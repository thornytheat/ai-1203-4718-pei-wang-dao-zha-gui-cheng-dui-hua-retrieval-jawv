from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from grid_dispatch_rag.config import RuntimeConfig
from grid_dispatch_rag.duty_handover import (
    HandoverAuthorizationError,
    HandoverIdempotencyConflict,
    HandoverNotFoundError,
    HandoverValidationError,
)
from grid_dispatch_rag.pipeline import GridDispatchRagPipeline
from grid_dispatch_rag.procedure_ver_index import (
    EffectiveOverlapError,
    ProcedureValidationError,
    ProcedureVersion,
    StaleProcedureVersionError,
)
from grid_dispatch_rag.substation_acl_store import (
    AclRule,
    AclValidationError,
    StaleAclVersionError,
)

ROUTE_CATALOG: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "服务健康检查与世代状态"},
    {"method": "GET", "path": "/routes", "summary": "列出所有已注册 HTTP API 端点"},
    {"method": "GET", "path": "/api/acl/rules", "summary": "查询变电站分级权限规则"},
    {"method": "POST", "path": "/api/acl/rules", "summary": "新增或基于乐观锁更新权限规则"},
    {"method": "POST", "path": "/api/acl/evaluate", "summary": "执行确定性优先级 ACL 权限裁决"},
    {"method": "GET", "path": "/api/procedures", "summary": "查询配网倒闸规程版本列表"},
    {"method": "POST", "path": "/api/procedures", "summary": "登记新规程版本并检测时间窗重叠"},
    {"method": "POST", "path": "/api/procedures/supersede", "summary": "升版规程并作废旧版递增世代"},
    {"method": "POST", "path": "/api/sessions/ask", "summary": "执行多轮倒闸规程对话检索与重检"},
    {"method": "GET", "path": "/api/sessions/{session_id}/audit", "summary": "审计会话历史依据单现行状态"},
    {"method": "POST", "path": "/api/journal/export", "summary": "原子导出问答台账 JSON 快照"},
    {"method": "POST", "path": "/api/handover/export", "summary": "从台账导出并签发值班交接单（权限过滤+前提裁决+幂等）"},
    {"method": "GET", "path": "/api/handover", "summary": "查询已签发值班交接单列表"},
    {"method": "GET", "path": "/api/handover/premises", "summary": "查询交接引证前提登记库"},
    {"method": "POST", "path": "/api/handover/premises", "summary": "登记引证依赖的前提条件"},
    {"method": "GET", "path": "/api/handover/{handover_id}", "summary": "获取值班交接单详情与回执"},
    {"method": "GET", "path": "/api/handover/{handover_id}/receipt", "summary": "重新获取签发回执（回执丢失重试不重复签发）"},
    {"method": "POST", "path": "/api/handover/{handover_id}/issue", "summary": "签发草稿交接单（幂等）"},
    {"method": "POST", "path": "/api/handover/{handover_id}/review", "summary": "有权复核人还原签发时冻结的引证快照"},
]

HANDOVER_PATH_PREFIXES = frozenset({"handover", "duty-handover", "shift-handover", "handover-sheet"})


class GridDispatchHttpServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        pipeline: GridDispatchRagPipeline,
    ) -> None:
        self.pipeline = pipeline
        super().__init__(server_address, GridDispatchRequestHandler)


class GridDispatchRequestHandler(BaseHTTPRequestHandler):
    server: GridDispatchHttpServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = int(self.headers.get("Content-Length", "0"))
        if raw_len <= 0:
            return {}
        raw_bytes = self.rfile.read(raw_len)
        parsed = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("请求体必须为 JSON 对象")
        return parsed

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        pipe = self.server.pipeline

        if path == "/healthz":
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "service": "grid_dispatch_rag",
                    "code_version": pipe.config.code_version,
                    "config_hash": pipe.config.config_hash,
                    "acl_generation": pipe.acl_store.get_generation(),
                    "index_generation": pipe.proc_index.get_generation(),
                },
            )
            return

        if path == "/routes":
            self._send_json(HTTPStatus.OK, {"routes": ROUTE_CATALOG})
            return

        if path == "/api/acl/rules":
            active_only = query.get("active_only", ["true"])[0].lower() != "false"
            rules = [rule.to_dict() for rule in pipe.acl_store.list_rules(active_only=active_only)]
            self._send_json(
                HTTPStatus.OK,
                {"acl_generation": pipe.acl_store.get_generation(), "rules": rules},
            )
            return

        if path == "/api/procedures":
            substation_id = query.get("substation_id", [None])[0]
            active_only = query.get("active_only", ["true"])[0].lower() != "false"
            versions = [
                item.to_dict()
                for item in pipe.proc_index.list_versions(
                    substation_id=substation_id,
                    active_only=active_only,
                )
            ]
            self._send_json(
                HTTPStatus.OK,
                {"index_generation": pipe.proc_index.get_generation(), "procedures": versions},
            )
            return

        parts = [seg for seg in path.split("/") if seg]
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "sessions" and parts[3] == "audit":
            session_id = parts[2]
            self._send_json(HTTPStatus.OK, pipe.audit_session(session_id))
            return

        if len(parts) >= 2 and parts[0] == "api" and parts[1] in HANDOVER_PATH_PREFIXES:
            self._handle_handover_get(parts[2:], query)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"未找到路由: {path}"})

    def _handle_handover_get(self, rest: list[str], query: dict[str, list[str]]) -> None:
        pipe = self.server.pipeline
        service = pipe.handover_service
        try:
            if not rest:
                sheets = service.list_handovers(
                    status=query.get("status", [None])[0],
                    successor_operator_id=query.get("successor_operator_id", [None])[0],
                )
                self._send_json(
                    HTTPStatus.OK,
                    {"count": len(sheets), "handovers": [sheet.to_dict() for sheet in sheets]},
                )
                return
            if rest[0] == "premises":
                premises = service.list_premises()
                self._send_json(
                    HTTPStatus.OK,
                    {"count": len(premises), "premises": [premise.to_dict() for premise in premises]},
                )
                return
            handover_id = rest[0]
            if len(rest) == 1:
                sheet = service.get_handover(handover_id)
                self._send_json(HTTPStatus.OK, sheet.to_dict())
                return
            if len(rest) == 2 and rest[1] == "receipt":
                receipt = service.get_receipt(handover_id)
                self._send_json(HTTPStatus.OK, receipt.to_dict())
                return
            if len(rest) == 2 and rest[1] == "review":
                reviewer_id = query.get("reviewer_operator_id", [""])[0]
                reconstruction = service.reconstruct_citations(
                    handover_id, reviewer_operator_id=reviewer_id
                )
                self._send_json(HTTPStatus.OK, reconstruction.to_dict())
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"未找到交接单路由: /api/handover/{'/'.join(rest)}"})
        except HandoverAuthorizationError as exc:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
        except HandoverNotFoundError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except (HandoverValidationError, ValueError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    def _handle_handover_post(self, path: str, body: dict[str, Any]) -> bool:
        pipe = self.server.pipeline
        service = pipe.handover_service
        normalized = path.rstrip("/")
        export_paths = {
            "/api/handover/export",
            "/api/duty-handover/export",
            "/api/shift-handover/export",
            "/api/handover-sheet/export",
            "/api/journal/handover/export",
        }
        if normalized in export_paths:
            request_body = dict(body)
            filename = request_body.pop("filename", None) or request_body.pop("output_filename", None)
            output_path = request_body.pop("output_path", None)
            sheet = service.export_handover(request_body)
            file_manifest = None
            if output_path:
                file_manifest = service.write_sheet_json(sheet, output_path)
            elif filename:
                target = pipe.config.data_dir / Path(str(filename)).name
                file_manifest = service.write_sheet_json(sheet, target)
            payload = sheet.to_dict()
            if file_manifest is not None:
                payload["file_manifest"] = file_manifest
            status = HTTPStatus.OK if sheet.replayed else HTTPStatus.CREATED
            self._send_json(status, payload)
            return True

        if normalized in {"/api/handover/premises", "/api/duty-handover/premises"}:
            if "premise_id" in body:
                premise = service.register_premise(body)
                registered = [premise.to_dict()]
            else:
                registered = [
                    service.register_premise(item).to_dict()
                    for item in body.get("premises", [])
                    if isinstance(item, dict)
                ]
            self._send_json(HTTPStatus.CREATED, {"premises": registered})
            return True

        parts = [seg for seg in normalized.split("/") if seg]
        # /api/handover/{id}/issue | /review （兼容各前缀别名）
        if (
            len(parts) == 4
            and parts[0] == "api"
            and parts[1] in HANDOVER_PATH_PREFIXES
            and parts[3] in {"issue", "review"}
        ):
            handover_id = parts[2]
            action = parts[3]
            if action == "issue":
                sheet = service.issue_handover(
                    handover_id,
                    idempotency_key=body.get("idempotency_key"),
                    issuer_operator_id=body.get("issuer_operator_id"),
                )
                self._send_json(HTTPStatus.OK, sheet.to_dict())
                return True
            reconstruction = service.reconstruct_citations(
                handover_id,
                reviewer_operator_id=str(body.get("reviewer_operator_id", "")),
            )
            self._send_json(HTTPStatus.OK, reconstruction.to_dict())
            return True

        return False

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        pipe = self.server.pipeline
        try:
            body = self._read_json_body()
            if path == "/api/acl/rules":
                if "expected_version" in body:
                    updated = pipe.acl_store.update_rule_optimistic(
                        str(body["rule_id"]),
                        int(body["expected_version"]),
                        priority=body.get("priority"),
                        effect=body.get("effect"),
                        max_clearance=body.get("max_clearance"),
                        active=body.get("active"),
                        note=body.get("note"),
                    )
                    self._send_json(HTTPStatus.OK, {"rule": updated.to_dict()})
                    return
                created = pipe.acl_store.create_rule(AclRule.from_dict(body))
                self._send_json(HTTPStatus.CREATED, {"rule": created.to_dict()})
                return

            if path == "/api/acl/evaluate":
                decision = pipe.acl_store.evaluate_access(
                    operator_id=str(body["operator_id"]),
                    substation_id=str(body["substation_id"]),
                    category=str(body["category"]),
                    requested_clearance=str(body["requested_clearance"]),
                )
                self._send_json(HTTPStatus.OK, decision.to_dict())
                return

            if path == "/api/procedures":
                strict_overlap = bool(body.get("strict_overlap", True))
                proc = ProcedureVersion.from_dict(body)
                stored, conflicts = pipe.proc_index.register_version(proc, strict_overlap=strict_overlap)
                self._send_json(
                    HTTPStatus.CREATED,
                    {
                        "procedure": stored.to_dict(),
                        "conflicts": [item.to_dict() for item in conflicts],
                    },
                )
                return

            if path == "/api/procedures/supersede":
                new_proc = ProcedureVersion.from_dict(body["new_procedure"])
                published, generation = pipe.proc_index.supersede_and_publish(
                    old_version_label=str(body["old_version_label"]),
                    expected_old_lock_rev=int(body["expected_old_lock_rev"]),
                    new_procedure=new_proc,
                )
                self._send_json(
                    HTTPStatus.OK,
                    {"procedure": published.to_dict(), "index_generation": generation},
                )
                return

            if path == "/api/sessions/ask":
                result = pipe.ask_turn(
                    session_id=str(body["session_id"]),
                    operator_id=str(body["operator_id"]),
                    substation_id=str(body["substation_id"]),
                    query=str(body["query"]),
                    as_of=body.get("as_of"),
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/journal/export":
                session_id = body.get("session_id")
                filename = str(body.get("filename", "journal_export.json"))
                target = pipe.config.data_dir / Path(filename).name
                manifest = pipe.journal.export_atomic_json(target, session_id=session_id)
                self._send_json(HTTPStatus.OK, manifest.to_dict())
                return

            if self._handle_handover_post(path, body):
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"未找到路由: {path}"})
        except (
            StaleAclVersionError,
            StaleProcedureVersionError,
            EffectiveOverlapError,
            HandoverIdempotencyConflict,
        ) as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
        except HandoverAuthorizationError as exc:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
        except HandoverNotFoundError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except (AclValidationError, ProcedureValidationError, HandoverValidationError, KeyError, ValueError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})


def create_server(
    host: str,
    port: int,
    *,
    config: RuntimeConfig | None = None,
    sample_dir: str | Path | None = None,
) -> GridDispatchHttpServer:
    pipeline = GridDispatchRagPipeline(config=config)
    if sample_dir is not None and Path(sample_dir).is_dir():
        pipeline.bootstrap_from_sample_dir(sample_dir)
    return GridDispatchHttpServer((host, port), pipeline=pipeline)

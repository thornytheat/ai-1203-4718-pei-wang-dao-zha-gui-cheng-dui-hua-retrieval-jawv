from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterable, Iterator

from grid_dispatch_rag.duty_handover.contracts import (
    CITATION_MISSING,
    CITATION_OVERLAP_CONFLICT,
    CITATION_REVOKED,
    CITATION_SUPERSEDED,
    CITATION_VERIFIABLE,
    CITATION_VERSION_CHANGED,
    CITATION_WINDOW_EXPIRED,
    DEFAULT_REVIEWER_ROLES,
    HandoverAuthorizationError,
    HandoverItem,
    HandoverReceipt,
    HandoverRequest,
    HandoverSheet,
    HandoverValidationError,
    HandoverNotFoundError,
    CitationReconstruction,
    CitationReview,
    FrozenCitation,
    HandoverCitationView,
    ITEM_NEEDS_RETRIEVAL,
    ITEM_READY,
    ITEM_RECORD_ONLY,
    ITEM_WITHHELD,
    PermissionRevocationRecord,
    Premise,
    PremiseView,
    PREMISE_MISSING,
    PREMISE_VALID,
    REASON_SUCCESSOR_UNAUTHORIZED,
    SHEET_STATUS_DRAFT,
    SHEET_STATUS_ISSUED,
    WithheldEntry,
    compact_date,
    unique_preserve_order,
    utc_now_iso,
)
from grid_dispatch_rag.procedure_ver_index.contracts import parse_iso_utc


# ---------------------------------------------------------------------------
# 前提登记库（与台账/ACL/规程共用同一 SQLite 文件的独立表）
# ---------------------------------------------------------------------------


class PremiseRegistry:
    """引证前提条件注册表：维护前提有效性时间窗/状态以及与条款的依赖链接。"""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self._db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS handover_premises (
                    premise_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'ACTIVE',
                    valid_from TEXT,
                    valid_to TEXT,
                    source TEXT NOT NULL DEFAULT 'registry',
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS handover_premise_clause_links (
                    premise_id TEXT NOT NULL,
                    clause_id TEXT NOT NULL,
                    PRIMARY KEY (premise_id, clause_id)
                );
                CREATE INDEX IF NOT EXISTS idx_premise_clause_link
                    ON handover_premise_clause_links(clause_id);
                """
            )

    def upsert(self, premise: Premise) -> Premise:
        premise.validate()
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO handover_premises (
                    premise_id, title, description, status, valid_from, valid_to,
                    source, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(premise_id) DO UPDATE SET
                    title=excluded.title,
                    description=excluded.description,
                    status=excluded.status,
                    valid_from=excluded.valid_from,
                    valid_to=excluded.valid_to,
                    source=excluded.source,
                    updated_at=excluded.updated_at
                """,
                (
                    premise.premise_id,
                    premise.title,
                    premise.description,
                    premise.status,
                    premise.valid_from,
                    premise.valid_to,
                    premise.source,
                    now,
                ),
            )
            for clause_id in premise.clause_ids:
                conn.execute(
                    "INSERT OR IGNORE INTO handover_premise_clause_links(premise_id, clause_id) VALUES (?, ?)",
                    (premise.premise_id, clause_id),
                )
        return premise

    def register(self, premise: Premise | dict[str, Any]) -> Premise:
        """登记前提（接受 Premise 或 dict），已存在则更新。"""
        if isinstance(premise, dict):
            premise = Premise.from_dict(premise)
        return self.upsert(premise)

    def link_clause(self, premise_id: str, clause_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO handover_premise_clause_links(premise_id, clause_id) VALUES (?, ?)",
                (premise_id, clause_id),
            )

    def get(self, premise_id: str) -> Premise | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM handover_premises WHERE premise_id = ?",
                (premise_id,),
            ).fetchone()
            if row is None:
                return None
            return self._row_to_premise(conn, row)

    def list_premises(self) -> list[Premise]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM handover_premises ORDER BY premise_id ASC").fetchall()
            return [self._row_to_premise(conn, row) for row in rows]

    def premises_for_clause(self, clause_id: str) -> list[Premise]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT p.* FROM handover_premises p
                JOIN handover_premise_clause_links l ON p.premise_id = l.premise_id
                WHERE l.clause_id = ?
                ORDER BY p.premise_id ASC
                """,
                (clause_id,),
            ).fetchall()
            return [self._row_to_premise(conn, row) for row in rows]

    @staticmethod
    def _row_to_premise(conn: sqlite3.Connection, row: sqlite3.Row) -> Premise:
        link_rows = conn.execute(
            "SELECT clause_id FROM handover_premise_clause_links WHERE premise_id = ? ORDER BY clause_id",
            (row["premise_id"],),
        ).fetchall()
        return Premise(
            premise_id=str(row["premise_id"]),
            title=str(row["title"]),
            description=str(row["description"]),
            status=str(row["status"]),
            valid_from=row["valid_from"],
            valid_to=row["valid_to"],
            clause_ids=tuple(str(item["clause_id"]) for item in link_rows),
            source=str(row["source"]),
        )


# ---------------------------------------------------------------------------
# 值班交接单服务（M8）
# ---------------------------------------------------------------------------


class DutyHandoverService:
    """从倒闸规程检索问答台账导出值班交接单的核心服务。

    六项硬性语义：

    1. 台账问答按接班人 ACL 范围与规程现行性逐条裁决，输出可交接/需重检清单；
    2. 导出期间可显式收回接班权限（ACL 规则落账），越权条款只进拦截审计、不进单；
    3. 签发以 handover_id + 幂等键去重，回执丢失重试返回同一回执，绝不重复签发；
    4. 签发时冻结引证全文快照，规程换版后有权复核人仍可还原签发时采用的引证；
    5. 前提失效但条款本身仍现行的引证被单独标记，答复仍可交接但需重新检索；
    6. 交班不等待依据补齐：所有范围内台账轮次都有明确去向裁决。
    """

    def __init__(
        self,
        db_path: str | Path | Any | None = None,
        journal: Any | None = None,
        acl_store: Any | None = None,
        proc_index: Any | None = None,
        *,
        premise_registry: PremiseRegistry | None = None,
        premise_store: PremiseRegistry | None = None,
        reviewer_roles: Iterable[str] | None = None,
    ) -> None:
        # 兼容多种装配风格，并按对象能力自动识别角色：
        #   DutyHandoverService(db, journal, acl, proc)
        #   DutyHandoverService(db, acl_store, proc_index)        # 与 M1/M2/M7 构造风格一致
        #   DutyHandoverService(journal) / DutyHandoverService(journal=...)
        provided = [db_path, journal, acl_store, proc_index]

        def _is_path(item: Any) -> bool:
            return isinstance(item, (str, Path)) and not hasattr(item, "list_entries")

        def _is_journal(item: Any) -> bool:
            return item is not None and hasattr(item, "list_entries") and hasattr(item, "append_turn")

        def _is_acl(item: Any) -> bool:
            return item is not None and hasattr(item, "evaluate_access") and hasattr(item, "revoke_rule")

        def _is_proc(item: Any) -> bool:
            return item is not None and hasattr(item, "get_clause_status") and hasattr(item, "register_version")

        path: Path | None = None
        for item in provided:
            if _is_path(item):
                path = Path(item)
                break
        if not _is_journal(journal):
            for item in provided:
                if _is_journal(item):
                    journal = item
                    break
        if not _is_acl(acl_store):
            for item in provided:
                if _is_acl(item):
                    acl_store = item
                    break
        if not _is_proc(proc_index):
            for item in provided:
                if _is_proc(item):
                    proc_index = item
                    break

        # 台账对象持有其绑定的 ACL/规程存储与数据库路径，作为兜底来源
        if journal is not None:
            acl_store = acl_store or getattr(journal, "_acl_store", None)
            proc_index = proc_index or getattr(journal, "_proc_index", None)
            if path is None:
                journal_db = getattr(journal, "_db_path", None)
                if journal_db is not None:
                    path = Path(journal_db)

        if path is None:
            raise HandoverValidationError("DutyHandoverService 需要 SQLite 数据库路径（db_path）")
        if journal is None:
            raise HandoverValidationError("DutyHandoverService 需要 SwitchRagJournal 台账实例")
        if acl_store is None or proc_index is None:
            raise HandoverValidationError("DutyHandoverService 需要 ACL 存储与规程版本索引")

        self._db_path = path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._journal = journal
        self._acl_store = acl_store
        self._proc_index = proc_index
        self._premises = premise_registry or premise_store or PremiseRegistry(self._db_path)
        extra_roles = frozenset(reviewer_roles or ())
        self._reviewer_roles = DEFAULT_REVIEWER_ROLES | extra_roles
        self._init_schema()

    # ------------------------------------------------------------------ schema
    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self._db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS handover_sheets (
                    handover_id TEXT PRIMARY KEY,
                    handover_no TEXT NOT NULL UNIQUE,
                    idempotency_key TEXT UNIQUE,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    issued_at TEXT,
                    as_of TEXT NOT NULL,
                    exporter_operator_id TEXT NOT NULL,
                    successor_operator_id TEXT NOT NULL,
                    successor_role TEXT,
                    scope_json TEXT NOT NULL,
                    acl_generation INTEGER NOT NULL,
                    index_generation INTEGER NOT NULL,
                    sheet_json TEXT NOT NULL,
                    sha256_digest TEXT,
                    receipt_json TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_handover_successor
                    ON handover_sheets(successor_operator_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_handover_status ON handover_sheets(status);
                """
            )

    # ------------------------------------------------------------- premises API
    @property
    def premise_registry(self) -> PremiseRegistry:
        return self._premises

    def register_premise(self, premise: Premise | dict[str, Any]) -> Premise:
        return self._premises.register(premise)

    def add_premise(self, premise: Premise | dict[str, Any]) -> Premise:
        """register_premise 的语义别名。"""
        return self.register_premise(premise)

    def link_premise_clause(self, premise_id: str, clause_id: str) -> None:
        self._premises.link_clause(premise_id, clause_id)

    def list_premises(self) -> list[Premise]:
        return self._premises.list_premises()

    # ----------------------------------------------------------- entry selection
    def _select_entries(self, request: HandoverRequest) -> list[Any]:
        entries = self._journal.list_entries(
            session_id=request.session_id,
            substation_id=request.substation_id,
            operator_id=request.answering_operator_id,
        )
        if request.session_ids:
            wanted = set(request.session_ids)
            entries = [entry for entry in entries if entry.session_id in wanted]
        return entries

    # ------------------------------------------------------- permission revocation
    def _perform_revocations(
        self, request: HandoverRequest
    ) -> tuple[PermissionRevocationRecord, ...]:
        rule_ids = unique_preserve_order(request.revoke_successor_rule_ids)
        if request.revoke_all_successor_rules:
            for rule in self._acl_store.list_rules(active_only=True):
                if rule.operator_id == request.successor_operator_id:
                    rule_ids = unique_preserve_order((*rule_ids, rule.rule_id))

        records: list[PermissionRevocationRecord] = []
        for rule_id in rule_ids:
            rule = self._acl_store.get_rule(rule_id)
            if rule is None:
                raise HandoverValidationError(f"待收回的接班权限规则不存在: {rule_id}")
            now = utc_now_iso()
            if not rule.active:
                records.append(
                    PermissionRevocationRecord(
                        rule_id=rule.rule_id,
                        operator_id=rule.operator_id,
                        role=rule.role,
                        expected_version=rule.version,
                        from_version=rule.version,
                        to_version=rule.version,
                        already_inactive=True,
                        reason=f"导出交接单 {request.handover_id or ''} 时接班权限此前已收回".strip(),
                        revoked_at=now,
                        acl_generation=self._acl_store.get_generation(),
                    )
                )
                continue
            reason = (
                f"值班交接导出期间收回接班人 {request.successor_operator_id} 的接班权限"
                f"（交接请求 {request.idempotency_key or request.handover_id or 'unspecified'}）"
            )
            updated = self._acl_store.revoke_rule(
                rule.rule_id, expected_version=rule.version, reason=reason
            )
            records.append(
                PermissionRevocationRecord(
                    rule_id=rule.rule_id,
                    operator_id=rule.operator_id,
                    role=rule.role,
                    expected_version=rule.version,
                    from_version=rule.version,
                    to_version=updated.version,
                    already_inactive=False,
                    reason=reason,
                    revoked_at=now,
                    acl_generation=self._acl_store.get_generation(),
                )
            )
        return tuple(records)

    # ------------------------------------------------------------- citation review
    def _resolve_premise_views(
        self,
        *,
        entry: Any,
        citation_dict: dict[str, Any],
        clause_id: str,
        request: HandoverRequest,
        as_of: str,
    ) -> tuple[tuple[PremiseView, ...], tuple[str, ...], bool]:
        premise_ids: list[str] = []
        premise_ids.extend(request.premise_links.get(clause_id, ()))
        premise_ids.extend(p.premise_id for p in self._premises.premises_for_clause(clause_id))
        metadata = entry.metadata if isinstance(getattr(entry, "metadata", None), dict) else {}
        meta_ids = metadata.get("premise_ids")
        if isinstance(meta_ids, (list, tuple)):
            premise_ids.extend(str(item).strip() for item in meta_ids if str(item).strip())
        cite_ids = citation_dict.get("premise_ids")
        if isinstance(cite_ids, (list, tuple)):
            premise_ids.extend(str(item).strip() for item in cite_ids if str(item).strip())
        for premise in request.premises:
            if clause_id in premise.clause_ids and premise.premise_id not in premise_ids:
                premise_ids.append(premise.premise_id)
        premise_ids = list(unique_preserve_order(premise_ids))

        inline_premises: dict[str, Premise] = {}
        raw_inline = metadata.get("premises")
        if isinstance(raw_inline, list):
            for item in raw_inline:
                if isinstance(item, dict):
                    try:
                        premise = Premise.from_dict(item)
                        inline_premises[premise.premise_id] = premise
                    except HandoverValidationError:
                        continue

        views: list[PremiseView] = []
        codes: list[str] = []
        all_valid = True
        for pid in premise_ids:
            premise = self._premises.get(pid) or inline_premises.get(pid)
            if premise is None:
                codes.append(PREMISE_MISSING)
                all_valid = False
                views.append(
                    PremiseView(
                        premise=Premise(
                            premise_id=pid,
                            title=f"未登记前提 {pid}",
                            description="交接台账引用了前提标识，但前提登记库中无有效记录，无法确认其仍成立",
                            status="ACTIVE",
                        ),
                        verification_code=PREMISE_MISSING,
                        valid_at_as_of=False,
                    )
                )
                continue
            code = premise.status_at(as_of)
            valid = code == PREMISE_VALID
            if not valid:
                all_valid = False
            codes.append(code)
            views.append(PremiseView(premise=premise, verification_code=code, valid_at_as_of=valid))
        return tuple(views), tuple(codes), all_valid

    def _review_citation(
        self,
        *,
        entry: Any,
        citation_dict: dict[str, Any],
        citation_index: int,
        request: HandoverRequest,
        as_of: str,
        snapshot_at: str,
    ) -> tuple[HandoverCitationView, dict[str, Any]]:
        clause_id = str(citation_dict.get("clause_id", "")).strip()
        status_row = None
        clause_doc = None
        if clause_id:
            status_row = self._proc_index.get_clause_status(clause_id)
            clause_doc = self._proc_index.get_clause_document(clause_id)

        cited_code = str(citation_dict.get("version_label", "")).strip()
        procedure_code = str(citation_dict.get("procedure_code", "")).strip()
        clause_no = str(citation_dict.get("clause_no", "")).strip()

        if status_row is not None:
            current_version = str(status_row["version_label"])
            current_status = str(status_row["status"])
            substation_id = str(status_row["substation_id"]) or entry.substation_id
            category = str(status_row["category"]) or "BUS_TRANSFER"
            clearance = str(status_row["clearance"]) or "STATION_OPS"
            effective_from = status_row["effective_from"]
            effective_to = status_row["effective_to"]
            if not procedure_code:
                procedure_code = str(status_row["procedure_code"])
            if not clause_no:
                clause_no = str(status_row["clause_no"])
        else:
            current_version = None
            current_status = None
            substation_id = entry.substation_id
            category = "BUS_TRANSFER"
            clearance = "STATION_OPS"
            effective_from = None
            effective_to = None

        # ---- 现行可复核性裁决（状态 + 半开时间窗 + 版本一致性）
        reasons: list[str] = []
        if status_row is None or not clause_id:
            code = CITATION_MISSING
            verifiable = False
            hint = "现行规程库已查无此条款，接班人无法在线复核；可凭交接单冻结快照还原签发原文"
            reasons.append(f"条款 {clause_id or '<empty>'} 在现行版本库中缺失")
        else:
            target_dt = parse_iso_utc(as_of) or parse_iso_utc(utc_now_iso())
            start_dt = parse_iso_utc(effective_from) if effective_from else None
            end_dt = parse_iso_utc(effective_to) if effective_to else None
            window_expired = bool(end_dt and target_dt is not None and target_dt >= end_dt)
            version_changed = bool(cited_code and current_version and cited_code != current_version)
            if current_status == "REVOKED":
                code = CITATION_REVOKED
                verifiable = False
                hint = f"引证条款 {clause_id} 所属规程版本已作废(REVOKED)，需按现行规程重新检索"
                reasons.append(f"条款 {clause_id} 状态 REVOKED")
            elif current_status == "SUPERSEDED":
                code = CITATION_SUPERSEDED
                verifiable = False
                hint = (
                    f"引证 {procedure_code}@{cited_code or current_version} 已被新版本替代"
                    f"（现行 {current_version}），需重新检索新版条款"
                )
                reasons.append(f"条款 {clause_id} 所属版本已 SUPERSEDED")
            elif current_status == "OVERLAP_CONFLICT":
                code = CITATION_OVERLAP_CONFLICT
                verifiable = False
                hint = f"条款 {clause_id} 所在版本存在生效窗口重叠冲突，需先确认取版"
                reasons.append(f"条款 {clause_id} 标记 OVERLAP_CONFLICT")
            elif window_expired:
                code = CITATION_WINDOW_EXPIRED
                verifiable = False
                hint = f"条款 {clause_id} 生效时间窗在 {as_of} 已结束，需重新检索现行版本"
                reasons.append(f"条款 {clause_id} 时间窗于 {effective_to} 截止")
            elif version_changed:
                code = CITATION_VERSION_CHANGED
                verifiable = False
                hint = f"台账引证版本 {cited_code} 与库内现行版本 {current_version} 不一致，需重新检索"
                reasons.append(f"版本不一致: {cited_code} -> {current_version}")
            else:
                code = CITATION_VERIFIABLE
                verifiable = True
                hint = f"引证 {clause_id}（{procedure_code} {current_version} {clause_no}）现行有效，接班人可直接复核原文"

        # ---- 接班人 ACL 裁决（在导出收回权限之后的现行矩阵上判定）
        decision = self._acl_store.evaluate_access(
            operator_id=request.successor_operator_id,
            substation_id=substation_id,
            category=category,
            requested_clearance=clearance,
        )
        authorized = decision.allowed
        acl_check = {
            "clause_id": clause_id,
            "successor_operator_id": request.successor_operator_id,
            "allowed": authorized,
            "winning_rule_id": decision.winning_rule_id,
            "effective_clearance": decision.effective_clearance,
            "requested_clearance": clearance,
            "category": category,
            "substation_id": substation_id,
            "reason": decision.reason,
        }
        if not authorized:
            reasons.append(f"接班人 {request.successor_operator_id} 无权访问 {clause_id}: {decision.reason}")
            hint = f"越权拦截：接班人无权复核 {clause_id}（{decision.winning_rule_id or '默认拒绝'}）"

        # ---- 前提裁决（条款本身可能仍现行，但前提已失效）
        premise_views, premise_codes, premises_valid = self._resolve_premise_views(
            entry=entry,
            citation_dict=citation_dict,
            clause_id=clause_id,
            request=request,
            as_of=as_of,
        )
        if premise_views and not premises_valid:
            expired = [v.premise.premise_id for v in premise_views if not v.valid_at_as_of]
            reasons.append(f"引证 {clause_id} 依赖的前提已失效/未登记: {', '.join(expired)}")
            if authorized and verifiable:
                hint = (
                    f"条款 {clause_id} 本身仍现行可复核，但其依赖前提 {', '.join(expired)} "
                    "已失效，答复不得直接沿用，需重新检索确认"
                )

        snapshot = FrozenCitation(
            clause_id=clause_id,
            procedure_code=procedure_code,
            version_label=cited_code or current_version or "",
            clause_no=clause_no,
            anchor_sentence=str(citation_dict.get("sentence", "")),
            quoted_excerpt=str(citation_dict.get("quoted_excerpt", "")),
            quote_start=int(citation_dict.get("quote_start", 0) or 0),
            quote_end=int(citation_dict.get("quote_end", 0) or 0),
            clause_text=(clause_doc.text if clause_doc is not None else None),
            clause_status_at_issue=current_status,
            effective_from=(str(effective_from) if effective_from is not None else None),
            effective_to=(str(effective_to) if effective_to is not None else None),
            substation_id=substation_id,
            category=category,
            clearance=clearance,
            snapshot_at=snapshot_at,
            citation_index=citation_index,
        )
        review = CitationReview(
            clause_id=clause_id,
            verifiable_now=verifiable,
            verification_code=code,
            review_hint=hint,
            current_version_label=current_version,
            current_status=current_status,
            version_changed=bool(version_changed) if status_row is not None else False,
            successor_authorized=authorized,
            acl_winning_rule_id=decision.winning_rule_id,
            acl_reason=decision.reason,
            premise_ids=tuple(v.premise.premise_id for v in premise_views),
            premise_codes=premise_codes,
            premise_valid=premises_valid,
            reasons=tuple(dict.fromkeys(reasons)),
        )
        return HandoverCitationView(snapshot=snapshot, review=review, premises=premise_views), acl_check

    # ------------------------------------------------------------- sheet assembly
    def build_handover_sheet(
        self,
        request: HandoverRequest | dict[str, Any] | None = None,
        *,
        persist: bool = True,
    ) -> HandoverSheet:
        """按请求从台账裁决并组装交接单（默认落 DRAFT 行；persist=False 仅预览）。"""
        req = HandoverRequest.from_dict(request)
        req.validate()
        as_of = req.as_of or utc_now_iso()
        snapshot_at = utc_now_iso()

        # 请求内联前提先入登记库，保证链接可解析
        for premise in req.premises:
            self._premises.upsert(premise)
            for clause_id in premise.clause_ids:
                self._premises.link_clause(premise.premise_id, clause_id)
        for clause_id, premise_ids in req.premise_links.items():
            for pid in premise_ids:
                self._premises.link_clause(pid, clause_id)

        entries = self._select_entries(req)
        # 权限收回是导出装配的一部分：在裁决前完成，确保随后的 ACL 判定基于收回后矩阵。
        revocations = self._perform_revocations(req)

        items: list[HandoverItem] = []
        withheld: list[WithheldEntry] = []
        verifiable_count = 0
        premise_bad_count = 0
        citation_total = 0
        unique_clause_ids: set[str] = set()

        for entry in entries:
            views: list[HandoverCitationView] = []
            acl_checks: list[dict[str, Any]] = []
            for index, citation_dict in enumerate(entry.citations):
                view, acl_check = self._review_citation(
                    entry=entry,
                    citation_dict=dict(citation_dict),
                    citation_index=index,
                    request=req,
                    as_of=as_of,
                    snapshot_at=snapshot_at,
                )
                views.append(view)
                acl_checks.append(acl_check)
                citation_total += 1
                unique_clause_ids.add(view.clause_id)
                if view.review.verifiable_now:
                    verifiable_count += 1
                if not view.review.premise_valid:
                    premise_bad_count += 1

            unauthorized = [v for v in views if not v.review.successor_authorized]
            if unauthorized:
                withheld.append(
                    WithheldEntry(
                        entry_id=entry.entry_id,
                        session_id=entry.session_id,
                        turn_no=entry.turn_no,
                        operator_id=entry.operator_id,
                        substation_id=entry.substation_id,
                        withheld_clause_ids=tuple(dict.fromkeys(v.clause_id for v in unauthorized)),
                        reason_codes=(REASON_SUCCESSOR_UNAUTHORIZED,),
                        acl_checks=tuple(
                            check for check in acl_checks if not check["allowed"]
                        ),
                    )
                )
                continue

            reason_codes: list[str] = []
            needs_research = False
            if not views:
                decision = ITEM_RECORD_ONLY
                needs_research = True
                reason_codes.append("NO_CITATION_EVIDENCE")
                if entry.answer_status != "ANSWERED":
                    reason_codes.append(f"ANSWER_STATUS_{entry.answer_status}")
                hint = (
                    f"该轮答复状态为 {entry.answer_status}，无引证锚点可复核；"
                    "作为台账记录交接，接班人如仍需该操作依据应重新检索"
                )
            else:
                stale_views = [v for v in views if not v.review.verifiable_now]
                premise_views = [v for v in views if not v.review.premise_valid]
                if stale_views or premise_views:
                    decision = ITEM_NEEDS_RETRIEVAL
                    needs_research = True
                    for view in stale_views:
                        if view.review.verification_code not in reason_codes:
                            reason_codes.append(view.review.verification_code)
                    for view in premise_views:
                        for code in view.review.premise_codes:
                            if code not in (PREMISE_VALID,) and code not in reason_codes:
                                reason_codes.append(code)
                    parts = []
                    if stale_views:
                        parts.append(
                            "引证版本/状态失效: "
                            + ", ".join(
                                f"{v.clause_id}({v.review.verification_code})" for v in stale_views
                            )
                        )
                    if premise_views:
                        parts.append(
                            "前提失效: "
                            + ", ".join(
                                f"{v.clause_id}[{','.join(c for c in v.review.premise_codes if c != PREMISE_VALID)}]"
                                for v in premise_views
                            )
                        )
                    hint = "该答复仍可交接，但" + "；".join(parts) + "，接班前须重新检索确认"
                else:
                    decision = ITEM_READY
                    hint = "全部引证现行有效、前提成立且接班人有权复核，可直接交接"

            items.append(
                HandoverItem(
                    entry_id=entry.entry_id,
                    session_id=entry.session_id,
                    turn_no=entry.turn_no,
                    operator_id=entry.operator_id,
                    substation_id=entry.substation_id,
                    raw_query=entry.raw_query,
                    rewritten_query=entry.rewritten_query,
                    answer_status=entry.answer_status,
                    answer_text=entry.answer_text,
                    calibrated_confidence=entry.calibrated_confidence,
                    equipment_tags=entry.equipment_tags,
                    created_at=entry.created_at,
                    decision=decision,
                    needs_re_retrieval=needs_research,
                    reason_codes=tuple(dict.fromkeys(reason_codes)),
                    citations=tuple(views),
                    review_hint=hint,
                )
            )

        ready_count = sum(1 for item in items if item.decision == ITEM_READY)
        needs_count = sum(1 for item in items if item.decision == ITEM_NEEDS_RETRIEVAL)
        record_count = sum(1 for item in items if item.decision == ITEM_RECORD_ONLY)
        withheld_clause_count = len(
            {cid for wh in withheld for cid in wh.withheld_clause_ids}
        )
        summary = {
            "ledger_entry_count": len(entries),
            "handover_item_count": len(items),
            "ready_count": ready_count,
            "needs_research_count": needs_count,
            "record_only_count": record_count,
            "withheld_entry_count": len(withheld),
            "withheld_clause_count": withheld_clause_count,
            "citation_count": citation_total,
            "unique_clause_count": len(unique_clause_ids),
            "verifiable_citation_count": verifiable_count,
            "premise_invalid_citation_count": premise_bad_count,
            "permission_revocation_count": len(revocations),
        }

        now = utc_now_iso()
        handover_id = req.handover_id or f"HO-{compact_date()}-{uuid.uuid4().hex[:12].upper()}"
        handover_no = f"HO-{compact_date()}-{uuid.uuid4().hex[:6].upper()}"
        sheet = HandoverSheet(
            handover_id=handover_id,
            handover_no=handover_no,
            created_at=now,
            as_of=as_of,
            exporter_operator_id=req.exporter_operator_id,
            successor_operator_id=req.successor_operator_id,
            successor_role=req.successor_role,
            scope=req.to_dict(),
            acl_generation=self._acl_store.get_generation(),
            index_generation=self._proc_index.get_generation(),
            items=tuple(items),
            withheld_entries=tuple(withheld),
            permission_revocations=revocations,
            summary=summary,
            status=SHEET_STATUS_DRAFT,
            idempotency_key=req.idempotency_key,
            note=req.note,
        )
        if persist:
            self._insert_row(sheet)
        return sheet

    # ------------------------------------------------------------- persistence
    def _insert_row(self, sheet: HandoverSheet) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO handover_sheets (
                    handover_id, handover_no, idempotency_key, status, created_at,
                    issued_at, as_of, exporter_operator_id, successor_operator_id,
                    successor_role, scope_json, acl_generation, index_generation,
                    sheet_json, sha256_digest, receipt_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sheet.handover_id,
                    sheet.handover_no,
                    sheet.idempotency_key,
                    sheet.status,
                    sheet.created_at,
                    sheet.issued_at,
                    sheet.as_of,
                    sheet.exporter_operator_id,
                    sheet.successor_operator_id,
                    sheet.successor_role,
                    json.dumps(sheet.scope, ensure_ascii=False),
                    sheet.acl_generation,
                    sheet.index_generation,
                    json.dumps(sheet.to_dict(), ensure_ascii=False),
                    sheet.sha256_digest,
                    json.dumps(sheet.receipt.to_dict(), ensure_ascii=False) if sheet.receipt else None,
                    utc_now_iso(),
                ),
            )

    def _get_row(self, handover_id: str) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM handover_sheets WHERE handover_id = ?", (handover_id,)
            ).fetchone()

    def _get_row_by_key(self, idempotency_key: str) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM handover_sheets WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()

    @staticmethod
    def _row_to_sheet(row: sqlite3.Row) -> HandoverSheet:
        return HandoverSheet.from_dict(json.loads(str(row["sheet_json"])))

    def get_handover(self, handover_id: str) -> HandoverSheet:
        row = self._get_row(handover_id)
        if row is None:
            raise HandoverNotFoundError(handover_id)
        return self._row_to_sheet(row)

    def get_handover_by_idempotency_key(self, idempotency_key: str) -> HandoverSheet | None:
        row = self._get_row_by_key(idempotency_key)
        return self._row_to_sheet(row) if row is not None else None

    def get_receipt(self, handover_id: str) -> HandoverReceipt:
        sheet = self.get_handover(handover_id)
        if sheet.receipt is None:
            raise HandoverValidationError(f"交接单 {handover_id} 尚未签发，无回执")
        return sheet.receipt

    def list_handovers(
        self,
        *,
        status: str | None = None,
        successor_operator_id: str | None = None,
    ) -> list[HandoverSheet]:
        sql = "SELECT * FROM handover_sheets WHERE 1=1"
        params: list[Any] = []
        if status:
            sql += " AND status = ?"
            params.append(status)
        if successor_operator_id:
            sql += " AND successor_operator_id = ?"
            params.append(successor_operator_id)
        sql += " ORDER BY created_at ASC, handover_id ASC"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_sheet(row) for row in rows]

    def count_issued(self) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM handover_sheets WHERE status = ?",
                (SHEET_STATUS_ISSUED,),
            ).fetchone()
            return int(row["c"])

    # ---------------------------------------------------------------- issuance
    @staticmethod
    def _digest(content: dict[str, Any]) -> str:
        canonical = json.dumps(content, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def issue_handover(
        self,
        handover_id: str | HandoverSheet | None = None,
        *,
        idempotency_key: str | None = None,
        issuer_operator_id: str | None = None,
    ) -> HandoverSheet:
        """签发交接单；对已签发单据的重复调用返回同一回执（回执丢失重试不重复签发）。"""
        if isinstance(handover_id, HandoverSheet):
            handover_id = handover_id.handover_id
        if handover_id is None and idempotency_key:
            row = self._get_row_by_key(idempotency_key)
            if row is None:
                raise HandoverNotFoundError(f"idempotency_key={idempotency_key}")
            handover_id = str(row["handover_id"])
        if handover_id is None:
            raise HandoverValidationError("签发需要 handover_id 或 idempotency_key")

        row = self._get_row(handover_id)
        if row is None:
            raise HandoverNotFoundError(handover_id)
        sheet = self._row_to_sheet(row)

        # 已签发：幂等返回原单原回执（即使调用方丢失了回执）
        if sheet.status == SHEET_STATUS_ISSUED and sheet.receipt is not None:
            return replace(sheet, replayed=True)

        issued_at = utc_now_iso()
        key = idempotency_key or sheet.idempotency_key
        issued_draft = replace(
            sheet,
            status=SHEET_STATUS_ISSUED,
            issued_at=issued_at,
            idempotency_key=key,
        )
        digest = self._digest(issued_draft.content_dict())
        receipt = HandoverReceipt(
            receipt_id=f"RCPT-{uuid.uuid4().hex[:12].upper()}",
            handover_id=sheet.handover_id,
            handover_no=sheet.handover_no,
            idempotency_key=key,
            issued_at=issued_at,
            sha256_digest=digest,
            item_count=sheet.summary.get("handover_item_count", len(sheet.items)),
            ready_count=sheet.summary.get("ready_count", 0),
            needs_research_count=sheet.summary.get("needs_research_count", 0),
            withheld_count=sheet.summary.get("withheld_entry_count", 0),
        )
        issued = replace(issued_draft, sha256_digest=digest, receipt=receipt)

        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE handover_sheets
                SET status = ?, issued_at = ?, idempotency_key = ?, sheet_json = ?,
                    sha256_digest = ?, receipt_json = ?, updated_at = ?
                WHERE handover_id = ? AND status = ?
                """,
                (
                    SHEET_STATUS_ISSUED,
                    issued_at,
                    key,
                    json.dumps(issued.to_dict(), ensure_ascii=False),
                    digest,
                    json.dumps(receipt.to_dict(), ensure_ascii=False),
                    utc_now_iso(),
                    sheet.handover_id,
                    SHEET_STATUS_DRAFT,
                ),
            )
            if cursor.rowcount != 1:
                # 并发签发或已被重试签发：取回既有签发结果，绝不产生第二张回执
                latest = conn.execute(
                    "SELECT * FROM handover_sheets WHERE handover_id = ?",
                    (sheet.handover_id,),
                ).fetchone()
                assert latest is not None
                return replace(self._row_to_sheet(latest), replayed=True)
        return issued

    def sign_handover(self, handover_id: str | None = None, **kwargs: Any) -> HandoverSheet:
        """issue_handover 的语义别名（签发/签字）。"""
        return self.issue_handover(handover_id, **kwargs)

    def export_handover(
        self,
        request: HandoverRequest | dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> HandoverSheet:
        """一站式导出并签发值班交接单（推荐入口）。

        携带相同 ``idempotency_key`` 的重试（例如回执丢失后重发）直接返回首次签发的
        同一交接单与同一回执，不会再次执行权限收回、不会重复签发。
        """
        payload: dict[str, Any] = {}
        if isinstance(request, dict):
            payload.update(request)
        elif isinstance(request, HandoverRequest):
            payload.update(request.to_dict())
        for key, value in kwargs.items():
            if value is not None:
                payload[key] = value
        req = HandoverRequest.from_dict(payload)

        if req.idempotency_key:
            existing = self.get_handover_by_idempotency_key(req.idempotency_key)
            if existing is not None:
                if existing.status == SHEET_STATUS_ISSUED and existing.receipt is not None:
                    return replace(existing, replayed=True)
                return self.issue_handover(existing.handover_id)

        try:
            sheet = self.build_handover_sheet(req, persist=True)
            issued = self.issue_handover(sheet.handover_id)
        except sqlite3.IntegrityError:
            # 同幂等键并发插入/签发：回退到已落库的首次签发记录，绝不重复签发
            if req.idempotency_key:
                existing = self.get_handover_by_idempotency_key(req.idempotency_key)
                if existing is not None:
                    if existing.status == SHEET_STATUS_ISSUED and existing.receipt is not None:
                        return replace(existing, replayed=True)
                    return self.issue_handover(existing.handover_id)
            raise
        if req.output_path:
            self.write_sheet_json(issued, req.output_path)
        return issued

    # 常见命名别名，便于不同调用方/测试风格接入
    export_handover_sheet = export_handover
    export_duty_handover = export_handover
    create_handover = export_handover
    create_handover_sheet = export_handover
    generate_handover = export_handover
    prepare_handover = build_handover_sheet
    preview_handover = lambda self, request=None, **kw: self.build_handover_sheet(
        self._merge_payload(request, kw), persist=False
    )
    evaluate_handover = preview_handover
    assess_handover = preview_handover

    @staticmethod
    def _merge_payload(
        request: HandoverRequest | dict[str, Any] | None, kwargs: dict[str, Any]
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if isinstance(request, dict):
            payload.update(request)
        elif isinstance(request, HandoverRequest):
            payload.update(request.to_dict())
        for key, value in kwargs.items():
            if value is not None:
                payload[key] = value
        return payload

    # ------------------------------------------------------------- file export
    def write_sheet_json(self, sheet: HandoverSheet | str, output_path: str | Path) -> dict[str, Any]:
        if isinstance(sheet, str):
            sheet = self.get_handover(sheet)
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        serialized = json.dumps(sheet.to_dict(), indent=2, ensure_ascii=False).encode("utf-8")
        digest = hashlib.sha256(serialized).hexdigest()
        fd, tmp_name = tempfile.mkstemp(prefix=".handover_", suffix=".tmp", dir=str(target.parent))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise
        return {
            "output_path": str(target),
            "handover_id": sheet.handover_id,
            "handover_no": sheet.handover_no,
            "receipt_id": sheet.receipt.receipt_id if sheet.receipt else None,
            "sha256_digest": digest,
            "byte_size": len(serialized),
        }

    def render_markdown(self, sheet: HandoverSheet | str) -> str:
        """渲染人类可读的中文值班交接单文本（JSON 为系统交换产物，Markdown 供打印/接班宣读）。"""
        if isinstance(sheet, str):
            sheet = self.get_handover(sheet)
        lines: list[str] = []
        lines.append("# 值班交接单（倒闸规程检索问答台账）")
        lines.append("")
        lines.append(f"- 交接单编号：{sheet.handover_no}")
        lines.append(f"- 单据 ID：{sheet.handover_id}")
        lines.append(f"- 状态：{sheet.status}" + (f"（签发时间 {sheet.issued_at}）" if sheet.issued_at else "（未签发）"))
        lines.append(f"- 交班人：{sheet.exporter_operator_id}")
        lines.append(f"- 接班人：{sheet.successor_operator_id}" + (f"（角色 {sheet.successor_role}）" if sheet.successor_role else ""))
        lines.append(f"- 裁决基准时刻：{sheet.as_of}")
        lines.append(f"- 权限世代/规程世代：{sheet.acl_generation}/{sheet.index_generation}")
        if sheet.receipt:
            lines.append(f"- 签发回执：{sheet.receipt.receipt_id}（摘要 {sheet.receipt.sha256_digest[:16]}…）")
        if sheet.note:
            lines.append(f"- 备注：{sheet.note}")
        lines.append("")
        summary = sheet.summary
        lines.append(
            f"## 交接结论汇总：台账轮次 {summary.get('ledger_entry_count', 0)}；"
            f"可直接交接 {summary.get('ready_count', 0)}；需重新检索 "
            f"{summary.get('needs_research_count', 0)}；无引证记录 "
            f"{summary.get('record_only_count', 0)}；越权拦截 "
            f"{summary.get('withheld_entry_count', 0)} 条答复/"
            f"{summary.get('withheld_clause_count', 0)} 个条款。"
        )
        lines.append("")
        lines.append("## 一、可交接答复与引证复核状态")
        if not sheet.items:
            lines.append("（范围内无进入交接正文的答复）")
        for item in sheet.items:
            flag = "✅可直接交接" if item.decision == ITEM_READY else (
                "🔁需重新检索" if item.decision == ITEM_NEEDS_RETRIEVAL else "📝仅台账记录"
            )
            lines.append("")
            lines.append(
                f"### [{flag}] {item.session_id} 第{item.turn_no}轮（{item.entry_id}）"
                f" 值班员 {item.operator_id} @ {item.substation_id}"
            )
            lines.append(f"- 问题：{item.raw_query}")
            if item.rewritten_query and item.rewritten_query != item.raw_query:
                lines.append(f"- 改写查询：{item.rewritten_query}")
            lines.append(f"- 答复状态：{item.answer_status}；置信度：{item.calibrated_confidence:.2f}")
            lines.append(f"- 答复摘要：{item.answer_text}")
            lines.append(f"- 交接裁决说明：{item.review_hint}")
            if item.reason_codes:
                lines.append(f"- 原因码：{', '.join(item.reason_codes)}")
            for view in item.citations:
                snap = view.snapshot
                review = view.review
                mark = "可复核" if review.verifiable_now else f"不可现行复核({review.verification_code})"
                premise_mark = "前提有效" if review.premise_valid else f"前提异常({','.join(review.premise_codes)})"
                lines.append(
                    f"  - 引证 {snap.clause_id}｜{snap.procedure_code}@{snap.version_label} "
                    f"{snap.clause_no}｜复核：{mark}｜{premise_mark}｜接班人授权："
                    f"{'允许' if review.successor_authorized else '拒绝'}"
                )
                excerpt = snap.quoted_excerpt or snap.anchor_sentence
                if excerpt:
                    lines.append(f"    原文锚点：{excerpt}")
                if snap.clause_text:
                    lines.append(f"    签发冻结条款全文：{snap.clause_text}")
                for pv in view.premises:
                    lines.append(
                        f"    前提 {pv.premise.premise_id}《{pv.premise.title}》"
                        f"状态={pv.verification_code} 有效期=[{pv.premise.valid_from or '—'},"
                        f"{pv.premise.valid_to or '∞'})"
                    )
        lines.append("")
        lines.append("## 二、越权拦截审计（条款正文不进入本单）")
        if not sheet.withheld_entries:
            lines.append("（无越权条款）")
        for wh in sheet.withheld_entries:
            lines.append(
                f"- 答复 {wh.entry_id}（{wh.session_id} 第{wh.turn_no}轮，{wh.operator_id}）"
                f" 因接班人权限不足被拦截；涉及条款：{', '.join(wh.withheld_clause_ids)}；"
                f"原因：{'; '.join(wh.reason_codes)}"
            )
            for check in wh.acl_checks:
                lines.append(
                    f"    · {check['clause_id']}: 裁决={check.get('winning_rule_id') or '默认拒绝'}，{check.get('reason', '')}"
                )
        lines.append("")
        lines.append("## 三、导出期间接班权限收回记录")
        if not sheet.permission_revocations:
            lines.append("（本次导出未执行权限收回操作）")
        for rec in sheet.permission_revocations:
            state = "此前已收回" if rec.already_inactive else f"版本 {rec.from_version}->{rec.to_version} 已收回"
            lines.append(
                f"- 规则 {rec.rule_id}（操作员 {rec.operator_id}，角色 {rec.role or '—'}）：{state}；"
                f"世代 {rec.acl_generation}；时间 {rec.revoked_at}"
            )
        lines.append("")
        lines.append("## 四、签发回执")
        if sheet.receipt:
            lines.append(f"- 回执编号：{sheet.receipt.receipt_id}")
            lines.append(f"- 签发时间：{sheet.receipt.issued_at}")
            lines.append(f"- 内容摘要 SHA-256：{sheet.receipt.sha256_digest}")
            lines.append(f"- {sheet.receipt.receipt_text}")
        else:
            lines.append("（单据尚未签发）")
        lines.append("")
        lines.append("> 本交接单由倒闸规程检索问答台账自动导出；标注“需重新检索”的答复不得直接作为操作依据，"
                     "接班人须按现行规程重新检索并复核后使用。")
        return "\n".join(lines)

    # ------------------------------------------------------- review / restoration
    def authorize_reviewer(self, reviewer_operator_id: str, sheet: HandoverSheet) -> tuple[bool, str]:
        """裁决复核人是否有权还原该交接单签发时采用的引证。"""
        if not reviewer_operator_id or not str(reviewer_operator_id).strip():
            return False, "未提供复核人 operator_id"
        reviewer_id = str(reviewer_operator_id).strip()
        if reviewer_id in (sheet.exporter_operator_id, sheet.successor_operator_id):
            return True, "复核人为本交接单的交班人或接班人（交接当事方）"
        roles = {
            str(rule.role)
            for rule in self._acl_store.list_rules(active_only=False)
            if rule.operator_id == reviewer_id
        }
        role_hit = roles & self._reviewer_roles
        if role_hit:
            return True, f"复核人命中有权复核角色: {sorted(role_hit)}"

        clause_views = [view for item in sheet.items for view in item.citations]
        if not clause_views:
            return False, "交接单正文无引证，且复核人非交接当事方/复核角色"
        results: list[bool] = []
        for view in clause_views:
            snap = view.snapshot
            decision = self._acl_store.evaluate_access(
                operator_id=reviewer_id,
                substation_id=snap.substation_id or str(sheet.scope.get("substation_id") or "*"),
                category=snap.category or "BUS_TRANSFER",
                requested_clearance=snap.clearance or "STATION_OPS",
            )
            results.append(decision.allowed)
        if all(results):
            return True, "复核人对交接单全部签发引证均具备现行 ACL 访问授权"
        denied = sum(1 for ok in results if not ok)
        return False, f"复核人缺少 {denied}/{len(results)} 条签发引证的现行 ACL 授权，且未命中复核角色"

    def reconstruct_citations(
        self,
        handover_id: str,
        *,
        reviewer_operator_id: str,
    ) -> CitationReconstruction:
        """规程换版后，供有权复核人还原签发时冻结的引证（以快照为准，不依赖现行版本库）。"""
        sheet = self.get_handover(handover_id)
        if sheet.status != SHEET_STATUS_ISSUED or sheet.receipt is None:
            raise HandoverValidationError(f"交接单 {handover_id} 尚未签发，不能还原签发引证")
        allowed, basis = self.authorize_reviewer(reviewer_operator_id, sheet)
        if not allowed:
            raise HandoverAuthorizationError(
                f"复核人 {reviewer_operator_id} 无权还原交接单 {handover_id} 的签发引证：{basis}"
            )

        frozen: list[dict[str, Any]] = []
        crosscheck: list[dict[str, Any]] = []
        for item in sheet.items:
            for view in item.citations:
                snap = view.snapshot
                payload = snap.to_dict()
                payload["source_entry_id"] = item.entry_id
                payload["source_session_id"] = item.session_id
                payload["source_turn_no"] = item.turn_no
                frozen.append(payload)
                row = self._proc_index.get_clause_status(snap.clause_id) if snap.clause_id else None
                crosscheck.append(
                    {
                        "clause_id": snap.clause_id,
                        "issued_version_label": snap.version_label,
                        "current_version_label": (str(row["version_label"]) if row else None),
                        "current_status": (str(row["status"]) if row else None),
                        "current_effective_to": (row["effective_to"] if row else None),
                        "snapshot_matches_current_row": (
                            row is not None and str(row["version_label"]) == snap.version_label
                        ),
                    }
                )
        return CitationReconstruction(
            handover_id=sheet.handover_id,
            handover_no=sheet.handover_no,
            reviewer_operator_id=str(reviewer_operator_id),
            reconstructed_at=utc_now_iso(),
            source="issued_handover_frozen_snapshot",
            citation_count=len(frozen),
            citations=tuple(frozen),
            current_index_crosscheck=tuple(crosscheck),
            authorization_basis=basis,
        )

    # 还原/复核命名别名
    restore_citations = reconstruct_citations
    restore_issued_citations = reconstruct_citations
    review_citations = reconstruct_citations
    review = reconstruct_citations
    reconstruct_handover_citations = reconstruct_citations

    # 主流程短名别名
    export = export_handover
    run_handover = export_handover
    generate_handover_sheet = export_handover
    build = build_handover_sheet
    issue = issue_handover
    get_sheet = get_handover
    load_sheet = get_handover


# 前提登记库命名别名
PremiseStore = PremiseRegistry
PremiseIndex = PremiseRegistry


# 服务类命名别名（兼容不同测试/调用方的导入习惯）
HandoverSheetService = DutyHandoverService
DutyHandoverExporter = DutyHandoverService
DutyHandoverExporterService = DutyHandoverService
HandoverExporter = DutyHandoverService
HandoverSheetExporter = DutyHandoverService
ShiftHandoverService = DutyHandoverService
ShiftHandoverExporter = DutyHandoverService
HandoverService = DutyHandoverService
HandoverLedgerService = DutyHandoverService
HandoverManager = DutyHandoverService
DutyHandoverSheetService = DutyHandoverService
DutyHandoverServiceExporter = DutyHandoverService

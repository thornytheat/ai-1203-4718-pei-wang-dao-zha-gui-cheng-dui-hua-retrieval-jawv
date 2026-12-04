from __future__ import annotations

import hashlib
import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from grid_dispatch_rag.cli import main as cli_main
from grid_dispatch_rag.config import load_runtime_config
from grid_dispatch_rag.duty_handover import (
    CITATION_SUPERSEDED,
    CITATION_VERIFIABLE,
    ITEM_NEEDS_RETRIEVAL,
    ITEM_READY,
    HandoverAuthorizationError,
    DutyHandoverService,
    Premise,
)
from grid_dispatch_rag.grounded_answer_synth import GroundedAnswer, SentenceAnchor
from grid_dispatch_rag.procedure_ver_index import ProcedureVersion, ProcedureVersionIndex
from grid_dispatch_rag.server import create_server
from grid_dispatch_rag.stale_citation_reaper import CacheFingerprint, ReapAndRefreshResult
from grid_dispatch_rag.substation_acl_store import AclRule, SubstationAclStore
from grid_dispatch_rag.switch_rag_journal import SwitchRagJournal

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = PROJECT_ROOT / "sample_data"
CONFIG_DIR = PROJECT_ROOT / "configs"

AS_OF = "2026-12-04T09:00:00Z"
SUB_DC = "SUB-35KV-DONGCHENG"
SUB_SN = "SUB-110KV-SHUNING"


class TestDutyHandoverService(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "handover.sqlite"
        self.acl_store = SubstationAclStore(self.db_path)
        self.proc_index = ProcedureVersionIndex(self.db_path)
        self.journal = SwitchRagJournal(self.db_path, self.acl_store, self.proc_index)
        self.service = DutyHandoverService(
            self.db_path,
            journal=self.journal,
            acl_store=self.acl_store,
            proc_index=self.proc_index,
        )
        self._seed_acl()
        self._seed_procedures()
        self._seed_premises()
        self._seed_entries()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ------------------------------------------------------------- fixtures
    def _acl(self, **overrides: object) -> None:
        payload: dict[str, object] = {
            "rule_id": "ACL-X",
            "operator_id": "OP-X",
            "role": "SHIFT_OPERATOR",
            "substation_id": SUB_DC,
            "region": "EAST",
            "max_clearance": "STATION_OPS",
            "allowed_categories": ["BUS_TRANSFER"],
            "effect": "ALLOW",
            "priority": 60,
        }
        payload.update(overrides)
        self.acl_store.create_rule(AclRule.from_dict(payload))

    def _seed_acl(self) -> None:
        self._acl(
            rule_id="ACL-OUT",
            operator_id="OP-DC",
            allowed_categories=["BUS_TRANSFER", "GROUNDING", "BZT_CONTROL"],
        )
        self._acl(
            rule_id="ACL-SUCC-BASE",
            operator_id="OP-SUCC",
            allowed_categories=["BUS_TRANSFER", "GROUNDING"],
            priority=60,
        )
        self._acl(
            rule_id="ACL-SUCC-TEMP",
            operator_id="OP-SUCC",
            allowed_categories=["BZT_CONTROL"],
            priority=70,
            note="交接临时授权，导出时收回",
        )
        self._acl(
            rule_id="ACL-CHIEF",
            operator_id="OP-CHIEF",
            role="DISPATCH_CHIEF",
            substation_id="*",
            region="*",
            max_clearance="DISPATCH_RESTRICTED",
            allowed_categories=["BUS_TRANSFER", "GROUNDING", "BZT_CONTROL", "EMERGENCY_ISLAND"],
            priority=70,
        )

    def _proc(self, payload: dict) -> None:
        self.proc_index.register_version(ProcedureVersion.from_dict(payload))

    def _seed_procedures(self) -> None:
        self._proc(
            {
                "procedure_code": "DL-HO-BUS",
                "version_label": "v2.0",
                "substation_id": SUB_DC,
                "category": "BUS_TRANSFER",
                "clearance": "STATION_OPS",
                "status": "ACTIVE",
                "effective_from": "2026-06-01T00:00:00Z",
                "effective_to": None,
                "title": "交接测试母线规程",
                "clauses": [
                    {
                        "clause_id": "CL-H-READY",
                        "clause_no": "4.1.1",
                        "equipment_tags": ["BUS"],
                        "text": "READY-CLAUSE-TEXT 倒母线前先确认验电器合格并退出备自投压板。",
                    },
                    {
                        "clause_id": "CL-H-PREMISE",
                        "clause_no": "4.2.1",
                        "equipment_tags": ["BUS", "BZT"],
                        "text": "PREMISE-CLAUSE-TEXT 该条款本身现行有效，但依赖现场确认单前提。",
                    },
                ],
            }
        )
        self._proc(
            {
                "procedure_code": "DL-HO-BZT",
                "version_label": "v1.0",
                "substation_id": SUB_DC,
                "category": "BZT_CONTROL",
                "clearance": "STATION_OPS",
                "status": "ACTIVE",
                "effective_from": "2026-01-01T00:00:00Z",
                "effective_to": None,
                "title": "交接测试备自投规程",
                "clauses": [
                    {
                        "clause_id": "CL-H-TEMP",
                        "clause_no": "6.1.1",
                        "equipment_tags": ["BZT"],
                        "text": "TEMP-SECRET-CLAUSE-TEXT 仅靠临时接班授权可见的备自投条款正文。",
                    }
                ],
            }
        )
        self._proc(
            {
                "procedure_code": "DL-HO-EMERG",
                "version_label": "v3.0",
                "substation_id": SUB_SN,
                "category": "EMERGENCY_ISLAND",
                "clearance": "EMERGENCY_COMMAND",
                "status": "ACTIVE",
                "effective_from": "2026-01-01T00:00:00Z",
                "effective_to": None,
                "title": "交接测试应急规程",
                "clauses": [
                    {
                        "clause_id": "CL-H-EMERG",
                        "clause_no": "9.1.1",
                        "equipment_tags": ["EMERG"],
                        "text": "EMERG-SECRET-CLAUSE-TEXT 接班人无权访问的枢纽应急受控条款正文。",
                    }
                ],
            }
        )

    def _seed_premises(self) -> None:
        self.service.register_premise(
            Premise(
                premise_id="PRE-OK",
                title="合格验电器前提",
                status="ACTIVE",
                valid_from="2026-01-01T00:00:00Z",
                valid_to="2027-01-01T00:00:00Z",
                clause_ids=("CL-H-READY",),
            )
        )
        self.service.register_premise(
            Premise(
                premise_id="PRE-EXPIRED",
                title="已过期现场确认单前提",
                status="ACTIVE",
                valid_from="2026-11-01T00:00:00Z",
                valid_to="2026-12-03T08:00:00Z",
                clause_ids=("CL-H-PREMISE",),
            )
        )

    def _append_entry(
        self,
        *,
        turn_no: int,
        operator_id: str,
        substation_id: str,
        query: str,
        clause: dict,
        session_id: str = "SESS-HO-1",
        metadata: dict | None = None,
    ) -> str:
        anchor = SentenceAnchor(
            sentence=clause.get("sentence", clause["quoted_excerpt"]),
            clause_id=clause["clause_id"],
            procedure_code=clause["procedure_code"],
            version_label=clause["version_label"],
            clause_no=clause.get("clause_no", ""),
            quote_start=0,
            quote_end=len(clause["quoted_excerpt"]),
            quoted_excerpt=clause["quoted_excerpt"],
        )
        answer = GroundedAnswer(
            answer_status="ANSWERED",
            answer_text=clause.get("answer_text", f"依据 {clause['clause_id']} 的答复正文。"),
            anchors=(anchor,),
            raw_logit=2.0,
            uncalibrated_confidence=0.9,
            calibrated_confidence=0.75,
            ood_energy=0.2,
            ood_rejected=False,
            cited_clause_ids=(clause["clause_id"],),
        )
        reap = ReapAndRefreshResult(
            cache_status="MISS_COMPUTED",
            cache_key=f"key-{turn_no}",
            retriggered_recall=False,
            stage_order=("acl_snapshot", "answer_synth"),
            fingerprint=CacheFingerprint(
                code_version="1.0.0",
                config_hash="cfg_ho",
                upstream_digest="up",
                acl_generation=self.acl_store.get_generation(),
                index_generation=self.proc_index.get_generation(),
            ),
            stale_notices=(),
            retained_clause_ids=(),
            refreshed_clause_ids=(clause["clause_id"],),
        )
        entry = self.journal.append_turn(
            session_id=session_id,
            turn_no=turn_no,
            operator_id=operator_id,
            substation_id=substation_id,
            raw_query=query,
            rewritten_query=query,
            equipment_tags=("TAG",),
            answer=answer,
            reap_result=reap,
            metadata=metadata or {},
        )
        return entry.entry_id

    def _seed_entries(self) -> None:
        self._append_entry(
            turn_no=1,
            operator_id="OP-DC",
            substation_id=SUB_DC,
            query="就绪引证对应的问题",
            clause={
                "clause_id": "CL-H-READY",
                "procedure_code": "DL-HO-BUS",
                "version_label": "v2.0",
                "clause_no": "4.1.1",
                "sentence": "READY-CLAUSE-TEXT 倒母线前先确认验电器合格并退出备自投压板。",
                "quoted_excerpt": "倒母线前先确认验电器合格并退出备自投压板",
            },
        )
        self._append_entry(
            turn_no=2,
            operator_id="OP-DC",
            substation_id=SUB_DC,
            query="前提已失效引证对应的问题",
            clause={
                "clause_id": "CL-H-PREMISE",
                "procedure_code": "DL-HO-BUS",
                "version_label": "v2.0",
                "clause_no": "4.2.1",
                "sentence": "PREMISE-CLAUSE-TEXT 该条款本身现行有效，但依赖现场确认单前提。",
                "quoted_excerpt": "该条款本身现行有效，但依赖现场确认单前提",
            },
        )
        self._append_entry(
            turn_no=3,
            operator_id="OP-DC",
            substation_id=SUB_DC,
            query="仅临时授权可见的备自投问题",
            clause={
                "clause_id": "CL-H-TEMP",
                "procedure_code": "DL-HO-BZT",
                "version_label": "v1.0",
                "clause_no": "6.1.1",
                "sentence": "TEMP-SECRET-CLAUSE-TEXT 仅靠临时接班授权可见的备自投条款正文。",
                "quoted_excerpt": "仅靠临时接班授权可见的备自投条款正文",
            },
        )
        self._append_entry(
            turn_no=4,
            operator_id="OP-CHIEF",
            substation_id=SUB_SN,
            query="接班人越权的应急问题",
            clause={
                "clause_id": "CL-H-EMERG",
                "procedure_code": "DL-HO-EMERG",
                "version_label": "v3.0",
                "clause_no": "9.1.1",
                "sentence": "EMERG-SECRET-CLAUSE-TEXT 接班人无权访问的枢纽应急受控条款正文。",
                "quoted_excerpt": "接班人无权访问的枢纽应急受控条款正文",
            },
        )

    def _export_kwargs(self, key: str, **overrides: object) -> dict:
        payload: dict[str, object] = {
            "session_id": "SESS-HO-1",
            "successor_operator_id": "OP-SUCC",
            "exporter_operator_id": "OP-DC",
            "as_of": AS_OF,
            "idempotency_key": key,
        }
        payload.update(overrides)
        return payload

    # ------------------------------------------------------------- tests
    def test_premise_window_and_status_semantics(self) -> None:
        active = Premise("P1", "有效", valid_from="2026-01-01T00:00:00Z", valid_to="2027-01-01T00:00:00Z")
        self.assertTrue(active.is_valid_at(AS_OF))
        self.assertEqual(active.status_at("2028-01-01T00:00:00Z"), "PREMISE_EXPIRED")
        # 左闭右开：恰好等于 valid_to 即失效
        self.assertEqual(active.status_at("2027-01-01T00:00:00Z"), "PREMISE_EXPIRED")
        self.assertEqual(active.status_at("2026-01-01T00:00:00Z"), "PREMISE_VALID")
        revoked = Premise("P2", "被撤销", status="REVOKED")
        self.assertEqual(revoked.status_at(AS_OF), "PREMISE_REVOKED")
        future = Premise("P3", "未生效", valid_from="2027-01-01T00:00:00Z")
        self.assertEqual(future.status_at(AS_OF), "PREMISE_EXPIRED")

    def test_export_triage_revocation_filter_and_no_text_leak(self) -> None:
        sheet = self.service.export_handover(
            self._export_kwargs("KEY-TRIAGE-1", revoke_successor_rule_ids=["ACL-SUCC-TEMP"])
        )
        self.assertEqual(sheet.status, "ISSUED")
        self.assertIsNotNone(sheet.receipt)
        summary = sheet.summary
        self.assertEqual(summary["ledger_entry_count"], 4)
        self.assertEqual(summary["handover_item_count"], 2)
        self.assertEqual(summary["ready_count"], 1)
        self.assertEqual(summary["needs_research_count"], 1)
        self.assertEqual(summary["withheld_entry_count"], 2)
        self.assertEqual(summary["withheld_clause_count"], 2)
        self.assertEqual(summary["permission_revocation_count"], 1)

        items_by_turn = {item.turn_no: item for item in sheet.items}
        self.assertEqual(items_by_turn[1].decision, ITEM_READY)
        self.assertFalse(items_by_turn[1].needs_re_retrieval)
        ready_view = items_by_turn[1].citations[0]
        self.assertEqual(ready_view.review.verification_code, CITATION_VERIFIABLE)
        self.assertTrue(ready_view.review.verifiable_now)
        self.assertTrue(ready_view.review.premise_valid)
        self.assertEqual(ready_view.snapshot.clause_text, "READY-CLAUSE-TEXT 倒母线前先确认验电器合格并退出备自投压板。")

        needs_item = items_by_turn[2]
        self.assertEqual(needs_item.decision, ITEM_NEEDS_RETRIEVAL)
        self.assertTrue(needs_item.needs_re_retrieval)
        self.assertIn("PREMISE_EXPIRED", needs_item.reason_codes)
        premise_view = needs_item.citations[0]
        # 关键陷阱：条款本身仍现行可复核，但前提已失效
        self.assertTrue(premise_view.review.verifiable_now)
        self.assertEqual(premise_view.review.verification_code, CITATION_VERIFIABLE)
        self.assertFalse(premise_view.review.premise_valid)
        self.assertIn("PREMISE_EXPIRED", premise_view.review.premise_codes)

        withheld_by_turn = {wh.turn_no: wh for wh in sheet.withheld_entries}
        self.assertEqual(withheld_by_turn[3].withheld_clause_ids, ("CL-H-TEMP",))
        self.assertEqual(withheld_by_turn[4].withheld_clause_ids, ("CL-H-EMERG",))
        self.assertTrue(all(not check["allowed"] for wh in sheet.withheld_entries for check in wh.acl_checks))

        # 接班权限确实在导出期间被收回并落账
        record = sheet.permission_revocations[0]
        self.assertEqual(record.rule_id, "ACL-SUCC-TEMP")
        self.assertEqual(record.from_version, 1)
        self.assertEqual(record.to_version, 2)
        self.assertFalse(record.already_inactive)
        temp_rule = self.acl_store.get_rule("ACL-SUCC-TEMP")
        assert temp_rule is not None and not temp_rule.active and temp_rule.version == 2
        decision = self.acl_store.evaluate_access("OP-SUCC", SUB_DC, "BZT_CONTROL", "STATION_OPS")
        self.assertFalse(decision.allowed)

        # 越权条款正文/锚点摘录不得出现在交接单 JSON 与 Markdown 中（ID 审计元数据保留）
        raw_json = json.dumps(sheet.to_dict(), ensure_ascii=False)
        raw_md = self.service.render_markdown(sheet)
        for secret in ("TEMP-SECRET-CLAUSE-TEXT", "EMERG-SECRET-CLAUSE-TEXT"):
            self.assertNotIn(secret, raw_json)
            self.assertNotIn(secret, raw_md)
        self.assertIn("CL-H-TEMP", raw_json)
        self.assertIn("CL-H-EMERG", raw_json)
        self.assertIn("SUCCESSOR_NOT_AUTHORIZED", raw_json)

    def test_idempotent_retry_after_lost_receipt_never_reissues(self) -> None:
        payload = self._export_kwargs("KEY-IDEM-1", revoke_successor_rule_ids=["ACL-SUCC-TEMP"])
        first = self.service.export_handover(payload)
        assert first.receipt is not None
        first_receipt_id = first.receipt.receipt_id

        # 回执丢失后用同一请求重试
        replay = self.service.export_handover(dict(payload))
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.handover_id, first.handover_id)
        assert replay.receipt is not None
        self.assertEqual(replay.receipt.receipt_id, first_receipt_id)

        # 再按交接单 ID 重复签发 / 重新取回执
        reissue = self.service.issue_handover(first.handover_id)
        self.assertTrue(reissue.replayed)
        assert reissue.receipt is not None
        self.assertEqual(reissue.receipt.receipt_id, first_receipt_id)
        receipt = self.service.get_receipt(first.handover_id)
        self.assertEqual(receipt.receipt_id, first_receipt_id)

        keyed = [sheet for sheet in self.service.list_handovers() if sheet.idempotency_key == "KEY-IDEM-1"]
        self.assertEqual(len(keyed), 1)
        with self.service._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM handover_sheets WHERE idempotency_key = ?",
                ("KEY-IDEM-1",),
            ).fetchone()
        self.assertEqual(int(row["c"]), 1)
        self.assertEqual(self.service.count_issued(), 1)
        # 第二次导出没有再次执行权限收回（规则仍停留在版本 2，只有一条收回记录）
        self.assertEqual(len(first.permission_revocations), 1)
        rule = self.acl_store.get_rule("ACL-SUCC-TEMP")
        assert rule is not None and rule.version == 2

    def test_snapshot_restoration_after_version_change_and_reviewer_gate(self) -> None:
        # 签发前先登记一个随后会换版的规程与台账引证
        self.proc_index.register_version(
            ProcedureVersion.from_dict(
                {
                    "procedure_code": "DL-HO-REV",
                    "version_label": "v1.0",
                    "substation_id": SUB_DC,
                    "category": "BUS_TRANSFER",
                    "clearance": "STATION_OPS",
                    "status": "ACTIVE",
                    "effective_from": "2025-06-01T00:00:00Z",
                    "effective_to": None,
                    "title": "换版还原测试规程",
                    "clauses": [
                        {
                            "clause_id": "CL-H-OLD-V1",
                            "clause_no": "3.1.1",
                            "text": "OLD-FROZEN-TEXT 签发时采用的旧版条款原文，换版后仍须可还原。",
                        }
                    ],
                }
            )
        )
        self._append_entry(
            turn_no=5,
            operator_id="OP-DC",
            substation_id=SUB_DC,
            query="换版还原问题",
            clause={
                "clause_id": "CL-H-OLD-V1",
                "procedure_code": "DL-HO-REV",
                "version_label": "v1.0",
                "clause_no": "3.1.1",
                "sentence": "OLD-FROZEN-TEXT 签发时采用的旧版条款原文，换版后仍须可还原。",
                "quoted_excerpt": "签发时采用的旧版条款原文",
            },
        )
        sheet = self.service.export_handover(self._export_kwargs("KEY-REV-1"))
        # 未执行权限收回：E1/E2/E3（临时授权仍有效）/E5 共 4 条进入正文，E4 越权拦截
        self.assertEqual(sheet.summary["handover_item_count"], 4)
        self.assertEqual(sheet.summary["withheld_entry_count"], 1)
        e3 = next(item for item in sheet.items if item.turn_no == 3)
        self.assertTrue(e3.citations[0].review.successor_authorized)

        # 规程换版
        old = self.proc_index.get_version("DL-HO-REV", "v1.0")
        assert old is not None
        self.proc_index.supersede_and_publish(
            old_version_label="v1.0",
            expected_old_lock_rev=old.lock_revision,
            new_procedure=ProcedureVersion.from_dict(
                {
                    "procedure_code": "DL-HO-REV",
                    "version_label": "v2.0",
                    "substation_id": SUB_DC,
                    "category": "BUS_TRANSFER",
                    "clearance": "STATION_OPS",
                    "status": "ACTIVE",
                    "effective_from": "2026-12-05T00:00:00Z",
                    "effective_to": None,
                    "title": "换版还原测试规程（新版）",
                    "clauses": [
                        {
                            "clause_id": "CL-H-NEW-V2",
                            "clause_no": "3.1.1",
                            "text": "NEW-VERSION-TEXT 换版后的新条款。",
                        }
                    ],
                }
            ),
        )

        # 有权复核人（值班长角色）还原的是签发快照而非现行库
        reconstruction = self.service.reconstruct_citations(
            sheet.handover_id, reviewer_operator_id="OP-CHIEF"
        )
        restored = next(c for c in reconstruction.citations if c["clause_id"] == "CL-H-OLD-V1")
        self.assertIn("OLD-FROZEN-TEXT", restored["clause_text"])
        cross = next(c for c in reconstruction.current_index_crosscheck if c["clause_id"] == "CL-H-OLD-V1")
        self.assertEqual(cross["current_status"], "SUPERSEDED")
        self.assertIn("DISPATCH_CHIEF", reconstruction.authorization_basis)

        # 交接当事方接班人也可还原；无关操作员被拒
        party = self.service.reconstruct_citations(
            sheet.handover_id, reviewer_operator_id="OP-SUCC"
        )
        self.assertEqual(party.citation_count, reconstruction.citation_count)
        with self.assertRaises(HandoverAuthorizationError):
            self.service.reconstruct_citations(sheet.handover_id, reviewer_operator_id="OP-STRANGER")

        # 换版后再导出：旧引证被标为 CITATION_SUPERSEDED 并要求重新检索
        after = self.service.export_handover(self._export_kwargs("KEY-REV-AFTER"))
        old_item = next(
            item for item in after.items if any(c.clause_id == "CL-H-OLD-V1" for c in item.citations)
        )
        self.assertEqual(old_item.decision, ITEM_NEEDS_RETRIEVAL)
        self.assertIn(CITATION_SUPERSEDED, old_item.reason_codes)
        old_view = next(c for c in old_item.citations if c.clause_id == "CL-H-OLD-V1")
        self.assertEqual(old_view.review.verification_code, CITATION_SUPERSEDED)

    def test_preview_persists_nothing_but_returns_verdict(self) -> None:
        request = self._export_kwargs("KEY-PREVIEW")
        request.pop("idempotency_key")
        preview = self.service.build_handover_sheet(request, persist=False)
        self.assertEqual(preview.status, "DRAFT")
        self.assertEqual(self.service.list_handovers(), [])

    def test_journal_facade_and_alias_packages(self) -> None:
        via_journal = self.journal.duty_handover_service()
        self.assertIsInstance(via_journal, DutyHandoverService)
        sheet = self.journal.export_duty_handover(self._export_kwargs("KEY-FACADE"))
        self.assertEqual(sheet.status, "ISSUED")

        # 构造风格兼容：(db, journal, acl, proc) 位置参数与仅传 journal
        svc_positional = DutyHandoverService(
            self.db_path, self.journal, self.acl_store, self.proc_index
        )
        self.assertIs(svc_positional._journal, self.journal)
        svc_journal_only = DutyHandoverService(self.journal)
        self.assertIs(svc_journal_only._acl_store, self.acl_store)
        self.assertIs(svc_journal_only._proc_index, self.proc_index)
        compat_sheet = svc_journal_only.export_handover(self._export_kwargs("KEY-CTOR"))
        self.assertEqual(compat_sheet.status, "ISSUED")

        import grid_dispatch_rag.duty_handover_export as dhe
        import grid_dispatch_rag.handover as ho_pkg
        import grid_dispatch_rag.handover_export as he_pkg
        import grid_dispatch_rag.handover_sheet as hs_pkg
        import grid_dispatch_rag.shift_handover as sh_pkg

        self.assertIs(ho_pkg.DutyHandoverService, DutyHandoverService)
        self.assertIs(sh_pkg.ShiftHandoverService, DutyHandoverService)
        self.assertIs(hs_pkg.HandoverSheetService, DutyHandoverService)
        self.assertIs(dhe.DutyHandoverService, DutyHandoverService)
        self.assertIs(he_pkg.DutyHandoverService, DutyHandoverService)
        from grid_dispatch_rag.handover.service import DutyHandoverService as AliasSvc

        self.assertIs(AliasSvc, DutyHandoverService)
        from grid_dispatch_rag.duty_handover.service import HandoverSheetExporter

        self.assertIs(HandoverSheetExporter, DutyHandoverService)

    def test_json_file_atomic_export_and_markdown(self) -> None:
        sheet = self.service.export_handover(self._export_kwargs("KEY-FILE"))
        out_path = Path(self._tmp.name) / "exports" / "handover.json"
        manifest = self.service.write_sheet_json(sheet, out_path)
        self.assertTrue(out_path.is_file())
        self.assertEqual(hashlib.sha256(out_path.read_bytes()).hexdigest(), manifest["sha256_digest"])
        self.assertEqual(list(out_path.parent.glob(".handover_*.tmp")), [])
        data = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(data["receipt"]["receipt_id"], sheet.receipt.receipt_id)
        markdown = self.service.render_markdown(sheet)
        self.assertIn("值班交接单", markdown)
        self.assertIn(sheet.handover_no, markdown)

    def test_missing_handover_raises(self) -> None:
        with self.assertRaises(Exception):
            self.service.get_handover("HO-MISSING")
        with self.assertRaises(Exception):
            self.service.reconstruct_citations("HO-MISSING", reviewer_operator_id="OP-CHIEF")

    def test_citationless_abstain_entry_is_record_only(self) -> None:
        answer = GroundedAnswer(
            answer_status="REJECT_OOD",
            answer_text="该问题与倒闸规程无关，系统拒识。",
            anchors=(),
            raw_logit=-1.0,
            uncalibrated_confidence=0.1,
            calibrated_confidence=0.05,
            ood_energy=0.9,
            ood_rejected=True,
            cited_clause_ids=(),
        )
        reap = ReapAndRefreshResult(
            cache_status="MISS_COMPUTED",
            cache_key="key-ood",
            retriggered_recall=False,
            stage_order=("acl_snapshot", "answer_synth"),
            fingerprint=CacheFingerprint(
                code_version="1.0.0",
                config_hash="cfg_ho",
                upstream_digest="up",
                acl_generation=self.acl_store.get_generation(),
                index_generation=self.proc_index.get_generation(),
            ),
            stale_notices=(),
            retained_clause_ids=(),
        )
        self.journal.append_turn(
            session_id="SESS-ABSTAIN",
            turn_no=1,
            operator_id="OP-DC",
            substation_id=SUB_DC,
            raw_query="明天海边露营带什么？",
            rewritten_query="明天海边露营带什么？",
            equipment_tags=(),
            answer=answer,
            reap_result=reap,
        )
        sheet = self.service.export_handover(
            {
                "session_id": "SESS-ABSTAIN",
                "successor_operator_id": "OP-SUCC",
                "exporter_operator_id": "OP-DC",
                "as_of": AS_OF,
                "idempotency_key": "KEY-ABSTAIN",
            }
        )
        self.assertEqual(sheet.summary["handover_item_count"], 1)
        item = sheet.items[0]
        self.assertEqual(item.decision, "HANDOVER_RECORD_ONLY")
        self.assertTrue(item.needs_re_retrieval)
        self.assertIn("NO_CITATION_EVIDENCE", item.reason_codes)
        self.assertEqual(item.citations, ())
        self.assertIn("仅台账记录", self.service.render_markdown(sheet))


class TestDutyHandoverHttpAndCli(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.config = load_runtime_config(
            config_dir=CONFIG_DIR,
            data_dir=self.data_dir,
            db_path=self.data_dir / "handover_http.sqlite",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _start_server(self):
        httpd = create_server("127.0.0.1", 0, config=self.config, sample_dir=SAMPLE_DIR)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        return httpd, thread

    @staticmethod
    def _post(base: str, path: str, payload: dict):
        req = urllib.request.Request(
            f"{base}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_http_handover_export_replay_review_gate_and_premises(self) -> None:
        httpd, thread = self._start_server()
        port = httpd.server_address[1]
        base = f"http://127.0.0.1:{port}"
        try:
            with urllib.request.urlopen(f"{base}/routes", timeout=5) as resp:
                routes = {item["path"] for item in json.loads(resp.read().decode("utf-8"))["routes"]}
            self.assertIn("/api/handover/export", routes)

            self._post(
                base,
                "/api/sessions/ask",
                {
                    "session_id": "HTTP-HO-S1",
                    "operator_id": "OP-DONGCHENG-01",
                    "substation_id": SUB_DC,
                    "query": "10kV II段母线倒母线前备自投和100母联断路器怎么操作？",
                    "as_of": "2026-12-03T08:30:00Z",
                },
            )

            export_body = {
                "session_id": "HTTP-HO-S1",
                "successor_operator_id": "OP-DONGCHENG-01",
                "exporter_operator_id": "OP-CHIEF-09",
                "as_of": AS_OF,
                "idempotency_key": "HTTP-HO-KEY-1",
            }
            status, sheet = self._post(base, "/api/handover/export", export_body)
            self.assertEqual(status, 201)
            self.assertEqual(sheet["status"], "ISSUED")
            handover_id = sheet["handover_id"]
            receipt_id = sheet["receipt"]["receipt_id"]
            self.assertGreaterEqual(sheet["summary"]["handover_item_count"], 1)

            # 重试：同一幂等键返回同一回执，HTTP 200 + replayed
            status2, replay = self._post(base, "/api/handover/export", dict(export_body))
            self.assertEqual(status2, 200)
            self.assertTrue(replay["replayed"])
            self.assertEqual(replay["handover_id"], handover_id)
            self.assertEqual(replay["receipt"]["receipt_id"], receipt_id)

            with urllib.request.urlopen(f"{base}/api/handover/{handover_id}", timeout=5) as resp:
                fetched = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(fetched["handover_id"], handover_id)

            with urllib.request.urlopen(f"{base}/api/handover/{handover_id}/receipt", timeout=5) as resp:
                receipt = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(receipt["receipt_id"], receipt_id)

            status_rev, reconstruction = self._post(
                base,
                f"/api/handover/{handover_id}/review",
                {"reviewer_operator_id": "OP-CHIEF-09"},
            )
            self.assertEqual(status_rev, 200)
            self.assertGreaterEqual(reconstruction["citation_count"], 1)
            self.assertTrue(all(c.get("clause_text") for c in reconstruction["citations"]))

            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._post(
                    base,
                    f"/api/handover/{handover_id}/review",
                    {"reviewer_operator_id": "OP-STRANGER-99"},
                )
            self.assertEqual(ctx.exception.code, 403)
            ctx.exception.close()

            status_p, premise = self._post(
                base,
                "/api/handover/premises",
                {
                    "premise_id": "PRE-HTTP-1",
                    "title": "HTTP 登记前提",
                    "status": "ACTIVE",
                    "valid_from": "2026-01-01T00:00:00Z",
                    "valid_to": "2027-01-01T00:00:00Z",
                },
            )
            self.assertEqual(status_p, 201)
            with urllib.request.urlopen(f"{base}/api/handover/premises", timeout=5) as resp:
                premises = json.loads(resp.read().decode("utf-8"))
            self.assertIn("PRE-HTTP-1", {p["premise_id"] for p in premises["premises"]})

            # 别名路由同样可用
            status_alias, alias_sheet = self._post(
                base,
                "/api/duty-handover/export",
                {
                    "session_id": "HTTP-HO-S1",
                    "successor_operator_id": "OP-DONGCHENG-01",
                    "as_of": AS_OF,
                    "idempotency_key": "HTTP-HO-KEY-ALIAS",
                },
            )
            self.assertIn(status_alias, (200, 201))
            self.assertEqual(alias_sheet["successor_operator_id"], "OP-DONGCHENG-01")
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=3)

    def test_cli_export_and_review_handover(self) -> None:
        db_file = self.data_dir / "cli_handover.sqlite"
        export_file = self.data_dir / "cli_handover.json"

        buf_ask = io.StringIO()
        with redirect_stdout(buf_ask):
            rc_ask = cli_main(
                [
                    "--config-dir",
                    str(CONFIG_DIR),
                    "--data-dir",
                    str(self.data_dir),
                    "--db-path",
                    str(db_file),
                    "ask",
                    "--session-id",
                    "CLI-HO-S1",
                    "--operator-id",
                    "OP-DONGCHENG-01",
                    "--substation-id",
                    SUB_DC,
                    "--query",
                    "112东城线转检修前如何验电挂接地线？",
                    "--as-of",
                    "2026-12-03T08:45:00Z",
                    "--bootstrap-sample-dir",
                    str(SAMPLE_DIR),
                ]
            )
        self.assertEqual(rc_ask, 0)

        buf_export = io.StringIO()
        with redirect_stdout(buf_export):
            rc_export = cli_main(
                [
                    "--config-dir",
                    str(CONFIG_DIR),
                    "--data-dir",
                    str(self.data_dir),
                    "--db-path",
                    str(db_file),
                    "export-handover",
                    "--session-id",
                    "CLI-HO-S1",
                    "--successor-id",
                    "OP-DONGCHENG-01",
                    "--exporter-id",
                    "OP-CHIEF-09",
                    "--as-of",
                    AS_OF,
                    "--idempotency-key",
                    "CLI-HO-KEY-1",
                    "--output",
                    str(export_file),
                ]
            )
        self.assertEqual(rc_export, 0)
        sheet = json.loads(buf_export.getvalue())
        self.assertEqual(sheet["status"], "ISSUED")
        self.assertTrue(export_file.is_file())
        handover_id = sheet["handover_id"]

        buf_review = io.StringIO()
        with redirect_stdout(buf_review):
            rc_review = cli_main(
                [
                    "--config-dir",
                    str(CONFIG_DIR),
                    "--data-dir",
                    str(self.data_dir),
                    "--db-path",
                    str(db_file),
                    "review-handover",
                    "--handover-id",
                    handover_id,
                    "--reviewer-id",
                    "OP-CHIEF-09",
                ]
            )
        self.assertEqual(rc_review, 0)
        reconstruction = json.loads(buf_review.getvalue())
        self.assertGreaterEqual(reconstruction["citation_count"], 1)


if __name__ == "__main__":
    unittest.main()

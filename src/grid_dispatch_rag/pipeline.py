from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from grid_dispatch_rag.config import RuntimeConfig, load_runtime_config
from grid_dispatch_rag.duty_handover import DutyHandoverService
from grid_dispatch_rag.grounded_answer_synth import (
    GroundedAnswer,
    GroundedAnswerSynthesizer,
    SentenceAnchor,
)
from grid_dispatch_rag.procedure_ver_index import (
    EffectiveOverlapError,
    ProcedureVersion,
    ProcedureVersionIndex,
)
from grid_dispatch_rag.scoped_clause_recall import ScopedClauseRecallService
from grid_dispatch_rag.stale_citation_reaper import (
    CacheFingerprint,
    ReapAndRefreshResult,
    StaleCitationReaper,
)
from grid_dispatch_rag.substation_acl_store import (
    AclRule,
    StaleAclVersionError,
    SubstationAclStore,
)
from grid_dispatch_rag.switch_rag_journal import SwitchRagJournal
from grid_dispatch_rag.turn_context_resolver import DialogTurnRecord, TurnContextResolver


class GridDispatchRagPipeline:
    """端到端配网倒闸规程多轮对话检索与权限-版本失效编排器。"""

    def __init__(self, config: RuntimeConfig | None = None) -> None:
        self.config = config or load_runtime_config()
        self.acl_store = SubstationAclStore(self.config.db_path)
        self.proc_index = ProcedureVersionIndex(self.config.db_path)
        self.context_resolver = TurnContextResolver(max_history_turns=self.config.max_history_turns)
        self.recall_service = ScopedClauseRecallService(
            acl_store=self.acl_store,
            proc_index=self.proc_index,
            policy=self.config.recall_policy,
        )
        self.citation_reaper = StaleCitationReaper(
            acl_store=self.acl_store,
            proc_index=self.proc_index,
            recall_service=self.recall_service,
            code_version=self.config.code_version,
        )
        self.answer_synth = GroundedAnswerSynthesizer(policy=self.config.synthesis_policy)
        self.journal = SwitchRagJournal(
            db_path=self.config.db_path,
            acl_store=self.acl_store,
            proc_index=self.proc_index,
        )
        self.handover_service = DutyHandoverService(
            self.config.db_path,
            journal=self.journal,
            acl_store=self.acl_store,
            proc_index=self.proc_index,
        )

    def bootstrap_from_sample_dir(self, sample_dir: str | Path) -> dict[str, int]:
        base = Path(sample_dir)
        acl_payload = json.loads((base / "acl_matrix_normal.json").read_text(encoding="utf-8"))
        proc_payload = json.loads((base / "procedures_normal.json").read_text(encoding="utf-8"))
        acl_rules = [AclRule.from_dict(item) for item in acl_payload.get("rules", [])]
        procedures = [ProcedureVersion.from_dict(item) for item in proc_payload.get("procedures", [])]
        acl_inserted = self.acl_store.seed_rules(acl_rules)
        proc_inserted = self.proc_index.seed_procedures(procedures)
        premises_inserted = 0
        premises_file = base / "handover_premises.json"
        if premises_file.is_file():
            premise_payload = json.loads(premises_file.read_text(encoding="utf-8"))
            for item in premise_payload.get("premises", []):
                premise = self.handover_service.register_premise(item)
                for clause_id in premise.clause_ids:
                    self.handover_service.link_premise_clause(premise.premise_id, clause_id)
                premises_inserted += 1
            for clause_id, premise_ids in premise_payload.get("premise_links", {}).items():
                for premise_id in premise_ids:
                    self.handover_service.link_premise_clause(str(premise_id), str(clause_id))
        return {
            "acl_rules_inserted": acl_inserted,
            "procedures_inserted": proc_inserted,
            "premises_inserted": premises_inserted,
            "acl_generation": self.acl_store.get_generation(),
            "index_generation": self.proc_index.get_generation(),
        }

    def ask_turn(
        self,
        *,
        session_id: str,
        operator_id: str,
        substation_id: str,
        query: str,
        as_of: str | None = None,
        config_hash_override: str | None = None,
    ) -> dict[str, Any]:
        prior_entries = self.journal.list_entries(session_id=session_id)
        history = [
            DialogTurnRecord(
                turn_no=entry.turn_no,
                raw_query=entry.raw_query,
                rewritten_query=entry.rewritten_query,
                equipment_tags=entry.equipment_tags,
                cited_clause_ids=entry.cited_clause_ids,
            )
            for entry in prior_entries
        ]
        next_turn_no = (prior_entries[-1].turn_no + 1) if prior_entries else 1
        resolved = self.context_resolver.resolve_turn(query, history=history)
        historical_citations = self.journal.load_session_citations(session_id)
        active_cfg_hash = config_hash_override or self.config.config_hash

        recall_outcome, reap_result = self.citation_reaper.verify_and_recall(
            session_id=session_id,
            resolved_query=resolved,
            operator_id=operator_id,
            substation_id=substation_id,
            config_hash=active_cfg_hash,
            historical_citations=historical_citations,
            as_of=as_of,
        )
        grounded = self.answer_synth.synthesize(
            resolved_query=resolved,
            recall_outcome=recall_outcome,
            reap_result=reap_result,
        )
        journal_entry = self.journal.append_turn(
            session_id=session_id,
            turn_no=next_turn_no,
            operator_id=operator_id,
            substation_id=substation_id,
            raw_query=query,
            rewritten_query=resolved.rewritten_query,
            equipment_tags=resolved.equipment_tags,
            answer=grounded,
            reap_result=reap_result,
            metadata={
                "as_of": as_of,
                "recall_status": recall_outcome.status_code,
                "blocked_by_acl_count": recall_outcome.blocked_by_acl_count,
            },
        )
        return {
            "entry_id": journal_entry.entry_id,
            "session_id": session_id,
            "turn_no": next_turn_no,
            "resolved_query": resolved.to_dict(),
            "recall": recall_outcome.to_dict(),
            "reap_audit": reap_result.to_dict(),
            "answer": grounded.to_dict(),
            "generations": {
                "acl_generation": reap_result.fingerprint.acl_generation,
                "index_generation": reap_result.fingerprint.index_generation,
            },
        }

    def audit_session(self, session_id: str) -> dict[str, Any]:
        entries = self.journal.list_entries(session_id=session_id)
        checks = [self.journal.verify_entry_currency(entry.entry_id).to_dict() for entry in entries]
        return {
            "session_id": session_id,
            "turn_count": len(entries),
            "current_acl_generation": self.acl_store.get_generation(),
            "current_index_generation": self.proc_index.get_generation(),
            "currency_checks": checks,
        }

    # ------------------------------------------------------------- 值班交接单门面
    def export_handover(self, request: Any = None, **kwargs: Any) -> Any:
        """导出并签发值班交接单（委托 M8 ``DutyHandoverService``）。"""
        return self.handover_service.export_handover(request, **kwargs)

    def build_handover_sheet(self, request: Any = None, *, persist: bool = True) -> Any:
        return self.handover_service.build_handover_sheet(request, persist=persist)

    def issue_handover(self, handover_id: str | None = None, **kwargs: Any) -> Any:
        return self.handover_service.issue_handover(handover_id, **kwargs)

    def get_handover(self, handover_id: str) -> Any:
        return self.handover_service.get_handover(handover_id)

    def reconstruct_handover_citations(self, handover_id: str, *, reviewer_operator_id: str) -> Any:
        return self.handover_service.reconstruct_citations(
            handover_id, reviewer_operator_id=reviewer_operator_id
        )

    def review_handover_citations(self, handover_id: str, *, reviewer_operator_id: str) -> Any:
        """reconstruct_handover_citations 的语义别名。"""
        return self.reconstruct_handover_citations(
            handover_id, reviewer_operator_id=reviewer_operator_id
        )

    def run_normal_demo(self, sample_dir: str | Path) -> dict[str, Any]:
        base = Path(sample_dir)
        boot = self.bootstrap_from_sample_dir(base)
        dialog = json.loads((base / "dialog_turns_normal.json").read_text(encoding="utf-8"))
        session_id = str(dialog["session_id"])
        operator_id = str(dialog["operator_id"])
        substation_id = str(dialog["substation_id"])

        turn_outputs: list[dict[str, Any]] = []
        for turn in dialog["turns"]:
            turn_outputs.append(
                self.ask_turn(
                    session_id=session_id,
                    operator_id=operator_id,
                    substation_id=substation_id,
                    query=str(turn["query"]),
                    as_of=str(turn["as_of"]),
                )
            )

        rev = dialog["mid_session_revision"]
        old_proc = self.proc_index.get_version(rev["procedure_code"], rev["superseded_version"])
        if old_proc is not None and old_proc.status == "ACTIVE":
            new_proc = ProcedureVersion.from_dict(
                {
                    "procedure_code": rev["procedure_code"],
                    "version_label": rev["new_version_label"],
                    "substation_id": substation_id,
                    "category": old_proc.category,
                    "clearance": old_proc.clearance,
                    "status": "ACTIVE",
                    "effective_from": rev["effective_from"],
                    "effective_to": rev["effective_to"],
                    "title": rev["title"],
                    "clauses": rev["clauses"],
                }
            )
            self.proc_index.supersede_and_publish(
                old_version_label=old_proc.version_label,
                expected_old_lock_rev=old_proc.lock_revision,
                new_procedure=new_proc,
            )

        recheck = rev["recheck_turn"]
        recheck_output = self.ask_turn(
            session_id=session_id,
            operator_id=operator_id,
            substation_id=substation_id,
            query=str(recheck["query"]),
            as_of=str(recheck["as_of"]),
        )
        turn_outputs.append(recheck_output)
        audit = self.audit_session(session_id)
        export_manifest = self.journal.export_atomic_json(
            self.config.data_dir / f"journal_{session_id}.json",
            session_id=session_id,
        )
        return {
            "bootstrap": boot,
            "turns": turn_outputs,
            "session_audit": audit,
            "export_manifest": export_manifest.to_dict(),
        }

    def run_dirty_demo(self, sample_dir: str | Path) -> dict[str, Any]:
        base = Path(sample_dir)
        self.bootstrap_from_sample_dir(base)
        dirty = json.loads((base / "dirty_audit_cases.json").read_text(encoding="utf-8"))

        overlap_candidate = ProcedureVersion.from_dict(dirty["overlap_procedure_candidate"])
        try:
            self.proc_index.register_version(overlap_candidate, strict_overlap=True)
            overlap_result: dict[str, Any] = {"rejected": False}
        except EffectiveOverlapError as exc:
            overlap_result = {
                "rejected": True,
                "error": str(exc),
                "conflicts": [item.to_dict() for item in exc.conflicts],
            }

        stale_req = dirty["stale_acl_update"]
        try:
            self.acl_store.update_rule_optimistic(
                str(stale_req["rule_id"]),
                int(stale_req["expected_version"]),
                priority=int(stale_req["new_priority"]),
                effect=str(stale_req["new_effect"]),
            )
            stale_acl_result: dict[str, Any] = {"rejected": False}
        except StaleAclVersionError as exc:
            stale_acl_result = {
                "rejected": True,
                "error": str(exc),
                "expected_version": exc.expected_version,
                "actual_version": exc.actual_version,
            }

        mixed = dirty["mixed_unicode_query"]
        mixed_resolved = self.context_resolver.resolve_turn(str(mixed["query"]))
        all_offsets_aligned = all(tok.matches_source(str(mixed["query"])) for tok in mixed_resolved.tokens)

        unauth = dirty["unauthorized_cross_station_query"]
        unauth_out = self.ask_turn(
            session_id="SESS-DIRTY-UNAUTH",
            operator_id=str(unauth["operator_id"]),
            substation_id=str(unauth["substation_id"]),
            query=str(unauth["query"]),
            as_of="2026-12-03T10:00:00Z",
        )
        empty_q = dirty["empty_hit_query"]
        empty_out = self.ask_turn(
            session_id="SESS-DIRTY-EMPTY",
            operator_id=str(empty_q["operator_id"]),
            substation_id=str(empty_q["substation_id"]),
            query=str(empty_q["query"]),
            as_of="2026-12-03T10:00:00Z",
        )
        ood_q = dirty["ood_chitchat_query"]
        ood_out = self.ask_turn(
            session_id="SESS-DIRTY-OOD",
            operator_id=str(ood_q["operator_id"]),
            substation_id=str(ood_q["substation_id"]),
            query=str(ood_q["query"]),
            as_of="2026-12-03T10:00:00Z",
        )
        return {
            "overlap_guard": overlap_result,
            "stale_acl_guard": stale_acl_result,
            "mixed_unicode_alignment": {
                "all_tokens_aligned": all_offsets_aligned,
                "token_count": len(mixed_resolved.tokens),
                "entities": [ent.to_dict() for ent in mixed_resolved.entities],
            },
            "unauthorized_query": {
                "recall_status": unauth_out["recall"]["status_code"],
                "answer_status": unauth_out["answer"]["answer_status"],
                "blocked_by_acl_count": unauth_out["recall"]["blocked_by_acl_count"],
            },
            "empty_hit_query": {
                "recall_status": empty_out["recall"]["status_code"],
                "answer_status": empty_out["answer"]["answer_status"],
            },
            "ood_query": {
                "answer_status": ood_out["answer"]["answer_status"],
                "ood_rejected": ood_out["answer"]["ood_rejected"],
                "abstention_reason": ood_out["answer"]["abstention_reason"],
            },
        }

    # ------------------------------------------------------------- 值班交接演练
    def _append_handover_case_entry(
        self,
        case: dict[str, Any],
        *,
        session_id: str,
    ) -> str:
        clause = case["clause"]
        anchor = SentenceAnchor(
            sentence=str(clause.get("sentence", clause.get("quoted_excerpt", ""))),
            clause_id=str(clause["clause_id"]),
            procedure_code=str(clause["procedure_code"]),
            version_label=str(clause["version_label"]),
            clause_no=str(clause.get("clause_no", "")),
            quote_start=0,
            quote_end=len(str(clause.get("quoted_excerpt", ""))),
            quoted_excerpt=str(clause.get("quoted_excerpt", clause.get("sentence", ""))),
        )
        confidence = float(case.get("calibrated_confidence", 0.7))
        answer = GroundedAnswer(
            answer_status=str(case.get("answer_status", "ANSWERED")),
            answer_text=str(case["answer_text"]),
            anchors=(anchor,),
            raw_logit=2.0,
            uncalibrated_confidence=min(0.99, confidence + 0.12),
            calibrated_confidence=confidence,
            ood_energy=0.2,
            ood_rejected=False,
            cited_clause_ids=(str(clause["clause_id"]),),
        )
        reap = ReapAndRefreshResult(
            cache_status="MISS_COMPUTED",
            cache_key=f"handover-demo-{case['turn_no']}",
            retriggered_recall=False,
            stage_order=("acl_snapshot", "answer_synth"),
            fingerprint=CacheFingerprint(
                code_version=self.config.code_version,
                config_hash=self.config.config_hash,
                upstream_digest="handover-demo",
                acl_generation=self.acl_store.get_generation(),
                index_generation=self.proc_index.get_generation(),
            ),
            stale_notices=(),
            retained_clause_ids=(),
            refreshed_clause_ids=(str(clause["clause_id"]),),
        )
        entry = self.journal.append_turn(
            session_id=session_id,
            turn_no=int(case["turn_no"]),
            operator_id=str(case["operator_id"]),
            substation_id=str(case["substation_id"]),
            raw_query=str(case["query"]),
            rewritten_query=str(case.get("rewritten_query", case["query"])),
            equipment_tags=tuple(case.get("equipment_tags", ())),
            answer=answer,
            reap_result=reap,
            metadata={"handover_demo": True, "as_of": None},
        )
        return entry.entry_id

    def run_handover_demo(self, sample_dir: str | Path) -> dict[str, Any]:
        """端到端演练：台账 → 权限收回过滤 → 签发幂等 → 换版快照还原 → 前提失效标记。"""
        base = Path(sample_dir)
        bootstrap = self.bootstrap_from_sample_dir(base)
        case_payload = json.loads((base / "handover_cases.json").read_text(encoding="utf-8"))
        session_id = str(case_payload["session_id"])
        as_of = str(case_payload["as_of"])
        successor_id = str(case_payload["successor_operator_id"])
        exporter_id = str(case_payload["exporter_operator_id"])
        reviewer_id = str(case_payload["reviewer_operator_id"])
        stranger_id = str(case_payload["stranger_operator_id"])
        idem_key = str(case_payload["idempotency_key"])

        for rule_payload in case_payload.get("extra_acl_rules", []):
            if self.acl_store.get_rule(str(rule_payload["rule_id"])) is None:
                self.acl_store.create_rule(AclRule.from_dict(rule_payload))
        for premise_payload in case_payload.get("premises", []):
            premise = self.handover_service.register_premise(premise_payload)
            for clause_id in premise.clause_ids:
                self.handover_service.link_premise_clause(premise.premise_id, clause_id)
        for proc_payload in case_payload.get("extra_procedures", []):
            self.proc_index.seed_procedures([ProcedureVersion.from_dict(proc_payload)])

        # 幂等：同一演练会话重复执行时不重复追加台账轮次
        existing_entries = self.journal.list_entries(session_id=session_id)
        if not existing_entries:
            for case in case_payload["entries"]:
                self._append_handover_case_entry(case, session_id=session_id)

        request = {
            "session_id": session_id,
            "successor_operator_id": successor_id,
            "exporter_operator_id": exporter_id,
            "successor_role": case_payload.get("successor_role"),
            "as_of": as_of,
            "idempotency_key": idem_key,
            "revoke_successor_rule_ids": case_payload.get("revoke_rule_ids", []),
            "note": "值班交接单端到端演练",
        }
        sheet = self.handover_service.export_handover(request)
        # 回执丢失重试：同一幂等键重放 + 按单据号重复签发
        replay = self.handover_service.export_handover(dict(request))
        reissue = self.handover_service.issue_handover(sheet.handover_id)
        key_rows = [
            item
            for item in self.handover_service.list_handovers()
            if item.idempotency_key == idem_key
        ]

        json_path = self.config.data_dir / f"{case_payload.get('output_basename', 'handover')}.json"
        file_manifest = self.handover_service.write_sheet_json(sheet, json_path)
        md_path = json_path.with_suffix(".md")
        md_path.write_text(self.handover_service.render_markdown(sheet), encoding="utf-8")

        def _item_brief(item: Any) -> dict[str, Any]:
            return {
                "entry_id": item.entry_id,
                "turn_no": item.turn_no,
                "operator_id": item.operator_id,
                "handover_decision": item.decision,
                "needs_re_retrieval": item.needs_re_retrieval,
                "reason_codes": list(item.reason_codes),
                "citations": [
                    {
                        "clause_id": view.clause_id,
                        "verification_code": view.review.verification_code,
                        "verifiable_now": view.review.verifiable_now,
                        "successor_authorized": view.review.successor_authorized,
                        "premise_codes": list(view.review.premise_codes),
                    }
                    for view in item.citations
                ],
            }

        # 规程换版：签发后再升版，有权复核人仍还原签发快照
        rev_spec = case_payload["version_change"]
        old_proc = self.proc_index.get_version(
            str(rev_spec["procedure_code"]), str(rev_spec["old_version_label"])
        )
        revision_info: dict[str, Any] = {"applied": False}
        if old_proc is not None and old_proc.status == "ACTIVE":
            new_proc = ProcedureVersion.from_dict(
                {
                    "procedure_code": rev_spec["procedure_code"],
                    "version_label": rev_spec["new_version_label"],
                    "substation_id": old_proc.substation_id,
                    "category": old_proc.category,
                    "clearance": old_proc.clearance,
                    "status": "ACTIVE",
                    "effective_from": rev_spec["effective_from"],
                    "effective_to": rev_spec.get("effective_to"),
                    "title": rev_spec["title"],
                    "clauses": rev_spec["clauses"],
                }
            )
            _, new_gen = self.proc_index.supersede_and_publish(
                old_version_label=old_proc.version_label,
                expected_old_lock_rev=old_proc.lock_revision,
                new_procedure=new_proc,
            )
            revision_info = {
                "applied": True,
                "procedure_code": rev_spec["procedure_code"],
                "old_version": rev_spec["old_version_label"],
                "new_version": rev_spec["new_version_label"],
                "index_generation": new_gen,
            }

        reconstruction = self.handover_service.reconstruct_citations(
            sheet.handover_id, reviewer_operator_id=reviewer_id
        )
        restored_old_clause = next(
            (c for c in reconstruction.citations if c["clause_id"] == "CL-HO-LOAD-OLD"),
            None,
        )
        stranger_denied: dict[str, Any] | None = None
        try:
            self.handover_service.reconstruct_citations(
                sheet.handover_id, reviewer_operator_id=stranger_id
            )
        except Exception as exc:  # 预期：无权复核
            stranger_denied = {"error_type": type(exc).__name__, "error": str(exc)}

        # 换版后重新导出一份交接单：旧引证应被标记为 SUPERSEDED 需重新检索
        post_request = dict(request)
        post_request["idempotency_key"] = str(case_payload["post_revision_idempotency_key"])
        post_sheet = self.handover_service.export_handover(post_request)
        post_load_brief = None
        for item in post_sheet.items:
            if any(view.clause_id == "CL-HO-LOAD-OLD" for view in item.citations):
                post_load_brief = _item_brief(item)
                break

        return {
            "bootstrap": bootstrap,
            "scenario": {
                "session_id": session_id,
                "as_of": as_of,
                "exporter_operator_id": exporter_id,
                "successor_operator_id": successor_id,
                "reviewer_operator_id": reviewer_id,
            },
            "first_issue": {
                "handover_id": sheet.handover_id,
                "handover_no": sheet.handover_no,
                "receipt": sheet.receipt.to_dict() if sheet.receipt else None,
                "summary": sheet.summary,
                "replayed": sheet.replayed,
            },
            "idempotent_retry": {
                "replay_same_handover_id": replay.handover_id == sheet.handover_id,
                "replay_same_receipt_id": (
                    replay.receipt is not None
                    and sheet.receipt is not None
                    and replay.receipt.receipt_id == sheet.receipt.receipt_id
                ),
                "replay_flag": replay.replayed,
                "reissue_same_receipt_id": (
                    reissue.receipt is not None
                    and sheet.receipt is not None
                    and reissue.receipt.receipt_id == sheet.receipt.receipt_id
                ),
                "idempotency_key_rows": len(key_rows),
                "total_issued_sheets": self.handover_service.count_issued(),
            },
            "permission_revocations": [rec.to_dict() for rec in sheet.permission_revocations],
            "items": [_item_brief(item) for item in sheet.items],
            "withheld_entries": [wh.to_dict() for wh in sheet.withheld_entries],
            "files": {
                "json_manifest": file_manifest,
                "markdown_path": str(md_path),
            },
            "version_change": revision_info,
            "snapshot_restoration": {
                "reviewer": reviewer_id,
                "authorization_basis": reconstruction.authorization_basis,
                "citation_count": reconstruction.citation_count,
                "restored_old_clause_text": (
                    restored_old_clause.get("clause_text") if restored_old_clause else None
                ),
                "crosscheck_load_old": next(
                    (c for c in reconstruction.current_index_crosscheck
                     if c["clause_id"] == "CL-HO-LOAD-OLD"),
                    None,
                ),
                "stranger_review_denied": stranger_denied,
            },
            "post_revision_export": {
                "handover_id": post_sheet.handover_id,
                "summary": post_sheet.summary,
                "load_old_item": post_load_brief,
            },
        }

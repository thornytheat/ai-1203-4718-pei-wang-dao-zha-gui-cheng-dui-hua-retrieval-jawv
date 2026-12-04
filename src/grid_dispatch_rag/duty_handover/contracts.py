from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

from grid_dispatch_rag.procedure_ver_index.contracts import parse_iso_utc

# ---------------------------------------------------------------------------
# 状态码与业务常量
# ---------------------------------------------------------------------------

SCHEMA_HANDOVER_SHEET = "grid_dispatch_rag.duty_handover_sheet.v1"
SCHEMA_HANDOVER_RECEIPT = "grid_dispatch_rag.handover_receipt.v1"

SHEET_STATUS_DRAFT = "DRAFT"
SHEET_STATUS_ISSUED = "ISSUED"
SHEET_STATUS_REVOKED = "REVOKED"

# 答复（台账轮次）级交接裁决
ITEM_READY = "HANDOVER_READY"                    # 可直接交接：引证可复核、前提有效、接班人有权
ITEM_NEEDS_RETRIEVAL = "HANDOVER_NEEDS_RETRIEVAL"  # 可交接但必须重新检索/复核
ITEM_RECORD_ONLY = "HANDOVER_RECORD_ONLY"         # 无引证的台账记录（拒答/弃权/OOD）
ITEM_WITHHELD = "WITHHOLD_UNAUTHORIZED"           # 越权拦截：不得进入交接单正文

# 引证现行可复核状态
CITATION_VERIFIABLE = "VERIFIABLE"
CITATION_SUPERSEDED = "CITATION_SUPERSEDED"
CITATION_REVOKED = "CITATION_REVOKED"
CITATION_MISSING = "CITATION_MISSING"
CITATION_WINDOW_EXPIRED = "CITATION_WINDOW_EXPIRED"
CITATION_OVERLAP_CONFLICT = "CITATION_OVERLAP_CONFLICT"
CITATION_VERSION_CHANGED = "CITATION_VERSION_CHANGED"

# 前提状态
PREMISE_VALID = "PREMISE_VALID"
PREMISE_EXPIRED = "PREMISE_EXPIRED"
PREMISE_REVOKED = "PREMISE_REVOKED"
PREMISE_MISSING = "PREMISE_MISSING"

# 裁决原因码
REASON_SUCCESSOR_UNAUTHORIZED = "SUCCESSOR_NOT_AUTHORIZED"
REASON_REVIEWER_UNAUTHORIZED = "REVIEWER_NOT_AUTHORIZED"
REASON_PERMISSION_REVOKED_DURING_EXPORT = "PERMISSION_REVOKED_DURING_EXPORT"
REASON_NO_CITATION = "NO_CITATION_EVIDENCE"
REASON_ANSWER_ABSTAIN = "ANSWER_NOT_ANSWERED"

# 有权复核的角色（角色名命中即视为复核人；此外还可用 ACL 全条款覆盖授权）
DEFAULT_REVIEWER_ROLES: frozenset[str] = frozenset(
    {
        "DISPATCH_CHIEF",
        "SHIFT_CHIEF",
        "DUTY_CHIEF",
        "HANDOVER_REVIEWER",
        "HANDOVER_AUDITOR",
        "AUDITOR",
        "SAFETY_OFFICER",
        "OPERATION_CHIEF",
    }
)

ITEM_DECISION_ZH: dict[str, str] = {
    ITEM_READY: "可直接交接（引证可复核、前提有效）",
    ITEM_NEEDS_RETRIEVAL: "仍可交接，但需重新检索/复核",
    ITEM_RECORD_ONLY: "仅作台账记录交接（无引证）",
    ITEM_WITHHELD: "越权拦截，不进入交接单正文",
}

# 前提自身状态集合
VALID_PREMISE_STATUSES: frozenset[str] = frozenset({"ACTIVE", "EXPIRED", "REVOKED"})


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compact_date(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y%m%d")


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class HandoverValidationError(ValueError):
    """交接单请求或前提数据不合法。"""


class HandoverNotFoundError(KeyError):
    """交接单不存在。"""

    def __init__(self, handover_id: str) -> None:
        self.handover_id = handover_id
        super().__init__(f"未找到值班交接单: {handover_id}")


class HandoverAuthorizationError(PermissionError):
    """复核人无权还原签发时引证，或交接操作越权。"""


class HandoverIdempotencyConflict(RuntimeError):
    """同一幂等键对应了内容不同的交接请求（防止键复用导致串单）。"""


# ---------------------------------------------------------------------------
# 前提（引证所依赖的 operational precondition）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Premise:
    """引证依赖的前提条件（如某安全措施已执行、某设备状态已确认）。

    与规程时间窗一致采用左闭右开 ``[valid_from, valid_to)`` 语义；
    ``status`` 为 ``EXPIRED``/``REVOKED`` 时即使时间窗未到也判定失效。
    """

    premise_id: str
    title: str
    description: str = ""
    status: str = "ACTIVE"
    valid_from: str | None = None
    valid_to: str | None = None
    clause_ids: tuple[str, ...] = ()
    source: str = "registry"

    def validate(self) -> None:
        if not self.premise_id.strip():
            raise HandoverValidationError("premise_id 不能为空")
        if not self.title.strip():
            raise HandoverValidationError(f"前提 {self.premise_id} 的 title 不能为空")
        if self.status not in VALID_PREMISE_STATUSES:
            raise HandoverValidationError(f"非法规前提状态: {self.status}")
        start = parse_iso_utc(self.valid_from)
        end = parse_iso_utc(self.valid_to)
        if self.valid_from and start is None:
            raise HandoverValidationError(f"前提 {self.premise_id} valid_from 非法: {self.valid_from}")
        if self.valid_to and end is None:
            raise HandoverValidationError(f"前提 {self.premise_id} valid_to 非法: {self.valid_to}")
        if start is not None and end is not None and end <= start:
            raise HandoverValidationError(
                f"前提 {self.premise_id} 半开区间要求 valid_to > valid_from"
            )

    def status_at(self, as_of: str | datetime | None = None) -> str:
        """返回前提在给定时刻的裁决码。"""
        if self.status == "REVOKED":
            return PREMISE_REVOKED
        if self.status == "EXPIRED":
            return PREMISE_EXPIRED
        target = as_of if isinstance(as_of, datetime) else parse_iso_utc(as_of)
        if target is None:
            target = datetime.now(timezone.utc)
        start = parse_iso_utc(self.valid_from)
        end = parse_iso_utc(self.valid_to)
        if start is not None and target < start:
            return PREMISE_EXPIRED
        if end is not None and target >= end:
            return PREMISE_EXPIRED
        return PREMISE_VALID

    def is_valid_at(self, as_of: str | datetime | None = None) -> bool:
        return self.status_at(as_of) == PREMISE_VALID

    def to_dict(self) -> dict[str, Any]:
        return {
            "premise_id": self.premise_id,
            "title": self.title,
            "description": self.description,
            "status": self.status,
            "valid_from": self.valid_from,
            "valid_to": self.valid_to,
            "clause_ids": list(self.clause_ids),
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "Premise":
        clause_ids = tuple(
            str(item).strip()
            for item in payload.get("clause_ids", [])
            if str(item).strip()
        )
        premise = cls(
            premise_id=str(payload["premise_id"]).strip(),
            title=str(payload.get("title", payload.get("name", ""))).strip(),
            description=str(payload.get("description", payload.get("detail", ""))),
            status=str(payload.get("status", "ACTIVE")).strip().upper(),
            valid_from=payload.get("valid_from") or payload.get("effective_from"),
            valid_to=payload.get("valid_to") or payload.get("effective_to"),
            clause_ids=clause_ids,
            source=str(payload.get("source", "dict")),
        )
        premise.validate()
        return premise


# ---------------------------------------------------------------------------
# 签发时冻结的引证快照
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FrozenCitation:
    """交接单签发瞬间采用的引证全文快照；规程换版后仍可凭此还原。"""

    clause_id: str
    procedure_code: str
    version_label: str
    clause_no: str
    anchor_sentence: str
    quoted_excerpt: str
    quote_start: int
    quote_end: int
    clause_text: str | None
    clause_status_at_issue: str | None
    effective_from: str | None
    effective_to: str | None
    substation_id: str
    category: str
    clearance: str
    snapshot_at: str
    citation_index: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "procedure_code": self.procedure_code,
            "version_label": self.version_label,
            "clause_no": self.clause_no,
            "anchor_sentence": self.anchor_sentence,
            "quoted_excerpt": self.quoted_excerpt,
            "quote_start": self.quote_start,
            "quote_end": self.quote_end,
            "clause_text": self.clause_text,
            "clause_status_at_issue": self.clause_status_at_issue,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "substation_id": self.substation_id,
            "category": self.category,
            "clearance": self.clearance,
            "snapshot_at": self.snapshot_at,
            "citation_index": self.citation_index,
            "snapshot_kind": "issued_handover_frozen",
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "FrozenCitation":
        return cls(
            clause_id=str(payload["clause_id"]),
            procedure_code=str(payload.get("procedure_code", "")),
            version_label=str(payload.get("version_label", "")),
            clause_no=str(payload.get("clause_no", "")),
            anchor_sentence=str(payload.get("anchor_sentence", "")),
            quoted_excerpt=str(payload.get("quoted_excerpt", "")),
            quote_start=int(payload.get("quote_start", 0)),
            quote_end=int(payload.get("quote_end", 0)),
            clause_text=payload.get("clause_text"),
            clause_status_at_issue=payload.get("clause_status_at_issue"),
            effective_from=payload.get("effective_from"),
            effective_to=payload.get("effective_to"),
            substation_id=str(payload.get("substation_id", "")),
            category=str(payload.get("category", "")),
            clearance=str(payload.get("clearance", "")),
            snapshot_at=str(payload.get("snapshot_at", "")),
            citation_index=int(payload.get("citation_index", 0)),
        )


@dataclass(frozen=True)
class PremiseView:
    premise: Premise
    verification_code: str
    valid_at_as_of: bool

    def to_dict(self) -> dict[str, Any]:
        data = self.premise.to_dict()
        data.update(
            {
                "verification_code": self.verification_code,
                "valid_at_as_of": self.valid_at_as_of,
            }
        )
        return data


@dataclass(frozen=True)
class CitationReview:
    """单条引证在导出时刻的可复核性 / 前提 / 接班人授权裁决。"""

    clause_id: str
    verifiable_now: bool
    verification_code: str
    review_hint: str
    current_version_label: str | None
    current_status: str | None
    version_changed: bool
    successor_authorized: bool
    acl_winning_rule_id: str | None
    acl_reason: str
    premise_ids: tuple[str, ...]
    premise_codes: tuple[str, ...]
    premise_valid: bool
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "verifiable_now": self.verifiable_now,
            "verification_code": self.verification_code,
            "review_hint": self.review_hint,
            "current_version_label": self.current_version_label,
            "current_status": self.current_status,
            "version_changed": self.version_changed,
            "successor_authorized": self.successor_authorized,
            "acl_winning_rule_id": self.acl_winning_rule_id,
            "acl_reason": self.acl_reason,
            "premise_ids": list(self.premise_ids),
            "premise_codes": list(self.premise_codes),
            "premise_valid": self.premise_valid,
            "reasons": list(self.reasons),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "CitationReview":
        return cls(
            clause_id=str(payload["clause_id"]),
            verifiable_now=bool(payload.get("verifiable_now", False)),
            verification_code=str(payload.get("verification_code", CITATION_MISSING)),
            review_hint=str(payload.get("review_hint", "")),
            current_version_label=payload.get("current_version_label"),
            current_status=payload.get("current_status"),
            version_changed=bool(payload.get("version_changed", False)),
            successor_authorized=bool(payload.get("successor_authorized", True)),
            acl_winning_rule_id=payload.get("acl_winning_rule_id"),
            acl_reason=str(payload.get("acl_reason", "")),
            premise_ids=tuple(payload.get("premise_ids", ())),
            premise_codes=tuple(payload.get("premise_codes", ())),
            premise_valid=bool(payload.get("premise_valid", True)),
            reasons=tuple(payload.get("reasons", ())),
        )


@dataclass(frozen=True)
class HandoverCitationView:
    """交接单正文中的一条引证：冻结快照 + 当下复核裁决 + 前提视图。"""

    snapshot: FrozenCitation
    review: CitationReview
    premises: tuple[PremiseView, ...] = ()

    @property
    def clause_id(self) -> str:
        return self.snapshot.clause_id

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.snapshot.to_dict(),
            "review": self.review.to_dict(),
            "premises": [item.to_dict() for item in self.premises],
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "HandoverCitationView":
        review_payload = payload.get("review") or {}
        snapshot_payload = {k: v for k, v in payload.items() if k not in {"review", "premises"}}
        premises = tuple(
            PremiseView(
                premise=Premise.from_dict(item),
                verification_code=str(item.get("verification_code", PREMISE_VALID)),
                valid_at_as_of=bool(item.get("valid_at_as_of", True)),
            )
            for item in payload.get("premises", [])
        )
        return cls(
            snapshot=FrozenCitation.from_dict(snapshot_payload),
            review=CitationReview.from_dict(review_payload),
            premises=premises,
        )


@dataclass(frozen=True)
class HandoverItem:
    """一条台账问答（一个轮次）在交接单中的裁决条目。"""

    entry_id: str
    session_id: str
    turn_no: int
    operator_id: str
    substation_id: str
    raw_query: str
    rewritten_query: str
    answer_status: str
    answer_text: str
    calibrated_confidence: float
    equipment_tags: tuple[str, ...]
    created_at: str
    decision: str
    needs_re_retrieval: bool
    reason_codes: tuple[str, ...]
    citations: tuple[HandoverCitationView, ...] = ()
    review_hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "session_id": self.session_id,
            "turn_no": self.turn_no,
            "operator_id": self.operator_id,
            "substation_id": self.substation_id,
            "raw_query": self.raw_query,
            "rewritten_query": self.rewritten_query,
            "answer_status": self.answer_status,
            "answer_text": self.answer_text,
            "calibrated_confidence": round(self.calibrated_confidence, 6),
            "equipment_tags": list(self.equipment_tags),
            "created_at": self.created_at,
            "handover_decision": self.decision,
            "decision": self.decision,
            "decision_zh": ITEM_DECISION_ZH.get(self.decision, self.decision),
            "needs_re_retrieval": self.needs_re_retrieval,
            "reason_codes": list(self.reason_codes),
            "review_hint": self.review_hint,
            "citations": [item.to_dict() for item in self.citations],
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "HandoverItem":
        return cls(
            entry_id=str(payload["entry_id"]),
            session_id=str(payload["session_id"]),
            turn_no=int(payload["turn_no"]),
            operator_id=str(payload["operator_id"]),
            substation_id=str(payload["substation_id"]),
            raw_query=str(payload["raw_query"]),
            rewritten_query=str(payload["rewritten_query"]),
            answer_status=str(payload["answer_status"]),
            answer_text=str(payload["answer_text"]),
            calibrated_confidence=float(payload.get("calibrated_confidence", 0.0)),
            equipment_tags=tuple(payload.get("equipment_tags", ())),
            created_at=str(payload.get("created_at", "")),
            decision=str(payload.get("handover_decision", payload.get("decision", ITEM_RECORD_ONLY))),
            needs_re_retrieval=bool(payload.get("needs_re_retrieval", False)),
            reason_codes=tuple(payload.get("reason_codes", ())),
            citations=tuple(
                HandoverCitationView.from_dict(item) for item in payload.get("citations", [])
            ),
            review_hint=str(payload.get("review_hint", "")),
        )


@dataclass(frozen=True)
class WithheldEntry:
    """越权拦截审计条目：只保留 ID 与裁决依据，绝不携带条款正文/引证摘录。"""

    entry_id: str
    session_id: str
    turn_no: int
    operator_id: str
    substation_id: str
    withheld_clause_ids: tuple[str, ...]
    reason_codes: tuple[str, ...]
    acl_checks: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "session_id": self.session_id,
            "turn_no": self.turn_no,
            "operator_id": self.operator_id,
            "substation_id": self.substation_id,
            "withheld_clause_ids": list(self.withheld_clause_ids),
            "reason_codes": list(self.reason_codes),
            "acl_checks": list(self.acl_checks),
            "policy": "越权条款不得进入交接单正文，仅留存拦截审计元数据",
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "WithheldEntry":
        return cls(
            entry_id=str(payload["entry_id"]),
            session_id=str(payload["session_id"]),
            turn_no=int(payload["turn_no"]),
            operator_id=str(payload["operator_id"]),
            substation_id=str(payload["substation_id"]),
            withheld_clause_ids=tuple(payload.get("withheld_clause_ids", ())),
            reason_codes=tuple(payload.get("reason_codes", ())),
            acl_checks=tuple(payload.get("acl_checks", ())),
        )


@dataclass(frozen=True)
class PermissionRevocationRecord:
    """导出期间收回接班权限的落账记录。"""

    rule_id: str
    operator_id: str
    role: str | None
    expected_version: int
    from_version: int | None
    to_version: int | None
    already_inactive: bool
    reason: str
    revoked_at: str
    acl_generation: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "operator_id": self.operator_id,
            "role": self.role,
            "expected_version": self.expected_version,
            "from_version": self.from_version,
            "to_version": self.to_version,
            "already_inactive": self.already_inactive,
            "reason": self.reason,
            "revoked_at": self.revoked_at,
            "acl_generation": self.acl_generation,
            "action": "REVOKE_SUCCESSOR_PERMISSION_DURING_EXPORT",
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "PermissionRevocationRecord":
        return cls(
            rule_id=str(payload["rule_id"]),
            operator_id=str(payload.get("operator_id", "")),
            role=payload.get("role"),
            expected_version=int(payload.get("expected_version", 0)),
            from_version=payload.get("from_version"),
            to_version=payload.get("to_version"),
            already_inactive=bool(payload.get("already_inactive", False)),
            reason=str(payload.get("reason", "")),
            revoked_at=str(payload.get("revoked_at", "")),
            acl_generation=int(payload.get("acl_generation", 0)),
        )


@dataclass(frozen=True)
class HandoverReceipt:
    """签发回执：回执丢失后凭 handover_id / 幂等键重试只会取回同一回执。"""

    receipt_id: str
    handover_id: str
    handover_no: str
    idempotency_key: str | None
    issued_at: str
    sha256_digest: str
    item_count: int
    ready_count: int
    needs_research_count: int
    withheld_count: int
    receipt_text: str = "值班交接单已签发，本回执为唯一签发凭证；重复重试不重复签发。"

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "receipt_no": self.receipt_id,
            "handover_id": self.handover_id,
            "handover_no": self.handover_no,
            "idempotency_key": self.idempotency_key,
            "issued_at": self.issued_at,
            "sha256_digest": self.sha256_digest,
            "item_count": self.item_count,
            "ready_count": self.ready_count,
            "needs_research_count": self.needs_research_count,
            "withheld_count": self.withheld_count,
            "receipt_text": self.receipt_text,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "HandoverReceipt":
        return cls(
            receipt_id=str(payload["receipt_id"]),
            handover_id=str(payload["handover_id"]),
            handover_no=str(payload["handover_no"]),
            idempotency_key=payload.get("idempotency_key"),
            issued_at=str(payload.get("issued_at", "")),
            sha256_digest=str(payload.get("sha256_digest", "")),
            item_count=int(payload.get("item_count", 0)),
            ready_count=int(payload.get("ready_count", 0)),
            needs_research_count=int(payload.get("needs_research_count", 0)),
            withheld_count=int(payload.get("withheld_count", 0)),
            receipt_text=str(payload.get("receipt_text", "")),
        )


@dataclass(frozen=True)
class HandoverRequest:
    """导出值班交接单的请求范围与安全选项。"""

    successor_operator_id: str
    exporter_operator_id: str = "OP-SHIFT-OUTGOING"
    successor_role: str | None = None
    session_id: str | None = None
    session_ids: tuple[str, ...] = ()
    substation_id: str | None = None
    answering_operator_id: str | None = None
    as_of: str | None = None
    idempotency_key: str | None = None
    handover_id: str | None = None
    output_path: str | None = None
    revoke_successor_rule_ids: tuple[str, ...] = ()
    revoke_all_successor_rules: bool = False
    reviewer_roles: tuple[str, ...] = ()
    premises: tuple[Premise, ...] = ()
    premise_links: dict[str, tuple[str, ...]] = field(default_factory=dict)
    note: str = ""

    def validate(self) -> None:
        if not self.successor_operator_id.strip():
            raise HandoverValidationError("successor_operator_id（接班人）不能为空")
        if not self.exporter_operator_id.strip():
            raise HandoverValidationError("exporter_operator_id（交班人）不能为空")
        if self.as_of is not None and parse_iso_utc(self.as_of) is None:
            raise HandoverValidationError(f"as_of 非法 ISO-8601 时间: {self.as_of}")
        for premise in self.premises:
            premise.validate()

    @property
    def scope_key(self) -> str:
        parts = [
            self.session_id or "",
            ",".join(sorted(self.session_ids)),
            self.substation_id or "",
            self.answering_operator_id or "",
            self.as_of or "",
            self.successor_operator_id,
            self.exporter_operator_id,
            ",".join(sorted(self.revoke_successor_rule_ids)),
            "ALL_SUCC" if self.revoke_all_successor_rules else "",
        ]
        return "|".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "successor_operator_id": self.successor_operator_id,
            "exporter_operator_id": self.exporter_operator_id,
            "successor_role": self.successor_role,
            "session_id": self.session_id,
            "session_ids": list(self.session_ids),
            "substation_id": self.substation_id,
            "answering_operator_id": self.answering_operator_id,
            "as_of": self.as_of,
            "idempotency_key": self.idempotency_key,
            "handover_id": self.handover_id,
            "output_path": self.output_path,
            "revoke_successor_rule_ids": list(self.revoke_successor_rule_ids),
            "revoke_all_successor_rules": self.revoke_all_successor_rules,
            "reviewer_roles": list(self.reviewer_roles),
            "premises": [p.to_dict() for p in self.premises],
            "premise_links": {k: list(v) for k, v in self.premise_links.items()},
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, payload: "HandoverRequest | dict[str, Any] | None") -> "HandoverRequest":
        if payload is None:
            raise HandoverValidationError("交接单请求不能为空")
        if isinstance(payload, HandoverRequest):
            return payload
        if not isinstance(payload, dict):
            raise HandoverValidationError("交接单请求必须为 JSON 对象")

        def _tuple(key: str) -> tuple[str, ...]:
            raw = payload.get(key, ())
            if raw is None:
                return ()
            if isinstance(raw, str):
                raw = [raw]
            return tuple(str(item).strip() for item in raw if str(item).strip())

        links_raw = payload.get("premise_links", {}) or {}
        links: dict[str, tuple[str, ...]] = {}
        if isinstance(links_raw, dict):
            for clause_id, premise_ids in links_raw.items():
                if isinstance(premise_ids, str):
                    premise_ids = [premise_ids]
                links[str(clause_id)] = tuple(
                    str(item).strip() for item in premise_ids if str(item).strip()
                )

        premises_raw = payload.get("premises", []) or []
        premises = tuple(Premise.from_dict(item) for item in premises_raw if isinstance(item, dict))

        request = cls(
            successor_operator_id=str(
                payload.get("successor_operator_id", payload.get("successor_id", payload.get("to_operator_id", "")))
            ).strip(),
            exporter_operator_id=str(
                payload.get("exporter_operator_id", payload.get("exporter_id", payload.get("from_operator_id", "OP-SHIFT-OUTGOING")))
            ).strip(),
            successor_role=payload.get("successor_role") or payload.get("successor_role_label"),
            session_id=payload.get("session_id"),
            session_ids=_tuple("session_ids"),
            substation_id=payload.get("substation_id"),
            answering_operator_id=payload.get("answering_operator_id") or payload.get("operator_id"),
            as_of=payload.get("as_of"),
            idempotency_key=payload.get("idempotency_key") or payload.get("key"),
            handover_id=payload.get("handover_id"),
            output_path=payload.get("output_path") or payload.get("filename"),
            revoke_successor_rule_ids=(
                _tuple("revoke_successor_rule_ids")
                or _tuple("successor_grant_rule_ids")
                or _tuple("successor_rule_ids")
                or _tuple("grant_rule_ids")
                or _tuple("revoke_rule_ids")
            ),
            revoke_all_successor_rules=bool(
                payload.get("revoke_all_successor_rules",
                            payload.get("revoke_successor_permissions",
                                        payload.get("revoke_successor",
                                                    payload.get("withdraw_successor_permissions", False))))
            ),
            reviewer_roles=_tuple("reviewer_roles"),
            premises=premises,
            premise_links=links,
            note=str(payload.get("note", "")),
        )
        request.validate()
        return request


@dataclass(frozen=True)
class HandoverSheet:
    """值班交接单聚合根（导出产物）。"""

    handover_id: str
    handover_no: str
    created_at: str
    as_of: str
    exporter_operator_id: str
    successor_operator_id: str
    scope: dict[str, Any]
    acl_generation: int
    index_generation: int
    items: tuple[HandoverItem, ...] = ()
    withheld_entries: tuple[WithheldEntry, ...] = ()
    permission_revocations: tuple[PermissionRevocationRecord, ...] = ()
    summary: dict[str, int] = field(default_factory=dict)
    schema: str = SCHEMA_HANDOVER_SHEET
    status: str = SHEET_STATUS_DRAFT
    successor_role: str | None = None
    idempotency_key: str | None = None
    issued_at: str | None = None
    sha256_digest: str | None = None
    receipt: HandoverReceipt | None = None
    replayed: bool = False
    note: str = ""

    def content_dict(self) -> dict[str, Any]:
        """参与签发摘要的稳定内容（不含回执与摘要本身、不含运行时重放标记）。"""
        return {
            "schema": self.schema,
            "document_type": "DUTY_HANDOVER_SHEET",
            "handover_id": self.handover_id,
            "handover_no": self.handover_no,
            "status": self.status,
            "created_at": self.created_at,
            "issued_at": self.issued_at,
            "as_of": self.as_of,
            "exporter_operator_id": self.exporter_operator_id,
            "successor_operator_id": self.successor_operator_id,
            "successor_role": self.successor_role,
            "scope": self.scope,
            "acl_generation": self.acl_generation,
            "index_generation": self.index_generation,
            "note": self.note,
            "items": [item.to_dict() for item in self.items],
            "withheld_entries": [item.to_dict() for item in self.withheld_entries],
            "permission_revocations": [item.to_dict() for item in self.permission_revocations],
            "summary": dict(self.summary),
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self.content_dict()
        payload.update(
            {
                "sheet_id": self.handover_id,
                "sheet_no": self.handover_no,
                "idempotency_key": self.idempotency_key,
                "sha256_digest": self.sha256_digest,
                "receipt": self.receipt.to_dict() if self.receipt is not None else None,
                "replayed": self.replayed,
                # 统一答复裁决视图：正文条目 + 越权拦截审计（拦截条目不含任何正文）
                "entries": [
                    {**item.to_dict(), "record_type": "HANDOVER_ITEM"} for item in self.items
                ]
                + [
                    {**wh.to_dict(), "record_type": "WITHHELD_ENTRY"}
                    for wh in self.withheld_entries
                ],
            }
        )
        return payload

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "HandoverSheet":
        receipt_payload = payload.get("receipt")
        receipt = HandoverReceipt.from_dict(receipt_payload) if isinstance(receipt_payload, dict) else None
        return cls(
            handover_id=str(payload["handover_id"]),
            handover_no=str(payload.get("handover_no", payload["handover_id"])),
            created_at=str(payload.get("created_at", "")),
            as_of=str(payload.get("as_of", "")),
            exporter_operator_id=str(payload.get("exporter_operator_id", "")),
            successor_operator_id=str(payload.get("successor_operator_id", "")),
            scope=dict(payload.get("scope", {})),
            acl_generation=int(payload.get("acl_generation", 0)),
            index_generation=int(payload.get("index_generation", 0)),
            items=tuple(HandoverItem.from_dict(item) for item in payload.get("items", [])),
            withheld_entries=tuple(
                WithheldEntry.from_dict(item) for item in payload.get("withheld_entries", [])
            ),
            permission_revocations=tuple(
                PermissionRevocationRecord.from_dict(item)
                for item in payload.get("permission_revocations", [])
            ),
            summary=dict(payload.get("summary", {})),
            schema=str(payload.get("schema", SCHEMA_HANDOVER_SHEET)),
            status=str(payload.get("status", SHEET_STATUS_DRAFT)),
            successor_role=payload.get("successor_role"),
            idempotency_key=payload.get("idempotency_key"),
            issued_at=payload.get("issued_at"),
            sha256_digest=payload.get("sha256_digest"),
            receipt=receipt,
            replayed=bool(payload.get("replayed", False)),
            note=str(payload.get("note", "")),
        )


@dataclass(frozen=True)
class CitationReconstruction:
    """有权复核人在规程换版后还原的签发时引证集合。"""

    handover_id: str
    handover_no: str
    reviewer_operator_id: str
    reconstructed_at: str
    source: str
    citation_count: int
    citations: tuple[dict[str, Any], ...]
    current_index_crosscheck: tuple[dict[str, Any], ...]
    authorization_basis: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "handover_id": self.handover_id,
            "handover_no": self.handover_no,
            "reviewer_operator_id": self.reviewer_operator_id,
            "reconstructed_at": self.reconstructed_at,
            "source": self.source,
            "citation_count": self.citation_count,
            "citations": list(self.citations),
            "current_index_crosscheck": list(self.current_index_crosscheck),
            "authorization_basis": self.authorization_basis,
        }


def unique_preserve_order(items: Iterable[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return tuple(result)


# 聚合根/请求/回执的命名别名
DutyHandoverSheet = HandoverSheet
HandoverOrder = HandoverSheet
ShiftHandoverSheet = HandoverSheet
DutyHandoverRequest = HandoverRequest
DutyHandoverReceipt = HandoverReceipt
ShiftHandoverRequest = HandoverRequest
ShiftHandoverReceipt = HandoverReceipt

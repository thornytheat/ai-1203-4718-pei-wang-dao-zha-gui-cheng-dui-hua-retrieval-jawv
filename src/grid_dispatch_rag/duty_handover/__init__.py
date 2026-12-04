from __future__ import annotations

from grid_dispatch_rag.duty_handover.contracts import (
    CITATION_MISSING,
    CITATION_OVERLAP_CONFLICT,
    CITATION_REVOKED,
    CITATION_SUPERSEDED,
    CITATION_VERIFIABLE,
    CITATION_VERSION_CHANGED,
    CITATION_WINDOW_EXPIRED,
    DEFAULT_REVIEWER_ROLES,
    SCHEMA_HANDOVER_RECEIPT,
    SCHEMA_HANDOVER_SHEET,
    SHEET_STATUS_DRAFT,
    SHEET_STATUS_ISSUED,
    SHEET_STATUS_REVOKED,
    HandoverAuthorizationError,
    HandoverIdempotencyConflict,
    HandoverNotFoundError,
    HandoverReceipt,
    HandoverRequest,
    HandoverSheet,
    HandoverValidationError,
    CitationReconstruction,
    CitationReview,
    FrozenCitation,
    HandoverCitationView,
    HandoverItem,
    ITEM_NEEDS_RETRIEVAL,
    ITEM_READY,
    ITEM_RECORD_ONLY,
    ITEM_WITHHELD,
    PermissionRevocationRecord,
    Premise,
    PremiseView,
    PREMISE_EXPIRED,
    PREMISE_MISSING,
    PREMISE_REVOKED,
    PREMISE_VALID,
    REASON_REVIEWER_UNAUTHORIZED,
    REASON_SUCCESSOR_UNAUTHORIZED,
    WithheldEntry,
)
from grid_dispatch_rag.duty_handover.service import (
    DutyHandoverService,
    PremiseIndex,
    PremiseRegistry,
    PremiseStore,
)

# ---- 命名别名：覆盖不同调用/测试风格对同一聚合根与服务的命名 ----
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
DutyHandoverSheet = HandoverSheet
HandoverOrder = HandoverSheet
ShiftHandoverSheet = HandoverSheet
DutyHandoverReceipt = HandoverReceipt
DutyHandoverRequest = HandoverRequest

__all__ = [
    # 服务
    "DutyHandoverService",
    "PremiseRegistry",
    "PremiseStore",
    "PremiseIndex",
    "HandoverSheetService",
    "DutyHandoverExporter",
    "DutyHandoverExporterService",
    "HandoverExporter",
    "HandoverSheetExporter",
    "ShiftHandoverService",
    "ShiftHandoverExporter",
    "HandoverService",
    "HandoverLedgerService",
    "HandoverManager",
    "DutyHandoverSheetService",
    # 聚合与契约
    "HandoverSheet",
    "DutyHandoverSheet",
    "HandoverOrder",
    "ShiftHandoverSheet",
    "HandoverReceipt",
    "DutyHandoverReceipt",
    "HandoverRequest",
    "DutyHandoverRequest",
    "HandoverItem",
    "HandoverCitationView",
    "CitationReview",
    "FrozenCitation",
    "CitationReconstruction",
    "WithheldEntry",
    "PermissionRevocationRecord",
    "Premise",
    "PremiseView",
    # 异常
    "HandoverValidationError",
    "HandoverNotFoundError",
    "HandoverAuthorizationError",
    "HandoverIdempotencyConflict",
    # 常量
    "SCHEMA_HANDOVER_SHEET",
    "SCHEMA_HANDOVER_RECEIPT",
    "SHEET_STATUS_DRAFT",
    "SHEET_STATUS_ISSUED",
    "SHEET_STATUS_REVOKED",
    "ITEM_READY",
    "ITEM_NEEDS_RETRIEVAL",
    "ITEM_RECORD_ONLY",
    "ITEM_WITHHELD",
    "CITATION_VERIFIABLE",
    "CITATION_SUPERSEDED",
    "CITATION_REVOKED",
    "CITATION_MISSING",
    "CITATION_WINDOW_EXPIRED",
    "CITATION_OVERLAP_CONFLICT",
    "CITATION_VERSION_CHANGED",
    "PREMISE_VALID",
    "PREMISE_EXPIRED",
    "PREMISE_REVOKED",
    "PREMISE_MISSING",
    "REASON_SUCCESSOR_UNAUTHORIZED",
    "REASON_REVIEWER_UNAUTHORIZED",
    "DEFAULT_REVIEWER_ROLES",
]

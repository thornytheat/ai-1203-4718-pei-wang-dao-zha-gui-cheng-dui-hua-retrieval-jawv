# 系统规格说明书（SPEC）

## 1. 业务目标与运行约束

本系统服务于供电所配网运行值班员在倒闸操作前的多轮规程核查场景，确保每条操作依据均满足以下四项硬性约束：

1. **先鉴权后检索**：仅在操作员于目标变电站享有对应操作类别与密级授权的条款集合中执行召回与打分。
2. **仅引用现行版本**：条款必须处于 `ACTIVE` 状态且查询时刻落在左闭右开 `[effective_from, effective_to)` 有效时间窗内。
3. **变更即刻失效重检**：规程升版/作废、权限撤销或检索配置变更时，自动识别并失效历史会话中的旧引用，并触发重新检索。
4. **可审计可复核**：每轮问答记录写入 SQLite WAL 台账，绑定 `acl_generation`、`index_generation`、`config_hash` 与逐句原文锚点，支持原子 JSON 快照导出。

## 2. 数据契约与状态机

### 2.1 权限规则（`AclRule`）
- 关键字段：`rule_id`, `operator_id`, `role`, `substation_id`, `region`, `max_clearance`, `allowed_categories`, `effect` (`ALLOW`/`DENY`), `priority` (`0..1000`), `version` (乐观锁版本号), `active`。
- 裁决排序键：`(-priority, -specificity_score, 0 if DENY else 1, rule_id)`，保证结果与规则存储顺序完全无关。

### 2.2 规程版本（`ProcedureVersion`）
- 状态集合：`ACTIVE`、`SUPERSEDED`、`REVOKED`、`OVERLAP_CONFLICT`。
- 时间窗语义：`effective_from <= as_of < effective_to`（`effective_to` 为 `null` 表示无限期有效）。
- 升版事务：在单个 SQLite 事务内校验旧版本 `lock_revision`，将旧版本置为 `SUPERSEDED` 并截断 `effective_to` 为新版本 `effective_from`，插入新版本条款并递增 `index_generation`。

### 2.3 检索与拒识状态码
- 召回状态：`OK`、`NO_AUTHORIZED_CORPUS`、`EMPTY_HIT`。
- 评估状态：`OK`、`PARTIAL_EMPTY_POSITIVE`、`ZERO_POSITIVE_EVAL`、`EMPTY_EVAL_BATCH`。
- 回答状态：`ANSWERED`、`ABSTAIN_UNAUTHORIZED`、`ABSTAIN_NO_EVIDENCE`、`ABSTAIN_LOW_CONFIDENCE`、`REJECT_OOD`。

## 3. HTTP API 接口清单

| 方法 | 路径 | 功能说明 |
|---|---|---|
| `GET` | `/healthz` | 返回服务状态、代码版本、配置哈希与最新 ACL/规程世代 |
| `GET` | `/routes` | 返回全部已注册 HTTP API 端点清单 |
| `GET` | `/api/acl/rules` | 查询变电站权限规则列表 |
| `POST` | `/api/acl/rules` | 创建权限规则或携带 `expected_version` 执行乐观锁更新（冲突返回 `409`） |
| `POST` | `/api/acl/evaluate` | 执行变电站权限裁决并输出冲突报告 |
| `GET` | `/api/procedures` | 查询配网倒闸规程版本及条款 |
| `POST` | `/api/procedures` | 登记新规程版本并执行时间窗重叠检查（重叠严格模式返回 `409`） |
| `POST` | `/api/procedures/supersede` | 原子升版规程并作废旧版本 |
| `POST` | `/api/sessions/ask` | 执行单轮或多轮续问检索、失效重检与依据单生成 |
| `GET` | `/api/sessions/{session_id}/audit` | 校验会话全部历史依据单是否仍为现行有效 |
| `POST` | `/api/sessions/ask` | 执行单轮或多轮续问检索、失效重检与依据单生成 |
| `GET` | `/api/sessions/{session_id}/audit` | 校验会话全部历史依据单是否仍为现行有效 |
| `POST` | `/api/journal/export` | 原子导出台账 JSON 快照并返回 SHA-256 摘要 |
| `POST` | `/api/handover/export` | 从台账导出并签发值班交接单（权限过滤、前提裁决、幂等签发）；兼容 `/api/duty-handover/export`、`/api/shift-handover/export`、`/api/handover-sheet/export`、`/api/journal/handover/export` |
| `GET` | `/api/handover` | 查询交接单列表（可按 `status`、`successor_operator_id` 过滤） |
| `GET` | `/api/handover/premises` | 查询引证前提登记库 |
| `POST` | `/api/handover/premises` | 登记引证依赖的前提条件（时间窗/状态/条款链接） |
| `GET` | `/api/handover/{handover_id}` | 获取交接单完整内容与签发回执 |
| `GET` | `/api/handover/{handover_id}/receipt` | 重新获取签发回执（回执丢失重试不重复签发） |
| `POST` | `/api/handover/{handover_id}/issue` | 签发草稿交接单（按 handover_id/幂等键幂等） |
| `POST` | `/api/handover/{handover_id}/review` | 有权复核人还原签发时冻结的引证快照（无权返回 `403`） |

### 3.1 值班交接单（M8 `duty_handover`）业务契约

- **导出范围**：默认按 `session_id`/`session_ids`/`substation_id`/`answering_operator_id` 从 `switch_rag_journal` 台账选取轮次，裁决基准时刻 `as_of` 缺省为当前 UTC。
- **接班人权限边界**：请求必须声明 `successor_operator_id`；每条引证在导出装配阶段按接班人在 ACL 矩阵上的裁决过滤。请求可携带 `revoke_successor_rule_ids`（或 `revoke_all_successor_rules=true`），导出期间通过 `SubstationAclStore.revoke_rule` 收回指定接班权限并写入 `permission_revocations` 落账记录；收回后的矩阵即过滤依据。
- **越权拦截**：只要一条台账答复含接班人无权访问的引证，整条答复进入 `withheld_entries` 审计区，交接单正文（JSON/Markdown）只保留 `entry_id`、条款 ID、ACL 裁决元数据与原因码，**绝不携带条款正文、原文锚点或答复文本**。
- **答复级裁决**（`HandoverItem.handover_decision`）：
  - `HANDOVER_READY`：全部引证现行可复核（条款 `ACTIVE` 且落在 `[effective_from, effective_to)`）、全部前提有效、接班人全部授权；
  - `HANDOVER_NEEDS_RETRIEVAL`：答复仍进入交接单（交班不等待补齐依据），但存在 `CITATION_SUPERSEDED`/`CITATION_REVOKED`/`CITATION_MISSING`/`CITATION_WINDOW_EXPIRED`/`CITATION_OVERLAP_CONFLICT`/`CITATION_VERSION_CHANGED` 或前提 `PREMISE_EXPIRED`/`PREMISE_REVOKED`/`PREMISE_MISSING`；其中**条款本身仍现行但依赖前提失效**是重点标记场景；
  - `HANDOVER_RECORD_ONLY`：无引证锚点的拒答/弃权/OOD 轮次，仅作台账记录并提示重新检索。
- **前提模型**（`Premise`）：`status` 为 `ACTIVE/EXPIRED/REVOKED`，时间窗采用与规程一致的左闭右开语义；前提通过 `handover_premise_clause_links` 链接条款，也可由请求内联 `premises`/`premise_links` 或台账 `metadata.premise_ids`/`metadata.premises` 提供。
- **幂等签发**：`handover_sheets` 表以 `handover_id` 为主键、`handover_no` 与 `idempotency_key` 为唯一键；签发用 `status='DRAFT'` 条件更新做状态机CAS。相同幂等键重试（含回执丢失后的跨进程重试）或对已签发单据再次 `issue`，都返回首次的同一 `handover_no` 与同一 `receipt_id`，不新增单据、不重复收回权限。
- **签发快照与换版还原**：签发时为每条引证冻结 `FrozenCitation`（含引用版本、条款号、锚点区间/摘录与**条款全文**、签发时状态与时间窗），摘要 SHA-256 覆盖稳定内容。规程换版后，`reconstruct_citations(handover_id, reviewer_operator_id=...)` 仅从冻结快照还原；复核人授权满足以下任一：交接当事方（交班人/接班人）、命中 `DISPATCH_CHIEF/SHIFT_CHIEF/HANDOVER_REVIEWER/AUDITOR` 等复核角色、或对全部冻结引证具备现行 ACL 授权；否则抛 `HandoverAuthorizationError`（HTTP `403`）。
- **CLI**：`export-handover`（支持 `--idempotency-key`、`--revoke-rule` 重复、`--output`/`--markdown-output`、`--markdown`）、`review-handover`、`demo-handover`（全链路演练）。

## 4. 配置说明

- `configs/retrieval_policy.json`：定义 BM25 参数、RRF 常数 `rrf_k`、三路融合权重、IPS 裁剪下限、温度缩放参数与 OOD 拒识门限。
- `configs/substation_catalog.json`：定义密级等级映射、变电站基础目录与冲突决胜默认策略。

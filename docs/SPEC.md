# 保税仓拆拼箱规程对话问答接口与数据契约规范

## 1. 服务定位

- **包名**：`customsfaq`
- **使用角色**：保税区关务审单专员
- **主业务对象**：保税仓拆拼箱操作规范与海关公告片段
- **主业务结果**：经租户角色权限校验并附逐字引文的规程答复
- **核心指标字段**：`clause_trust_score`（标准单位 `score`，兼容辅助单位 `pct`，换算倍率 `0.01`）
- **业务分区字段**：`bonded_zone`

## 2. SQLite WAL 数据表清单

| 表名 | 角色 | 主键 / 唯一约束 |
| --- | --- | --- |
| `cst_edition_ledger` | 四维世代台账（lexicon/catalog/restriction/telemetry） | `PRIMARY KEY (cst_domain_slot)` |
| `cst_lexicon_rules` | 词典映射与生效时间窗规则 | `PRIMARY KEY (cst_rule_id)` |
| `cst_active_clauses` | 在线主目录记录 | `PRIMARY KEY (clause_id)` |
| `cst_staged_clauses` | 暂存待发布批次（坏行已隔离） | `PRIMARY KEY (cst_batch_id, clause_id)` |
| `cst_catalog_snapshots` | 历史目录世代全量快照 | `PRIMARY KEY (cst_generation)` |
| `cst_restriction_rules` | 禁售/停权独立约束表（不随目录回滚覆盖） | `PRIMARY KEY (clause_id, cst_win_start)` |
| `cst_telemetry_feed` | 双时点（采样/到达）遥测与实验观测流水 | 索引 `(clause_id, cst_sampled_at)` |
| `cst_issued_receipts` | 已签发回执与四维世代摘要台账 | `PRIMARY KEY (cst_receipt_id)` |
| `cst_runtime_state` | 授权凭据、Schema 版本与熔断开关状态 | `PRIMARY KEY (cst_state_key)` |

## 3. HTTP API 端点与状态码

- `GET /healthz` → `200 OK`：返回 WAL 模式、各表计数、四维世代与熔断状态。
- `GET /routes` → `200 OK`：返回全部已注册路由清单。
- `GET /api/v1/editions` → `200 OK`：返回当前四维世代号与有效 Schema。
- `GET|POST /api/v1/answers` → `200 OK`：执行主查询，返回 `cited_passages`、词典解析、可见性决策、召回轨迹、遥测摘要及绑定世代的 `receipt`。响应另含：
  - `query_analysis.lexicon_resolution`：查询时刻词典解析，含同一简称的全部释义、`active_at_query`、`exclusion_reason`（`CST_RULE_FUTURE_EFFECTIVE` / `CST_RULE_EXPIRED`）、作业锚点 `anchor_source`（`query_text` / `dialog_history`）与 `resolution_mode`（`CST_LEXICON_NO_MATCH` / `UNIQUE` / `AMBIGUOUS` / `EXPLICIT_OPERATION` / `CONTEXT_ANCHORED`）；
  - `disambiguation`：引文按作业分组后的结构化歧义说明，含 `conflict` / `conflict_type`（`deadline_mismatch`）、各作业 `operations[].deadline`（中文数字与时单位归一化）、`candidates[].cited_clause_ids`、`excluded_definitions` 与合成 `answer_text`；
  - `recall` 为作业守卫重排后的有序命中（含 `operation_group`、`ranking_guard` 与 `cst:operation_anchor_pin:<group>` / `cst:ambiguous_operation_diversity_order` 轨迹），`recall_raw_rrf` 保留 M4 原始 RRF 顺序。
- `POST /api/v1/lexicon` → `200 OK` / `400 Bad Request`：写入或更新词典规则并递增 `lexicon` 世代。
- `POST /api/v1/catalog/stage` → `200 OK`：校验待发布批次，合法行写入暂存表，非法行原样返回至 `rejected`。
- `POST /api/v1/catalog/publish` → `200 OK` / `409 Conflict`：校验 `expected_generation` 乐观锁后签发新世代。
- `POST /api/v1/catalog/restore` → `200 OK` / `409 Conflict`：按历史快照恢复主目录并继续递增目录世代号，保留独立禁售约束。
- `POST /api/v1/restrictions` / `POST /api/v1/grants` / `POST /api/v1/telemetry` → `200 OK`：分别推进 `restriction` / `telemetry` 世代。
- `GET /api/v1/receipts/<receipt_id>` → `200 OK`（有效） / `409 Conflict`（世代已漂移） / `404 Not Found`。
- `POST /api/v1/receipts/<receipt_id>/feedback` → `200 OK` / `409 Conflict`（陈旧回执拦截）。

## 4. CLI 子命令约定

- `python3 -m customsfaq init-db [--force]`：建表并幂等装载 `sample_data/baseline_seed.json`。
- `python3 -m customsfaq status`：打印当前数据库状态与四维世代。
- `python3 -m customsfaq ask-customs --query "..." [--at ...] [--zone ...]`：执行单次查询并输出结构化 JSON。
- `python3 -m customsfaq demo-dirty`：一键演示脏查询退化、零结果轨迹与坏行隔离。
- `python3 -m customsfaq stage / publish / restore / verify-receipt / feedback`：直接从终端验证目录发布、回滚与回执防漂移。

## 5. 仓库简称多作业歧义治理契约

基线种子以简称 `拼箱掏箱单` 构造完整歧义场景，查询时刻统一为 `2026-12-02T10:00:00Z`：

| 词典规则 | 指向作业（规范名） | 分组 | 生效窗 | 对应时限条文 | 处置时限 |
| --- | --- | --- | --- | --- | --- |
| `Q-01` | 保税仓拼箱分拨核注清单 | `cus-lcl` | 2026-01-01 ~ 2027-01-01 | `CST-1301` | 入区后二十四小时内电子申报 |
| `Q-02` | 一般贸易散货出库单 | `cus-bulk` | 2026-01-01 ~ 2027-01-01 | `CST-1307` | 出库前六小时内电子申报 |
| `Q-04` | 保税仓跨境电商拼箱直提作业规程 | `cus-crossborder` | 2026-12-20 ~ 2027-03-01（查询时刻尚未生效） | `CST-1309`（条文窗同为 2026-12-20 起） | 运抵前十二小时内清单申报 |

验收规则：

1. **显式作业锚点优先**：问句（或最近 3 轮历史中的规范名完整出现 / 作业独有二字片语命中 ≥2）写明作业时，`resolution_mode=CST_LEXICON_EXPLICIT_OPERATION`（历史锚点为 `CST_LEXICON_CONTEXT_ANCHORED`），守卫把锚定分组整体前置并按时限意图精排，`cited_passages[0]` 必须属于该作业；同构作业名的共有片语不参与锚定。
2. **查询时刻时间窗硬过滤**：`at < eff_start` 的释义进入 `excluded_definitions` 且原因为 `CST_RULE_FUTURE_EFFECTIVE`，其规范名不进入 `expanded_terms`、其作业条文不进入引文；`at == eff_start` 生效、`at == eff_end` 释放（左闭右开）。
3. **歧义冲突分作业答复**：无锚点且 ≥2 个有效作业分组各有授权引文、时限归一化键不同（如 `hour:24` 与 `hour:6`）时，`disambiguation.conflict=true`、`conflict_type=deadline_mismatch`，`grounded_answer` 逐条给出“作业规范名 + 适用时限 + `[clause_id]` 逐字引文”，并提示审单员按实际作业选择，不得二选一静默落条。

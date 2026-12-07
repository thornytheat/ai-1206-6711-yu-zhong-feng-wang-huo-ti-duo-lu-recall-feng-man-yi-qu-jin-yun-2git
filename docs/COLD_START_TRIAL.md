# 冷启动蜂场补单试单裁决（`cold_start_trial`）

> 场景：酷暑禁运把主供蜂场挤出放行池后，育种召回入口收到补单，候选池只剩**无邮寄历史的冷启动场**。
> 普通 `historical_propensity / historical_acceptance_rate / base_quality_prior` 先验对这些场无区分度，直接排序会失真。
> 本模块改以**可核验的谱系证据**与**抗螨复检证据**为唯一裁决依据，逐场给出 `试单 / 拒识 / 禁运排除`，
> 并输出带额度、期限、幂等键与版本链的**一张可发运结果单**。

## 1. 入口

| 入口 | 调用 |
|---|---|
| Python 运行时 | `QueenRecallRuntime.execute_cold_start_trial(order_payload)`（`execute_recall` 检测到 `cold_start_yards` / `order_type=cold_start_replenishment` 时自动路由） |
| 服务门面 | `queen_bee_recall.cold_start_trial.ColdStartTrialService.submit_order(payload)`（别名 `adjudicate_order / process_order / handle_supplement`） |
| 纯裁决核 | `adjudicate_cold_start_order(order_input, trial_policy, embargo_policy)` |
| HTTP | `POST /api/queen/cold-trial/orders`、`GET /api/queen/cold-trial/orders/{order_id}`、`POST .../reissue`、`GET /api/queen/cold-trial/orders`、`GET /api/queen/cold-trial/ledger`（兼容 `/api/queen/cold-start/*`、`/api/queen/cold_start/*`）；`POST /api/queen/recall` 同样自动路由 |
| CLI | `python -m queen_bee_recall.cli cold-trial`（别名 `cold-start` / `supplement`）、`cold-reissue`、`cold-ledger` |
| 样例批次 | `sample_data/cold_start_replenishment.json`（11 个场，覆盖全部裁决路径；由 `scripts/build_cold_start_sample.py` 生成带正确哈希的证据） |

## 2. 订单与证据契约

订单载荷复用 `NormalizedBreederRequest` 的全部字段（`request_id`、`destination_region`、`subspecies`、
`mating_line`、`trait_query`、`target_climate_vector`、`forecast_ambient_c`、`target_queens`、
`max_transit_hours`、`request_time_utc`），并增加：

| 字段 | 说明 |
|---|---|
| `order_id` | 补单幂等键；缺省回退 `request_id`。同一 `order_id` 只允许一张当前结果单 |
| `order_type` | 固定 `cold_start_replenishment`（用于入口识别） |
| `cold_start_yards[]` | 冷启动场记录； lot 字段沿用 `BreedingQueenLot` 契约（先验三字段仍需合法值，但裁决**不使用**） |
| `cold_start_yards[].mailing_history_count` | 历史邮寄笼次；冷启动场景为 `0` |
| `cold_start_yards[].pedigree_evidence` | 谱系证书，见下 |
| `cold_start_yards[].mite_recheck_evidence` | 抗螨复检报告，见下 |

### 2.1 可核验谱系 `pedigree_evidence`

- `certificate_id`、`issuer`（登记/基因库/协会）、`issued_at_utc` 非空且 `verification_status="verified"`
  （兼容 `authority_verified / certified / ok`）。
- `lineage_chain[]`：每代含 `generation`、`queen_id`、`record_ref` 与亲本引用（首代需 `sire_ref`，
  其余代 `dam_id` 必须等于上一代 `queen_id`，形成连续母系链）。
- `certificate_hash`：对**排除哈希字段自身**后的规范 JSON（`sort_keys=True, separators=(",",":")`）
  计算的 SHA-256，可带 `sha256:` 前缀；重算不一致即判篡改。
- 代数门槛：B 级 ≥ `pedigree_min_generations_grade_b=2`，A 级 ≥ `..._grade_a=3`。
- 可选 `valid_until_utc`，晚于订单业务时间即 `QBR_CS_PEDIGREE_CERTIFICATE_EXPIRED`。

### 2.2 可核验抗螨复检 `mite_recheck_evidence`

- `report_id`、`lab`、`tested_at_utc`、`verification_status="verified"` 齐全；`report_hash` 同谱系哈希机制。
- 新鲜度以**订单 `request_time_utc` 为业务锚点**（保证同一补单可重放）：`tested_at` 距今
  ≤ `mite_recheck_max_age_days=45`；未来日期判 `QBR_CS_MITE_RECHECK_FUTURE_DATED`。
- 复检螨载 `varroa_mite_load_pct`（缺省回退 lot 普查值）≤ 试单严限 `mite_recheck_max_load_pct=1.0`
  （常规禁运阈值为 2.0%，试单更严）。
- 抗性指标至少一项达标：`vsh_score ≥ 0.60`、`hygienic_removal_pct ≥ 80`，或
  `resistance_certified=true`（附证书号）；否则 `QBR_CS_RESISTANCE_EVIDENCE_INSUFFICIENT`。

## 3. 裁决顺序与决策词汇

每个场按下列固定顺序处理，结果与输入数组顺序无关（文档最终按 `lot_id` 排序）：

1. **禁运硬门禁**：复用 `mite_zone_gate.arbitrate_embargo_gate` 的固定优先级仲裁
   （`varroa_quarantine=100 > heatwave_embargo=80 > queen_age_limit=60 > transit_duration_cap=40`，
   规则窗为严格半开区间）。命中即 `EMBARGO_EXCLUDED`，携带 `InterceptTicket` 明细，
   **无论证据多完整都不进入放行池、不分配额度、不占笼**。禁运区包括蜂场区域或目的地区域。
2. **证据核验**：谱系或抗螨证据缺失/无效/哈希不符/断链/过期/陈旧/螨载超限/抗性不足 → `REJECTED`
   并附稳定原因码（`QBR_CS_*`）。
3. **分级试单**：两类证据全过硬门后计算 `evidence_score ∈ [0,1]`（谱系深度/权威/哈希 + 复检新鲜度/
   螨载裕度/抗性强度）。满足 A 级强度（≥3 代连续链、哈希有效、且 VSH≥0.80 或卫生抗螨≥90% 或
   抗性证书、综合分 ≥ `grade_a_min_evidence_score=0.80`）→ `TRIAL_APPROVED / grade=A`；
   其余通过者 → `TRIAL_APPROVED / grade=B`。
4. **额度**：`trial_quota_cap = min(available_cages, 等级配额(A=12/B=6), max_trial_cages_per_yard=20)`。
   订单级总上限 `max_trial_cages_per_order=60`，需求 `demand = min(target_queens, Σcaps, order_cap)`。
5. **足额分配**：按 `(等级 A 优先, evidence_score 降序, lot_id)` 确定性排序后在各场 cap 内贪心填充，
   强制守恒 `Σallocated = demand` 且每场不超 cap；输入排列置换不改变结果（`content_hash` 不变）。
   因此 `Σallocated = min(target, Σ有效额度, 订单上限)`——能足额则足额，不能则尽量发满。
6. **期限**：`trial_valid_from_utc = 订单业务时间`；A 级 `+21` 天、B 级 `+10` 天
   （`grade_a_validity_days / grade_b_validity_days`）。下游须在窗口内发运。

订单级状态：

- 有分配量：`TRIAL_ORDER_ISSUED`（`shippable=true`），文档即**可发运结果单**；
- 有候选但零分配（全部拒识/禁运/零库存）：`COLD_TRIAL_NO_SHIPMENT`（`shippable=false`）；
- 候选列表为空：`COLD_TRIAL_EMPTY_POOL`。

## 4. 结果单与下游防误用

结果单 `document_type=COLD_START_TRIAL_SHIPMENT_ORDER`，关键字段：

- `release_lines[]`：仅含 `TRIAL_APPROVED 且 allocated_cages>0` 的行，每行带
  `supplier_class="COLD_START_TRIAL"`、`labels=["COLD_START","TRIAL_ONLY","EVIDENCE_VERIFIED",...]`、
  `trial_quota_cap`、`allocated_cages`、`trial_valid_until_utc`、`reservation_id`。
- `decisions[]`：全部场的完整裁决（含 `evidence_checks` 明细与原因码）。
- `rejected_decisions[]` / `embargo_excluded[]`：拒识与禁运排除清单（含拦截票据）。
- `acceptance_notice.must_not_treat_as_established_history=true` 与中文下游指令：
  只能按试单额度/期限收货，**不得把这些批次登记为有邮寄历史依据的常规场**；证据不全或禁运批次不得进入放行池。
- `policy_binding`：冻结决策时的禁运策略 `version/config_hash/完整快照` 与试单规则
  `policy_version/trial_rule_hash/完整策略`。
- `idempotency.payload_hash`（输入规范哈希）与 `content_hash`（业务结论指纹，不含墙钟时间戳）。

## 5. 幂等、占笼与版本追溯（SQLite WAL）

三张新表（与既有 `embargo_policy_*`、`queen_audit_entries` 同库，`BEGIN IMMEDIATE` 事务）：

- `cold_trial_orders`：`order_id PRIMARY KEY`，保存 `payload_hash`、原始载荷、当前文档指针、
  状态、配额合计与双策略绑定。
- `cold_trial_documents`：`(order_id, revision)` 唯一，`document_id PRIMARY KEY`，
  `issue_kind=INITIAL|REISSUE`，`reissue_of_document_id` 构成版本链，`document_json` 为不可变完整快照。
- `cold_trial_cage_reservations`：`reservation_key = order_id|lot_id` **UNIQUE**，
  每单每场一条占笼记录；`reserved_cages` 即实际分配笼数。

不变式：

1. **同一订单只出一张当前可发运结果单**：`submit_order` 以 `order_id` 幂等；重试（含新进程、
   HTTP 重复提交、`/api/queen/recall` 重复路由）返回已存文档与同一组预留，
   `idempotent_replay=true`，不新增文档、不新增占笼。
2. **同 `order_id` 不同载荷** → `QBR_COLD_TRIAL_IDEMPOTENCY_CONFLICT`（HTTP 409）。
3. **规则发布/回滚不作废结论**：首次裁决把当时的禁运策略与试单规则快照写入文档；之后
   publish/rollback 只改变后续新单读取的活动策略。旧单重试仍返回 R1 及其原始绑定哈希。
4. **重出可追溯**：`reissue_order` 生成下一修订号的忠实重印（业务结论、`content_hash`、分配、
   规则绑定逐字不变，仅更新修订信封与 `reissue_of` 链），不新增占笼；R1 及全部历史修订
   可经 `GET .../orders/{id}` 的 `revision_chain` 与 `GET .../cold-trial/ledger` /
   `ColdStartTrialService.get_revision_history` 调取。
5. 未知订单查询/重出 → `QBR_COLD_TRIAL_ORDER_NOT_FOUND`（HTTP 404）。
6. `cold-ledger --export-json` 或 `ColdTrialDocumentLedger.export_snapshot` 原子导出
   订单、全部文档修订与预留台账。

## 6. 策略配置

`configs/cold_start_trial_policy.json`（`policy_version=1`）集中所有门槛与额度/期限；
`normalize_trial_policy` 与默认值合并并校验范围，`trial_policy_hash` 计算规范 SHA-256。
测试可向 `ColdStartTrialService(..., trial_policy={...覆盖项})` 注入策略模拟规则更新；
每个文档快照所用策略与哈希，因此策略变更同样不会改写历史结论。

## 7. 测试

```bash
PYTHONPATH=src /opt/py311/bin/python -m unittest discover -s tests -p "test_*.py" -v
# 或
PYTHONPATH=src /opt/py311/bin/python -m pytest -q
```

新增 `tests/test_cold_start_trial.py`（25 个用例）覆盖样例决策矩阵、证据缺陷码、禁运硬门禁
（含目的地区域与满分证据场）、额度最大化/稀缺优先/订单上限/排列不变、幂等重试/跨进程重放、
publish-rollback 后结论存续、R2/R3 重出链与旧单追溯、载荷冲突 409、404、HTTP 生命周期与 CLI 批次/重出/台账/单文件。

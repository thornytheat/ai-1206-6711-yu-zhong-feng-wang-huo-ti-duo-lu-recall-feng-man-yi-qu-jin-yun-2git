# 育种蜂王活体多路召回与蜂螨疫区禁运联动 规格契约

## 1. 数据契约与字段定义

### 1.1 育种蜂王召回请求 (`NormalizedBreederRequest`)
| 字段 | 类型 | 约束与单位 |
|---|---|---|
| `request_id` | `str` | 非空唯一请求标识 |
| `destination_region` | `str` | 区域编码，正则 `^[A-Z]{2}-[A-Z]{2}-\d{2}$` |
| `subspecies` | `str` | 枚举：`carniolan`、`italian`、`caucasian`、`buckfast`、`anatolian`（支持学名别名归一） |
| `mating_line` | `str` | 枚举：`instrumental_insemination`、`island_isolated`、`mountain_open`、`controlled_drone_yard` |
| `trait_tokens` | `tuple[str, ...]` | NFKC 规范化去重小写词元序列 |
| `target_climate_vector` | `tuple[float, float, float, float]` | 4 维有限非零 L2 范数生境向量，每维范围 `[0.0, 1.5]` |
| `forecast_ambient_c` | `float` | 目的地及干线预报最高气温（摄氏度 `[-20.0, 55.0]`） |
| `target_queens` | `int` | 需求活体蜂王整数只数 `[1, 500]` |
| `max_transit_hours` | `float` | 最大耐受邮寄时效（小时 `[1.0, 168.0]`） |
| `request_time_utc` | `str` | 统一归一为 UTC `...Z` 的 ISO-8601 时间戳 |

### 1.2 禁运规则与时间窗 (`EmbargoRuleSpec`)
- 生效窗口采用严格半开区间 `[effective_start_utc, effective_end_utc)`，即满足 `start <= request_time_utc < end` 时生效。
- 固定优先级等级：
  - `varroa_quarantine`: `100`
  - `heatwave_embargo`: `80`
  - `queen_age_limit`: `60`
  - `transit_duration_cap`: `40`
  - `default_clearance`: `0`

## 2. 核心数学公式与误差容限

### 2.1 三路异构召回与融合
1. **性状倒排 BM25**：基于 `k1=1.5, b=0.75` 与标准平滑 IDF 计算性状与品系匹配分。
2. **生境气候余弦**：4 维目标气候向量与育王场生境向量夹角余弦，边界限制 `[-1.0, 1.0]`。
3. **活体运距与耐温邻近度**：结合指数运输衰减 `exp(-transit_base_hours / max_transit_hours)` 与热裕度。
4. **RRF 与分位数融合**：
   $$\text{Score}(d) = \sum_{m \in \{T,C,P\}} \frac{w_m}{k + \text{rank}_m(d)} + 10^{-4} \sum_{m} w_m \cdot q_m(d)$$
   对任意单路原始分乘以正数倍（如 `1000x`）保持融合排序严格不变。

### 2.2 裁剪 IPS 纠偏、平移 Softmax 与 OOD 自由能
- **裁剪 IPS 权重**：$w_{\text{ips}}(d) = \min\left(w_{\max}, \frac{1}{\max(p_e(d), p_{\text{floor}})}\right)$，其中默认 $p_{\text{floor}} = 0.05$，$w_{\max} = 20.0$。
- **平移 LogSumExp 与 Decimal 概率归一**：
  $$\text{LSE}(z) = m + \ln \sum_i \exp(z_i - m), \quad m = \max_i z_i$$
  在 `60` 位 `Decimal` 上下文内量化至 `1e-28` 并向主峰回补残差，保证 `sum(probability_decimal) == Decimal("1")`，浮点相对精度误差 `< 1e-9`。
- **Helmholtz 自由能 OOD 判定**：
  $$E(x) = -T \cdot \text{LSE}(z / T)$$
  当 `domain_token_ratio < min_domain_token_ratio` 或 `E(x) > energy_ood_threshold` 时触发 `QBR_OOD_QUERY_REJECTED`。

### 2.3 Hamilton 最大余额配额守恒
在逐场可用王笼上限 `available_cages` 约束下，先执行 `Decimal`（精度 50 位）迭代封顶分配，再对未封顶场地按余数降序补足余缺，严格满足：
$$\sum_{i} \text{allocated\_cages}_i = \min(\text{target\_queens}, \sum_i \text{available\_cages}_i)$$

## 3. 配置版本与跨模块传播规范
1. 每次发布或回滚规则前，使用非递归 Tarjan SCC 算法校验规则依赖图无环。
2. 计算规范排序 JSON 的 SHA-256 `config_hash`，写入 SQLite WAL `embargo_policy_revisions` 与 `embargo_policy_pointer`（事务内使用 `BEGIN IMMEDIATE` 与 `expected_version` 乐观锁）。
3. 事务提交后通过 `PolicyInvalidationRegistry.publish_hash` 同步清空 `mite_zone_gate`、`queen_debias_cal`、`queen_audit_book` 三个下游模块的缓存桶。

## 4. 错误码清单
| 错误码 | HTTP 状态 | 触发场景 |
|---|---|---|
| `QBR_MALFORMED_JSON` / `QBR_MISSING_REQUEST_FIELDS` | `400` | 请求体非合法 JSON 或缺少必填字段 |
| `QBR_INVALID_REGION_CODE` / `QBR_UNSUPPORTED_SUBSPECIES` | `400` | 区域编码格式错误或不支持的蜂种 |
| `QBR_STALE_POLICY_VERSION` / `QBR_CONFLICTING_WINDOW` | `409` | 乐观锁版本号陈旧或同规则生效窗重叠 |
| `QBR_OOD_QUERY_REJECTED` | `422` | 严格模式下非养蜂领域或高自由能 OOD 查询 |
| `QBR_PERSISTENCE_READONLY` | `500` | SQLite WAL 目录不可写或原子 JSON 导出失败 |
| `QBR_CYCLE_DEPENDENCY` | `400` | 策略依赖图或模块依赖图存在环 |

## 5. 冷启动补单试单裁决契约 (`cold_start_trial`)

### 5.1 证据核验

- 谱系证据 `pedigree_evidence` 必须具备 `certificate_id`、`issuer`、`issued_at_utc`、`verification_status="verified"`、连续母系 `lineage_chain`（B 级 ≥2 代、A 级 ≥3 代，`generation g>1` 的 `dam_id` 须等于上一代 `queen_id`），且 `certificate_hash` 与排除哈希字段的规范 JSON SHA-256 重算一致。
- 抗螨复检 `mite_recheck_evidence` 必须具备 `report_id`、`lab`、`tested_at_utc`、`verified` 状态与有效 `report_hash`；以订单 `request_time_utc` 为锚点的复检年龄 ≤ `mite_recheck_max_age_days=45`；复检螨载 ≤ `mite_recheck_max_load_pct=1.0`；且满足 `vsh_score≥0.60` 或 `hygienic_removal_pct≥80` 或有效抗性证书之一。
- 任一硬条件不满足即 `REJECTED`，原因码为 `QBR_CS_PEDIGREE_*` / `QBR_CS_MITE_*` / `QBR_CS_RESISTANCE_EVIDENCE_INSUFFICIENT`。

### 5.2 裁决、额度与期限

- 禁运门禁先于证据分级：复用 `mite_zone_gate` 仲裁，命中规则的场为 `EMBARGO_EXCLUDED`（原因码 `QBR_CS_EMBARGO_ZONE` + 原拦截码），不进入放行池、不分配笼位；蜂场区域或目的地区域命中均阻断。
- 证据全过者按综合分与强度分 `TRIAL_APPROVED` 为 `A`（配额 12 笼/场、期限 21 天）或 `B`（配额 6 笼/场、期限 10 天）；单场上限 `min(等级配额, max_trial_cages_per_yard=20, available_cages)`，订单上限 `max_trial_cages_per_order=60`。
- 分配满足 $\sum_i allocated_i = \min(target\_queens,\ \sum_i cap_i,\ order\_cap)$，按 `(grade, -evidence_score, lot_id)` 确定性贪心填充，结果对输入排列不变。
- 结果单 `document_type=COLD_START_TRIAL_SHIPMENT_ORDER` 强制携带 `must_not_treat_as_established_history=true` 与每行 `COLD_START_TRIAL/TRIAL_ONLY` 标签。

### 5.3 幂等与版本追溯

- `cold_trial_orders.order_id` 为主键幂等键；同 `order_id` 同 `payload_hash` 的重试返回当前文档且不新增 `cold_trial_documents` 行与 `cold_trial_cage_reservations` 行；不同载荷返回 `QBR_COLD_TRIAL_IDEMPOTENCY_CONFLICT`（409）。
- 预留唯一键 `reservation_key = order_id|lot_id`；每单每场至多一条 `RESERVED` 记录。
- 每次裁决快照当时的禁运策略 `version/config_hash/payload` 与试单策略 `policy_version/trial_rule_hash/policy`；`cold_trial_documents` 以 `(order_id, revision)` 唯一并经 `reissue_of_document_id` 形成链；`reissue` 仅追加忠实修订（`content_hash` 与结论不变），不改动预留。
- 未知订单查询/重出返回 `QBR_COLD_TRIAL_ORDER_NOT_FOUND`（404）。

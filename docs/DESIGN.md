# 育种蜂王活体多路召回与蜂螨疫区禁运联动 设计文档

## 1. 项目定位与核心目标
- 应用领域：AI/ML - 搜索与推荐
- 工程定位：面向活体育种蜂王供需匹配构建离线自足的多路召回、优先级确定性禁运仲裁、IPS 纠偏校准及配置哈希跨模块联动服务，并通过 SQLite WAL 与原子 JSON 持久化履行记录。
- 目标场景：养蜂场育种采购员提交蜂种、交尾方式、耐温与抗螨性状请求，获取可邮寄蜂王配额方案及受蜂螨疫区/酷暑禁运阻断批次的拦截凭证；兽医检疫调度员负责发布与回滚禁运阈值。

## 2. 系统模块划分与调用入口
| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `apiary_req_lex` | 解析育种蜂王请求（亚种、交尾系、气候向量、UTC 时间与边界校验） | `POST /api/queen/recall` / `CLI recall` | `src/queen_bee_recall/apiary_req_lex/lex_validator.py` | `tests/test_apiary_req_lex.py` |
| `breeder_tri_hit` | 性状倒排 BM25、气候余弦、活体运距三路召回与 RRF 融合及空集评测保护 | `POST /api/queen/recall` | `src/queen_bee_recall/breeder_tri_hit/tri_recall_fusion.py` | `tests/test_breeder_tri_hit.py` |
| `mite_zone_gate` | 蜂螨疫区与酷暑禁运优先级仲裁，生成含冲突明细的拦截单 | `POST /api/queen/recall` | `src/queen_bee_recall/mite_zone_gate/embargo_arbiter.py` | `tests/test_mite_zone_gate.py` |
| `queen_debias_cal` | 裁剪 IPS 纠偏、平移 Decimal Softmax、温度缩放 ECE 与自由能 OOD 拒识 | `POST /api/queen/recall` | `src/queen_bee_recall/queen_debias_cal/calibration_ood.py` | `tests/test_queen_debias_cal.py` |
| `cage_quota_mix` | 库存封顶约束下基于 Hamilton 最大余额的整数邮寄王笼配额守恒分配 | `POST /api/queen/recall` | `src/queen_bee_recall/cage_quota_mix/cage_allocator.py` | `tests/test_cage_quota_mix.py` |
| `apiary_ban_store` | SQLite WAL 乐观锁发布/回滚禁运与校准规则并广播 `config_hash` | `POST /api/queen/ban/publish` / `POST /api/queen/ban/rollback` | `src/queen_bee_recall/apiary_ban_store/policy_ledger.py` | `tests/test_apiary_ban_store.py` |
| `queen_audit_book` | `config_hash` 绑定可发池与禁运拦截单持久化归档及原子 JSON 导出 | `GET /api/queen/audit` / `CLI audit` | `src/queen_bee_recall/queen_audit_book/archive_book.py` | `tests/test_queen_audit_book.py` |

## 3. 关键边界条件与防错设计
| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 同一育王场同时命中蜂螨疫区、酷暑高温与蜂王超龄多条规则 | 按规则输入顺序覆盖结果导致裁决漂移 | 建立固定优先级序列并按 `(-priority, rule_id)` 仲裁，保留完整冲突清单 | `src/queen_bee_recall/mite_zone_gate/embargo_arbiter.py` | `tests/test_mite_zone_gate.py::TestMiteZoneGate::test_rule_order_invariance_across_permutations` |
| 三路召回原始分值量纲相差数个数量级且离线评估遇无正例查询 | 线性相加导致单一召回垄断，无正例时除零崩溃或虚高 | RRF 秩融合结合分位数归一消除量纲影响；空正例显式返回 `NO_POSITIVE_GROUND_TRUTH` | `src/queen_bee_recall/breeder_tri_hit/tri_recall_fusion.py` | `tests/test_breeder_tri_hit.py::TestBreederTriHit::test_scale_invariance_under_1000x_bm25_multiplier` |
| 极端 Logit 溢出、高置信误判与非养蜂领域 OOD 请求 | `exp(520)` 溢出为 NaN 或对无关工业词给出高置信推荐 | 平移 LogSumExp 与 60 位 Decimal 归一保和为 1；温度缩放降 ECE 并结合自由能与词表覆盖度拒识 | `src/queen_bee_recall/queen_debias_cal/calibration_ood.py` | `tests/test_queen_debias_cal.py::TestQueenDebiasCal::test_extreme_logits_shifted_softmax_and_decimal_unity` |
| 整数王笼按概率分摊出现四舍五入尾差或单场库存溢出 | 各育王场取整相加小于目标总王数 | 采用 50 位 Decimal 迭代水漫封顶与 Hamilton 最大余额分配，强制校验总量守恒 | `src/queen_bee_recall/cage_quota_mix/cage_allocator.py` | `tests/test_cage_quota_mix.py::TestCageQuotaMix::test_equal_shares_hamilton_conservation_vs_naive_round` |
| 并发提交携带过期 `expected_version` 或不可写存储路径 | 后提交覆盖最新疫区规则或静默丢失落盘失败 | SQLite WAL `BEGIN IMMEDIATE` 校验单调版本号拒绝陈旧提交；IO 异常映射为结构化错误码 | `src/queen_bee_recall/apiary_ban_store/policy_ledger.py` | `tests/test_apiary_ban_store.py::TestApiaryBanStore::test_stale_expected_version_rejected` |
| 发布或回滚禁运/校准参数后下游缓存仍命中旧版本，或规则依赖成环 | 门禁、校准与审计台账混用旧策略结果 | 通过非递归 Tarjan 检环，发布/回滚计算规范 `config_hash` 并清空三模块缓存桶 | `src/queen_bee_recall/core/apiary_wal_store.py` | `tests/test_end_to_end.py::TestEndToEndQueenRecall::test_config_hash_invalidation_across_modules_on_publish_and_rollback` |

## 4. 核心一致性与工程不变式
- **规则仲裁顺序不变性**：任意打乱 `active_rules` 顺序，同一请求与同一批次的阻断主因 `primary_rule_type` 与放行池保持一致。
- **概率与配额双重守恒**：所有非空合格候选集的 `Decimal` 概率之和精确等于 `Decimal("1")`，分配王笼总数精确等于 `min(target_queens, sum(available_cages))`。
- **配置版本与跨模块传播一致性**：每次策略发布或回滚生成唯一的 SHA-256 `config_hash`，并原子失效 `mite_zone_gate`、`queen_debias_cal` 与 `queen_audit_book` 缓存桶。

## 5. 当前范围与运行边界
- 纯 Python 3.11 标准库离线运行，无需外网权重或第三方依赖包。
- 当前覆盖单批请求召回、区域禁运与 SQLite WAL 审计持久化，不含实时物流车辆 GPS 轨迹调度与气象局流式预报订阅。

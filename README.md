> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 育种蜂王活体多路召回与蜂螨疫区禁运联动 (`queen_bee_recall`)

基于 Python 3.11 纯标准库实现的养蜂场育种蜂王活体多路召回、蜂螨疫区与酷暑高温禁运仲裁、IPS 位置纠偏校准与 OOD 拒识、整数邮寄王笼最大余额配额，以及 SQLite WAL 乐观锁规则库与跨模块配置版本联动服务。

针对**酷暑禁运挤走主供蜂场、补单池只剩无邮寄历史冷启动场**的场景，新增 `cold_start_trial` 子系统：按可核验的谱系证书与抗螨复检证据逐场裁决 `试单 / 拒识 / 禁运排除`，给出证据分级额度与有效期；同一补单只出一张幂等可发运结果单，重试不新增单据、不重复占笼，规则发布/回滚不作废既有结论，重出保留完整修订追溯链，禁运区蜂场强制不进放行池。详见 [docs/COLD_START_TRIAL.md](docs/COLD_START_TRIAL.md)。

## 运行环境与约束

- **运行时**：Python 3.11+（零第三方依赖，仅使用 Python 标准库）
- **环境变量**：
  - `QBR_HOST`：HTTP 监听地址（默认 `0.0.0.0`）
  - `QBR_PORT`：容器内 HTTP 端口（默认 `8000`，Compose 宿主机映射 `19211`）
  - `QBR_DB_PATH`：SQLite WAL 持久化路径（默认 `/app/data/queen_bee_recall.sqlite3`）
  - `QBR_CONFIG_DIR`：策略与权重配置目录（默认 `configs/`）

## 快速启动与命令行

### 1. 运行标准库测试套件

```bash
cd projects/6711
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. CLI 子命令

```bash
# 运行正常样例批次（默认加载 sample_data/apiary_requests_nominal.json）
PYTHONPATH=src python3 -m queen_bee_recall.cli demo

# 运行退化与疫区高温样例批次（含 OOD 拒识、双禁运仲裁与空召回场景）
PYTHONPATH=src python3 -m queen_bee_recall.cli degraded

# 执行单条召回请求
PYTHONPATH=src python3 -m queen_bee_recall.cli recall --request-json '{"request_id":"REQ-CLI-1","destination_region":"CN-JL-04","subspecies":"carniolan","mating_line":"instrumental_insemination","trait_query":"carniolan vsh hygienic varroa","target_climate_vector":[0.45,0.62,0.85,0.80],"forecast_ambient_c":24.0,"target_queens":10,"max_transit_hours":48,"request_time_utc":"2026-05-12T08:00:00Z"}'

# 发布与回滚禁运策略版本
PYTHONPATH=src python3 -m queen_bee_recall.cli publish --payload-json '{"expected_version":1,"varroa_quarantine_regions":["CN-GD-11","CN-HN-14","CN-SC-07"],"reason":"new_varroa_outbreak"}'
PYTHONPATH=src python3 -m queen_bee_recall.cli rollback --target-version 1 --expected-version 2 --reason quarantine_lifted

# 查询与原子导出审计台账
PYTHONPATH=src python3 -m queen_bee_recall.cli audit --limit 20 --export-json /tmp/queen_audit_snapshot.json

# 冷启动补单试单裁决（默认加载 sample_data/cold_start_replenishment.json，11 个场覆盖全部分支）
PYTHONPATH=src python3 -m queen_bee_recall.cli cold-trial \
  --db-path /tmp/qbr_cold.sqlite3 --export-json /tmp/cold_ledger.json
# 单条补单（也可直接走 recall 入口，含 cold_start_yards 时自动路由）
PYTHONPATH=src python3 -m queen_bee_recall.cli cold-trial --order-file /path/to/supplement_order.json
# 重出结果单（生成 R2 修订，R1 仍可追溯，不新增占笼）与台账查询
PYTHONPATH=src python3 -m queen_bee_recall.cli cold-reissue --order-id SUP-CS-20260718-001 --reason downstream_reprint
PYTHONPATH=src python3 -m queen_bee_recall.cli cold-ledger --order-id SUP-CS-20260718-001
```

### 3. 启动 HTTP 服务与 Docker Compose

```bash
PYTHONPATH=src QBR_PORT=19211 python3 -m queen_bee_recall.server
# 或使用 Docker Compose:
docker compose up --build
```

### HTTP 接口清单

| 方法与路径 | 说明 |
|---|---|
| `GET /healthz` | 服务存活探针与当前生效策略版本号、`config_hash` |
| `GET /routes` | 列出所有已注册 HTTP 接口 |
| `POST /api/queen/recall` | 执行三路召回、疫区禁运门禁、IPS 校准与王笼整数配额并归档 |
| `POST /api/queen/ban/publish` | 基于 `expected_version` 乐观锁发布新版蜂螨/高温规则并触发缓存失效 |
| `POST /api/queen/ban/rollback` | 回滚至历史版本规则并同步更新下游缓存版本号 |
| `GET /api/queen/audit` | 按 `request_id` / `config_hash` 查询台账及跨模块缓存失效状态 |
| `POST /api/queen/cold-trial/orders` | 冷启动补单证据裁决；`order_id` 幂等，重试返回同一张结果单与预留 |
| `GET /api/queen/cold-trial/orders` | 列出冷启动订单及绑定的双策略哈希 |
| `GET /api/queen/cold-trial/orders/{order_id}` | 当前结果单、笼位预留与 `revision_chain` |
| `POST /api/queen/cold-trial/orders/{order_id}/reissue` | 忠实重出为新修订（旧单保留可追溯，不重复占笼） |
| `GET /api/queen/cold-trial/ledger` | 冷启动文档/修订/预留台账（支持 `?order_id=`、`?limit=`） |

> `/api/queen/recall` 收到含 `cold_start_yards` 或 `order_type=cold_start_replenishment` 的补单时自动进入冷启动裁决流；`/api/queen/cold-start/*` 与 `/api/queen/cold_start/*` 为等价路径别名。

## 工程文档

- 架构与防错设计：[docs/DESIGN.md](docs/DESIGN.md)
- 数据契约与数学规格：[docs/SPEC.md](docs/SPEC.md)
- 冷启动补单试单裁决契约与不变式：[docs/COLD_START_TRIAL.md](docs/COLD_START_TRIAL.md)

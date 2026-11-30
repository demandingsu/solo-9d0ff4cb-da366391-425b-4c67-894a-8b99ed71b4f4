# 布景墙分格涂装交接 API

布景墙分格涂装的班组交接工具。开工时设定**格数**和**底涂刷完需等候的分钟数**；
施工中填报**底涂单**（填刷完分钟）和**面涂单**（填开刷分钟，均从开工起算）；
交班时按指定分钟查询**交接单**，逐格给出：是否待刷底涂、最早可刷面涂的分钟、
面涂时间合规或待返工，并附依据单号。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs （Swagger UI，可直接演示）
```

本地开发（无需 Docker）：

```bash
pip install -r requirements-dev.txt
uvicorn app.main:app --reload
pytest            # 运行规则测试
```

数据存 SQLite（默认 `./data/handover.db`，容器内 `/app/data/handover.db`，
Compose 挂载命名卷 `handover-data` 持久化；可用环境变量 `DATABASE_PATH` 改路径）。
连接自动开启 WAL；多进程部署时可直接 `uvicorn app.main:app --workers N`，
并发正确性由 `BEGIN IMMEDIATE` 写事务与 `order_slots` 唯一约束保证。

并发与入库失败的实测脚本在 `scripts/local/`（不随镜像打包）：

```bash
# 双进程共用同一 SQLite 库的并发受理实测
python3 scripts/local/live_concurrency_demo.py
# 入库失败（需服务带 FAIL_COMMIT_ORDER_NO=B-FAIL 启动）与恢复重交实测
SKIP_RECOVERY=1 python3 scripts/local/live_commit_failure_demo.py   # 故障段
python3 scripts/local/live_commit_failure_demo.py                  # 恢复段
```

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/shift` | 开工设定：`{"segment_count": 3, "wait_minutes": 30}` |
| GET | `/shift` | 查看当前开工设定 |
| POST | `/orders/base` | 底涂单：`{"order_no": "B-01", "segments": [1,2], "finished_minute": 10}` |
| POST | `/orders/top` | 面涂单：`{"order_no": "T-01", "segments": [1], "started_minute": 45}` |
| GET | `/orders` | 全部已受理施工单（含补录，原单照留） |
| GET | `/handover?minute=N` | 按第 N 分钟查交接单（逐格判定 + 汇总） |

## 判定口径

- 每格只认**最近一次底涂**和**该次底涂之后最后一次面涂**；更早的记录被取代，不作依据。
- **重刷底涂重新等候**：等候从新的底涂刷完分钟重新起算，之前的面涂记录不再算数。
- **待返工**：没刷底涂就刷面涂；或底涂刷完未等够分钟数就刷面涂。
- 交接单按查询分钟 N 只统计 `minute <= N` 的单；**补录漏单**按其实际施工分钟生效，
  重查过去的分钟会按全部已录单**重新计算**，原单不删不改。
- **幂等**：同单号同内容重发只记一次（返回 `duplicate_ignored`，并带回首次受理的那张单）。
- **整单退回（409）**：同单号改内容；或不同单（同类型）占用同格同分钟。
  底涂与面涂属两类事件，同格同分钟不互相冲突。

## 并发与入库一致性（本次修复重点）

- **写事务串行化**：所有写操作在一个 `BEGIN IMMEDIATE` 事务里完成
  （查重 → 插入 → 提交），连接为 autocommit 模式，事务边界完全显式。
  即使两个 uvicorn 进程共用同一个 SQLite 文件，同一时刻也只有一个写事务；
  同类型施工单在同一施工分钟占到同一格时，**只受理一张，另一张整单 409**。
- **数据库级唯一约束兜底**：新增 `order_slots (kind, minute, segment)` 唯一表，
  任何竞态下数据库都不会放进两张同格同分钟同类单；万一约束被直接撞到，
  统一转成带冲突单号的 409，而不是 500。
- **并发幂等**：同一单号原样并发重发，恰有一次 `accepted`，其余 `duplicate_ignored`，
  每次响应带回的都是首次受理的同一张单；同号内容有变则全部 409。
- **提交成功才回报受理**：只有 `COMMIT` 成功后才返回 200；提交/入库失败一律回滚并返回
  500（提示「未受理，恢复后原样重交」），不会出现「回报成功但没入库」。
  交接单只读取已提交数据，未入库的单天然不可见；恢复后可原样重交。
- **WAL + busy_timeout**：连接统一开启 WAL（读写并发更平稳）和 10 秒锁等待，
  多进程抢锁时等待而不是立刻报 `database is locked`。

## 交接单字段（每格）

`status`：`待刷底涂` / `待刷面涂` / `合规` / `待返工`；
`base` / `top`：依据单号与分钟；`earliest_top_minute`：最早可刷面涂分钟；
`waited_minutes` / `required_wait_minutes`：实际已等 / 要求等候分钟；`detail`：判定说明。

## /docs 演示步骤

在 Swagger UI 依次执行（与下方实测同一剧本）：

1. `POST /shift` → `{"segment_count": 3, "wait_minutes": 30}`
2. `POST /orders/base` → `{"order_no": "B-01", "segments": [1,2], "finished_minute": 10}`
3. `POST /orders/top` → `{"order_no": "T-01", "segments": [1], "started_minute": 45}`（等 35 分钟 → 合规）
4. `POST /orders/top` → `{"order_no": "T-02", "segments": [2], "started_minute": 30}`（只等 20 分钟 → 待返工）
5. `POST /orders/top` → `{"order_no": "T-03", "segments": [3], "started_minute": 40}`（无底涂 → 待返工）
6. `GET /handover?minute=45` → 格1 合规 / 格2 待返工 / 格3 待返工
7. **补录漏单** `POST /orders/base` → `{"order_no": "B-00", "segments": [3], "finished_minute": 5}`，
   再 `GET /handover?minute=45` → 格3 重算为合规，`GET /orders` 可见原单照留
8. **重刷底涂** `POST /orders/base` → `{"order_no": "B-02", "segments": [2], "finished_minute": 60}`，
   `GET /handover?minute=75` → 格2 待刷面涂、最早第 90 分钟（旧面涂 T-02 被取代）
9. `POST /orders/top` → `{"order_no": "T-04", "segments": [2], "started_minute": 95}`，
   `GET /handover?minute=95` → 格2 合规
10. 幂等与退回：原样重发 B-01 → `duplicate_ignored`；B-01 改内容 → 409；
    新单 `B-09` 报格1第10分钟（与 B-01 同格同分钟）→ 409

## 实测结果（交付前核对）

- `pytest`：**27 passed**（原 15 条规则测试无回归 + 新增 12 条并发/入库失败专项测试，
  连续多轮运行无抖动）。新增测试覆盖：多线程独立连接（等价多进程共用同一 SQLite 文件）
  同格同分钟底涂/面涂并发只受理一张、不冲突单全部受理、同号并发原样重发幂等且返回首单、
  同号改内容并发全 409、真实 uvicorn + httpx 的 HTTP 并发、提交失败 500 且不落库、
  恢复后原样重交成功、失败回滚释放格位、唯一约束兜底转 409、旧库自动补登格位表。
- **真实双进程实测**：`uvicorn --workers 2`（两个 OS 进程共用同一 SQLite 库文件）+
  `scripts/local/live_concurrency_demo.py`：
  - 8 张底涂单并发抢格 2 第 10 分钟 → 1 张 200 `accepted`、7 张 409 且退回原因点明受理单号；
  - 同单号同内容 6 并发 → 1 次 `accepted` + 5 次 `duplicate_ignored`，响应均为首次受理的单；
  - 同号改内容 3 并发 → 全部 409，原单不变；
  - 同分钟格互不相交的 6 张单 → 全部受理；
  - 面涂单同格同分钟 5 并发 → 1 张受理、4 张 409；底涂/面涂同格同分钟互不冲突；
  - 全程服务日志无 `database is locked`。
- **入库失败与恢复实测**（`scripts/local/live_commit_failure_demo.py`，
  用 `FAIL_COMMIT_ORDER_NO` 注入提交失败）：
  - 故障期间连续 3 次报单均返回 500「入库失败，本次未受理，请恢复后原样重交」，
    `/orders` 为空、`/handover` 格 2/3 仍为「待刷底涂」（未入库单不进交接单）；
  - 无故障重启（同一库文件）后原样重交 → `accepted`，再原样重发 → `duplicate_ignored`，
    交接单格 2/3 正确变为「待刷面涂」；
  - 另用只读库文件制造真实 I/O 故障：写请求同样返回 500，只读请求仍 200。
- `/docs`（Swagger UI）与 `/openapi.json` 实测可达，按本文件演示剧本逐项验证通过。
- 本环境无 Docker 守护进程，`docker compose up` 未在本机执行；已用与容器相同的启动命令
  （`uvicorn app.main:app`，含 `--workers 2` 多进程形态）完成实测，
  Dockerfile/Compose 为常规 FastAPI 布局，Compose 另加了 `/docs` 健康检查。

## 余项（已知限制）

- 无鉴权与多班组/多墙面隔离：全库只有一份开工设定，且设定后不可改（重复提交同参数幂等）。
- 时间只用「从开工起算的分钟」，不接真实时钟；跨天由班组自行折算。
- 同格同分钟冲突按底涂/面涂分别判定（两类事件不互斥）；如需更严的一格一分钟一单，可收紧。
- 返工只有判定、没有「整改确认」单类型；返工后重新刷底涂/面涂即按最新记录重新判定。
- SQLite 单库 + WAL：写事务经 `BEGIN IMMEDIATE` 串行化，能保证多进程下的正确性，
  但高写入吞吐场景仍是单点；量级继续增长建议换 PostgreSQL 并保留相同事务边界。
- `FAIL_COMMIT_ORDER_NO` 仅为演练/测试用的故障注入开关，生产环境不要设置；
  `SQLITE_BUSY_TIMEOUT_MS` 可调锁等待，默认 10000 毫秒。

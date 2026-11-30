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
- **幂等**：同单号同内容重发只记一次（返回 `duplicate_ignored`）。
- **整单退回（409）**：同单号改内容；或不同单（同类型）占用同格同分钟。
  底涂与面涂属两类事件，同格同分钟不互相冲突。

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

- `pytest`：**15 passed**（开工设定幂等/拒改、未开工拒单、待刷底涂/面涂、恰好等满合规、
  未等够返工、无底涂返工、查询分钟过滤未来单、重刷重新等候并取代旧面涂、
  补录重算过去且原单照留、补录重刷底涂致历史结论翻转为返工、同号重发只记一次、
  同号改内容 409、同格同分钟 409、参数校验 422、`/docs` 与 `openapi.json` 可达）。
- uvicorn 实跑 + curl 按上面 10 步剧本逐项验证，结果与预期一致：
  第 45 分钟交接单为 格1 合规（等 35）/ 格2 待返工（等 20）/ 格3 待返工（无底涂）；
  补录 B-00 后重查第 45 分钟格3 翻转为合规（等 35），全部 7 张原单照留；
  格2 重刷后最早可刷分钟变为 90，T-04 第 95 分钟开刷判合规；
  B-01 原样重发返回 `duplicate_ignored` 且库里仍只 1 张；两类退回均 409 且未落库。
- 本环境无 Docker，`docker compose up` 未在本机执行；Dockerfile/Compose 为常规
  FastAPI 布局，应用本体已用与容器相同的启动命令（`uvicorn app.main:app`）实测。

## 余项（已知限制）

- 无鉴权与多班组/多墙面隔离：全库只有一份开工设定，且设定后不可改（重复提交同参数幂等）。
- 时间只用「从开工起算的分钟」，不接真实时钟；跨天由班组自行折算。
- 同格同分钟冲突按底涂/面涂分别判定（两类事件不互斥）；如需更严的一格一分钟一单，可收紧。
- 返工只有判定、没有「整改确认」单类型；返工后重新刷底涂/面涂即按最新记录重新判定。
- SQLite 单文件，适合单班组顺序填报；多人高并发同时录单建议换 PostgreSQL。

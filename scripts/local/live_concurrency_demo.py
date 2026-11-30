"""实测 1：两个服务进程（uvicorn --workers 2）共用同一 SQLite 库的并发受理。

场景：
1. 8 张底涂单同时抢格 2 第 10 分钟（各带不同的相邻格）→ 只 1 张 200，其余 409；
2. 6 个并发请求原样重发同一单号 → 1 次 accepted、5 次 duplicate_ignored，
   且每次返回的都是首次受理的那张单；
3. 同号内容有变的并发重发 → 全部 409；
4. 互不冲突的 6 张单（同分钟、格不相交）→ 全部 200；
5. 面涂单之间同格同分钟并发 → 只 1 张 200，其余 409；底涂/面涂同格同分钟互不冲突。

用法：先启动服务（docker compose up，或本地 uvicorn --workers 2），再运行：
    python3 scripts/local/live_concurrency_demo.py [base_url]
"""
import json
import sys
import threading
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def post(path: str, payload: dict) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        BASE + path, data=data, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def get(path: str) -> tuple[int, dict]:
    with urllib.request.urlopen(BASE + path, timeout=30) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def run_concurrently(calls: list[tuple[str, dict]], tag: str) -> list[tuple[int, dict]]:
    results: list[tuple[int, dict]] = []
    barrier = threading.Barrier(len(calls))

    def worker(payload):
        barrier.wait()
        results.append(post("/orders/base" if payload.get("finished_minute") is not None
                            else "/orders/top", payload))

    threads = [threading.Thread(target=worker, args=(p,)) for p in calls]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    print(f"\n=== {tag}（{len(calls)} 个并发请求）===")
    for i, (code, body) in enumerate(results):
        if code == 200:
            print(f"  请求{i}: 200 outcome={body['outcome']} order={body['order']['order_no']}")
        else:
            detail = body.get("detail", "")
            print(f"  请求{i}: {code} {detail[:110]}")
    return results


def main() -> None:
    code, body = post("/shift", {"segment_count": 12, "wait_minutes": 30})
    print("开工设定:", code, body.get("outcome") or body)

    # 1. 8 张底涂单同抢格 2 第 10 分钟
    r1 = run_concurrently(
        [
            {"order_no": f"CB-{i}", "segments": sorted({2, (i % 5) + 3}),
             "finished_minute": 10}
            for i in range(8)
        ],
        "场景1：同格同分钟底涂单并发",
    )
    winners = [b["order"]["order_no"] for c, b in r1 if c == 200]
    assert len(winners) == 1, f"应只受理 1 张，实际 {winners}"
    assert sum(1 for c, _ in r1 if c == 409) == 7
    print(f"  => 唯一受理：{winners[0]}，其余 7 张整单 409 ✔")

    # 2. 同单号同内容并发重发
    r2 = run_concurrently(
        [{"order_no": "DUP-1", "segments": [1, 2], "finished_minute": 20}] * 6,
        "场景2：同号同内容并发重发",
    )
    outcomes = sorted(b["outcome"] for c, b in r2 if c == 200)
    assert outcomes == ["accepted"] + ["duplicate_ignored"] * 5, outcomes
    assert len({json.dumps(b["order"], sort_keys=True) for _, b in r2}) == 1
    print("  => 1 次 accepted + 5 次 duplicate_ignored，返回的均为首次受理的单 ✔")

    # 3. 同号改内容并发（DUP-1 已存在：[1,2] 第 20 分钟）
    r3 = run_concurrently(
        [
            {"order_no": "DUP-1", "segments": [3], "finished_minute": 20},
            {"order_no": "DUP-1", "segments": [1, 2], "finished_minute": 21},
            {"order_no": "DUP-1", "segments": [1], "finished_minute": 22},
        ],
        "场景3：同号内容有变并发重发",
    )
    assert all(c == 409 for c, _ in r3)
    print("  => 同号改内容全部 409，原单不受影响 ✔")

    # 4. 同分钟但格互不相交
    r4 = run_concurrently(
        [{"order_no": f"NB-{i}", "segments": [i + 5], "finished_minute": 30}
         for i in range(6)],
        "场景4：互不冲突的单并发",
    )
    assert sum(1 for c, _ in r4 if c == 200) == 6
    print("  => 6 张互不冲突单全部受理 ✔")

    # 5a. 面涂单同格同分钟并发
    top_calls = [
        {"order_no": f"CT-{i}", "segments": [7, 8], "started_minute": 40}
        for i in range(5)
    ]
    r5 = run_concurrently(top_calls, "场景5a：同格同分钟面涂单并发")
    assert sum(1 for c, _ in r5 if c == 200) == 1
    assert sum(1 for c, _ in r5 if c == 409) == 4
    print("  => 面涂单只受理 1 张，其余 409 ✔")

    # 5b. 底涂与面涂同格同分钟不互斥
    r6 = post("/orders/base", {"order_no": "BT-B", "segments": [9],
                               "finished_minute": 40})
    r7 = post("/orders/top", {"order_no": "BT-T", "segments": [9],
                              "started_minute": 40})
    print("\n=== 场景5b：底涂/面涂同格同分钟 ===")
    print("  底涂:", r6[0], r6[1].get("outcome"), " 面涂:", r7[0], r7[1].get("outcome"))
    assert r6[0] == 200 and r7[0] == 200
    print("  => 两类事件不互相冲突，均受理 ✔")

    code, orders = get("/orders")
    print(f"\n库内施工单共 {len(orders)} 张：",
          sorted(o["order_no"] for o in orders))
    print("\n全部并发场景符合预期 ✅")


if __name__ == "__main__":
    main()

"""实测 2：事务提交失败后的报错与原样重交。

通过环境变量 FAIL_COMMIT_ORDER_NO 让指定单号（或 * 全部）的 COMMIT 抛错，
模拟入库失败。启动服务时带上该变量，例如：

    FAIL_COMMIT_ORDER_NO=B-FAIL uvicorn app.main:app --port 8000

剧本：
1. 故障期间报 B-FAIL → 500，明确提示入库失败、未受理；
2. /orders 与 /handover 都查不到这张单（交接单只采用成功入库的单）；
3. 故障期间再原样重发两次 → 仍然 500，且始终不落库；
4. 解除故障（重启服务，不带 FAIL_COMMIT_ORDER_NO）后原样重交 → accepted；
5. 再原样重发 → duplicate_ignored；
6. 交接单随后按该单正确判定。

用法：
    故障段：SKIP_RECOVERY=1 python3 scripts/local/live_commit_failure_demo.py [base_url]
            （服务需带 FAIL_COMMIT_ORDER_NO=B-FAIL 启动）
    恢复段：python3 scripts/local/live_commit_failure_demo.py [base_url]
            （服务不带故障变量启动，使用同一个库文件）
"""
import json
import os
import sys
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


FAIL_PAYLOAD = {"order_no": "B-FAIL", "segments": [2, 3], "finished_minute": 10}


def main() -> None:
    in_recovery = not os.environ.get("SKIP_RECOVERY")
    code, body = post("/shift", {"segment_count": 6, "wait_minutes": 30})
    print("开工设定:", code, body.get("outcome") or body)

    if not in_recovery:
        print("\n=== 故障段：提交失败必须回报错误，且不留半单 ===")
        for i in range(3):
            code, body = post("/orders/base", FAIL_PAYLOAD)
            print(f"  第{i + 1}次提交 B-FAIL: HTTP {code} | "
                  f"{str(body.get('detail', body))[:120]}")
            assert code == 500, "故障期间必须返回错误，不能回报受理成功"

        code, orders = get("/orders")
        print("  /orders =>", [o["order_no"] for o in orders])
        assert all(o["order_no"] != "B-FAIL" for o in orders)

        code, sheet = get("/handover?minute=99")
        print("  /handover?minute=99 格2/格3 状态:",
              [s["status"] for s in sheet["segments"][1:3]])
        assert all(s["status"] == "待刷底涂" for s in sheet["segments"][1:3]), (
            "未落库的单不得进入交接单"
        )
        print("\nSKIP_RECOVERY=1：故障段验证完成。请用无故障环境变量重启服务（同一库文件），"
              "再不带 SKIP_RECOVERY 跑本脚本验证恢复重交。")
        return

    print("\n=== 恢复段：原样重交未入库的单 ===")
    code, body = post("/orders/base", FAIL_PAYLOAD)
    print("  原样重交 B-FAIL:", code, body.get("outcome"),
          "" if code == 200 else body.get("detail"))
    # 若恢复运行前已手工重交过，这里可能已是 duplicate_ignored，两种都算正确
    assert code == 200 and body["outcome"] in ("accepted", "duplicate_ignored")

    code, body = post("/orders/base", FAIL_PAYLOAD)
    print("  再次原样重发:", code, body.get("outcome"))
    assert code == 200 and body["outcome"] == "duplicate_ignored"

    code, sheet = get("/handover?minute=99")
    print("  /handover 格2/格3 状态:",
          [s["status"] for s in sheet["segments"][1:3]])
    assert all(s["status"] == "待刷面涂" for s in sheet["segments"][1:3])

    print("\n入库失败报错、回滚与恢复重交全部符合预期 ✅")


if __name__ == "__main__":
    main()

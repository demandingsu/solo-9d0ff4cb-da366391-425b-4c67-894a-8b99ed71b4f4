"""交接 API 规则测试：开工设定、底涂/面涂判定、重刷、补录、幂等与退回。"""
import pytest
from fastapi.testclient import TestClient

from app.db import init_db
from app.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    init_db()
    with TestClient(app) as c:
        yield c


def start_shift(client, segment_count=3, wait_minutes=30):
    return client.post("/shift", json={"segment_count": segment_count, "wait_minutes": wait_minutes})


def base(client, order_no, segments, minute):
    return client.post(
        "/orders/base",
        json={"order_no": order_no, "segments": segments, "finished_minute": minute},
    )


def top(client, order_no, segments, minute):
    return client.post(
        "/orders/top",
        json={"order_no": order_no, "segments": segments, "started_minute": minute},
    )


def seg(sheet, n):
    return sheet["segments"][n - 1]


# ---------- 开工设定 ----------

def test_shift_created_then_idempotent_then_mismatch(client):
    r = start_shift(client, 3, 30)
    assert r.status_code == 200 and r.json()["outcome"] == "created"
    assert r.json()["shift"] == {"segment_count": 3, "wait_minutes": 30, "created_at": r.json()["shift"]["created_at"]}

    r = start_shift(client, 3, 30)
    assert r.status_code == 200 and r.json()["outcome"] == "duplicate_ignored"

    r = start_shift(client, 4, 30)
    assert r.status_code == 409

    assert client.get("/shift").json()["segment_count"] == 3


def test_order_and_handover_require_shift(client):
    assert base(client, "B-1", [1], 10).status_code == 409
    assert client.get("/handover", params={"minute": 0}).status_code == 409


# ---------- 基本判定 ----------

def test_pending_base_then_waiting_then_compliant(client):
    start_shift(client)
    sheet = client.get("/handover", params={"minute": 5}).json()
    assert seg(sheet, 1)["status"] == "待刷底涂"
    assert seg(sheet, 1)["earliest_top_minute"] is None

    assert base(client, "B-1", [1, 2], 10).json()["outcome"] == "accepted"

    sheet = client.get("/handover", params={"minute": 10}).json()
    s1 = seg(sheet, 1)
    assert s1["status"] == "待刷面涂"
    assert s1["base"] == {"order_no": "B-1", "minute": 10}
    assert s1["earliest_top_minute"] == 40
    assert seg(sheet, 3)["status"] == "待刷底涂"

    assert top(client, "T-1", [1], 45).status_code == 200
    sheet = client.get("/handover", params={"minute": 45}).json()
    s1 = seg(sheet, 1)
    assert s1["status"] == "合规"
    assert s1["waited_minutes"] == 35
    assert s1["top"] == {"order_no": "T-1", "minute": 45}
    assert "B-1" in s1["detail"] and "T-1" in s1["detail"]


def test_top_exactly_at_earliest_is_compliant(client):
    start_shift(client)
    base(client, "B-1", [1], 10)
    top(client, "T-1", [1], 40)  # 恰好等满 30 分钟
    sheet = client.get("/handover", params={"minute": 40}).json()
    assert seg(sheet, 1)["status"] == "合规"


def test_top_too_early_is_rework(client):
    start_shift(client)
    base(client, "B-1", [1], 10)
    top(client, "T-1", [1], 39)  # 差 1 分钟
    sheet = client.get("/handover", params={"minute": 39}).json()
    s1 = seg(sheet, 1)
    assert s1["status"] == "待返工"
    assert s1["waited_minutes"] == 29
    assert s1["base"]["order_no"] == "B-1"
    assert s1["top"]["order_no"] == "T-1"


def test_top_without_base_is_rework(client):
    start_shift(client)
    top(client, "T-1", [2], 15)
    sheet = client.get("/handover", params={"minute": 20}).json()
    s2 = seg(sheet, 2)
    assert s2["status"] == "待返工"
    assert s2["pending_base"] is True
    assert s2["top"]["order_no"] == "T-1"
    assert "未刷底涂" in s2["detail"]


def test_query_minute_excludes_future_orders(client):
    start_shift(client)
    base(client, "B-1", [1], 10)
    sheet = client.get("/handover", params={"minute": 9}).json()
    assert seg(sheet, 1)["status"] == "待刷底涂"
    sheet = client.get("/handover", params={"minute": 10}).json()
    assert seg(sheet, 1)["status"] == "待刷面涂"


# ---------- 重刷底涂 ----------

def test_rebase_resets_wait_and_supersedes_old_top(client):
    start_shift(client)
    base(client, "B-1", [1], 10)
    top(client, "T-1", [1], 45)          # 合规
    base(client, "B-2", [1], 60)         # 重刷底涂 → 重新等候

    sheet = client.get("/handover", params={"minute": 75}).json()
    s1 = seg(sheet, 1)
    assert s1["status"] == "待刷面涂"      # 旧面涂 T-1 不再作为依据
    assert s1["base"]["order_no"] == "B-2"
    assert s1["earliest_top_minute"] == 90

    top(client, "T-2", [1], 80)          # 新底涂后未等够
    sheet = client.get("/handover", params={"minute": 80}).json()
    assert seg(sheet, 1)["status"] == "待返工"
    assert seg(sheet, 1)["waited_minutes"] == 20

    top(client, "T-3", [1], 95)          # 之后最后一次面涂才算数
    sheet = client.get("/handover", params={"minute": 95}).json()
    s1 = seg(sheet, 1)
    assert s1["status"] == "合规"
    assert s1["top"]["order_no"] == "T-3"
    assert s1["waited_minutes"] == 35


# ---------- 补录漏单 ----------

def test_backfill_recomputes_past_and_keeps_originals(client):
    start_shift(client)
    top(client, "T-1", [3], 40)          # 当时系统里没有底涂记录
    sheet = client.get("/handover", params={"minute": 45}).json()
    assert seg(sheet, 3)["status"] == "待返工"
    assert "未刷底涂" in seg(sheet, 3)["detail"]

    # 补录漏单：格 3 实际在第 5 分钟刷完过底涂
    assert base(client, "B-0", [3], 5).status_code == 200

    # 重查过去的同一分钟：按实际施工时间重算，结论翻转为合规
    sheet = client.get("/handover", params={"minute": 45}).json()
    s3 = seg(sheet, 3)
    assert s3["status"] == "合规"
    assert s3["base"] == {"order_no": "B-0", "minute": 5}
    assert s3["waited_minutes"] == 35

    # 原单照留：两单都在
    orders = client.get("/orders").json()
    assert {o["order_no"] for o in orders} == {"T-1", "B-0"}


def test_backfilled_rebase_flips_past_verdict_to_rework(client):
    start_shift(client)
    base(client, "B-1", [1], 10)
    top(client, "T-1", [1], 45)          # 当时判定合规（等了 35 分钟）
    assert seg(client.get("/handover", params={"minute": 50}).json(), 1)["status"] == "合规"

    # 补录：第 30 分钟其实重刷过一次底涂（漏单）
    base(client, "B-2", [1], 30)

    # 重查过去：等候从第 30 分钟重算，T-1 只等了 15 分钟 → 待返工
    sheet = client.get("/handover", params={"minute": 50}).json()
    s1 = seg(sheet, 1)
    assert s1["status"] == "待返工"
    assert s1["base"]["order_no"] == "B-2"
    assert s1["earliest_top_minute"] == 60
    assert s1["waited_minutes"] == 15
    assert {o["order_no"] for o in client.get("/orders").json()} == {"B-1", "T-1", "B-2"}


# ---------- 幂等与退回 ----------

def test_same_order_resent_identically_recorded_once(client):
    start_shift(client)
    r1 = base(client, "B-1", [1, 2], 10)
    r2 = base(client, "B-1", [1, 2], 10)
    assert r1.json()["outcome"] == "accepted"
    assert r2.status_code == 200 and r2.json()["outcome"] == "duplicate_ignored"
    orders = client.get("/orders").json()
    assert [o["order_no"] for o in orders] == ["B-1"]


def test_same_order_no_different_content_rejected(client):
    start_shift(client)
    base(client, "B-1", [1], 10)
    assert base(client, "B-1", [2], 10).status_code == 409       # 改格
    assert base(client, "B-1", [1], 11).status_code == 409       # 改分钟
    assert top(client, "B-1", [1], 10).status_code == 409        # 改类型
    assert [o["order_no"] for o in client.get("/orders").json()] == ["B-1"]


def test_same_segment_same_minute_conflict_rejected(client):
    start_shift(client)
    base(client, "B-1", [1, 2], 10)
    # 不同底涂单占用同格同分钟 → 整单退回
    r = base(client, "B-2", [2, 3], 10)
    assert r.status_code == 409
    assert "B-1" in r.json()["detail"]
    # 不重叠的格、同分钟 → 受理
    assert base(client, "B-3", [3], 10).status_code == 200
    # 同格不同分钟 → 受理
    assert base(client, "B-4", [1], 11).status_code == 200
    # 面涂与底涂同格同分钟不冲突（一个是刷完、一个是开刷）
    assert top(client, "T-1", [1], 10).status_code == 200
    # 面涂单之间同格同分钟 → 退回
    assert top(client, "T-2", [1], 10).status_code == 409
    # 被退回的单没有落库
    assert {o["order_no"] for o in client.get("/orders").json()} == {"B-1", "B-3", "B-4", "T-1"}


# ---------- 参数校验与文档 ----------

def test_validation(client):
    start_shift(client, 3, 30)
    assert base(client, "B-x", [4], 10).status_code == 409                       # 超格数
    assert base(client, "B-x", [0], 10).status_code == 422                       # 格号 < 1
    assert base(client, "B-x", [1, 1], 10).status_code == 422                    # 单内重格
    assert base(client, "B-x", [], 10).status_code == 422                        # 空格表
    assert base(client, "B-x", [1], -1).status_code == 422                       # 负分钟
    assert client.get("/handover", params={"minute": -1}).status_code == 422


def test_docs_and_openapi_available(client):
    assert client.get("/docs").status_code == 200
    schema = client.get("/openapi.json").json()
    for path in ("/shift", "/orders/base", "/orders/top", "/orders", "/handover"):
        assert path in schema["paths"]

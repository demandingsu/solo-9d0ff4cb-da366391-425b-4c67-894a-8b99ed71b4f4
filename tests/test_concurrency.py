"""并发受理与入库失败专项测试。

覆盖修复目标：
- 多连接（模拟多进程共用同一 SQLite 库）并发报同格同分钟同类单：只受理一张，其余 409；
- 并发原样重发同一单号：一次 accepted，其余 duplicate_ignored，且都带回首次受理的单；
- 同号内容有变：409；互不冲突的单：全部照常受理；
- 事务提交失败：返回错误、不落库，交接单不采用，恢复后可原样重交成功。
"""
import json
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from app import service
from app.db import connect, init_db
from app.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    monkeypatch.delenv("FAIL_COMMIT_ORDER_NO", raising=False)
    init_db()
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def live_server(tmp_path, monkeypatch):
    """线程内真实 uvicorn 服务：httpx 多线程并发打接口，贴近容器内运行方式。"""
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "live.db"))
    monkeypatch.delenv("FAIL_COMMIT_ORDER_NO", raising=False)
    init_db()
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.02)
    if not server.started:
        raise RuntimeError("uvicorn 测试服务启动超时")
    host, port = server.servers[0].sockets[0].getsockname()
    base_url = f"http://{host}:{port}"
    try:
        yield base_url
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def start_shift(client, segment_count=6, wait_minutes=30):
    r = client.post(
        "/shift",
        json={"segment_count": segment_count, "wait_minutes": wait_minutes},
    )
    assert r.status_code == 200
    return r


def base_payload(order_no, segments, minute):
    return {"order_no": order_no, "segments": segments, "finished_minute": minute}


def run_threads(target, n):
    threads = [threading.Thread(target=target, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def _open_service_conn():
    """每个线程独立连接，等价于不同进程共用同一个 SQLite 文件。"""
    return connect()


# ---------- 多连接并发：同格同分钟同类单只受理一张 ----------

def test_concurrent_overlapping_base_orders_only_one_accepted(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "cc.db"))
    init_db()
    setup = connect()
    service.set_shift(setup, 6, 30)
    setup.close()

    results: list[tuple[int, object]] = []
    barrier = threading.Barrier(8)

    def worker(i):
        conn = _open_service_conn()
        barrier.wait()  # 尽量把 8 个事务挤到同一时刻
        try:
            # 8 张底涂单都覆盖格 2，分钟同为 10；各自还带不同的格
            segs = sorted({2, (i % 5) + 2})
            order, created = service.place_order(conn, "base", f"B-{i}", segs, 10)
            results.append((i, ("ok", created, order["order_no"])))
        except service.OrderRejected as exc:
            results.append((i, ("409", exc.detail)))
        finally:
            conn.close()

    run_threads(worker, 8)

    accepted = [r for r in results if r[1][0] == "ok"]
    rejected = [r for r in results if r[1][0] == "409"]
    assert len(accepted) == 1
    assert accepted[0][1][1] is True
    assert len(rejected) == 7
    # 退回原因里必须点出受理方单号与冲突格
    winner = accepted[0][1][2]
    for _, (_, detail) in rejected:
        assert winner in detail and "2" in detail

    checker = connect()
    rows = checker.execute("SELECT order_no FROM work_orders").fetchall()
    assert [r["order_no"] for r in rows] == [winner]
    slots = checker.execute(
        "SELECT segment, order_no FROM order_slots WHERE kind='base' AND minute=10 ORDER BY segment"
    ).fetchall()
    assert all(r["order_no"] == winner for r in slots)
    assert 2 in [r["segment"] for r in slots]
    checker.close()


def test_concurrent_overlapping_top_orders_only_one_accepted(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    init_db()
    setup = connect()
    service.set_shift(setup, 4, 30)
    setup.close()

    results = []
    barrier = threading.Barrier(5)

    def worker(i):
        conn = _open_service_conn()
        barrier.wait()
        try:
            service.place_order(conn, "top", f"T-{i}", [1, 2], 40)
            results.append(("ok", i))
        except service.OrderRejected:
            results.append(("409", i))
        finally:
            conn.close()

    run_threads(worker, 5)
    assert sorted(r[0] for r in results).count("ok") == 1
    assert sorted(r[0] for r in results).count("409") == 4

    checker = connect()
    assert checker.execute("SELECT COUNT(*) FROM work_orders").fetchone()[0] == 1
    checker.close()


def test_concurrent_non_conflicting_orders_all_accepted(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    init_db()
    setup = connect()
    service.set_shift(setup, 8, 30)
    setup.close()

    results = []
    barrier = threading.Barrier(6)

    def worker(i):
        conn = _open_service_conn()
        barrier.wait()
        try:
            # 同分钟但格互不相交
            service.place_order(conn, "base", f"B-{i}", [i + 1], 10)
            results.append(("ok", i))
        except service.OrderRejected as exc:
            results.append(("409", exc.detail))
        finally:
            conn.close()

    run_threads(worker, 6)
    assert len(results) == 6 and all(r[0] == "ok" for r in results)

    checker = connect()
    assert checker.execute("SELECT COUNT(*) FROM work_orders").fetchone()[0] == 6
    assert checker.execute("SELECT COUNT(*) FROM order_slots").fetchone()[0] == 6
    checker.close()


def test_concurrent_same_no_identical_resend_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    init_db()
    setup = connect()
    service.set_shift(setup, 4, 30)
    setup.close()

    outcomes = []
    returned_orders = []
    lock = threading.Lock()
    barrier = threading.Barrier(6)

    def worker(_):
        conn = _open_service_conn()
        barrier.wait()
        try:
            order, created = service.place_order(conn, "base", "DUP-1", [1, 2], 10)
            with lock:
                outcomes.append(created)
                returned_orders.append(order)
        finally:
            conn.close()

    run_threads(worker, 6)

    assert sorted(outcomes).count(True) == 1
    assert sorted(outcomes).count(False) == 5
    # 每次都带回首次受理的同一张单
    assert all(o["order_no"] == "DUP-1" and o["segments"] == [1, 2] and o["minute"] == 10
               for o in returned_orders)
    assert len({json.dumps(o, sort_keys=True) for o in returned_orders}) == 1

    checker = connect()
    assert checker.execute("SELECT COUNT(*) FROM work_orders").fetchone()[0] == 1
    assert checker.execute("SELECT COUNT(*) FROM order_slots").fetchone()[0] == 2
    checker.close()


def test_concurrent_same_no_changed_content_all_but_first_409(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    init_db()
    setup = connect()
    service.set_shift(setup, 4, 30)
    setup.close()

    # 先让 DUP-2 以 [1] 第 10 分钟受理
    first = connect()
    order, created = service.place_order(first, "base", "DUP-2", [1], 10)
    assert created is True
    first.close()

    statuses = []
    barrier = threading.Barrier(4)

    def worker(i):
        conn = _open_service_conn()
        barrier.wait()
        try:
            # 同号改内容：改分钟/改格
            minute = 11 if i % 2 else 10
            segs = [2] if i % 2 else [1, 2]
            service.place_order(conn, "base", "DUP-2", segs, minute)
            statuses.append("ok")
        except service.OrderRejected:
            statuses.append("409")
        finally:
            conn.close()

    run_threads(worker, 4)
    assert statuses == ["409"] * 4

    checker = connect()
    row = checker.execute("SELECT * FROM work_orders WHERE order_no='DUP-2'").fetchone()
    assert json.loads(row["segments"]) == [1] and row["minute"] == 10
    checker.close()


# ---------- HTTP 层并发（真实 uvicorn + httpx 多线程压测接口） ----------

def test_http_concurrent_overlap_only_one_200(live_server):
    with httpx.Client(base_url=live_server, timeout=30) as http:
        r = http.post("/shift", json={"segment_count": 6, "wait_minutes": 30})
        assert r.status_code == 200

        responses = []
        barrier = threading.Barrier(8)

        def call(i):
            barrier.wait()
            responses.append(
                httpx.post(
                    f"{live_server}/orders/base", json=base_payload(f"HB-{i}", [2, 3], 10),
                    timeout=30,
                )
            )

        run_threads(call, 8)

    codes = sorted(r.status_code for r in responses)
    assert codes.count(200) == 1
    assert codes.count(409) == 7

    with httpx.Client(base_url=live_server) as http:
        orders = http.get("/orders").json()
    assert len(orders) == 1
    winner = orders[0]["order_no"]
    for r in responses:
        if r.status_code == 409:
            assert winner in r.json()["detail"]


def test_http_concurrent_identical_resend(live_server):
    with httpx.Client(base_url=live_server, timeout=30) as http:
        http.post("/shift", json={"segment_count": 6, "wait_minutes": 30})

        responses = []
        barrier = threading.Barrier(6)

        def call(_):
            barrier.wait()
            responses.append(
                httpx.post(
                    f"{live_server}/orders/base",
                    json=base_payload("HD-1", [1, 2], 10),
                    timeout=30,
                )
            )

        run_threads(call, 6)

    outcomes = sorted(r.json()["outcome"] for r in responses)
    assert outcomes.count("accepted") == 1
    assert outcomes.count("duplicate_ignored") == 5
    assert all(r.json()["order"]["order_no"] == "HD-1" for r in responses)
    with httpx.Client(base_url=live_server) as http:
        assert len(http.get("/orders").json()) == 1


# ---------- 提交失败：回报错误、不落库，恢复后原样重交 ----------

def test_commit_failure_returns_error_and_nothing_persists(client, monkeypatch):
    start_shift(client)
    # 先正常受理一张不相关的单
    ok = client.post("/orders/base", json=base_payload("B-OK", [1], 5))
    assert ok.status_code == 200

    monkeypatch.setenv("FAIL_COMMIT_ORDER_NO", "B-FAIL")
    r = client.post("/orders/base", json=base_payload("B-FAIL", [2, 3], 10))
    assert r.status_code == 500
    assert "入库失败" in r.json()["detail"]

    # 失败单没有落库（work_orders 与 order_slots 都没有）
    orders = client.get("/orders").json()
    assert [o["order_no"] for o in orders] == ["B-OK"]

    sheet = client.get("/handover", params={"minute": 99}).json()
    assert sheet["segments"][1]["status"] == "待刷底涂"   # 格 2
    assert sheet["segments"][2]["status"] == "待刷底涂"   # 格 3

    # 恢复（解除故障）后原样重交 → 正常受理，不被当成重复或冲突
    monkeypatch.delenv("FAIL_COMMIT_ORDER_NO")
    retry = client.post("/orders/base", json=base_payload("B-FAIL", [2, 3], 10))
    assert retry.status_code == 200
    assert retry.json()["outcome"] == "accepted"
    assert {o["order_no"] for o in client.get("/orders").json()} == {"B-OK", "B-FAIL"}

    sheet = client.get("/handover", params={"minute": 99}).json()
    assert sheet["segments"][1]["status"] == "待刷面涂"


def test_commit_failure_then_identical_resend_during_outage(client, monkeypatch):
    start_shift(client)
    monkeypatch.setenv("FAIL_COMMIT_ORDER_NO", "*")
    for _ in range(3):
        r = client.post("/orders/base", json=base_payload("B-X", [1], 10))
        assert r.status_code == 500
    assert client.get("/orders").json() == []

    monkeypatch.delenv("FAIL_COMMIT_ORDER_NO")
    r1 = client.post("/orders/base", json=base_payload("B-X", [1], 10))
    assert r1.json()["outcome"] == "accepted"
    # 恢复后再原样重发 → 幂等忽略
    r2 = client.post("/orders/base", json=base_payload("B-X", [1], 10))
    assert r2.status_code == 200 and r2.json()["outcome"] == "duplicate_ignored"
    assert len(client.get("/orders").json()) == 1


def test_commit_failure_does_not_block_later_conflicting_decision(client, monkeypatch):
    """失败回滚后，格位被释放：另一张同格同分钟的单可以正常受理。"""
    start_shift(client)
    monkeypatch.setenv("FAIL_COMMIT_ORDER_NO", "B-FAIL")
    r = client.post("/orders/base", json=base_payload("B-FAIL", [1], 10))
    assert r.status_code == 500
    monkeypatch.delenv("FAIL_COMMIT_ORDER_NO")

    other = client.post("/orders/base", json=base_payload("B-WIN", [1], 10))
    assert other.status_code == 200 and other.json()["outcome"] == "accepted"

    # 原失败单恢复重交时，格已被 B-WIN 占用 → 409，而不会静默覆盖
    again = client.post("/orders/base", json=base_payload("B-FAIL", [1], 10))
    assert again.status_code == 409
    assert "B-WIN" in again.json()["detail"]


# ---------- 唯一约束兜底：绕过查重直接撞库也转 409 ----------

def test_integrity_error_backstop_maps_to_409(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    init_db()
    conn = connect()
    service.set_shift(conn, 3, 30)
    # 直接在格位表塞一条占位，模拟查重逻辑被绕过/历史脏数据
    conn.execute(
        "INSERT INTO order_slots (kind, minute, segment, order_no) VALUES ('base', 10, 1, 'GHOST')"
    )
    with pytest.raises(service.OrderRejected) as exc:
        service.place_order(conn, "base", "B-NEW", [1, 2], 10)
    assert exc.value.status_code == 409
    assert "GHOST" in exc.value.detail
    # 整单回滚：work_orders 里没有 B-NEW
    assert conn.execute(
        "SELECT COUNT(*) FROM work_orders WHERE order_no='B-NEW'"
    ).fetchone()[0] == 0
    conn.close()


# ---------- 旧库升级：历史单补登格位表 ----------

def test_init_db_backfills_order_slots_for_legacy_database(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "legacy.db"))
    legacy = connect()
    legacy.executescript(
        """
        CREATE TABLE shift (id INTEGER PRIMARY KEY CHECK (id = 1),
            segment_count INTEGER NOT NULL, wait_minutes INTEGER NOT NULL, created_at TEXT NOT NULL);
        INSERT INTO shift VALUES (1, 4, 30, 't');
        CREATE TABLE work_orders (order_no TEXT PRIMARY KEY, kind TEXT NOT NULL,
            segments TEXT NOT NULL, minute INTEGER NOT NULL, recorded_at TEXT NOT NULL);
        INSERT INTO work_orders VALUES ('B-1', 'base', '[1,2]', 10, 't');
        """
    )
    legacy.close()

    init_db()  # 新版建表 + 补登
    check = connect()
    slots = check.execute(
        "SELECT kind, minute, segment, order_no FROM order_slots ORDER BY segment"
    ).fetchall()
    assert [(r["kind"], r["minute"], r["segment"], r["order_no"]) for r in slots] == [
        ("base", 10, 1, "B-1"),
        ("base", 10, 2, "B-1"),
    ]
    # 补登后唯一约束生效：同格同分钟新单被拒
    with pytest.raises(service.OrderRejected):
        service.place_order(check, "base", "B-2", [2], 10)
    check.close()

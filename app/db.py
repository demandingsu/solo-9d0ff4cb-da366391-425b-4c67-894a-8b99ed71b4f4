"""SQLite 存取层：连接、建表与写事务。

并发口径（多个 uvicorn 进程/线程共用同一个 SQLite 文件时同样成立）：
- 连接统一开启 WAL 并设置 busy_timeout，写冲突时等待而不是立即报锁错；
- 所有写操作走 ``immediate_transaction``：一上来就拿 RESERVED 锁，
  同一时刻全库只有一个写事务，「查重 → 插入 → 提交」在一个事务内完成，
  两个班组同格同分钟的单被串行化，先提交的受理、后到的整单 409；
- ``order_slots`` 对 (kind, minute, segment) 加唯一约束做最后兜底，
  即便查重逻辑被绕过，数据库也不会放进两张同格同分钟同类型的单；
- 事务提交失败时连接回滚，调用方一定拿到异常而不是成功响应，
  未落库的单恢复后可原样重交。
"""
import os
import sqlite3

DEFAULT_DB_PATH = os.path.join("data", "handover.db")
DEFAULT_BUSY_TIMEOUT_MS = 10_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS shift (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    segment_count INTEGER NOT NULL,
    wait_minutes INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS work_orders (
    order_no    TEXT PRIMARY KEY,
    kind        TEXT NOT NULL CHECK (kind IN ('base', 'top')),
    segments    TEXT NOT NULL,   -- JSON 数组，格号升序去重
    minute      INTEGER NOT NULL, -- 底涂：刷完分钟；面涂：开刷分钟（均从开工起算）
    recorded_at TEXT NOT NULL     -- 补录单也按 minute（实际施工时间）参与重算，本字段仅留痕
);

CREATE INDEX IF NOT EXISTS idx_work_orders_kind_minute ON work_orders (kind, minute);

-- 同类型施工单在同一施工分钟占用同一格的唯一约束（跨进程并发的最终防线）
CREATE TABLE IF NOT EXISTS order_slots (
    kind    TEXT NOT NULL CHECK (kind IN ('base', 'top')),
    minute  INTEGER NOT NULL,
    segment INTEGER NOT NULL,
    order_no TEXT NOT NULL,
    PRIMARY KEY (kind, minute, segment)
) WITHOUT ROWID;
"""


def db_path() -> str:
    return os.environ.get("DATABASE_PATH", DEFAULT_DB_PATH)


def busy_timeout_ms() -> int:
    try:
        return int(os.environ.get("SQLITE_BUSY_TIMEOUT_MS", DEFAULT_BUSY_TIMEOUT_MS))
    except ValueError:
        return DEFAULT_BUSY_TIMEOUT_MS


def connect() -> sqlite3.Connection:
    path = db_path()
    if path != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    # autocommit 模式（isolation_level=None）：事务边界完全由业务代码用
    # BEGIN IMMEDIATE / COMMIT 显式控制，杜绝驱动隐式事务造成的漏提交。
    # check_same_thread=False：每个请求仍取自己的连接，但 uvicorn 工作线程
    # 与启动线程不同，不能用默认的跨线程禁令；写安全由 BEGIN IMMEDIATE 保证。
    conn = sqlite3.connect(
        path,
        timeout=busy_timeout_ms() / 1000,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = {}".format(busy_timeout_ms()))
    if path != ":memory:":
        # WAL 允许读写并发；多个进程共用同一库文件时锁行为更平稳。
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db() -> None:
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        # 兼容旧库：把历史施工单补登到格位表，主键冲突自动忽略。
        conn.execute(
            "INSERT OR IGNORE INTO order_slots (kind, minute, segment, order_no)"
            " SELECT w.kind, w.minute, j.value, w.order_no"
            " FROM work_orders w, json_each(w.segments) j"
        )
    finally:
        conn.close()

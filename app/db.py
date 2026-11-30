"""SQLite 存取层：连接与建表。"""
import os
import sqlite3

DEFAULT_DB_PATH = os.path.join("data", "handover.db")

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
"""


def db_path() -> str:
    return os.environ.get("DATABASE_PATH", DEFAULT_DB_PATH)


def connect() -> sqlite3.Connection:
    path = db_path()
    if path != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)

"""业务规则：开工设定、施工单受理（幂等/退回）、交接单逐格判定。

判定口径（与交班约定一致）：
- 每格只认「最近一次底涂」和「该次底涂之后最后一次面涂」；
- 重刷底涂后，等候时间从新的底涂刷完分钟重新起算，之前的面涂记录不再作为依据；
- 没刷底涂就刷面涂、或底涂刷完未等够分钟数就刷面涂，列为「待返工」；
- 交接单按查询分钟 T 只统计 minute <= T 的单；补录漏单按其实际施工分钟生效，
  重查过去的分钟会按全部已录单重新计算，原单不删不改。

并发与一致性：
- 写操作全部包在 BEGIN IMMEDIATE 事务里，多进程共用同一 SQLite 库时
  写事务被数据库串行化，同格同分钟同类单只会受理一张，另一张整单 409；
- order_slots 唯一约束 + 单号主键是最终防线，IntegrityError 统一转 409；
- 只有 COMMIT 成功后才返回受理结果；提交失败一律回滚并抛错，
  交接单只采用成功入库的施工单，未入库的单恢复后可原样重交。
"""
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone


class DomainError(Exception):
    """业务规则错误，由 main 层转成 HTTP 响应。"""

    status_code = 400

    def __init__(self, detail):
        super().__init__(str(detail))
        self.detail = detail


class ShiftNotSet(DomainError):
    status_code = 409


class ShiftMismatch(DomainError):
    status_code = 409


class OrderRejected(DomainError):
    status_code = 409


@contextmanager
def immediate_transaction(conn: sqlite3.Connection):
    """BEGIN IMMEDIATE 写事务：进入即拿 RESERVED 锁，提交/回滚均显式执行。

    连接为 autocommit 模式，事务边界完全由这里控制；任何异常都先回滚再抛出，
    保证调用方要么看到提交成功、要么拿到错误，不会出现「回报成功但没入库」。
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _maybe_fail_commit(order_no: str | None = None) -> None:
    """提交失败注入点（仅用于实测/演练，默认关闭）。

    设置 FAIL_COMMIT_ORDER_NO 后，匹配单号（或 * 表示全部）的提交会抛错，
    模拟数据库磁盘满/IO 故障等「入库失败」场景。
    """
    target = os.environ.get("FAIL_COMMIT_ORDER_NO")
    if not target:
        return
    if target == "*" or target == order_no:
        raise sqlite3.OperationalError(
            "模拟事务提交失败（FAIL_COMMIT_ORDER_NO={}）".format(target)
        )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------- 开工设定 ----------

def get_shift(conn: sqlite3.Connection) -> dict | None:
    row = conn.execute(
        "SELECT segment_count, wait_minutes, created_at FROM shift WHERE id = 1"
    ).fetchone()
    return dict(row) if row else None


def set_shift(conn: sqlite3.Connection, segment_count: int, wait_minutes: int) -> tuple[dict, bool]:
    """开工设定。已设定时：内容一致按幂等处理，不一致拒绝更改。"""
    with immediate_transaction(conn):
        existing = get_shift(conn)
        if existing:
            if (
                existing["segment_count"] == segment_count
                and existing["wait_minutes"] == wait_minutes
            ):
                return existing, False
            raise ShiftMismatch(
                "已开工设定：格数 {seg}、底涂等候 {wait} 分钟，与本次提交不一致，开工设定不可更改".format(
                    seg=existing["segment_count"], wait=existing["wait_minutes"]
                )
            )
        conn.execute(
            "INSERT INTO shift (id, segment_count, wait_minutes, created_at)"
            " VALUES (1, ?, ?, ?)",
            (segment_count, wait_minutes, _now()),
        )
        _maybe_fail_commit()
        shift = get_shift(conn)
    return shift, True


# ---------- 施工单 ----------

def _row_to_order(row: sqlite3.Row) -> dict:
    return {
        "order_no": row["order_no"],
        "kind": row["kind"],
        "segments": json.loads(row["segments"]),
        "minute": row["minute"],
        "recorded_at": row["recorded_at"],
    }


def list_orders(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM work_orders ORDER BY minute, order_no"
    ).fetchall()
    return [_row_to_order(r) for r in rows]


def _integrity_error_to_rejection(
    conn: sqlite3.Connection,
    kind: str,
    order_no: str,
    segments: list[int],
    minute: int,
) -> OrderRejected:
    """唯一约束兜底命中后，回查原因，转成带依据单号的 409。"""
    existing_no = conn.execute(
        "SELECT order_no FROM work_orders WHERE order_no = ?", (order_no,)
    ).fetchone()
    if existing_no:
        # 并发同号重发且内容不同（原样重发走幂等分支，不会走到这里）
        return OrderRejected(
            "单号 {no} 已存在且内容不一致，整单退回".format(no=order_no)
        )
    placeholders = ",".join("?" for _ in segments)
    holder = conn.execute(
        "SELECT order_no, segment FROM order_slots"
        " WHERE kind = ? AND minute = ? AND segment IN ({})".format(placeholders),
        (kind, minute, *segments),
    ).fetchall()
    conflicts = [
        {"order_no": r["order_no"], "overlap_segments": r["segment"]} for r in holder
    ]
    return OrderRejected(
        "与已受理施工单占用同格同分钟（第 {m} 分钟），整单退回：{c}".format(
            m=minute, c=conflicts
        )
    )


def place_order(
    conn: sqlite3.Connection, kind: str, order_no: str, segments: list[int], minute: int
) -> tuple[dict, bool]:
    """受理一张施工单，返回 (单, 是否新写入)。

    - 同号同内容重发：幂等，只记一次，返回 (已存在的单, False)；
    - 同号改内容：整单退回（409）；
    - 不同单（同类型）占用同格同分钟：整单退回（409）；
    - 全程在 BEGIN IMMEDIATE 事务内完成，多进程并发也只会有一张胜出；
    - 提交失败抛 sqlite3.Error（main 层转 500），事务回滚、不留半单。
    """
    segments = sorted(set(segments))

    with immediate_transaction(conn):
        shift = get_shift(conn)
        if not shift:
            raise ShiftNotSet("尚未开工：请先 POST /shift 设定格数与底涂等候分钟数")

        out_of_range = [s for s in segments if s > shift["segment_count"]]
        if out_of_range:
            raise OrderRejected(
                "格号超出范围（本班共 {n} 格）：{bad}".format(
                    n=shift["segment_count"], bad=out_of_range
                )
            )

        row = conn.execute(
            "SELECT * FROM work_orders WHERE order_no = ?", (order_no,)
        ).fetchone()
        if row:
            existing = _row_to_order(row)
            if (
                existing["kind"] == kind
                and existing["minute"] == minute
                and existing["segments"] == segments
            ):
                # 同号同内容：幂等忽略，不重复写库（事务内无写入，提交为空操作）
                return existing, False
            raise OrderRejected(
                "单号 {no} 已存在且内容不一致，整单退回。已存内容：{old}".format(
                    no=order_no, old=existing
                )
            )

        # 不同单占用同格同分钟（按底涂/面涂分别判定）→ 整单退回。
        # 写事务已持有 RESERVED 锁，此处读到的都是此前已提交的数据，
        # 与后续插入之间不存在并发窗口。
        placeholders = ",".join("?" for _ in segments)
        holders = conn.execute(
            "SELECT order_no, segment FROM order_slots"
            " WHERE kind = ? AND minute = ? AND segment IN ({})".format(placeholders),
            (kind, minute, *segments),
        ).fetchall()
        overlap_map: dict[str, list[int]] = {}
        for r in holders:
            overlap_map.setdefault(r["order_no"], []).append(r["segment"])
        if overlap_map:
            conflicts = [
                {"order_no": no, "overlap_segments": sorted(segs)}
                for no, segs in sorted(overlap_map.items())
            ]
            raise OrderRejected(
                "与已受理施工单占用同格同分钟（第 {m} 分钟），整单退回：{c}".format(
                    m=minute, c=conflicts
                )
            )

        record = {
            "order_no": order_no,
            "kind": kind,
            "segments": segments,
            "minute": minute,
            "recorded_at": _now(),
        }
        try:
            conn.execute(
                "INSERT INTO work_orders (order_no, kind, segments, minute, recorded_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (order_no, kind, json.dumps(segments), minute, record["recorded_at"]),
            )
            conn.executemany(
                "INSERT INTO order_slots (kind, minute, segment, order_no)"
                " VALUES (?, ?, ?, ?)",
                [(kind, minute, s, order_no) for s in segments],
            )
        except sqlite3.IntegrityError:
            # 唯一约束兜底：理论上前置查重已覆盖，这里保证任何竞态下
            # 数据库都不会放进冲突单，且对外仍是明确的 409 而非 500。
            raise _integrity_error_to_rejection(
                conn, kind, order_no, segments, minute
            )

        _maybe_fail_commit(order_no)
    return record, True


# ---------- 交接单 ----------

def handover(conn: sqlite3.Connection, as_of_minute: int) -> dict:
    shift = get_shift(conn)
    if not shift:
        raise ShiftNotSet("尚未开工：请先 POST /shift 设定格数与底涂等候分钟数")

    wait = shift["wait_minutes"]
    count = shift["segment_count"]
    # 只读：未提交（含提交失败已回滚）的单在这里天然不可见，
    # 交接单只采用成功入库的施工单。
    rows = conn.execute(
        "SELECT * FROM work_orders WHERE minute <= ? ORDER BY minute, recorded_at, order_no",
        (as_of_minute,),
    ).fetchall()

    bases: dict[int, list[dict]] = {s: [] for s in range(1, count + 1)}
    tops: dict[int, list[dict]] = {s: [] for s in range(1, count + 1)}
    for r in rows:
        order = _row_to_order(r)
        bucket = bases if order["kind"] == "base" else tops
        for s in order["segments"]:
            bucket[s].append(order)

    segments_out = [
        _segment_state(s, bases[s], tops[s], wait) for s in range(1, count + 1)
    ]
    summary: dict[str, int] = {}
    for st in segments_out:
        summary[st["status"]] = summary.get(st["status"], 0) + 1

    return {
        "as_of_minute": as_of_minute,
        "segment_count": count,
        "wait_minutes": wait,
        "summary": summary,
        "segments": segments_out,
    }


def _segment_state(segment: int, base_list: list[dict], top_list: list[dict], wait: int) -> dict:
    base = base_list[-1] if base_list else None  # 最近一次底涂

    if base is None:
        top = top_list[-1] if top_list else None
        if top is None:
            return {
                "segment": segment,
                "status": "待刷底涂",
                "pending_base": True,
                "base": None,
                "earliest_top_minute": None,
                "top": None,
                "waited_minutes": None,
                "required_wait_minutes": wait,
                "detail": "无底涂记录，需先安排底涂",
            }
        return {
            "segment": segment,
            "status": "待返工",
            "pending_base": True,
            "base": None,
            "earliest_top_minute": None,
            "top": {"order_no": top["order_no"], "minute": top["minute"]},
            "waited_minutes": None,
            "required_wait_minutes": wait,
            "detail": "未刷底涂即刷面涂（面涂单 {no}，第 {m} 分钟开刷），列为待返工".format(
                no=top["order_no"], m=top["minute"]
            ),
        }

    earliest = base["minute"] + wait
    base_ref = {"order_no": base["order_no"], "minute": base["minute"]}

    # 只认最近一次底涂之后（含同一分钟）的最后一次面涂
    tops_after = [t for t in top_list if t["minute"] >= base["minute"]]
    top = tops_after[-1] if tops_after else None

    if top is None:
        return {
            "segment": segment,
            "status": "待刷面涂",
            "pending_base": False,
            "base": base_ref,
            "earliest_top_minute": earliest,
            "top": None,
            "waited_minutes": None,
            "required_wait_minutes": wait,
            "detail": "底涂单 {no} 第 {m} 分钟刷完，需等 {w} 分钟，最早第 {e} 分钟可刷面涂".format(
                no=base["order_no"], m=base["minute"], w=wait, e=earliest
            ),
        }

    waited = top["minute"] - base["minute"]
    top_ref = {"order_no": top["order_no"], "minute": top["minute"]}
    if waited >= wait:
        return {
            "segment": segment,
            "status": "合规",
            "pending_base": False,
            "base": base_ref,
            "earliest_top_minute": earliest,
            "top": top_ref,
            "waited_minutes": waited,
            "required_wait_minutes": wait,
            "detail": "面涂单 {no} 第 {m} 分钟开刷，距底涂单 {bno} 刷完已等 {wt} 分钟"
            "（要求 {w} 分钟），面涂时间合规".format(
                no=top["order_no"], m=top["minute"], bno=base["order_no"], wt=waited, w=wait
            ),
        }
    return {
        "segment": segment,
        "status": "待返工",
        "pending_base": False,
        "base": base_ref,
        "earliest_top_minute": earliest,
        "top": top_ref,
        "waited_minutes": waited,
        "required_wait_minutes": wait,
        "detail": "面涂单 {no} 第 {m} 分钟开刷，距底涂单 {bno} 刷完仅 {wt} 分钟"
        "（要求 {w} 分钟），未等够即刷面涂，列为待返工".format(
            no=top["order_no"], m=top["minute"], bno=base["order_no"], wt=waited, w=wait
        ),
    }

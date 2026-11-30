"""布景墙分格涂装交接 API。

开工设定格数与底涂等候分钟数后，受理底涂单（填刷完分钟）与面涂单（填开刷分钟），
并可按任意分钟查询交接单：逐格给出是否待刷底涂、最早可刷面涂分钟、
面涂合规或待返工，并附依据单号。
"""
import sqlite3
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse

from . import models, service
from .db import connect, init_db


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="布景墙分格涂装交接 API",
    version="1.1.0",
    description=(
        "布景墙分格涂装的班组交接工具。\n\n"
        "流程：POST /shift 开工设定 → POST /orders/base、/orders/top 填报施工单 → "
        "GET /handover?minute=N 按分钟查交接单。\n\n"
        "规则：每格只认最近一次底涂及其后最后一次面涂；重刷底涂重新等候；"
        "未刷底涂或未等够即刷面涂列为待返工；同号同内容重发只记一次，"
        "同号改内容或不同单占用同格同分钟整单退回。\n\n"
        "并发：多进程共用同一 SQLite 库时，写事务经 BEGIN IMMEDIATE 串行化，"
        "同格同分钟同类单仅一张受理（另一张 409）；只有事务提交成功才返回受理，"
        "入库失败返回错误且不留半单，恢复后可原样重交未入库的单。"
    ),
    lifespan=lifespan,
)


@app.exception_handler(service.DomainError)
async def domain_error_handler(_: Request, exc: service.DomainError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.exception_handler(sqlite3.Error)
async def sqlite_error_handler(_: Request, exc: sqlite3.Error) -> JSONResponse:
    # 事务提交/入库失败：绝不能回报受理成功。
    return JSONResponse(
        status_code=500,
        content={"detail": "施工单入库失败，本次未受理，请恢复后原样重交：{!r}".format(exc)},
    )


def get_conn():
    # 连接为 autocommit 模式，事务由 service 层显式 BEGIN IMMEDIATE/COMMIT 管理，
    # 这里只负责连接生命周期，不在请求收尾时隐式 commit。
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse(url="/docs")


@app.post(
    "/shift",
    response_model=models.ShiftResult,
    summary="开工设定：格数 + 底涂等候分钟数",
    tags=["开工"],
)
def start_shift(payload: models.ShiftIn, conn=Depends(get_conn)):
    shift, created = service.set_shift(conn, payload.segment_count, payload.wait_minutes)
    return models.ShiftResult(
        outcome="created" if created else "duplicate_ignored",
        shift=shift,
        message="开工设定完成" if created else "开工设定与已有一致，幂等忽略",
    )


@app.get("/shift", response_model=models.ShiftOut, summary="查看当前开工设定", tags=["开工"])
def read_shift(conn=Depends(get_conn)):
    shift = service.get_shift(conn)
    if not shift:
        raise service.ShiftNotSet("尚未开工：请先 POST /shift 设定格数与底涂等候分钟数")
    return shift


@app.post(
    "/orders/base",
    response_model=models.OrderResult,
    summary="填报底涂单（填刷完分钟）",
    tags=["施工单"],
)
def submit_base_order(payload: models.BaseOrderIn, conn=Depends(get_conn)):
    order, created = service.place_order(
        conn, "base", payload.order_no, payload.segments, payload.finished_minute
    )
    return models.OrderResult(
        outcome="accepted" if created else "duplicate_ignored",
        order=order,
        message="底涂单已受理" if created else "同号同内容重复提交，只记一次，已忽略",
    )


@app.post(
    "/orders/top",
    response_model=models.OrderResult,
    summary="填报面涂单（填开刷分钟）",
    tags=["施工单"],
)
def submit_top_order(payload: models.TopOrderIn, conn=Depends(get_conn)):
    order, created = service.place_order(
        conn, "top", payload.order_no, payload.segments, payload.started_minute
    )
    return models.OrderResult(
        outcome="accepted" if created else "duplicate_ignored",
        order=order,
        message="面涂单已受理" if created else "同号同内容重复提交，只记一次，已忽略",
    )


@app.get(
    "/orders",
    response_model=list[models.OrderOut],
    summary="列出全部已受理施工单（含补录，原单照留）",
    tags=["施工单"],
)
def list_orders(conn=Depends(get_conn)):
    return service.list_orders(conn)


@app.get(
    "/handover",
    response_model=models.HandoverSheet,
    summary="按分钟查交接单（逐格判定）",
    tags=["交接"],
)
def handover_sheet(
    minute: int = Query(ge=0, description="从开工起算的分钟，只统计该分钟及之前的施工单"),
    conn=Depends(get_conn),
):
    return service.handover(conn, minute)

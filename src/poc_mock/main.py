"""FastAPI のアプリとパス。

各パスは Request だけを受け取り、本文と条件をここで検査する。検査で失敗したら 400 を返す
（FastAPI の既定の 422 は使わない）。障害の注入と記録は middleware.py で行う。
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from datetime import date
from typing import Any, AsyncIterator

from fastapi import FastAPI
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

from . import __version__
from .config import BULK_MAX_ROWS, ORDERS_POST_MAX_BYTES, Settings
from .middleware import CTX_KEY, NOT_JSON, MockMiddleware, RequestContext
from .models import (
    ORDER_ID_PATTERN,
    ORDER_STATUSES,
    SITES,
    ConfigPatch,
    FaultRequest,
    InvalidRequest,
    ResetRequest,
)
from .state import MockState
from .util import error_response, is_int, is_number, iso_jst, json_response, now_ms, parse_json

DATE_PATTERN = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
INT_PATTERN = re.compile(r"^-?[0-9]+$")


def _mock(request: Request) -> MockState:
    return request.app.state.mock


def _ctx(request: Request) -> RequestContext:
    return request.scope[CTX_KEY]


# --- 死活 ---


async def health(request: Request):
    mock = _mock(request)
    return json_response(
        {
            "status": "ok",
            "version": __version__,
            "runId": mock.run.run_id,
            "uptimeSec": int(time.monotonic() - mock.started_mono),
        }
    )


# --- 受注照会（/orders/v1） ---


class _ParamError(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _date_param(request: Request, name: str) -> str | None:
    value = request.query_params.get(name)
    if value is None:
        return None
    if DATE_PATTERN.match(value):
        try:
            date.fromisoformat(value)
            return value
        except ValueError:
            pass
    raise _ParamError(f"{name} には YYYY-MM-DD 形式の日付を指定してください。")


def _enum_param(request: Request, name: str, allowed: dict[str, str]) -> str | None:
    value = request.query_params.get(name)
    if value is None:
        return None
    if value not in allowed:
        raise _ParamError(f"{name} には {'、'.join(allowed)} のどれかを指定してください。")
    return value


def _int_param(request: Request, name: str, default: int, minimum: int, maximum: int | None) -> int:
    value = request.query_params.get(name)
    if value is None:
        return default
    if INT_PATTERN.match(value):
        number = int(value)
        if number >= minimum and (maximum is None or number <= maximum):
            return number
    if maximum is None:
        raise _ParamError(f"{name} には {minimum} 以上の整数を指定してください。")
    raise _ParamError(f"{name} には {minimum}〜{maximum} の整数を指定してください。")


def _orders_bad_request(request: Request, message: str) -> Response:
    return error_response(request.scope["path"], 400, "INVALID_PARAMETER", message)


async def list_orders(request: Request):
    try:
        date_from = _date_param(request, "from")
        date_to = _date_param(request, "to")
        site_code = _enum_param(request, "siteCode", SITES)
        status = _enum_param(request, "status", ORDER_STATUSES)
        limit = _int_param(request, "limit", 50, 1, 500)
        offset = _int_param(request, "offset", 0, 0, None)
    except _ParamError as exc:
        return _orders_bad_request(request, exc.message)
    total, items = _mock(request).orders.query(date_from, date_to, site_code, status, limit, offset)
    body = b'{"total":%d,"limit":%d,"offset":%d,"items":[%s]}' % (total, limit, offset, b",".join(items))
    return Response(body, media_type="application/json")


def _order_id(request: Request) -> tuple[str | None, Response | None]:
    order_id = request.path_params["orderId"]
    if not ORDER_ID_PATTERN.match(order_id):
        return None, _orders_bad_request(request, "orderId は SO-YYYY-NNNNNN の形（例 SO-2026-000001）で指定してください。")
    if _mock(request).orders.get(order_id) is None:
        return None, error_response(
            request.scope["path"], 404, "NOT_FOUND", f"受注番号 {order_id} は見つかりません。"
        )
    return order_id, None


async def get_order(request: Request):
    order_id, error = _order_id(request)
    if error is not None:
        return error
    return Response(_mock(request).orders.order_json(order_id), media_type="application/json")


async def list_order_lines(request: Request):
    order_id, error = _order_id(request)
    if error is not None:
        return error
    return Response(_mock(request).orders.lines_json(order_id), media_type="application/json")


async def probe_order_body(request: Request):
    """試験用の受け口。本文のバイト数、入れ子の深さ、いちばん長い文字列の長さを返す（記録はミドルウェアが残す）。"""
    ctx = _ctx(request)
    path = request.scope["path"]
    if len(ctx.body) > ORDERS_POST_MAX_BYTES:
        return error_response(path, 413, "PAYLOAD_TOO_LARGE", "本文は 1 MB までにしてください。")
    if ctx.json is NOT_JSON:
        return error_response(path, 400, "INVALID_JSON", "本文を JSON にしてください。")
    ev = ctx.event
    return json_response(
        {"accepted": True, "bytes": len(ctx.body), "depth": ev.json_depth, "maxStringLength": ev.max_string_length},
        201,
    )


# --- 遅い相手（/slow/orders） ---


def _slow_problem(data: Any, accept_poison: bool) -> str | None:
    if not isinstance(data, dict):
        return "本文を JSON のオブジェクトにしてください。"
    receipt_id = data.get("receiptId")
    if not isinstance(receipt_id, str) or receipt_id == "":
        return "receiptId を文字列で入れてください。"
    seq = data.get("seq")
    if not is_int(seq) or seq < 1:
        return "seq を 1 以上の整数で入れてください。"
    if data.get("poison") is True and not accept_poison:
        return "poison が true のデータは処理できません。"
    return None


async def slow_order(request: Request):
    """1 件ずつしか処理できない相手を演じる。手順は要件書の 4.2 のとおり（1 の障害の判定はミドルウェアで済んでいる）。"""
    mock = _mock(request)
    ctx = _ctx(request)
    ev = ctx.event
    run = ctx.run
    path = request.scope["path"]

    # 2. 処理中の件数を増やし、2 以上なら重なり
    mock.slow_inflight += 1
    inflight = mock.slow_inflight
    if inflight > run.slow_max_inflight:
        run.slow_max_inflight = inflight
    if inflight >= 2:
        mock.slow_inflight -= 1
        ev.overlap = True
        return error_response(path, 409, "CONCURRENT", "前の受注を処理している間は受け付けられません。")
    ev.overlap = False
    try:
        # 3. 本文の検査
        problem = _slow_problem(ctx.json, mock.config.accept_poison)
        if problem is not None:
            return error_response(path, 400, "INVALID", problem)
        # 4. 待つ（障害 slow の分を足す）
        delay_ms = mock.config.slow_delay_ms + ctx.slow_extra_ms
        if delay_ms > 0:
            await asyncio.sleep(delay_ms / 1000)
        receipt_id: str = ctx.json["receiptId"]
        seq: int = ctx.json["seq"]
        # 5. 二重 6. 順序の乱れ（二重のものは数えない）
        duplicate = receipt_id in run.slow_ok_receipts
        out_of_order = not duplicate and run.slow_max_seq is not None and seq < run.slow_max_seq
        run.slow_ok_receipts.add(receipt_id)
        if run.slow_max_seq is None or seq > run.slow_max_seq:
            run.slow_max_seq = seq
        ev.duplicate = duplicate
        ev.out_of_order = out_of_order
        processed_at = now_ms()
    finally:
        # 7. 処理中の件数を減らす
        mock.slow_inflight -= 1
    return json_response(
        {"receiptId": receipt_id, "seq": seq, "processedAt": iso_jst(processed_at), "duplicate": duplicate}
    )


# --- まとめて登録（/bulk/registrations、/bulk/import-reports） ---

REJECT_UNKNOWN_ITEM = "品目マスタにない"


def _judge_row(row: Any) -> tuple[str | None, str | None]:
    """行を判定する。業務で断る行は rejected、形が正しくない行は invalid、それ以外は (None, None)。"""
    if isinstance(row, dict) and isinstance(row.get("itemCode"), str) and row["itemCode"].startswith("X-UNKNOWN-"):
        return "rejected", REJECT_UNKNOWN_ITEM
    if not isinstance(row, dict):
        return "invalid", "行が JSON のオブジェクトでない"
    if not isinstance(row.get("regKey"), str) or row["regKey"] == "":
        return "invalid", "regKey が空"
    if not isinstance(row.get("itemCode"), str) or row["itemCode"] == "":
        return "invalid", "itemCode が空"
    qty = row.get("qty")
    if not is_int(qty) or qty < 1:
        return "invalid", "qty が 1 以上の整数でない"
    price = row.get("unitPrice")
    if not is_number(price) or price < 0:
        return "invalid", "unitPrice が 0 以上の数でない"
    if row.get("siteCode") not in SITES:
        return "invalid", "siteCode が 4 つの拠点にない"
    return None, None


async def bulk_registrations(request: Request):
    mock = _mock(request)
    ctx = _ctx(request)
    run = ctx.run
    path = request.scope["path"]
    data = ctx.json
    if not isinstance(data, dict):
        return error_response(path, 400, "INVALID", "本文を JSON のオブジェクトにしてください。")
    import_id = data.get("importId")
    if not isinstance(import_id, str) or import_id == "":
        return error_response(path, 400, "INVALID", "importId を入れてください。")
    rows = data.get("rows")
    if not isinstance(rows, list) or not rows:
        return error_response(path, 400, "INVALID", "rows に 1 行以上を入れてください。")
    if len(rows) > BULK_MAX_ROWS:
        return error_response(path, 413, "TOO_MANY_ROWS", f"1 回に送れるのは {BULK_MAX_ROWS} 行までです。")

    now = ctx.event.received_at
    counts = {"created": 0, "duplicate": 0, "rejected": 0, "invalid": 0}
    results = []
    for row in rows:
        reg_key = row.get("regKey") if isinstance(row, dict) else None
        status, reason = _judge_row(row)
        if status is None:
            if reg_key in run.bulk_created_keys:
                status = "duplicate"
            else:
                status = "created"
                run.bulk_created_keys.add(reg_key)
            mock.store.add_registration(run.run_id, reg_key, import_id, now)
        counts[status] += 1
        result: dict[str, Any] = {"regKey": reg_key if isinstance(reg_key, str) else None, "status": status}
        if reason is not None:
            result["reason"] = reason
        results.append(result)

    run.bulk_rows["received"] += len(rows)
    for key, n in counts.items():
        run.bulk_rows[key] += n

    if mock.config.bulk_delay_ms > 0:
        await asyncio.sleep(mock.config.bulk_delay_ms / 1000)
    return json_response({"importId": import_id, "received": len(rows), **counts, "results": results})


async def import_report(request: Request):
    mock = _mock(request)
    ctx = _ctx(request)
    path = request.scope["path"]
    data = ctx.json
    if not isinstance(data, dict):
        return error_response(path, 400, "INVALID", "本文を JSON のオブジェクトにしてください。")
    import_id = data.get("importId")
    if not isinstance(import_id, str) or import_id == "":
        return error_response(path, 400, "INVALID", "importId を入れてください。")
    try:
        text = ctx.body.decode("utf-8")  # 知らない項目も含め、受けた本文のまま残す
    except UnicodeDecodeError:
        text = json_response(data).body.decode("utf-8")
    ctx.run.import_reports += 1
    mock.store.add_import_report(ctx.run.run_id, import_id, ctx.event.received_at, text)
    return json_response({"accepted": True, "importId": import_id, "runId": ctx.run.run_id}, 201)


# --- 管理（/admin） ---


async def _admin_json(request: Request) -> Any:
    body = await request.body()
    try:
        return parse_json(body) if body else None
    except ValueError:
        raise InvalidRequest("本文を JSON にしてください。") from None


def _invalid(request: Request, exc: InvalidRequest) -> Response:
    return error_response(request.scope["path"], 400, "INVALID", exc.message)


async def admin_reset(request: Request):
    mock = _mock(request)
    try:
        req = ResetRequest.parse(await _admin_json(request))
    except InvalidRequest as exc:
        return _invalid(request, exc)
    now = now_ms()
    previous = mock.reset_run(req.run_id, req.keep_faults, now)
    return json_response(
        {"runId": req.run_id, "previousRunId": previous, "since": iso_jst(now), "keepFaults": req.keep_faults}
    )


async def admin_fault_inject(request: Request):
    mock = _mock(request)
    try:
        req = FaultRequest.parse(await _admin_json(request))
    except InvalidRequest as exc:
        return _invalid(request, exc)
    now = now_ms()
    if req.mode == "none":
        cleared = mock.faults.clear(req.target, now)
        if cleared:
            return json_response(cleared[0].to_json())
        return json_response(
            {"target": req.target, "mode": "none", "durationSec": 0, "startedAt": iso_jst(now), "endsAt": iso_jst(now)}
        )
    fault = mock.faults.inject(req, mock.run.run_id, now)
    return json_response(fault.to_json())


async def admin_fault_list(request: Request):
    mock = _mock(request)
    return json_response({"faults": [f.to_json() for f in mock.faults.active(now_ms())]})


async def admin_fault_clear(request: Request):
    mock = _mock(request)
    target = request.query_params.get("target") or None
    return json_response({"faults": [f.to_json() for f in mock.faults.clear(target, now_ms())]})


async def admin_config(request: Request):
    mock = _mock(request)
    try:
        patch = ConfigPatch.parse(await _admin_json(request))
    except InvalidRequest as exc:
        return _invalid(request, exc)
    patch.apply(mock.config)
    return json_response(mock.config.to_json())


async def admin_stats(request: Request):
    mock = _mock(request)
    now = now_ms()
    active = [f.to_json() for f in mock.faults.active(now)]
    history = [f.history_json() for f in mock.faults.history]
    return json_response(mock.run.to_json(now, mock.config.to_json(), active, history))


async def admin_timeline(request: Request):
    mock = _mock(request)
    try:
        bucket_sec = _int_param(request, "bucketSec", 1, 1, 3600)
    except _ParamError as exc:
        return error_response(request.scope["path"], 400, "INVALID", exc.message)
    path = request.query_params.get("path") or None
    run_id = mock.run.run_id
    await asyncio.to_thread(mock.store.flush)
    buckets = await asyncio.to_thread(mock.store.timeline, run_id, path, bucket_sec)
    return json_response(buckets)


async def admin_events(request: Request):
    mock = _mock(request)
    fmt = request.query_params.get("format") or "csv"
    if fmt not in ("csv", "json"):
        return error_response(request.scope["path"], 400, "INVALID", "format は csv か json にしてください。")
    path = request.query_params.get("path") or None
    run_id = request.query_params.get("runId") or mock.run.run_id
    await asyncio.to_thread(mock.store.flush)
    if run_id != mock.run.run_id and not await asyncio.to_thread(mock.store.run_exists, run_id):
        return error_response(request.scope["path"], 404, "NOT_FOUND", f"runId {run_id} の記録はありません。")
    if fmt == "csv":
        return StreamingResponse(mock.store.iter_events_csv(run_id, path), media_type="text/csv; charset=utf-8")
    return StreamingResponse(mock.store.iter_events_json(run_id, path), media_type="application/json")


async def admin_import_reports(request: Request):
    mock = _mock(request)
    run_id = request.query_params.get("runId") or mock.run.run_id
    await asyncio.to_thread(mock.store.flush)
    return json_response(await asyncio.to_thread(mock.store.import_reports, run_id))


# --- アプリ ---

ERROR_TEXTS = {
    404: ("NOT_FOUND", "そのパスはありません。"),
    405: ("METHOD_NOT_ALLOWED", "そのパスでは、このメソッドは使えません。"),
}


async def http_exception(request: Request, exc: HTTPException):
    code, message = ERROR_TEXTS.get(exc.status_code, ("HTTP_ERROR", str(exc.detail)))
    return error_response(request.scope["path"], exc.status_code, code, message, headers=exc.headers)


ROUTES: list[tuple[str, str, Any]] = [
    ("GET", "/health", health),
    ("GET", "/orders/v1/orders", list_orders),
    ("POST", "/orders/v1/orders", probe_order_body),
    ("GET", "/orders/v1/orders/{orderId}", get_order),
    ("GET", "/orders/v1/orders/{orderId}/lines", list_order_lines),
    ("POST", "/slow/orders", slow_order),
    ("POST", "/bulk/registrations", bulk_registrations),
    ("POST", "/bulk/import-reports", import_report),
    ("POST", "/admin/reset", admin_reset),
    ("POST", "/admin/fault", admin_fault_inject),
    ("GET", "/admin/fault", admin_fault_list),
    ("DELETE", "/admin/fault", admin_fault_clear),
    ("POST", "/admin/config", admin_config),
    ("GET", "/admin/stats", admin_stats),
    ("GET", "/admin/timeline", admin_timeline),
    ("GET", "/admin/events", admin_events),
    ("GET", "/admin/import-reports", admin_import_reports),
]


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    mock = MockState(settings)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        mock.open()
        try:
            yield
        finally:
            # 停止の合図を受けたら、残りを書き込んでから終わる
            await asyncio.to_thread(mock.close)

    # パスの型から OpenAPI を作らないので、/docs と /openapi.json は出さない（全パスの仕様は spec/mock-api.yaml）
    app = FastAPI(
        title="poc-mock",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.router.redirect_slashes = False
    app.state.mock = mock
    for method, path, endpoint in ROUTES:
        app.add_api_route(path, endpoint, methods=[method])
    app.add_exception_handler(HTTPException, http_exception)
    app.add_middleware(MockMiddleware, mock=mock)
    return app

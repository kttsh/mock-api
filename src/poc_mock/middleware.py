"""すべての呼び出しの前後で動く ASGI のミドルウェア。

- すべての応答に X-Mock-Run-Id と X-Mock-Seq を付ける。
- /health と /admin を除く呼び出しを記録し、集計に足す。
- 障害の注入を、各パスの処理より先に判定する（slow を除き、/slow/orders の処理中の件数の外で行う）。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .models import RequestEvent
from .stats import BULK, SLOW, RunState, endpoint_group
from .util import dumps, error_payload, is_int, measure_json, now_ms, parse_json

if TYPE_CHECKING:
    from .state import MockState

logger = logging.getLogger("poc_mock")

CTX_KEY = "poc_mock.ctx"
IMPORT_REPORTS = "/bulk/import-reports"

#: 本文が JSON でない（空の本文を含む）ことを表す印
NOT_JSON: Any = object()


@dataclass
class RequestContext:
    """ミドルウェアが読んだ本文と記録。各パスの処理は request.scope[CTX_KEY] から使う。"""

    event: RequestEvent
    run: RunState
    body: bytes
    json: Any
    slow_extra_ms: int = 0


def is_recorded(path: str) -> bool:
    for excluded in ("/health", "/admin"):
        if path == excluded or path.startswith(excluded + "/"):
            return False
    return True


def path_template(path: str) -> str:
    prefix = "/orders/v1/orders/"
    if path.startswith(prefix):
        rest = path[len(prefix) :]
        if rest and "/" not in rest:
            return "/orders/v1/orders/{orderId}"
        if rest.endswith("/lines") and rest[: -len("/lines")] and "/" not in rest[: -len("/lines")]:
            return "/orders/v1/orders/{orderId}/lines"
    return path


def _header(scope: Scope, name: bytes) -> str | None:
    values = [v.decode("latin-1") for k, v in scope.get("headers", []) if k == name]
    return ", ".join(values) if values else None


async def _read_body(receive: Receive) -> tuple[bytes, bool]:
    """本文をすべて読む。途中で切れたら (読めた分, True) を返す。"""
    chunks: list[bytes] = []
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return b"".join(chunks), True
        chunks.append(message.get("body", b""))
        if not message.get("more_body", False):
            return b"".join(chunks), False


def _replay(body: bytes, receive: Receive) -> Receive:
    """読んだ本文を、後ろのアプリにもう一度渡す receive。"""
    sent = False

    async def replay() -> Message:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    return replay


async def _wait_disconnect(receive: Receive) -> None:
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return


async def _hold(receive: Receive, seconds: float) -> bool:
    """hang：seconds だけ応答を止める。止め終えたら True、先に相手が切ったら False。"""
    sleeper = asyncio.ensure_future(asyncio.sleep(seconds))
    watcher = asyncio.ensure_future(_wait_disconnect(receive))
    try:
        done, _ = await asyncio.wait({sleeper, watcher}, return_when=asyncio.FIRST_COMPLETED)
        return sleeper in done
    finally:
        for task in (sleeper, watcher):
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task


async def _send_error(
    send: Send, path: str, status: int, code: str, message: str, extra: list[tuple[bytes, bytes]] | None = None
) -> None:
    body = dumps(error_payload(path, code, message))
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    if extra:
        headers.extend(extra)
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


def _peek_fields(ev: RequestEvent, parsed: Any) -> None:
    """記録に残す本文の値（seq、receiptId、importId、行数）を拾う。障害で断った呼び出しでも拾う。"""
    if not isinstance(parsed, dict):
        return
    if ev.path == SLOW:
        if is_int(parsed.get("seq")):
            ev.seq = parsed["seq"]
        if isinstance(parsed.get("receiptId"), str):
            ev.receipt_id = parsed["receiptId"]
    elif ev.path in (BULK, IMPORT_REPORTS):
        if isinstance(parsed.get("importId"), str):
            ev.import_id = parsed["importId"]
        if ev.path == BULK and isinstance(parsed.get("rows"), list):
            ev.row_count = len(parsed["rows"])


class _ResponseState:
    __slots__ = ("started", "status")

    def __init__(self) -> None:
        self.started = False
        self.status: int | None = None


class MockMiddleware:
    def __init__(self, app: ASGIApp, mock: "MockState") -> None:
        self.app = app
        self.mock = mock

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        mock = self.mock
        seq_header = str(mock.next_seq()).encode()
        response = _ResponseState()

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                response.started = True
                response.status = message["status"]
                headers = list(message.get("headers") or [])
                headers.append((b"x-mock-run-id", mock.run.run_id.encode("latin-1")))
                headers.append((b"x-mock-seq", seq_header))
                message = {**message, "headers": headers}
            await send(message)

        if not is_recorded(scope["path"]):
            await self.app(scope, receive, send_with_headers)
            return
        await self._handle_recorded(scope, receive, send_with_headers, response)

    async def _handle_recorded(self, scope: Scope, receive: Receive, send: Send, response: _ResponseState) -> None:
        mock = self.mock
        received_at = now_ms()
        t0 = time.perf_counter()
        run = mock.run
        path: str = scope["path"]
        method: str = scope["method"]
        group = endpoint_group(path)
        client = scope.get("client")
        ev = RequestEvent(
            run_id=run.run_id,
            received_at=received_at,
            method=method,
            path=path,
            path_template=path_template(path),
            source_ip=client[0] if client else None,
            x_forwarded_for=_header(scope, b"x-forwarded-for"),
        )
        try:
            body, disconnected = await _read_body(receive)
            if body or method not in ("GET", "HEAD"):
                ev.body_bytes = len(body)
            parsed = NOT_JSON
            if body:
                try:
                    parsed = parse_json(body)
                except ValueError:
                    parsed = NOT_JSON
                else:
                    ev.json_depth, ev.max_string_length = measure_json(parsed)
            _peek_fields(ev, parsed)
            if disconnected:
                return

            ctx = RequestContext(event=ev, run=run, body=body, json=parsed)
            decision = mock.faults.decide(path, received_at, time.monotonic())
            if decision is not None:
                ev.fault = decision.fault.mode
                if decision.action == "error":
                    await _send_error(send, path, decision.status, "FAULT_INJECTED", "障害を注入しています。")
                    return
                if decision.action == "ratelimit":
                    await _send_error(
                        send, path, 429, "FAULT_RATELIMIT", "呼び出しの上限を超えました。", [(b"retry-after", b"1")]
                    )
                    return
                if decision.action == "hang":
                    if await _hold(receive, decision.hold_sec):
                        await _send_error(send, path, 504, "FAULT_HANG", "応答を止めていました。")
                    return
                if decision.action == "slow":
                    if group == SLOW:
                        # /slow/orders では処理の中の待ち時間として足す
                        ctx.slow_extra_ms = decision.delay_ms
                    else:
                        await asyncio.sleep(decision.delay_ms / 1000)

            scope[CTX_KEY] = ctx
            try:
                await self.app(scope, _replay(body, receive), send)
            except Exception:
                logger.exception("%s %s の処理でエラーが起きました", method, path)
                if not response.started:
                    await _send_error(send, path, 500, "INTERNAL_ERROR", "モックの中でエラーが起きました。")
        finally:
            if response.started:
                ev.status = response.status
                ev.responded_at = now_ms()
                ev.latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            run.observe(ev, group)
            mock.store.add_request(ev)

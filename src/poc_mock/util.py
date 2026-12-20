"""時刻の書式、JSON の測定、エラーの本文など、各部品が使う小さな関数。"""

from __future__ import annotations

import json
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from starlette.responses import Response

JST = timezone(timedelta(hours=9))


def now_ms() -> int:
    """今の時刻（UTC の epoch ミリ秒）。内部の記録はすべてこれで持つ。"""
    return time.time_ns() // 1_000_000


def iso_jst(ms: int | None) -> str | None:
    """epoch ミリ秒を、日本時間の ISO 8601（ミリ秒まで）にする。"""
    if ms is None:
        return None
    sec, rem = divmod(ms, 1000)
    dt = datetime.fromtimestamp(sec, JST).replace(microsecond=rem * 1000)
    return dt.isoformat(timespec="milliseconds")


def _reject_constant(name: str) -> Any:
    raise ValueError(f"JSON に {name} は使えません")


def parse_json(body: bytes) -> Any:
    """本文を JSON として読む。NaN と Infinity は JSON ではないので断る。

    読めなければ ValueError を出す（入れ子が深すぎるときの RecursionError も ValueError にする）。
    """
    try:
        return json.loads(body, parse_constant=_reject_constant)
    except RecursionError:
        raise ValueError("JSON の入れ子が深すぎて読めません") from None


def measure_json(value: Any) -> tuple[int, int]:
    """JSON の入れ子の深さと、いちばん長い文字列の文字数を返す。

    深さは、いちばん外側のオブジェクトか配列を 1 と数える（外側が文字列や数なら 0）。
    文字列の長さは文字数で数え、オブジェクトのキーも含める。
    深い JSON でも止まらないよう、再帰を使わずに数える。
    """
    max_depth = 0
    max_len = 0
    if isinstance(value, str):
        return 0, len(value)
    if not isinstance(value, (dict, list)):
        return 0, 0
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > max_depth:
            max_depth = depth
        if isinstance(node, dict):
            for key, child in node.items():
                if len(key) > max_len:
                    max_len = len(key)
                if isinstance(child, (dict, list)):
                    stack.append((child, depth + 1))
                elif isinstance(child, str) and len(child) > max_len:
                    max_len = len(child)
        else:
            for child in node:
                if isinstance(child, (dict, list)):
                    stack.append((child, depth + 1))
                elif isinstance(child, str) and len(child) > max_len:
                    max_len = len(child)
    return max_depth, max_len


def is_int(value: Any) -> bool:
    """JSON の整数か（真偽値は Python では int の仲間なので除く）。"""
    return isinstance(value, int) and not isinstance(value, bool)


def is_number(value: Any) -> bool:
    """JSON の数か（真偽値を除き、有限の値だけ）。"""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, float) and math.isfinite(value)


def dumps(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def json_response(payload: Any, status: int = 200, headers: dict[str, str] | None = None) -> Response:
    return Response(dumps(payload), status_code=status, media_type="application/json", headers=headers)


def is_orders_path(path: str) -> bool:
    return path == "/orders/v1" or path.startswith("/orders/v1/")


def error_payload(path: str, code: str, message: str) -> dict[str, Any]:
    """エラーの本文。/orders/v1 の下は受注照会 API の形、それ以外は error で包んだ形にする。"""
    if is_orders_path(path):
        return {"code": code, "message": message}
    return {"error": {"code": code, "message": message}}


def error_response(
    path: str, status: int, code: str, message: str, headers: dict[str, str] | None = None
) -> Response:
    return json_response(error_payload(path, code, message), status, headers)

"""要求と応答の型。

FastAPI の既定の検査（422 と英語の説明）は使わず、ここで検査して 400 と日本語の説明を返す。
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any

from .config import DEFAULT_BULK_DELAY_MS, DEFAULT_SLOW_DELAY_MS
from .util import is_int, is_number

SITES: dict[str, str] = {
    "JP-TKY": "東京工場",
    "JP-NGY": "名古屋工場",
    "JP-OSK": "大阪物流センター",
    "TH-BKK": "バンコク工場",
}

ORDER_STATUSES: dict[str, str] = {
    "RECEIVED": "受付",
    "ALLOCATED": "引当済み",
    "SHIPPED": "出荷済み",
    "INVOICED": "請求済み",
    "CANCELLED": "取消",
}

FAULT_MODES = ("error", "hang", "slow", "flaky", "ratelimit", "none")

RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
ORDER_ID_PATTERN = re.compile(r"^SO-[0-9]{4}-[0-9]{6}$")


class InvalidRequest(ValueError):
    """要求の形が正しくない。message は応答の本文にそのまま出す。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _require_object(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise InvalidRequest("本文を JSON のオブジェクトにしてください。")
    return data


def _reject_unknown(data: dict[str, Any], allowed: tuple[str, ...]) -> None:
    unknown = [key for key in data if key not in allowed]
    if unknown:
        raise InvalidRequest(f"知らない項目があります: {', '.join(unknown)}。使える項目は {', '.join(allowed)} です。")


def _int_field(
    data: dict[str, Any], name: str, *, minimum: int | None = None, maximum: int | None = None
) -> int | None:
    if name not in data or data[name] is None:
        return None
    value = data[name]
    if not is_int(value):
        raise InvalidRequest(f"{name} は整数にしてください。")
    if minimum is not None and value < minimum:
        raise InvalidRequest(f"{name} は {minimum} 以上にしてください。")
    if maximum is not None and value > maximum:
        raise InvalidRequest(f"{name} は {maximum} 以下にしてください。")
    return value


def _bool_field(data: dict[str, Any], name: str) -> bool | None:
    if name not in data or data[name] is None:
        return None
    value = data[name]
    if not isinstance(value, bool):
        raise InvalidRequest(f"{name} は true か false にしてください。")
    return value


@dataclass
class MockConfig:
    """POST /admin/config で変える設定。"""

    slow_delay_ms: int = DEFAULT_SLOW_DELAY_MS
    bulk_delay_ms: int = DEFAULT_BULK_DELAY_MS
    accept_poison: bool = False

    def to_json(self) -> dict[str, Any]:
        return {
            "slowDelayMs": self.slow_delay_ms,
            "bulkDelayMs": self.bulk_delay_ms,
            "acceptPoison": self.accept_poison,
        }


@dataclass(frozen=True)
class ConfigPatch:
    slow_delay_ms: int | None
    bulk_delay_ms: int | None
    accept_poison: bool | None

    @classmethod
    def parse(cls, data: Any) -> "ConfigPatch":
        data = _require_object(data)
        _reject_unknown(data, ("slowDelayMs", "bulkDelayMs", "acceptPoison"))
        return cls(
            slow_delay_ms=_int_field(data, "slowDelayMs", minimum=0),
            bulk_delay_ms=_int_field(data, "bulkDelayMs", minimum=0),
            accept_poison=_bool_field(data, "acceptPoison"),
        )

    def apply(self, config: MockConfig) -> None:
        if self.slow_delay_ms is not None:
            config.slow_delay_ms = self.slow_delay_ms
        if self.bulk_delay_ms is not None:
            config.bulk_delay_ms = self.bulk_delay_ms
        if self.accept_poison is not None:
            config.accept_poison = self.accept_poison


@dataclass(frozen=True)
class ResetRequest:
    run_id: str
    keep_faults: bool

    @classmethod
    def parse(cls, data: Any) -> "ResetRequest":
        data = _require_object(data)
        _reject_unknown(data, ("runId", "keepFaults"))
        run_id = data.get("runId")
        if run_id is None or run_id == "":
            raise InvalidRequest("runId を入れてください。")
        if not isinstance(run_id, str) or not RUN_ID_PATTERN.match(run_id):
            raise InvalidRequest("runId は英数字で始め、英数字と . _ - だけを使った 80 文字以内にしてください。")
        keep = _bool_field(data, "keepFaults")
        return cls(run_id=run_id, keep_faults=bool(keep))


@dataclass(frozen=True)
class FaultRequest:
    target: str
    mode: str
    status: int | None = None
    delay_ms: int | None = None
    fail_rate: float | None = None
    rps: int | None = None
    duration_sec: int = 0

    @classmethod
    def parse(cls, data: Any) -> "FaultRequest":
        data = _require_object(data)
        _reject_unknown(data, ("target", "mode", "status", "delayMs", "failRate", "rps", "durationSec"))

        target = data.get("target")
        if not isinstance(target, str) or target == "":
            raise InvalidRequest("target に対象のパス（/slow/orders など）か * を入れてください。")
        if target != "*":
            if not target.startswith("/"):
                raise InvalidRequest("target は / で始まるパスか * にしてください。")
            if target.startswith("/admin") or target.startswith("/health"):
                raise InvalidRequest("/admin と /health には障害を注入できません。")

        mode = data.get("mode")
        if mode not in FAULT_MODES:
            raise InvalidRequest(f"mode は {'、'.join(FAULT_MODES)} のどれかにしてください。")

        status = _int_field(data, "status", minimum=400, maximum=599)
        delay_ms = _int_field(data, "delayMs", minimum=0)
        rps = _int_field(data, "rps", minimum=1)
        duration = _int_field(data, "durationSec", minimum=0)

        fail_rate = None
        if data.get("failRate") is not None:
            fail_rate = data["failRate"]
            if not is_number(fail_rate) or not 0 <= fail_rate <= 1:
                raise InvalidRequest("failRate は 0 から 1 までの数にしてください。")
            fail_rate = float(fail_rate)

        if mode == "slow" and delay_ms is None:
            raise InvalidRequest("slow では delayMs を入れてください。")
        if mode == "flaky" and fail_rate is None:
            raise InvalidRequest("flaky では failRate を入れてください。")
        if mode == "ratelimit" and rps is None:
            raise InvalidRequest("ratelimit では rps を入れてください。")

        # 種類に関係のない値は持たない（応答と履歴に出さないため）
        return cls(
            target=target,
            mode=mode,
            status=(status if status is not None else 503) if mode in ("error", "flaky") else None,
            delay_ms=delay_ms if mode == "slow" else None,
            fail_rate=fail_rate if mode == "flaky" else None,
            rps=rps if mode == "ratelimit" else None,
            duration_sec=duration or 0,
        )


# requests 表の列と、/admin/events の項目の名前（この順で CSV に出す）
EVENT_FIELDS: tuple[str, ...] = (
    "id",
    "runId",
    "receivedAt",
    "respondedAt",
    "method",
    "path",
    "pathTemplate",
    "sourceIp",
    "xForwardedFor",
    "status",
    "latencyMs",
    "fault",
    "seq",
    "receiptId",
    "importId",
    "rowCount",
    "duplicate",
    "outOfOrder",
    "overlap",
    "bodyBytes",
    "jsonDepth",
    "maxStringLength",
)


@dataclass
class RequestEvent:
    """受けた呼び出し 1 件の記録（requests 表の 1 行）。該当しない項目は None。"""

    run_id: str
    received_at: int
    method: str
    path: str
    path_template: str
    source_ip: str | None
    x_forwarded_for: str | None
    responded_at: int | None = None
    status: int | None = None
    latency_ms: float | None = None
    fault: str | None = None
    seq: int | None = None
    receipt_id: str | None = None
    import_id: str | None = None
    row_count: int | None = None
    duplicate: bool | None = None
    out_of_order: bool | None = None
    overlap: bool | None = None
    body_bytes: int | None = None
    json_depth: int | None = None
    max_string_length: int | None = None

    def as_row(self) -> tuple[Any, ...]:
        """requests 表に入れる値（id を除く。並びは store.py の INSERT と同じ）。"""
        return (
            self.run_id,
            self.received_at,
            self.responded_at,
            self.method,
            self.path,
            self.path_template,
            self.source_ip,
            self.x_forwarded_for,
            self.status,
            self.latency_ms,
            self.fault,
            self.seq,
            self.receipt_id,
            self.import_id,
            self.row_count,
            None if self.duplicate is None else int(self.duplicate),
            None if self.out_of_order is None else int(self.out_of_order),
            None if self.overlap is None else int(self.overlap),
            self.body_bytes,
            self.json_depth,
            self.max_string_length,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

"""今の run の集計。メモリで持ち、/admin/stats で返す。

集計は呼び出しを返し終えたときに足す。同じときに記録を書き込み役へ渡すので、
書き込みが追いついた後は、ここの件数と SQLite の件数が一致する。
"""

from __future__ import annotations

import math
from array import array
from collections import Counter
from typing import Any

from .models import RequestEvent
from .util import iso_jst

SLOW = "/slow/orders"
BULK = "/bulk/registrations"
ORDERS = "/orders/v1"


def endpoint_group(path: str) -> str | None:
    """集計の区分。/orders/v1 は GET と POST をまとめる。"""
    if path == SLOW:
        return SLOW
    if path == BULK:
        return BULK
    if path == ORDERS or path.startswith(ORDERS + "/"):
        return ORDERS
    return None


class Latencies:
    """処理時間（ミリ秒）。50 万件でも軽いよう、double の配列で持つ。"""

    def __init__(self) -> None:
        self._values = array("d")

    def add(self, value: float) -> None:
        self._values.append(value)

    def summary(self) -> dict[str, float | None]:
        if not self._values:
            return {"p50": None, "p95": None, "p99": None, "max": None}
        ordered = sorted(self._values)
        n = len(ordered)

        def rank(p: float) -> float:
            # 最近順位法（nearest-rank）
            return ordered[max(0, math.ceil(p / 100 * n) - 1)]

        return {"p50": rank(50), "p95": rank(95), "p99": rank(99), "max": ordered[-1]}


def _by_status(counter: Counter) -> dict[str, int]:
    return {str(code): counter[code] for code in sorted(counter)}


class RunState:
    """1 つの run の状態。二重と順序の判定に使う値も、ここに持つ。"""

    def __init__(self, run_id: str, since: int) -> None:
        self.run_id = run_id
        self.since = since

        # /slow/orders
        self.slow_received = 0
        self.slow_by_status: Counter = Counter()
        self.slow_ok_receipts: set[str] = set()
        self.slow_max_seq: int | None = None
        self.slow_duplicates = 0
        self.slow_out_of_order = 0
        self.slow_overlaps = 0
        self.slow_max_inflight = 0
        self.slow_first_at: int | None = None
        self.slow_last_at: int | None = None
        self.slow_latency = Latencies()

        # /bulk/registrations
        self.bulk_calls = 0
        self.bulk_by_status: Counter = Counter()
        self.bulk_rows = {"received": 0, "created": 0, "duplicate": 0, "rejected": 0, "invalid": 0}
        self.bulk_created_keys: set[str] = set()
        self.bulk_max_rows = 0
        self.bulk_latency = Latencies()

        # /orders/v1
        self.orders_received = 0
        self.orders_by_status: Counter = Counter()
        self.orders_post_received = 0
        self.orders_max_depth = 0
        self.orders_max_string_length = 0
        self.orders_latency = Latencies()

        self.import_reports = 0

    def observe(self, ev: RequestEvent, group: str | None) -> None:
        """返し終えた呼び出しを集計に足す。応答できなかった呼び出し（status が None）は byStatus に入れない。"""
        # hang で止めた呼び出しは処理時間に入れない
        latency = ev.latency_ms if ev.fault != "hang" else None
        if group == SLOW:
            self.slow_received += 1
            if ev.status is not None:
                self.slow_by_status[ev.status] += 1
            if ev.duplicate:
                self.slow_duplicates += 1
            if ev.out_of_order:
                self.slow_out_of_order += 1
            if ev.overlap:
                self.slow_overlaps += 1
            if self.slow_first_at is None or ev.received_at < self.slow_first_at:
                self.slow_first_at = ev.received_at
            if self.slow_last_at is None or ev.received_at > self.slow_last_at:
                self.slow_last_at = ev.received_at
            if latency is not None:
                self.slow_latency.add(latency)
        elif group == BULK:
            self.bulk_calls += 1
            if ev.status is not None:
                self.bulk_by_status[ev.status] += 1
            if ev.row_count is not None and ev.row_count > self.bulk_max_rows:
                self.bulk_max_rows = ev.row_count
            if latency is not None:
                self.bulk_latency.add(latency)
        elif group == ORDERS:
            self.orders_received += 1
            if ev.status is not None:
                self.orders_by_status[ev.status] += 1
            if ev.method == "POST" and ev.path == "/orders/v1/orders":
                self.orders_post_received += 1
                if ev.json_depth is not None and ev.json_depth > self.orders_max_depth:
                    self.orders_max_depth = ev.json_depth
                if ev.max_string_length is not None and ev.max_string_length > self.orders_max_string_length:
                    self.orders_max_string_length = ev.max_string_length
            if latency is not None:
                self.orders_latency.add(latency)

    def to_json(
        self,
        now: int,
        config: dict[str, Any],
        faults_active: list[dict[str, Any]],
        fault_history: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return {
            "runId": self.run_id,
            "since": iso_jst(self.since),
            "now": iso_jst(now),
            "config": config,
            "faultsActive": faults_active,
            "faultHistory": fault_history,
            "endpoints": {
                SLOW: {
                    "received": self.slow_received,
                    "byStatus": _by_status(self.slow_by_status),
                    "okUnique": len(self.slow_ok_receipts),
                    "duplicates": self.slow_duplicates,
                    "outOfOrder": self.slow_out_of_order,
                    "overlaps": self.slow_overlaps,
                    "maxInflight": self.slow_max_inflight,
                    "firstAt": iso_jst(self.slow_first_at),
                    "lastAt": iso_jst(self.slow_last_at),
                    "latencyMs": self.slow_latency.summary(),
                },
                BULK: {
                    "calls": self.bulk_calls,
                    "byStatus": _by_status(self.bulk_by_status),
                    "rows": dict(self.bulk_rows),
                    "distinctCreated": len(self.bulk_created_keys),
                    "maxRowsPerCall": self.bulk_max_rows,
                    "latencyMs": self.bulk_latency.summary(),
                },
                ORDERS: {
                    "received": self.orders_received,
                    "byStatus": _by_status(self.orders_by_status),
                    "post": {
                        "received": self.orders_post_received,
                        "maxDepthSeen": self.orders_max_depth,
                        "maxStringLengthSeen": self.orders_max_string_length,
                    },
                    "latencyMs": self.orders_latency.summary(),
                },
            },
            "importReports": self.import_reports,
        }

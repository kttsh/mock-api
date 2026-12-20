"""プロセスの中で 1 つだけ持つ状態（今の run、設定、障害、受注データ、書き込み役）。

uvicorn を 1 プロセスで動かし、状態はすべてイベントループのスレッドで変えるので、鍵は使わない。
"""

from __future__ import annotations

import time

from .config import DEFAULT_RUN_ID, Settings
from .data import OrderBook, generate
from .faults import FaultBook
from .models import MockConfig
from .stats import RunState
from .store import Store
from .util import now_ms


class MockState:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.store = Store(settings.db_path)
        self.faults = FaultBook(settings.seed, on_start=self.store.fault_started, on_end=self.store.fault_ended)
        self.orders: OrderBook = generate(settings.seed)
        self.config = MockConfig()
        self.run = RunState(DEFAULT_RUN_ID, now_ms())
        # /slow/orders の処理中の件数（hang で止めている呼び出しは数えない）
        self.slow_inflight = 0
        self._seq = 0
        self.started_mono = time.monotonic()

    def next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def open(self) -> None:
        self.store.open()

    def close(self) -> None:
        self.faults.expire(now_ms())
        self.store.close()

    def reset_run(self, run_id: str, keep_faults: bool, now: int) -> str:
        previous = self.run.run_id
        self.faults.start_run(keep_faults, now)
        if not keep_faults:
            self.config = MockConfig()
        self.run = RunState(run_id, now)
        return previous

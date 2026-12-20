"""障害の注入。

パス（target の前方一致）ごとに 1 つの障害を持つ。時間が来た障害は、次に障害を見たときに
（呼び出しを受けたとき、/admin で一覧や集計を読んだとき、止めるとき）解き、解いた時刻には
予定の終わりの時刻を入れる。
"""

from __future__ import annotations

import random
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from .config import HANG_MAX_SEC
from .models import FaultRequest
from .util import iso_jst


@dataclass
class Fault:
    id: str
    run_id: str
    target: str
    mode: str
    status: int | None
    delay_ms: int | None
    fail_rate: float | None
    rps: int | None
    duration_sec: int
    started_at: int
    ends_at: int | None  # 自動で解く予定の時刻。durationSec が 0 なら None
    ended_at: int | None = None  # 実際に解いた時刻
    rng: random.Random | None = None
    window: deque = field(default_factory=deque)  # ratelimit：直近 1 秒に通した呼び出しの時刻

    def params(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.status is not None:
            out["status"] = self.status
        if self.delay_ms is not None:
            out["delayMs"] = self.delay_ms
        if self.fail_rate is not None:
            out["failRate"] = self.fail_rate
        if self.rps is not None:
            out["rps"] = self.rps
        return out

    def to_json(self) -> dict[str, Any]:
        """Fault の形。解いた後は endsAt に解いた時刻を入れる。"""
        ends = self.ended_at if self.ended_at is not None else self.ends_at
        return {
            "target": self.target,
            "mode": self.mode,
            **self.params(),
            "durationSec": self.duration_sec,
            "startedAt": iso_jst(self.started_at),
            "endsAt": iso_jst(ends),
        }

    def history_json(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "mode": self.mode,
            **self.params(),
            "startedAt": iso_jst(self.started_at),
            "endedAt": iso_jst(self.ended_at),
        }


@dataclass(frozen=True)
class Decision:
    """呼び出しに対して障害が何をするか。action は error、hang、slow、ratelimit のどれか。"""

    fault: Fault
    action: str
    status: int = 0
    hold_sec: float = 0.0
    delay_ms: int = 0


FaultCallback = Callable[[Fault], None]


class FaultBook:
    def __init__(
        self,
        seed: int,
        on_start: FaultCallback | None = None,
        on_end: FaultCallback | None = None,
    ) -> None:
        self._seed = seed
        self._active: dict[str, Fault] = {}
        self.history: list[Fault] = []  # 今の run の注入と解除の履歴
        self._on_start = on_start or (lambda f: None)
        self._on_end = on_end or (lambda f: None)

    # --- 一覧と解除 ---

    def expire(self, now: int) -> None:
        for fault in list(self._active.values()):
            if fault.ends_at is not None and fault.ends_at <= now:
                self._end(fault, fault.ends_at)

    def _end(self, fault: Fault, at: int) -> None:
        fault.ended_at = at
        self._active.pop(fault.target, None)
        self._on_end(fault)

    def active(self, now: int) -> list[Fault]:
        self.expire(now)
        return sorted(self._active.values(), key=lambda f: f.started_at)

    def inject(self, req: FaultRequest, run_id: str, now: int) -> Fault:
        """障害を注入する。同じ target の障害があれば、解いてから置き換える。mode none は使わない。"""
        assert req.mode != "none"
        self.expire(now)
        old = self._active.get(req.target)
        if old is not None:
            self._end(old, now)
        fault = Fault(
            id=uuid.uuid4().hex,
            run_id=run_id,
            target=req.target,
            mode=req.mode,
            status=req.status,
            delay_ms=req.delay_ms,
            fail_rate=req.fail_rate,
            rps=req.rps,
            duration_sec=req.duration_sec,
            started_at=now,
            ends_at=now + req.duration_sec * 1000 if req.duration_sec > 0 else None,
        )
        if fault.mode == "flaky":
            # 乱数の種を固定する。同じ種と target なら、同じ順で失敗する
            fault.rng = random.Random(f"{self._seed}:{fault.target}")
        self._active[fault.target] = fault
        self.history.append(fault)
        self._on_start(fault)
        return fault

    def clear(self, target: str | None, now: int) -> list[Fault]:
        """障害を解き、解いたものを返す。target が None ならすべて解く。"""
        self.expire(now)
        if target is None:
            faults = sorted(self._active.values(), key=lambda f: f.started_at)
        else:
            faults = [self._active[target]] if target in self._active else []
        for fault in faults:
            self._end(fault, now)
        return faults

    def start_run(self, keep: bool, now: int) -> None:
        """run を切り替える。keep なら効いている障害を新しい run に引き継ぎ、そうでなければすべて解く。"""
        self.expire(now)
        if keep:
            self.history = sorted(self._active.values(), key=lambda f: f.started_at)
        else:
            self.clear(None, now)
            self.history = []

    # --- 呼び出しごとの判定 ---

    def match(self, path: str) -> Fault | None:
        """path に効く障害。いちばん長く一致する target を選び、* はいちばん弱い。"""
        best: Fault | None = None
        best_len = -1
        for target, fault in self._active.items():
            if target == "*":
                length = 0
            elif path.startswith(target):
                length = len(target)
            else:
                continue
            if length > best_len:
                best, best_len = fault, length
        return best

    def decide(self, path: str, now: int, mono: float) -> Decision | None:
        """呼び出しに効く障害を判定する。何もしないなら None。

        now は壁時計の epoch ミリ秒、mono は time.monotonic() の秒（ratelimit の窓に使う）。
        """
        if not self._active:
            return None
        self.expire(now)
        fault = self.match(path)
        if fault is None:
            return None
        mode = fault.mode
        if mode == "error":
            return Decision(fault, "error", status=fault.status or 503)
        if mode == "hang":
            if fault.ends_at is None:
                hold = HANG_MAX_SEC
            else:
                hold = min((fault.ends_at - now) / 1000, HANG_MAX_SEC)
            return Decision(fault, "hang", hold_sec=max(hold, 0.0))
        if mode == "slow":
            return Decision(fault, "slow", delay_ms=fault.delay_ms or 0)
        if mode == "flaky":
            assert fault.rng is not None and fault.fail_rate is not None
            if fault.rng.random() < fault.fail_rate:
                return Decision(fault, "error", status=fault.status or 503)
            return None
        if mode == "ratelimit":
            assert fault.rps is not None
            window = fault.window
            cutoff = mono - 1.0
            while window and window[0] <= cutoff:
                window.popleft()
            if len(window) >= fault.rps:
                return Decision(fault, "ratelimit")
            window.append(mono)
            return None
        return None

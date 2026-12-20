"""SQLite への書き込み役と読み出し。

書き込みは 1 本のスレッドにまとめ、0.5 秒か 500 件ごとにまとめてコミットする。
呼び出しの処理は待ち行列に入れるだけで、書き込みを待たない。
読み出しは呼び出しごとに別の接続を開く（WAL なので書き込みと並んで読める）。
"""

from __future__ import annotations

import csv
import io
import json
import logging
import queue
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterator

from .config import FLUSH_INTERVAL_SEC, FLUSH_MAX_ITEMS
from .models import EVENT_FIELDS, RequestEvent
from .util import iso_jst

logger = logging.getLogger("poc_mock.store")

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL,
    received_at INTEGER NOT NULL,      -- UTC の epoch ミリ秒
    responded_at INTEGER,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    path_template TEXT NOT NULL,
    source_ip TEXT,
    x_forwarded_for TEXT,
    status INTEGER,
    latency_ms REAL,
    fault TEXT,
    seq INTEGER,
    receipt_id TEXT,
    import_id TEXT,
    row_count INTEGER,
    duplicate INTEGER,
    out_of_order INTEGER,
    overlap INTEGER,
    body_bytes INTEGER,
    json_depth INTEGER,
    max_string_length INTEGER
);
CREATE INDEX IF NOT EXISTS requests_run_time ON requests (run_id, received_at);

CREATE TABLE IF NOT EXISTS registrations (
    run_id TEXT NOT NULL,
    reg_key TEXT NOT NULL,
    import_id TEXT,
    first_at INTEGER NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (run_id, reg_key)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS import_reports (
    id INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL,
    import_id TEXT,
    received_at INTEGER NOT NULL,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS import_reports_run_time ON import_reports (run_id, received_at);

CREATE TABLE IF NOT EXISTS faults (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    target TEXT NOT NULL,
    mode TEXT NOT NULL,
    params TEXT NOT NULL,
    started_at INTEGER NOT NULL,
    ended_at INTEGER
);
"""

INSERT_REQUEST = (
    "INSERT INTO requests (run_id, received_at, responded_at, method, path, path_template, source_ip,"
    " x_forwarded_for, status, latency_ms, fault, seq, receipt_id, import_id, row_count, duplicate,"
    " out_of_order, overlap, body_bytes, json_depth, max_string_length)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
UPSERT_REGISTRATION = (
    "INSERT INTO registrations (run_id, reg_key, import_id, first_at, count) VALUES (?, ?, ?, ?, 1)"
    " ON CONFLICT (run_id, reg_key) DO UPDATE SET count = count + 1"
)
INSERT_IMPORT_REPORT = "INSERT INTO import_reports (run_id, import_id, received_at, body) VALUES (?, ?, ?, ?)"
INSERT_FAULT = (
    "INSERT OR REPLACE INTO faults (id, run_id, target, mode, params, started_at, ended_at)"
    " VALUES (?, ?, ?, ?, ?, ?, NULL)"
)
UPDATE_FAULT_END = "UPDATE faults SET ended_at = ? WHERE id = ?"

SELECT_EVENTS = (
    "SELECT id, run_id, received_at, responded_at, method, path, path_template, source_ip, x_forwarded_for,"
    " status, latency_ms, fault, seq, receipt_id, import_id, row_count, duplicate, out_of_order, overlap,"
    " body_bytes, json_depth, max_string_length FROM requests WHERE run_id = ?"
)

_STOP = "stop"
_BARRIER = "barrier"
_REQUEST = "request"
_REGISTRATION = "registration"
_IMPORT_REPORT = "import_report"
_FAULT = "fault"

# 真偽値として出す列（SQLite では 0/1 で持つ）
_BOOL_COLUMNS = {16, 17, 18}
_TIME_COLUMNS = {2, 3}


def _prefix_clause(path_prefix: str | None) -> tuple[str, list[Any]]:
    # LIKE は大文字小文字を区別しないので、substr で前方一致を確かめる
    if not path_prefix:
        return "", []
    return " AND substr(path, 1, ?) = ?", [len(path_prefix), path_prefix]


def _event_values(row: tuple[Any, ...]) -> list[Any]:
    """SELECT_EVENTS の 1 行を、RequestEvent の項目の値（JSON に出す形）にする。"""
    values = list(row)
    for i in _TIME_COLUMNS:
        values[i] = iso_jst(values[i])
    for i in _BOOL_COLUMNS:
        if values[i] is not None:
            values[i] = bool(values[i])
    return values


class Store:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._queue: queue.SimpleQueue = queue.SimpleQueue()
        self._thread: threading.Thread | None = None

    # --- 開く・閉じる ---

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10, check_same_thread=False)
        conn.execute("PRAGMA busy_timeout = 10000")
        return conn

    def open(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)
            conn.commit()
        finally:
            conn.close()
        self._thread = threading.Thread(target=self._run, name="poc-mock-writer", daemon=True)
        self._thread.start()

    def close(self, timeout: float = 30.0) -> None:
        """残りを書き込んでから書き込み役を止める。"""
        if self._thread is None:
            return
        self._queue.put((_STOP,))
        self._thread.join(timeout)
        if self._thread.is_alive():
            logger.error("書き込み役が %s 秒で止まりませんでした", timeout)
        self._thread = None

    # --- 書き込みの依頼（イベントループから呼ぶ。待たない） ---

    def add_request(self, ev: RequestEvent) -> None:
        self._queue.put((_REQUEST, ev.as_row()))

    def add_registration(self, run_id: str, reg_key: str, import_id: str, at: int) -> None:
        self._queue.put((_REGISTRATION, (run_id, reg_key, import_id, at)))

    def add_import_report(self, run_id: str, import_id: str, at: int, body: str) -> None:
        self._queue.put((_IMPORT_REPORT, (run_id, import_id, at, body)))

    def fault_started(self, fault: Any) -> None:
        params = json.dumps(fault.params(), ensure_ascii=False)
        self._queue.put(
            (_FAULT, (INSERT_FAULT, (fault.id, fault.run_id, fault.target, fault.mode, params, fault.started_at)))
        )

    def fault_ended(self, fault: Any) -> None:
        self._queue.put((_FAULT, (UPDATE_FAULT_END, (fault.ended_at, fault.id))))

    def flush(self, timeout: float = 10.0) -> bool:
        """それまでに依頼した分がコミットされるまで待つ（スレッドで呼ぶ）。"""
        if self._thread is None:
            return True
        done = threading.Event()
        self._queue.put((_BARRIER, done))
        return done.wait(timeout)

    # --- 書き込み役 ---

    def _run(self) -> None:
        conn = self._connect()
        requests: list[tuple] = []
        registrations: list[tuple] = []
        reports: list[tuple] = []
        fault_ops: list[tuple[str, tuple]] = []
        first_at: float | None = None

        def commit() -> None:
            nonlocal first_at
            if not (requests or registrations or reports or fault_ops):
                first_at = None
                return
            try:
                with conn:
                    for sql, params in fault_ops:
                        conn.execute(sql, params)
                    if requests:
                        conn.executemany(INSERT_REQUEST, requests)
                    if registrations:
                        conn.executemany(UPSERT_REGISTRATION, registrations)
                    if reports:
                        conn.executemany(INSERT_IMPORT_REPORT, reports)
            except sqlite3.Error:
                logger.exception(
                    "SQLite への書き込みに失敗しました（requests %d 件、registrations %d 件を捨てます）",
                    len(requests),
                    len(registrations),
                )
            requests.clear()
            registrations.clear()
            reports.clear()
            fault_ops.clear()
            first_at = None

        try:
            while True:
                timeout = None
                if first_at is not None:
                    timeout = max(0.0, first_at + FLUSH_INTERVAL_SEC - time.monotonic())
                try:
                    item = self._queue.get(timeout=timeout)
                except queue.Empty:
                    commit()
                    continue
                kind = item[0]
                if kind == _STOP:
                    commit()
                    return
                if kind == _BARRIER:
                    commit()
                    item[1].set()
                    continue
                if kind == _REQUEST:
                    requests.append(item[1])
                elif kind == _REGISTRATION:
                    registrations.append(item[1])
                elif kind == _IMPORT_REPORT:
                    reports.append(item[1])
                elif kind == _FAULT:
                    fault_ops.append(item[1])
                if first_at is None:
                    first_at = time.monotonic()
                pending = len(requests) + len(registrations) + len(reports) + len(fault_ops)
                if pending >= FLUSH_MAX_ITEMS or time.monotonic() - first_at >= FLUSH_INTERVAL_SEC:
                    commit()
        finally:
            conn.close()

    # --- 読み出し（スレッドで呼ぶ） ---

    def count(self, table: str, run_id: str) -> int:
        assert table in ("requests", "registrations", "import_reports", "faults")
        conn = self._connect()
        try:
            return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE run_id = ?", (run_id,)).fetchone()[0]
        finally:
            conn.close()

    def run_exists(self, run_id: str) -> bool:
        conn = self._connect()
        try:
            return conn.execute("SELECT 1 FROM requests WHERE run_id = ? LIMIT 1", (run_id,)).fetchone() is not None
        finally:
            conn.close()

    def timeline(self, run_id: str, path_prefix: str | None, bucket_sec: int) -> list[dict[str, Any]]:
        bucket_ms = bucket_sec * 1000
        clause, params = _prefix_clause(path_prefix)
        sql = (
            "SELECT received_at / ? AS b, status, COUNT(*) FROM requests WHERE run_id = ?"
            + clause
            + " GROUP BY b, status ORDER BY b"
        )
        conn = self._connect()
        try:
            rows = conn.execute(sql, [bucket_ms, run_id, *params]).fetchall()
        finally:
            conn.close()
        buckets: dict[int, dict[str, Any]] = {}
        for b, status, n in rows:
            bucket = buckets.get(b)
            if bucket is None:
                bucket = buckets[b] = {"t": iso_jst(b * bucket_ms), "total": 0, "byStatus": {}}
            bucket["total"] += n
            if status is not None:
                bucket["byStatus"][str(status)] = n
        return [buckets[b] for b in sorted(buckets)]

    def import_reports(self, run_id: str) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT run_id, import_id, received_at, body FROM import_reports WHERE run_id = ?"
                " ORDER BY received_at, id",
                (run_id,),
            ).fetchall()
        finally:
            conn.close()
        return [
            {"runId": r, "importId": i, "receivedAt": iso_jst(at), "report": json.loads(body)}
            for r, i, at, body in rows
        ]

    def _iter_event_rows(self, run_id: str, path_prefix: str | None, batch: int = 1000) -> Iterator[list[Any]]:
        clause, params = _prefix_clause(path_prefix)
        sql = SELECT_EVENTS + clause + " ORDER BY received_at, id"
        conn = self._connect()
        try:
            cur = conn.execute(sql, [run_id, *params])
            while True:
                rows = cur.fetchmany(batch)
                if not rows:
                    return
                for row in rows:
                    yield _event_values(row)
        finally:
            conn.close()

    def iter_events_csv(self, run_id: str, path_prefix: str | None) -> Iterator[bytes]:
        """記録を CSV で少しずつ返す。1 行目は見出し。null は空、真偽値は true / false。"""
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(EVENT_FIELDS)
        count = 0
        for values in self._iter_event_rows(run_id, path_prefix):
            writer.writerow(
                ["" if v is None else ("true" if v is True else "false" if v is False else v) for v in values]
            )
            count += 1
            if count % 1000 == 0:
                yield buf.getvalue().encode("utf-8")
                buf.seek(0)
                buf.truncate(0)
        yield buf.getvalue().encode("utf-8")

    def iter_events_json(self, run_id: str, path_prefix: str | None) -> Iterator[bytes]:
        """記録を JSON の配列で少しずつ返す。"""
        yield b"["
        first = True
        chunk: list[str] = []
        for values in self._iter_event_rows(run_id, path_prefix):
            text = json.dumps(dict(zip(EVENT_FIELDS, values)), ensure_ascii=False, separators=(",", ":"))
            chunk.append(text if first else "," + text)
            first = False
            if len(chunk) >= 1000:
                yield "".join(chunk).encode("utf-8")
                chunk.clear()
        chunk.append("]")
        yield "".join(chunk).encode("utf-8")

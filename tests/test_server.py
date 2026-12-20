"""本物の uvicorn で `python -m poc_mock` を動かして確かめる（6.1 の SIGTERM、hang の切断、再起動、6.2 の速さ）。"""

from __future__ import annotations

import http.client
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import SHIM_DIR, USING_SHIM
from poc_mock.models import RequestEvent
from poc_mock.stats import RunState, endpoint_group

SRC_DIR = Path(__file__).resolve().parents[1] / "src"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.port = _free_port()
        self.proc: subprocess.Popen | None = None

    def start(self) -> None:
        env = dict(os.environ)
        paths = [str(SRC_DIR)] + ([str(SHIM_DIR)] if USING_SHIM else [])
        env.update(PYTHONPATH=os.pathsep.join(paths), PORT=str(self.port), HOST="127.0.0.1",
                   DATA_DIR=str(self.data_dir), LOG_LEVEL="warning")
        self.proc = subprocess.Popen([sys.executable, "-m", "poc_mock"], env=env)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                if self.request("GET", "/health")[0] == 200:
                    return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("poc-mock が起動しませんでした")

    def request(self, method: str, path: str, body: object = None) -> tuple[int, dict, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            data = None if body is None else json.dumps(body).encode()
            headers = {} if body is None else {"Content-Type": "application/json"}
            conn.request(method, path, body=data, headers=headers)
            r = conn.getresponse()
            return r.status, dict(r.getheaders()), r.read()
        finally:
            conn.close()

    def stop(self, sig: int = signal.SIGTERM) -> int:
        assert self.proc is not None
        self.proc.send_signal(sig)
        code = self.proc.wait(timeout=30)
        self.proc = None
        return code


@pytest.fixture
def server(tmp_path: Path):
    srv = Server(tmp_path / "data")
    srv.start()
    yield srv
    if srv.proc is not None:
        srv.proc.kill()
        srv.proc.wait()


def _count(db: Path, run_id: str) -> int:
    conn = sqlite3.connect(db)
    try:
        return conn.execute("SELECT COUNT(*) FROM requests WHERE run_id = ?", (run_id,)).fetchone()[0]
    finally:
        conn.close()


def test_sigterm_flushes_and_restart_keeps_records(server):
    status, headers, _ = server.request("POST", "/admin/reset", {"runId": "sig-1"})
    assert status == 200
    assert headers["x-mock-run-id"] == "sig-1"
    server.request("POST", "/admin/config", {"slowDelayMs": 0})
    for seq in range(1, 51):
        assert server.request("POST", "/slow/orders", {"seq": seq, "receiptId": f"r-{seq}"})[0] == 200
    # 0.5 秒のまとめを待たずに止める。uvicorn は片付けの後に SIGTERM を出し直して終わる
    # （systemd はこれを正常な停止と見なす）
    assert server.stop() in (0, -signal.SIGTERM)
    db = server.data_dir / "poc-mock.sqlite3"
    assert _count(db, "sig-1") == 50

    # 起動し直しても前の run の記録が読める
    server.start()
    status, _, body = server.request("GET", "/health")
    assert json.loads(body)["runId"] == "default"
    status, _, body = server.request("GET", "/admin/events?runId=sig-1&format=json")
    assert status == 200
    assert [e["seq"] for e in json.loads(body)] == list(range(1, 51))


def test_hang_client_gives_up(server):
    server.request("POST", "/admin/reset", {"runId": "hang-1"})
    server.request("POST", "/admin/fault", {"target": "/slow/orders", "mode": "hang", "durationSec": 30})
    body = json.dumps({"seq": 1, "receiptId": "r-1"}).encode()
    sock = socket.create_connection(("127.0.0.1", server.port))
    sock.sendall(
        b"POST /slow/orders HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
        + f"Content-Length: {len(body)}\r\n\r\n".encode()
        + body
    )
    time.sleep(0.5)
    sock.close()  # 呼び出し元がタイムアウトであきらめた
    time.sleep(0.3)
    server.request("DELETE", "/admin/fault")
    _, _, raw = server.request("GET", "/admin/events?format=json")
    (ev,) = json.loads(raw)
    assert ev["fault"] == "hang"
    assert ev["status"] is None and ev["respondedAt"] is None
    assert ev["seq"] == 1 and ev["receiptId"] == "r-1"
    _, _, raw = server.request("GET", "/admin/stats")
    slow = json.loads(raw)["endpoints"]["/slow/orders"]
    assert slow["received"] == 1 and slow["byStatus"] == {}
    assert slow["latencyMs"]["max"] is None


def test_stats_with_half_a_million_records_is_fast():
    run = RunState("perf", 0)
    groups = ["/slow/orders", "/bulk/registrations", "/orders/v1/orders"]
    for i in range(500_000):
        path = groups[i % 3]
        ev = RequestEvent(run_id="perf", received_at=i, method="GET", path=path, path_template=path,
                          source_ip="10.0.0.1", x_forwarded_for=None, status=200, latency_ms=float(i % 250),
                          duplicate=False, row_count=100)
        run.observe(ev, endpoint_group(path))
    start = time.perf_counter()
    payload = run.to_json(0, {}, [], [])
    elapsed = time.perf_counter() - start
    assert payload["endpoints"]["/slow/orders"]["received"] == 166_667
    assert elapsed < 1.0, elapsed

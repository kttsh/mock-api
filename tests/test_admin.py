"""T-13、T-15 と、共通の決まり（ヘッダー、記録の対象、エラーの形、/admin の検査）。"""

from __future__ import annotations

import csv
import io
import sqlite3

import pytest

from poc_mock.models import EVENT_FIELDS


def _sqlite_count(mock, sql: str, *params) -> int:
    conn = sqlite3.connect(mock.settings.db_path)
    try:
        return conn.execute(sql, params).fetchone()[0]
    finally:
        conn.close()


# --- 共通の決まり ---


def test_headers_on_every_response(mock):
    seqs = []
    for path in ("/health", "/admin/stats", "/orders/v1/orders/SO-2026-000001", "/nowhere"):
        r = mock.client.get(path)
        assert r.headers["x-mock-run-id"] == "default"
        seqs.append(int(r.headers["x-mock-seq"]))
    assert seqs == sorted(seqs) and len(set(seqs)) == 4
    r = mock.client.post("/admin/reset", json={"runId": "h-1"})
    assert r.headers["x-mock-run-id"] == "h-1"


def test_health(mock):
    body = mock.client.get("/health").json()
    assert body["status"] == "ok" and body["version"] == "1.0.0" and body["runId"] == "default"
    assert isinstance(body["uptimeSec"], int)


def test_health_and_admin_are_not_recorded(mock):
    run_id = mock.reset()
    mock.client.get("/health")
    mock.client.get("/admin/stats")
    mock.client.get("/nowhere")
    events = mock.events(runId=run_id)
    assert [e["path"] for e in events] == ["/nowhere"]
    assert events[0]["status"] == 404


def test_unknown_path_and_method(mock):
    r = mock.client.get("/nowhere")
    assert r.status_code == 404
    assert r.json() == {"error": {"code": "NOT_FOUND", "message": "そのパスはありません。"}}
    r = mock.client.get("/slow/orders")
    assert r.status_code == 405
    assert r.json()["error"]["code"] == "METHOD_NOT_ALLOWED"
    r = mock.client.delete("/orders/v1/orders")
    assert r.status_code == 405
    assert r.json()["code"] == "METHOD_NOT_ALLOWED"


def test_records_source_and_forwarded_for(mock):
    run_id = mock.reset()
    mock.client.get("/orders/v1/orders/SO-2026-000001", headers={"X-Forwarded-For": "10.1.2.3"})
    (ev,) = mock.events(runId=run_id)
    assert ev["xForwardedFor"] == "10.1.2.3"
    assert ev["sourceIp"]
    assert ev["pathTemplate"] == "/orders/v1/orders/{orderId}"
    assert ev["receivedAt"].endswith("+09:00") and ev["respondedAt"].endswith("+09:00")
    assert ev["bodyBytes"] is None and ev["fault"] is None


# --- /admin の検査 ---


@pytest.mark.parametrize(
    "body",
    [None, {}, {"runId": ""}, {"runId": "-bad"}, {"runId": "a" * 81}, {"runId": "ok", "keepFaults": "no"},
     {"runId": "日本語"}],
)
def test_reset_validation(mock, body):
    r = mock.client.post("/admin/reset", json=body) if body is not None else mock.client.post("/admin/reset")
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "INVALID"


@pytest.mark.parametrize("body", [{"slowDelayMs": -1}, {"bulkDelayMs": "50"}, {"acceptPoison": 1}, {"slowDelay": 1}])
def test_config_validation(mock, body):
    r = mock.client.post("/admin/config", json=body)
    assert r.status_code == 400


def test_config_patch_and_reset_defaults(mock):
    r = mock.client.post("/admin/config", json={"slowDelayMs": 5})
    assert r.json() == {"slowDelayMs": 5, "bulkDelayMs": 50, "acceptPoison": False}
    mock.fault(target="/slow/orders", mode="error")
    mock.reset(keep_faults=True)
    assert mock.stats()["config"]["slowDelayMs"] == 5
    assert len(mock.stats()["faultsActive"]) == 1
    # 引き継いだ障害は新しい run の履歴にも出る
    assert len(mock.stats()["faultHistory"]) == 1
    mock.reset(keep_faults=False)
    stats = mock.stats()
    assert stats["config"] == {"slowDelayMs": 200, "bulkDelayMs": 50, "acceptPoison": False}
    assert stats["faultsActive"] == [] and stats["faultHistory"] == []


@pytest.mark.parametrize("params", [{"bucketSec": 0}, {"bucketSec": 3601}, {"bucketSec": "x"}])
def test_timeline_validation(mock, params):
    assert mock.client.get("/admin/timeline", params=params).status_code == 400


def test_events_validation(mock):
    assert mock.client.get("/admin/events", params={"format": "xml"}).status_code == 400
    r = mock.client.get("/admin/events", params={"runId": "never-used"})
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "NOT_FOUND"


# --- T-13 reset ---


def test_reset_changes_run_and_keeps_old_records(mock):
    old = mock.reset("run-old", slowDelayMs=0)
    for seq in range(1, 4):
        mock.slow(seq)
    assert mock.stats()["endpoints"]["/slow/orders"]["received"] == 3

    r = mock.client.post("/admin/reset", json={"runId": "run-new"})
    assert r.status_code == 200
    body = r.json()
    assert body["runId"] == "run-new" and body["previousRunId"] == old and body["keepFaults"] is False
    stats = mock.stats()
    assert stats["runId"] == "run-new"
    assert stats["since"] == body["since"]
    slow = stats["endpoints"]["/slow/orders"]
    assert slow["received"] == 0 and slow["byStatus"] == {} and slow["okUnique"] == 0
    assert slow["firstAt"] is None
    assert slow["latencyMs"] == {"p50": None, "p95": None, "p99": None, "max": None}
    assert stats["endpoints"]["/bulk/registrations"]["calls"] == 0
    assert stats["endpoints"]["/orders/v1"]["received"] == 0
    assert stats["importReports"] == 0

    old_events = mock.events(runId=old)
    assert [e["seq"] for e in old_events] == [1, 2, 3]
    assert all(e["runId"] == old for e in old_events)
    assert mock.events() == []
    # 同じ receiptId でも、新しい run では二重にならない
    mock.client.post("/admin/config", json={"slowDelayMs": 0})
    assert mock.slow(1).json()["duplicate"] is False


def test_events_csv(mock):
    run_id = mock.reset(slowDelayMs=0)
    mock.slow(1, "6f1c9a52-3d1e-4b8f-9b0e-2a7d4c1e5f60")
    r = mock.client.get("/admin/events", params={"runId": run_id})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    rows = list(csv.reader(io.StringIO(r.text)))
    assert tuple(rows[0]) == EVENT_FIELDS
    record = dict(zip(rows[0], rows[1]))
    assert record["path"] == "/slow/orders" and record["status"] == "200"
    assert record["duplicate"] == "false" and record["overlap"] == "false" and record["importId"] == ""
    assert record["jsonDepth"] == "1" and record["maxStringLength"] == "36"


def test_timeline(mock):
    mock.reset(slowDelayMs=0)
    mock.fault(target="/slow/orders", mode="error", status=503)
    mock.slow(1)
    mock.slow(2)
    mock.client.delete("/admin/fault")
    mock.slow(3)
    mock.client.get("/orders/v1/orders/SO-2026-000001")
    buckets = mock.client.get("/admin/timeline", params={"path": "/slow/orders", "bucketSec": 60}).json()
    assert sum(b["total"] for b in buckets) == 3
    merged = {}
    for b in buckets:
        assert b["t"].endswith("+09:00")
        for code, n in b["byStatus"].items():
            merged[code] = merged.get(code, 0) + n
    assert merged == {"200": 1, "503": 2}
    everything = mock.client.get("/admin/timeline", params={"bucketSec": 3600}).json()
    assert sum(b["total"] for b in everything) == 4


# --- T-15 集計と SQLite の一致 ---


def test_stats_match_sqlite(mock):
    run_id = mock.reset(slowDelayMs=0, bulkDelayMs=0)
    for seq in range(1, 31):
        mock.slow(seq)
    mock.slow(5, "r-5")
    mock.slow(1, poison=True)
    for i in range(7):
        rows = [{"regKey": f"K-{i}-{j}", "itemCode": "PRD-10021", "siteCode": "TH-BKK", "qty": 1, "unitPrice": 1}
                for j in range(100)]
        mock.client.post("/bulk/registrations", json={"importId": f"imp-{i}", "rows": rows})
    for _ in range(40):
        mock.client.get("/orders/v1/orders", params={"limit": 50})
    mock.client.post("/orders/v1/orders", json={"a": 1})
    mock.client.post("/bulk/import-reports", json={"importId": "imp-0"})

    # 書き込みが追いつくのを待つ
    mock.state.store.flush()
    stats = mock.stats()
    ep = stats["endpoints"]

    def count(where: str) -> int:
        return _sqlite_count(mock, f"SELECT COUNT(*) FROM requests WHERE run_id = ? AND {where}", run_id)

    assert ep["/slow/orders"]["received"] == count("path = '/slow/orders'") == 32
    assert ep["/slow/orders"]["byStatus"]["200"] == count("path = '/slow/orders' AND status = 200")
    assert ep["/slow/orders"]["duplicates"] == count("path = '/slow/orders' AND duplicate = 1") == 1
    assert ep["/bulk/registrations"]["calls"] == count("path = '/bulk/registrations'") == 7
    assert ep["/orders/v1"]["received"] == count("substr(path, 1, 10) = '/orders/v1'") == 41
    assert ep["/bulk/registrations"]["distinctCreated"] == _sqlite_count(
        mock, "SELECT COUNT(*) FROM registrations WHERE run_id = ?", run_id
    ) == 700
    assert stats["importReports"] == _sqlite_count(
        mock, "SELECT COUNT(*) FROM import_reports WHERE run_id = ?", run_id
    ) == 1

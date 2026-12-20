"""T-8〜T-11：障害の注入。"""

from __future__ import annotations

import threading
import time

import pytest


# --- T-8 error ---


def test_error_fault_expires_automatically(mock):
    mock.reset(slowDelayMs=0)
    injected = mock.fault(target="/slow/orders", mode="error", status=503, durationSec=2)
    assert injected["mode"] == "error" and injected["status"] == 503 and injected["durationSec"] == 2
    assert injected["endsAt"] is not None

    r = mock.slow(1)
    assert r.status_code == 503
    assert r.json() == {"error": {"code": "FAULT_INJECTED", "message": "障害を注入しています。"}}
    assert len(mock.client.get("/admin/fault").json()["faults"]) == 1

    time.sleep(2.1)
    assert mock.slow(2).status_code == 200
    assert mock.client.get("/admin/fault").json() == {"faults": []}

    stats = mock.stats()
    assert stats["faultsActive"] == []
    (history,) = stats["faultHistory"]
    assert history["target"] == "/slow/orders" and history["mode"] == "error" and history["status"] == 503
    assert history["startedAt"] == injected["startedAt"]
    assert history["endedAt"] == injected["endsAt"]
    assert stats["endpoints"]["/slow/orders"]["byStatus"] == {"200": 1, "503": 1}

    events = mock.events(path="/slow/orders")
    assert [(e["status"], e["fault"]) for e in events] == [(503, "error"), (200, None)]
    # 注入で断った呼び出しでも、本文の seq と receiptId を記録する
    assert events[0]["seq"] == 1 and events[0]["receiptId"] == "r-1"


def test_fault_errors_under_orders_use_orders_shape(mock):
    mock.reset()
    mock.fault(target="/orders/v1", mode="error", status=500)
    r = mock.client.get("/orders/v1/orders/SO-2026-000001")
    assert r.status_code == 500
    assert r.json() == {"code": "FAULT_INJECTED", "message": "障害を注入しています。"}
    # /admin と /health には効かない
    assert mock.client.get("/health").status_code == 200


def test_wildcard_and_longest_target(mock):
    mock.reset(slowDelayMs=0)
    mock.fault(target="*", mode="error", status=502)
    mock.fault(target="/orders/v1/orders/SO-2026-000001", mode="error", status=500)
    assert mock.client.get("/orders/v1/orders/SO-2026-000001").status_code == 500
    assert mock.client.get("/orders/v1/orders/SO-2026-000002").status_code == 502
    assert mock.client.get("/nowhere").status_code == 502
    assert mock.client.get("/admin/stats").status_code == 200

    r = mock.client.delete("/admin/fault", params={"target": "*"})
    assert [f["target"] for f in r.json()["faults"]] == ["*"]
    assert mock.slow(1).status_code == 200
    r = mock.client.delete("/admin/fault")
    assert len(r.json()["faults"]) == 1
    assert mock.client.get("/orders/v1/orders/SO-2026-000001").status_code == 200


def test_reinject_replaces_and_none_clears(mock):
    mock.reset()
    mock.fault(target="/slow/orders", mode="error", status=503)
    mock.fault(target="/slow/orders", mode="error", status=500)
    (active,) = mock.client.get("/admin/fault").json()["faults"]
    assert active["status"] == 500 and active["endsAt"] is None and active["durationSec"] == 0
    cleared = mock.fault(target="/slow/orders", mode="none")
    assert cleared["status"] == 500 and cleared["endsAt"] is not None
    assert mock.client.get("/admin/fault").json() == {"faults": []}
    history = mock.stats()["faultHistory"]
    assert [h["status"] for h in history] == [503, 500]
    assert all(h["endedAt"] is not None for h in history)


@pytest.mark.parametrize(
    "body",
    [
        {"target": "/admin/stats", "mode": "error"},
        {"target": "/health", "mode": "error"},
        {"target": "slow", "mode": "error"},
        {"target": "/slow/orders", "mode": "explode"},
        {"target": "/slow/orders", "mode": "slow"},
        {"target": "/slow/orders", "mode": "flaky"},
        {"target": "/slow/orders", "mode": "flaky", "failRate": 1.5},
        {"target": "/slow/orders", "mode": "ratelimit"},
        {"target": "/slow/orders", "mode": "error", "status": 200},
        {"target": "/slow/orders", "mode": "error", "durationSec": -1},
        {"target": "/slow/orders", "mode": "error", "unknown": 1},
    ],
)
def test_bad_fault_requests(mock, body):
    r = mock.client.post("/admin/fault", json=body)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "INVALID"


# --- T-9 hang ---


def test_hang_is_not_counted_as_inflight(mock):
    mock.reset(slowDelayMs=0)
    mock.fault(target="/slow/orders", mode="hang", durationSec=2)
    results = {}

    def hung():
        start = time.monotonic()
        results["hung"] = mock.slow(1)
        results["hung_sec"] = time.monotonic() - start

    t = threading.Thread(target=hung)
    t.start()
    time.sleep(0.3)
    assert mock.state.slow_inflight == 0
    # 止めている呼び出しがあるまま障害を解き、別の呼び出しを送る
    mock.client.delete("/admin/fault", params={"target": "/slow/orders"})
    r = mock.slow(2)
    assert r.status_code == 200, r.text
    t.join()

    assert results["hung"].status_code == 504
    assert results["hung"].json() == {"error": {"code": "FAULT_HANG", "message": "応答を止めていました。"}}
    assert 1.5 <= results["hung_sec"] < 5
    s = mock.stats()["endpoints"]["/slow/orders"]
    assert s["overlaps"] == 0
    assert s["byStatus"] == {"200": 1, "504": 1}
    # hang で止めた呼び出しは処理時間に入れない
    assert s["latencyMs"]["max"] < 1000
    events = mock.events(path="/slow/orders")
    hung_event = next(e for e in events if e["fault"] == "hang")
    assert hung_event["status"] == 504 and hung_event["respondedAt"] is not None


# --- T-10 flaky ---


def test_flaky_fails_about_half(mock):
    mock.reset()
    mock.fault(target="/orders/v1", mode="flaky", status=503, failRate=0.5)
    codes = [mock.client.get("/orders/v1/orders/SO-2026-000001").status_code for _ in range(200)]
    failures = codes.count(503)
    assert 70 <= failures <= 130
    assert codes.count(200) == 200 - failures
    events = mock.events(path="/orders/v1")
    assert sum(1 for e in events if e["fault"] == "flaky") == failures


def test_flaky_is_reproducible(mock):
    def run_once():
        mock.reset()
        mock.fault(target="/orders/v1", mode="flaky", status=503, failRate=0.3)
        return [mock.client.get("/orders/v1/orders/SO-2026-000001").status_code for _ in range(50)]

    assert run_once() == run_once()


# --- T-11 ratelimit ---


def test_ratelimit_rejects_over_rps(mock):
    mock.reset()
    mock.fault(target="/orders/v1", mode="ratelimit", rps=5)
    start = time.monotonic()
    responses = [mock.client.get("/orders/v1/orders/SO-2026-000001") for _ in range(10)]
    assert time.monotonic() - start < 1.0
    limited = [r for r in responses if r.status_code == 429]
    assert 4 <= len(limited) <= 6
    assert limited[0].headers["retry-after"] == "1"
    assert limited[0].json() == {"code": "FAULT_RATELIMIT", "message": "呼び出しの上限を超えました。"}
    time.sleep(1.05)
    assert mock.client.get("/orders/v1/orders/SO-2026-000001").status_code == 200


# --- slow ---


def test_slow_fault_adds_delay(mock):
    mock.reset(slowDelayMs=0)
    mock.fault(target="/slow/orders", mode="slow", delayMs=300)
    r = mock.slow(1)
    assert r.status_code == 200
    mock.fault(target="/orders/v1", mode="slow", delayMs=200)
    mock.client.get("/orders/v1/orders/SO-2026-000001")
    s = mock.stats()["endpoints"]
    assert s["/slow/orders"]["latencyMs"]["max"] >= 300
    assert s["/orders/v1"]["latencyMs"]["max"] >= 200
    assert {e["fault"] for e in mock.events()} == {"slow"}


def test_slow_fault_on_slow_orders_counts_inside_processing(mock):
    """slow の待ちは /slow/orders の処理の中なので、その間に来た呼び出しは重なりになる。"""
    mock.reset(slowDelayMs=0)
    mock.fault(target="/slow/orders", mode="slow", delayMs=500)
    results = {}
    t = threading.Thread(target=lambda: results.setdefault("a", mock.slow(1)))
    t.start()
    time.sleep(0.15)
    second = mock.slow(2)
    t.join()
    assert second.status_code == 409
    assert results["a"].status_code == 200

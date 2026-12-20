"""T-4、T-5、T-6：/slow/orders。"""

from __future__ import annotations

import threading
import time


def _post_in_thread(mock, results, key, **kwargs):
    def run():
        results[key] = mock.slow(**kwargs)

    t = threading.Thread(target=run)
    t.start()
    return t


# --- T-4 重なり ---


def test_sequential_calls_have_no_overlap(mock):
    mock.reset(slowDelayMs=10)
    for seq in range(1, 11):
        r = mock.slow(seq)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["receiptId"] == f"r-{seq}" and body["seq"] == seq and body["duplicate"] is False
        assert body["processedAt"].endswith("+09:00")
    s = mock.stats()["endpoints"]["/slow/orders"]
    assert s["received"] == 10
    assert s["byStatus"] == {"200": 10}
    assert s["okUnique"] == 10
    assert s["overlaps"] == 0 and s["duplicates"] == 0 and s["outOfOrder"] == 0
    assert s["maxInflight"] == 1
    assert s["firstAt"] is not None and s["lastAt"] is not None
    assert s["latencyMs"]["p50"] >= 10


def test_two_concurrent_calls_overlap_once(mock):
    mock.reset(slowDelayMs=500)
    results = {}
    first = _post_in_thread(mock, results, "a", seq=1)
    time.sleep(0.15)
    second = _post_in_thread(mock, results, "b", seq=2)
    first.join()
    second.join()
    codes = sorted(r.status_code for r in results.values())
    assert codes == [200, 409]
    conflict = next(r for r in results.values() if r.status_code == 409)
    assert conflict.json() == {"error": {"code": "CONCURRENT", "message": "前の受注を処理している間は受け付けられません。"}}
    s = mock.stats()["endpoints"]["/slow/orders"]
    assert s["overlaps"] == 1
    assert s["maxInflight"] == 2
    assert s["byStatus"] == {"200": 1, "409": 1}
    # 重なりの後も、処理中の件数は 0 に戻る
    assert mock.state.slow_inflight == 0
    events = mock.events(path="/slow/orders")
    assert sorted(e["overlap"] for e in events) == [False, True]


# --- T-5 二重と順序の乱れ ---


def test_duplicate_receipt_is_counted(mock):
    mock.reset(slowDelayMs=0)
    assert mock.slow(1, "same").json()["duplicate"] is False
    r = mock.slow(2, "same")
    assert r.status_code == 200
    assert r.json()["duplicate"] is True
    s = mock.stats()["endpoints"]["/slow/orders"]
    assert s["duplicates"] == 1
    assert s["okUnique"] == 1
    assert s["outOfOrder"] == 0


def test_smaller_seq_is_out_of_order_but_duplicates_are_not(mock):
    mock.reset(slowDelayMs=0)
    mock.slow(1)
    mock.slow(3)
    mock.slow(2)  # 3 より小さい：順序の乱れ
    mock.slow(1, "r-1")  # 二重なので順序の乱れには数えない
    s = mock.stats()["endpoints"]["/slow/orders"]
    assert s["outOfOrder"] == 1
    assert s["duplicates"] == 1
    events = mock.events(path="/slow/orders")
    assert [(e["seq"], e["duplicate"], e["outOfOrder"]) for e in events] == [
        (1, False, False),
        (3, False, False),
        (2, False, True),
        (1, True, False),
    ]


# --- T-6 poison ---


def test_poison_is_rejected_unless_accept_poison(mock):
    mock.reset(slowDelayMs=0)
    r = mock.slow(1, poison=True)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "INVALID"

    assert mock.client.post("/admin/config", json={"acceptPoison": True}).json()["acceptPoison"] is True
    r = mock.slow(1, poison=True)
    assert r.status_code == 200
    s = mock.stats()["endpoints"]["/slow/orders"]
    assert s["byStatus"] == {"200": 1, "400": 1}
    assert s["okUnique"] == 1


def test_missing_fields_are_invalid(mock):
    mock.reset(slowDelayMs=0)
    for body in ({"seq": 1}, {"receiptId": "x"}, {"receiptId": "x", "seq": 0}, {"receiptId": "x", "seq": True},
                 {"receiptId": 5, "seq": 1}, [1, 2]):
        r = mock.client.post("/slow/orders", json=body)
        assert r.status_code == 400, body
        assert r.json()["error"]["code"] == "INVALID"
    r = mock.client.post("/slow/orders", content=b"not json")
    assert r.status_code == 400
    assert mock.state.slow_inflight == 0

"""T-1、T-2、T-3、T-12：受注照会（/orders/v1）。"""

from __future__ import annotations

import json

import pytest

from poc_mock.data import generate
from poc_mock.models import ORDER_STATUSES, SITES

ORDER_REQUIRED = ("orderId", "orderDate", "customerCode", "siteCode", "status")
LINE_REQUIRED = ("lineNo", "itemCode", "quantity", "unitPrice", "amount")


# --- T-1 一覧 ---


def test_list_default_and_required_fields(mock):
    r = mock.client.get("/orders/v1/orders")
    assert r.status_code == 200
    body = r.json()
    assert set(body) >= {"total", "limit", "offset", "items"}
    assert body["total"] == 2000
    assert body["limit"] == 50 and body["offset"] == 0
    assert len(body["items"]) == 50
    for order in body["items"]:
        for key in ORDER_REQUIRED:
            assert key in order
        assert order["siteCode"] in SITES
        assert order["status"] in ORDER_STATUSES
        assert order["currency"] == "JPY"


def test_list_filters_limit_offset(mock):
    params = {"from": "2026-12-01", "to": "2026-12-31", "siteCode": "JP-NGY", "status": "SHIPPED"}
    everything = mock.client.get("/orders/v1/orders", params={**params, "limit": 500}).json()
    assert 0 < everything["total"] < 2000
    assert len(everything["items"]) == everything["total"]
    for order in everything["items"]:
        assert "2026-12-01" <= order["orderDate"] <= "2026-12-31"
        assert order["siteCode"] == "JP-NGY"
        assert order["status"] == "SHIPPED"
        assert order["siteName"] == "名古屋工場"
        assert order["statusLabel"] == "出荷済み"

    page = mock.client.get("/orders/v1/orders", params={**params, "limit": 3, "offset": 2}).json()
    assert page["total"] == everything["total"]
    assert page["limit"] == 3 and page["offset"] == 2
    assert page["items"] == everything["items"][2:5]

    beyond = mock.client.get("/orders/v1/orders", params={**params, "offset": 10_000}).json()
    assert beyond["total"] == everything["total"] and beyond["items"] == []


def test_list_bounds_are_inclusive(mock):
    r = mock.client.get("/orders/v1/orders", params={"from": "2026-10-01", "to": "2026-10-01", "limit": 500})
    items = r.json()["items"]
    assert items and all(o["orderDate"] == "2026-10-01" for o in items)


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": 501},
        {"limit": "abc"},
        {"offset": -1},
        {"from": "2026/12/01"},
        {"to": "2026-13-01"},
        {"from": "20261201"},
        {"siteCode": "JP-XXX"},
        {"status": "shipped"},
    ],
)
def test_list_bad_parameters(mock, params):
    r = mock.client.get("/orders/v1/orders", params=params)
    assert r.status_code == 400
    body = r.json()
    # /orders/v1 の下のエラーは受注照会 API の形（error で包まない）
    assert body["code"] == "INVALID_PARAMETER"
    assert isinstance(body["message"], str) and body["message"]


# --- T-2 1 件と明細 ---


def test_get_order_and_lines(mock):
    first = mock.client.get("/orders/v1/orders", params={"limit": 1}).json()["items"][0]
    r = mock.client.get(f"/orders/v1/orders/{first['orderId']}")
    assert r.status_code == 200
    order = r.json()
    assert order == first
    for key in ORDER_REQUIRED:
        assert key in order

    r = mock.client.get(f"/orders/v1/orders/{first['orderId']}/lines")
    assert r.status_code == 200
    lines = r.json()
    assert 1 <= len(lines) <= 5
    for line in lines:
        for key in LINE_REQUIRED:
            assert key in line
        assert line["amount"] == line["quantity"] * line["unitPrice"]
        assert line["itemCode"][:4] in ("PRD-", "PRT-") and len(line["itemCode"]) == 9
    assert sum(line["amount"] for line in lines) == order["totalAmount"]


@pytest.mark.parametrize("suffix", ["", "/lines"])
def test_get_order_bad_and_missing(mock, suffix):
    r = mock.client.get(f"/orders/v1/orders/SO-26-1{suffix}")
    assert r.status_code == 400
    assert r.json()["code"] == "INVALID_PARAMETER"

    r = mock.client.get(f"/orders/v1/orders/SO-2026-999999{suffix}")
    assert r.status_code == 404
    assert r.json() == {"code": "NOT_FOUND", "message": "受注番号 SO-2026-999999 は見つかりません。"}


# --- T-3 同じ種なら同じデータ ---


def test_same_seed_same_data():
    a = generate(20261220)
    b = generate(20261220)
    assert a.orders == b.orders
    assert a.lines == b.lines
    c = generate(1)
    assert c.orders != a.orders


def test_generated_data_rules():
    book = generate(20261220)
    assert len(book.orders) == 2000
    assert len({o["customerCode"] for o in book.orders}) <= 40
    dates = [o["orderDate"] for o in book.orders]
    assert min(dates) >= "2026-10-01" and max(dates) <= "2027-01-31"
    ids = [o["orderId"] for o in book.orders]
    assert len(set(ids)) == 2000
    for o in book.orders:
        assert o["orderId"].startswith(f"SO-{o['orderDate'][:4]}-")
        assert sum(line["amount"] for line in book.lines[o["orderId"]]) == o["totalAmount"]
        assert "株式会社" in o["customerName"]
    assert {o["siteCode"] for o in book.orders} == set(SITES)
    assert {o["status"] for o in book.orders} == set(ORDER_STATUSES)


# --- T-12 POST /orders/v1/orders ---


def test_post_probe_records_depth_and_length(mock):
    run_id = mock.reset()
    payload = {"orderNo": "SO-2026-900001", "customer": {"code": "C-10001", "name": "株式会社サンプル精機"},
               "lines": [{"itemCode": "PRD-10021", "qty": 2}]}
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    r = mock.client.post("/orders/v1/orders", content=raw, headers={"content-type": "application/json"})
    assert r.status_code == 201
    assert r.json() == {"accepted": True, "bytes": len(raw), "depth": 3, "maxStringLength": 14}

    deep = {"a": [[["x" * 40]]]}
    r = mock.client.post("/orders/v1/orders", json=deep)
    assert r.status_code == 201
    assert r.json()["depth"] == 4 and r.json()["maxStringLength"] == 40

    events = mock.events(runId=run_id, path="/orders/v1/orders")
    assert [(e["jsonDepth"], e["maxStringLength"]) for e in events] == [(3, 14), (4, 40)]
    post = mock.stats()["endpoints"]["/orders/v1"]["post"]
    assert post == {"received": 2, "maxDepthSeen": 4, "maxStringLengthSeen": 40}


@pytest.mark.parametrize("body", [b"", b"not json", b"{\"a\": NaN}", b"{\"a\": 1"])
def test_post_probe_rejects_non_json(mock, body):
    r = mock.client.post("/orders/v1/orders", content=body, headers={"content-type": "application/json"})
    assert r.status_code == 400
    assert r.json()["code"] == "INVALID_JSON"


def test_post_probe_too_large(mock):
    big = b'{"s":"' + b"x" * (1024 * 1024) + b'"}'
    r = mock.client.post("/orders/v1/orders", content=big, headers={"content-type": "application/json"})
    assert r.status_code == 413
    assert r.json()["code"] == "PAYLOAD_TOO_LARGE"


def test_post_probe_very_deep_json_is_not_a_crash(mock):
    deep = b"[" * 100_000 + b"]" * 100_000
    r = mock.client.post("/orders/v1/orders", content=deep, headers={"content-type": "application/json"})
    assert r.status_code == 400

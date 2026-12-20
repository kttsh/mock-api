"""T-7、T-14：/bulk/registrations と /bulk/import-reports。"""

from __future__ import annotations

import pytest


def _rows(n: int, prefix: str = "R-F1A", start: int = 1) -> list[dict]:
    return [
        {"regKey": f"{prefix}-{i:06d}", "itemCode": "PRD-10021", "siteCode": "JP-TKY", "qty": 3, "unitPrice": 48000}
        for i in range(start, start + n)
    ]


# --- T-7 ---


def test_bulk_created_then_duplicate(mock):
    mock.reset(bulkDelayMs=0)
    rows = _rows(100)
    r = mock.client.post("/bulk/registrations", json={"importId": "imp-1", "rows": rows})
    assert r.status_code == 200
    body = r.json()
    assert body["importId"] == "imp-1"
    assert (body["received"], body["created"], body["duplicate"], body["rejected"], body["invalid"]) == (100, 100, 0, 0, 0)
    assert body["results"][0] == {"regKey": "R-F1A-000001", "status": "created"}

    r = mock.client.post("/bulk/registrations", json={"importId": "imp-1", "rows": rows})
    body = r.json()
    assert body["duplicate"] == 100 and body["created"] == 0
    s = mock.stats()["endpoints"]["/bulk/registrations"]
    assert s["calls"] == 2
    assert s["byStatus"] == {"200": 2}
    assert s["rows"] == {"received": 200, "created": 100, "duplicate": 100, "rejected": 0, "invalid": 0}
    assert s["distinctCreated"] == 100
    assert s["maxRowsPerCall"] == 100


def test_bulk_too_many_rows(mock):
    mock.reset(bulkDelayMs=0)
    r = mock.client.post("/bulk/registrations", json={"importId": "imp-1", "rows": _rows(101)})
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "TOO_MANY_ROWS"
    assert mock.stats()["endpoints"]["/bulk/registrations"]["maxRowsPerCall"] == 101


@pytest.mark.parametrize(
    "body",
    [{"importId": "imp-1", "rows": []}, {"importId": "imp-1"}, {"rows": [{}]}, {"importId": "", "rows": [{}]}, [1]],
)
def test_bulk_bad_request(mock, body):
    r = mock.client.post("/bulk/registrations", json=body)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "INVALID"


def test_bulk_rejected_and_invalid_rows(mock):
    mock.reset(bulkDelayMs=0)
    good = _rows(1)[0]
    rows = [
        {**good, "regKey": "K-1"},
        {**good, "regKey": "K-2", "itemCode": "X-UNKNOWN-0007"},
        {**good, "regKey": "K-3", "qty": "3"},
        {**good, "regKey": "K-4", "qty": 0},
        {**good, "regKey": "K-5", "unitPrice": -1},
        {**good, "regKey": "K-6", "siteCode": "JP-XXX"},
        {**good, "regKey": ""},
        {**good, "regKey": "K-8", "itemCode": ""},
        "not an object",
        {**good, "regKey": "K-1"},  # 同じ要求の中の二重
        {**good, "regKey": "K-11", "unitPrice": 0.5},
        # X-UNKNOWN- の判定は形の判定より先
        {"regKey": "K-12", "itemCode": "X-UNKNOWN-1", "qty": "bad"},
    ]
    r = mock.client.post("/bulk/registrations", json={"importId": "imp-2", "rows": rows})
    assert r.status_code == 200
    body = r.json()
    assert [x["status"] for x in body["results"]] == [
        "created", "rejected", "invalid", "invalid", "invalid", "invalid", "invalid", "invalid", "invalid",
        "duplicate", "created", "rejected",
    ]
    assert body["results"][1] == {"regKey": "K-2", "status": "rejected", "reason": "品目マスタにない"}
    assert body["results"][2]["reason"] == "qty が 1 以上の整数でない"
    assert body["results"][8]["regKey"] is None
    assert (body["created"], body["duplicate"], body["rejected"], body["invalid"]) == (2, 1, 2, 7)
    assert mock.stats()["endpoints"]["/bulk/registrations"]["distinctCreated"] == 2


def test_bulk_registrations_are_stored(mock):
    run_id = mock.reset(bulkDelayMs=0)
    mock.client.post("/bulk/registrations", json={"importId": "imp-3", "rows": _rows(5)})
    mock.client.post("/bulk/registrations", json={"importId": "imp-4", "rows": _rows(2)})
    mock.state.store.flush()
    import sqlite3

    conn = sqlite3.connect(mock.settings.db_path)
    rows = conn.execute(
        "SELECT reg_key, import_id, count FROM registrations WHERE run_id = ? ORDER BY reg_key", (run_id,)
    ).fetchall()
    conn.close()
    assert rows[0] == ("R-F1A-000001", "imp-3", 2)
    assert rows[4] == ("R-F1A-000005", "imp-3", 1)
    assert len(rows) == 5


# --- T-14 ---


def test_import_report_roundtrip(mock):
    run_id = mock.reset()
    report = {"importId": "imp-9", "totalRecords": 50000, "successfulRecords": 49975, "failedRecords": 25,
              "unknownField": {"keep": ["me"]}}
    r = mock.client.post("/bulk/import-reports", json=report)
    assert r.status_code == 201
    assert r.json() == {"accepted": True, "importId": "imp-9", "runId": run_id}
    assert mock.client.post("/bulk/import-reports", json={"importId": "imp-10"}).status_code == 201
    assert mock.client.post("/bulk/import-reports", json={"totalRecords": 1}).status_code == 400

    r = mock.client.get("/admin/import-reports")
    assert r.status_code == 200
    listed = r.json()
    assert [x["importId"] for x in listed] == ["imp-9", "imp-10"]
    assert listed[0]["runId"] == run_id
    assert listed[0]["report"] == report
    assert listed[0]["receivedAt"].endswith("+09:00")
    assert mock.stats()["importReports"] == 2

    other = mock.reset()
    assert mock.client.get("/admin/import-reports").json() == []
    assert len(mock.client.get("/admin/import-reports", params={"runId": run_id}).json()) == 2
    assert other != run_id

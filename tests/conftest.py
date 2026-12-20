from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any, Iterator

import pytest

SHIM_DIR = Path(__file__).parent / "shim"

try:
    import fastapi  # noqa: F401

    USING_SHIM = False
except ModuleNotFoundError:
    sys.path.insert(0, str(SHIM_DIR))
    USING_SHIM = True

from starlette.testclient import TestClient  # noqa: E402

from poc_mock.config import Settings  # noqa: E402
from poc_mock.main import create_app  # noqa: E402


def pytest_report_header(config: pytest.Config) -> str:
    if USING_SHIM:
        return "fastapi: 入っていないため tests/shim の代わり（Starlette）で試験する"
    import fastapi as real

    return f"fastapi: {real.__version__}"


class Mock:
    """試験から使う、モックへの呼び出しの小さな包み。"""

    def __init__(self, client: TestClient, app: Any, settings: Settings) -> None:
        self.client = client
        self.app = app
        self.settings = settings

    @property
    def state(self) -> Any:
        return self.app.state.mock

    def reset(self, run_id: str | None = None, keep_faults: bool = False, **config: Any) -> str:
        run_id = run_id or f"t-{uuid.uuid4().hex[:12]}"
        r = self.client.post("/admin/reset", json={"runId": run_id, "keepFaults": keep_faults})
        assert r.status_code == 200, r.text
        if config:
            r = self.client.post("/admin/config", json=config)
            assert r.status_code == 200, r.text
        return run_id

    def stats(self) -> dict[str, Any]:
        r = self.client.get("/admin/stats")
        assert r.status_code == 200, r.text
        return r.json()

    def fault(self, **body: Any) -> dict[str, Any]:
        r = self.client.post("/admin/fault", json=body)
        assert r.status_code == 200, r.text
        return r.json()

    def events(self, **params: Any) -> list[dict[str, Any]]:
        r = self.client.get("/admin/events", params={"format": "json", **params})
        assert r.status_code == 200, r.text
        return r.json()

    def slow(self, seq: int, receipt_id: str | None = None, **extra: Any) -> Any:
        body = {"runId": "t", "seq": seq, "receiptId": receipt_id or f"r-{seq}", "orderNo": "SO-2026-900001"}
        body.update(extra)
        return self.client.post("/slow/orders", json=body)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "data")


@pytest.fixture
def mock(settings: Settings) -> Iterator[Mock]:
    app = create_app(settings)
    with TestClient(app) as client:
        yield Mock(client, app, settings)

"""環境変数から読む設定と、要件書で決まっている定数。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

# 要件書で決まっている値
DEFAULT_SEED = 20261220
DEFAULT_SLOW_DELAY_MS = 200
DEFAULT_BULK_DELAY_MS = 50
HANG_MAX_SEC = 120.0
FLUSH_INTERVAL_SEC = 0.5
FLUSH_MAX_ITEMS = 500
ORDERS_POST_MAX_BYTES = 1024 * 1024
BULK_MAX_ROWS = 100
DEFAULT_RUN_ID = "default"
DB_FILE_NAME = "poc-mock.sqlite3"


class SettingsError(ValueError):
    """環境変数の値が正しくない。"""


def _env_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name, "").strip()
    if raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        raise SettingsError(f"{name} は整数にしてください（今の値: {raw!r}）") from None


def _env_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name, "").strip().lower()
    if raw == "":
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise SettingsError(f"{name} は true か false にしてください（今の値: {raw!r}）")


@dataclass(frozen=True)
class Settings:
    host: str = "0.0.0.0"
    port: int = 8080
    seed: int = DEFAULT_SEED
    data_dir: Path = Path("/var/lib/poc-mock")
    access_log: bool = False
    log_level: str = "info"

    @property
    def db_path(self) -> Path:
        return self.data_dir / DB_FILE_NAME

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env
        port = _env_int(env, "PORT", 8080)
        if not 1 <= port <= 65535:
            raise SettingsError(f"PORT は 1〜65535 にしてください（今の値: {port}）")
        return cls(
            host=env.get("HOST", "").strip() or "0.0.0.0",
            port=port,
            seed=_env_int(env, "MOCK_SEED", DEFAULT_SEED),
            data_dir=Path(env.get("DATA_DIR", "").strip() or "/var/lib/poc-mock"),
            access_log=_env_bool(env, "ACCESS_LOG", False),
            log_level=(env.get("LOG_LEVEL", "").strip() or "info").lower(),
        )

"""`python -m poc_mock` で起動する。設定は環境変数から読む（README の「設定」）。"""

from __future__ import annotations

import logging
import sys

import uvicorn

from .config import Settings, SettingsError
from .main import create_app

# SIGTERM を受けてから、処理中の呼び出し（hang で止めているものを含む）を待つ秒数。
# 過ぎたら打ち切り、記録を書き込んでから終わる。systemd の TimeoutStopSec より短くする。
GRACEFUL_SHUTDOWN_SEC = 5


def main() -> None:
    try:
        settings = Settings.from_env()
    except SettingsError as exc:
        print(f"poc-mock: {exc}", file=sys.stderr)
        sys.exit(2)

    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("poc_mock").info(
        "start port=%s seed=%s data=%s access_log=%s", settings.port, settings.seed, settings.db_path, settings.access_log
    )
    uvicorn.run(
        create_app(settings),
        host=settings.host,
        port=settings.port,
        workers=1,  # /slow/orders の重なりをプロセスの中で数えるため 1 プロセスで動かす
        access_log=settings.access_log,
        log_level=settings.log_level,
        lifespan="on",
        # 送信元 IP は TCP の相手のまま記録し、X-Forwarded-For は別の列に残す
        proxy_headers=False,
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SEC,
    )


if __name__ == "__main__":
    main()

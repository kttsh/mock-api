"""FastAPI が入っていない環境で試験するための代わり。

tests/conftest.py が、本物の fastapi を import できないときだけ sys.path に足す。本物があればそちらを使う。
poc_mock が FastAPI から使うのは、FastAPI クラスの生成と add_api_route だけである
（state、router、add_middleware、add_exception_handler は Starlette のものをそのまま使う）。
各パスは Request だけを受け取るので、Starlette の Route でも同じ関数がそのまま動く。
"""

from __future__ import annotations

from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.routing import Route

IS_TEST_SHIM = True

__all__ = ["FastAPI", "Request", "IS_TEST_SHIM"]


class FastAPI(Starlette):
    def __init__(
        self,
        *,
        title: str | None = None,
        version: str | None = None,
        docs_url: str | None = None,
        redoc_url: str | None = None,
        openapi_url: str | None = None,
        lifespan: Any = None,
        **_ignored: Any,
    ) -> None:
        super().__init__(lifespan=lifespan)
        self.title = title
        self.version = version

    def add_api_route(self, path: str, endpoint: Any, *, methods: list[str] | None = None, **_ignored: Any) -> None:
        self.router.routes.append(Route(path, endpoint, methods=methods))

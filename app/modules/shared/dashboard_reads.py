from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request

from app.modules.shared.schemas import DashboardModel


class DashboardRead[T: DashboardModel]:
    def __init__(self) -> None:
        self._pending: dict[tuple[asyncio.AbstractEventLoop, FastAPI, bytes], asyncio.Future[T | None]] = {}

    async def run(self, request: Request, read: Callable[[], Awaitable[T]]) -> T:
        loop = asyncio.get_running_loop()
        key = (loop, request.app, request.scope["query_string"])
        while (pending := self._pending.get(key)) is not None:
            result = await asyncio.shield(pending)
            if result is not None:
                return result

        pending = loop.create_future()
        self._pending[key] = pending
        try:
            result = await read()
            pending.set_result(result)
            return result
        except Exception as exc:
            pending.set_exception(exc)
            pending.exception()
            raise
        finally:
            del self._pending[key]
            if not pending.done():
                pending.set_result(None)

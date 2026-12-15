from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable
from contextvars import Context
from functools import cached_property
from weakref import WeakSet

from sqlalchemy.pool import AsyncAdaptedQueuePool, ConnectionPoolEntry
from sqlalchemy.util.concurrency import greenlet_spawn
from sqlalchemy.util.queue import AsyncAdaptedQueue


def _load_trim() -> Callable[[int], int] | None:
    if sys.platform != "linux":
        return None
    try:
        import ctypes

        libc = ctypes.CDLL(None)
        if not hasattr(libc, "gnu_get_libc_version"):
            return None
        trim = libc.malloc_trim
        trim.argtypes = [ctypes.c_size_t]
        trim.restype = ctypes.c_int
        return trim
    except (AttributeError, ImportError, OSError):
        return None


_trim = _load_trim()
_pools: WeakSet[SQLiteBurstPool] = WeakSet()


class _BurstQueue(AsyncAdaptedQueue[ConnectionPoolEntry]):
    @cached_property
    def _queue(self) -> asyncio.Queue[ConnectionPoolEntry]:
        return asyncio.LifoQueue() if self.use_lifo else asyncio.Queue()


class SQLiteBurstPool(AsyncAdaptedQueuePool):
    _queue_class = _BurstQueue
    idle_seconds = 10.0
    _deadline = 0.0
    _retirement: asyncio.Task[None] | None = None
    _closing = False

    def _create_connection(self) -> ConnectionPoolEntry:
        _pools.add(self)
        return super()._create_connection()

    def _do_return_conn(self, record: ConnectionPoolEntry) -> None:
        super()._do_return_conn(record)
        if self.overflow() <= 0:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self.checkedout() >= self.size() or self._retirement is None:
            self._deadline = loop.time() + self.idle_seconds
        if self._retirement is None and self.checkedin() > self.size():
            self._retirement = loop.create_task(self._retire(), context=Context())

    async def _retire(self) -> None:
        loop = asyncio.get_running_loop()
        retired = False
        try:
            while self.checkedin() > self.size():
                delay = self._deadline - loop.time()
                if delay > 0:
                    await asyncio.sleep(delay)
                    continue
                record = self._pool.get(False)
                self._dec_overflow()
                self._closing = True
                try:
                    await greenlet_spawn(record.close)
                    retired = True
                finally:
                    self._closing = False
        finally:
            self._retirement = None
        if (
            retired
            and _trim is not None
            and not any(pool._closing or pool.checkedout() or pool.overflow() > 0 for pool in _pools)
        ):
            await asyncio.to_thread(_trim, 0)

    def dispose(self) -> None:
        if self._retirement is not None and not self._closing:
            self._retirement.cancel()
        super().dispose()

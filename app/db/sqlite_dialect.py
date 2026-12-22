from __future__ import annotations

import sqlite3
from typing import Any

from sqlalchemy.dialects import registry
from sqlalchemy.dialects.sqlite.aiosqlite import SQLiteDialect_aiosqlite
from sqlalchemy.engine import URL, make_url
from sqlalchemy.engine.interfaces import ConnectArgsType

from app.core.config.settings import get_settings


class AgentSQLiteDialect(SQLiteDialect_aiosqlite):
    supports_statement_cache = True

    def on_connect_url(self, url: URL) -> None:
        return None

    def create_connect_args(self, url: URL) -> ConnectArgsType:
        args, options = super().create_connect_args(url)
        initialize = super().on_connect_url(url)
        cache_kib = -1024 * get_settings().database_sqlite_cache_mib
        pragmas = (
            "PRAGMA synchronous=NORMAL;"
            "PRAGMA foreign_keys=ON;"
            "PRAGMA busy_timeout=30000;"
            "PRAGMA temp_store=MEMORY;"
            f"PRAGMA cache_size={cache_kib};"
        )
        if url.database and ":memory:" not in url.database:
            pragmas = f"PRAGMA journal_mode=WAL;{pragmas}PRAGMA mmap_size=268435456;"

        def _open(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            connection = sqlite3.Connection(*args, **kwargs)
            try:
                connection.executescript(pragmas).close()
                if initialize is not None:
                    initialize(connection)
            except BaseException:
                connection.close()
                raise
            return connection

        return args, {**options, "timeout": 30.0, "factory": _open}


registry.register("sqlite.agent_lb", __name__, "AgentSQLiteDialect")


def sqlite_url(url: str) -> URL:
    return make_url(url).set(drivername="sqlite+agent_lb")

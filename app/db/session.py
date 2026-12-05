from __future__ import annotations

import logging
import os
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, AsyncIterator, Awaitable, Callable, Protocol, TypeVar

import anyio
from anyio import to_thread
from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config.settings import get_settings
from app.db.sqlite_utils import SqliteIntegrityCheckMode, check_sqlite_integrity, sqlite_db_path_from_url

if TYPE_CHECKING:
    from app.db.migrate import MigrationRunResult, MigrationState

_settings = get_settings()

logger = logging.getLogger(__name__)

_SQLITE_BUSY_TIMEOUT_MS = 30_000
_SQLITE_BUSY_TIMEOUT_SECONDS = _SQLITE_BUSY_TIMEOUT_MS / 1000
_SQLITE_CACHE_SIZE_KIB = -65_536
_SQLITE_MMAP_SIZE_BYTES = 268_435_456


def _is_sqlite_url(url: str) -> bool:
    return url.startswith("sqlite+aiosqlite:///") or url.startswith("sqlite:///")


def _is_sqlite_memory_url(url: str) -> bool:
    return _is_sqlite_url(url) and ":memory:" in url


def _postgres_async_connect_args(url: str) -> dict[str, int] | None:
    if not url.startswith("postgresql+asyncpg://"):
        return None
    if not os.environ.get("AGENT_LB_TEST_DATABASE_URL"):
        return None
    return {"prepared_statement_cache_size": 0}


def _postgres_async_engine_kwargs(url: str, *, background: bool) -> dict[str, object]:
    connect_args = _postgres_async_connect_args(url)
    kwargs: dict[str, object] = {"connect_args": connect_args or {}}
    if os.environ.get("AGENT_LB_TEST_DATABASE_URL") and url.startswith("postgresql+asyncpg://"):
        kwargs["poolclass"] = NullPool
    else:
        kwargs["pool_size"] = _database_pool_size(background=background)
        kwargs["max_overflow"] = _database_max_overflow(background=background)
        kwargs["pool_timeout"] = _settings.database_pool_timeout_seconds
        kwargs["pool_use_lifo"] = True
        kwargs["pool_pre_ping"] = True
        kwargs["pool_recycle"] = min(300, _settings.database_pool_recycle_seconds)
    return kwargs


def _database_pool_size(*, background: bool) -> int:
    if background:
        return _settings.database_background_pool_size or _settings.database_pool_size
    return _settings.database_pool_size


def _database_max_overflow(*, background: bool) -> int:
    if background:
        if _settings.database_background_max_overflow is not None:
            return _settings.database_background_max_overflow
        return _settings.database_max_overflow
    return _settings.database_max_overflow


def _configure_sqlite_engine(engine: Engine, *, enable_wal: bool) -> None:
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection: sqlite3.Connection, _: object) -> None:
        cursor: sqlite3.Cursor = dbapi_connection.cursor()
        try:
            if enable_wal:
                cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
            cursor.execute("PRAGMA temp_store=MEMORY")
            cursor.execute(f"PRAGMA cache_size={_SQLITE_CACHE_SIZE_KIB}")
            if enable_wal:
                cursor.execute(f"PRAGMA mmap_size={_SQLITE_MMAP_SIZE_BYTES}")
        finally:
            cursor.close()


if _is_sqlite_url(_settings.database_url):
    is_sqlite_memory = _is_sqlite_memory_url(_settings.database_url)
    if is_sqlite_memory:
        engine = create_async_engine(
            _settings.database_url,
            echo=False,
            connect_args={"timeout": _SQLITE_BUSY_TIMEOUT_SECONDS},
        )
    else:
        engine = create_async_engine(
            _settings.database_url,
            echo=False,
            pool_size=_settings.database_pool_size,
            max_overflow=_settings.database_max_overflow,
            pool_timeout=_settings.database_pool_timeout_seconds,
            connect_args={"timeout": _SQLITE_BUSY_TIMEOUT_SECONDS},
        )
    _configure_sqlite_engine(engine.sync_engine, enable_wal=not is_sqlite_memory)
else:
    engine = create_async_engine(
        _settings.database_url,
        echo=False,
        **_postgres_async_engine_kwargs(_settings.database_url, background=False),
    )

SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

_background_engine: AsyncEngine | None = None
_background_session_factory: async_sessionmaker[AsyncSession] | None = None
_sqlite_writer_lock: anyio.Lock | None = None

_T = TypeVar("_T")


class _SqliteBackupCreator(Protocol):
    def __call__(self, source: Path, *, max_files: int) -> Path: ...


def _ensure_sqlite_dir(url: str) -> None:
    if not (url.startswith("sqlite+aiosqlite:") or url.startswith("sqlite:")):
        return

    marker = ":///"
    marker_index = url.find(marker)
    if marker_index < 0:
        return

    path = url[marker_index + len(marker) :]
    path = path.partition("?")[0]
    path = path.partition("#")[0]

    if not path or path == ":memory:":
        return

    Path(path).expanduser().parent.mkdir(parents=True, exist_ok=True)


def _startup_sqlite_check_mode(raw_mode: str) -> SqliteIntegrityCheckMode | None:
    if raw_mode == "off":
        return None
    return SqliteIntegrityCheckMode(raw_mode)


async def _shielded(awaitable: Awaitable[object]) -> None:
    with anyio.CancelScope(shield=True):
        await awaitable


async def _safe_rollback(session: AsyncSession) -> None:
    if not session.in_transaction():
        return
    try:
        await _shielded(session.rollback())
    except BaseException:
        return


async def _safe_close(session: AsyncSession) -> None:
    try:
        await _shielded(session.close())
    except BaseException:
        return


def _load_migration_entrypoints() -> tuple[
    Callable[[str], "MigrationState"],
    Callable[[str], Awaitable["MigrationRunResult"]],
    Callable[[str], tuple[str, ...]],
]:
    from app.db.migrate import check_schema_drift, inspect_migration_state, run_startup_migrations

    return inspect_migration_state, run_startup_migrations, check_schema_drift


def _load_sqlite_backup_creator() -> _SqliteBackupCreator:
    from app.db.backup import create_sqlite_pre_migration_backup

    return create_sqlite_pre_migration_backup


def background_engine() -> AsyncEngine | None:
    return _background_engine


def init_background_db(url: str | None = None) -> None:

    global _background_engine, _background_session_factory
    db_url = url or _settings.database_url

    if _is_sqlite_url(db_url):
        is_sqlite_memory = _is_sqlite_memory_url(db_url)
        if is_sqlite_memory:
            _background_engine = engine
            _background_session_factory = SessionLocal
            return
        _background_engine = create_async_engine(
            db_url,
            echo=False,
            pool_size=_database_pool_size(background=True),
            max_overflow=_database_max_overflow(background=True),
            pool_timeout=_settings.database_pool_timeout_seconds,
            connect_args={"timeout": _SQLITE_BUSY_TIMEOUT_SECONDS},
        )
        _configure_sqlite_engine(_background_engine.sync_engine, enable_wal=not is_sqlite_memory)
    elif (
        db_url == _settings.database_url
        and _settings.database_background_pool_size is None
        and _settings.database_background_max_overflow is None
    ):
        _background_engine = engine
        _background_session_factory = SessionLocal
        return
    else:
        _background_engine = create_async_engine(
            db_url,
            echo=False,
            **_postgres_async_engine_kwargs(db_url, background=True),
        )

    _background_session_factory = async_sessionmaker(_background_engine, expire_on_commit=False, class_=AsyncSession)


@asynccontextmanager
async def get_background_session() -> AsyncIterator[AsyncSession]:

    factory = _background_session_factory or SessionLocal
    session = factory()
    try:
        yield session
    except BaseException:
        await _safe_rollback(session)
        raise
    finally:
        if session.in_transaction():
            await _safe_rollback(session)
        await _safe_close(session)


@asynccontextmanager
async def sqlite_writer_section(session: AsyncSession) -> AsyncIterator[None]:

    global _sqlite_writer_lock
    if not _is_sqlite_url(_settings.database_url) or _is_sqlite_memory_url(_settings.database_url):
        yield
        return

    await session.connection()
    if _sqlite_writer_lock is None:
        _sqlite_writer_lock = anyio.Lock()
    async with _sqlite_writer_lock:
        yield


async def get_session() -> AsyncIterator[AsyncSession]:
    session = SessionLocal()
    try:
        yield session
    except BaseException:
        await _safe_rollback(session)
        raise
    finally:
        if session.in_transaction():
            await _safe_rollback(session)
        await _safe_close(session)


async def init_db() -> None:
    _ensure_sqlite_dir(_settings.database_url)
    sqlite_path = sqlite_db_path_from_url(_settings.database_url)
    if sqlite_path is not None:
        check_mode = _startup_sqlite_check_mode(_settings.database_sqlite_startup_check_mode)
        if check_mode is not None:
            integrity = check_sqlite_integrity(sqlite_path, mode=check_mode)
            if not integrity.ok:
                details = integrity.details or "unknown error"
                pragma_name = "quick_check" if check_mode == SqliteIntegrityCheckMode.QUICK else "integrity_check"
                logger.error(
                    "SQLite %s failed path=%s details=%s",
                    pragma_name,
                    sqlite_path,
                    details,
                )
                if "locked" in details.lower():
                    message = (
                        f"SQLite {pragma_name} failed for {sqlite_path} ({details}). "
                        "Another instance may be running. Stop it and retry."
                    )
                else:
                    message = (
                        f"SQLite {pragma_name} failed for {sqlite_path} ({details}). "
                        "The database appears corrupted or the filesystem is unhealthy. "
                        "Stop the app and run "
                        f'`python -m app.db.recover --db "{sqlite_path}" --replace` '
                        "or restore a backup from the same directory."
                    )
                raise RuntimeError(message)

    try:
        inspect_migration_state, run_startup_migrations, check_schema_drift = _load_migration_entrypoints()
    except ModuleNotFoundError as exc:
        if exc.name != "app.db.migrate":
            raise
        logger.exception("Failed to import migration entrypoint module=app.db.migrate")
        raise RuntimeError("Database migration entrypoint app.db.migrate is unavailable") from exc
    except ImportError as exc:
        logger.exception("Failed to import database migration entrypoints from app.db.migrate")
        raise RuntimeError("Database migration entrypoint app.db.migrate is invalid") from exc

    if not _settings.database_migrate_on_startup:
        migration_state = await to_thread.run_sync(
            lambda: inspect_migration_state(_settings.database_url),
        )
        if migration_state.needs_upgrade:
            current_revision = migration_state.current_revision or "none"
            message = (
                "Startup database migration is disabled but database schema is behind Alembic head "
                f"(current={current_revision}, head={migration_state.head_revision}). "
                "Run the dedicated migration job or `python -m app.db.migrate upgrade` before starting the app."
            )
            logger.error(message)
            raise RuntimeError(message)

        logger.info("Startup database migration is disabled and database schema is current")
        return

    existing_migration_state: MigrationState | None = None
    if sqlite_path is not None and sqlite_path.exists():
        existing_migration_state = await to_thread.run_sync(
            lambda: inspect_migration_state(_settings.database_url),
        )
        if _settings.database_sqlite_pre_migrate_backup_enabled and existing_migration_state.needs_upgrade:
            try:
                create_sqlite_pre_migration_backup = _load_sqlite_backup_creator()
            except ModuleNotFoundError as exc:
                if exc.name != "app.db.backup":
                    raise
                logger.exception("Failed to import SQLite backup module=app.db.backup")
                raise RuntimeError("SQLite backup module app.db.backup is unavailable") from exc

            backup_path = await to_thread.run_sync(
                lambda: create_sqlite_pre_migration_backup(
                    sqlite_path,
                    max_files=_settings.database_sqlite_pre_migrate_backup_max_files,
                ),
            )
            logger.info(
                "Created SQLite pre-migration backup path=%s target_revision=%s",
                backup_path,
                existing_migration_state.head_revision,
            )

    try:
        if existing_migration_state is not None and not existing_migration_state.needs_upgrade:
            current_revision = existing_migration_state.current_revision
        else:
            result = await run_startup_migrations(_settings.database_url)
            current_revision = result.current_revision
        if current_revision is not None:
            logger.info("Database migration complete revision=%s", current_revision)
        if _settings.database_validate_schema_drift_on_startup:
            drift = await to_thread.run_sync(lambda: check_schema_drift(_settings.database_url))
            if drift:
                drift_details = "; ".join(drift)
                raise RuntimeError(f"Schema drift detected after startup migrations: {drift_details}")
        else:
            logger.info("Skipped full startup schema drift comparison; migration revision validation remains enabled")
    except Exception:
        logger.exception("Failed to apply database migrations")
        if _settings.database_migrations_fail_fast:
            raise


async def close_db() -> None:
    await engine.dispose()
    if _background_engine is not None:
        await _background_engine.dispose()


async def analytics_work_mem(session: AsyncSession) -> None:
    bind = session.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        await session.execute(text("SET LOCAL work_mem = '256MB'"))

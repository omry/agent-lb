from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, event, pool

from app.core.config.settings import get_settings
from app.db.base import Base
from app.db.migration_url import to_sync_database_url
from app.db.models_trace import RequestContextParts
from app.db.oauth_models import OAuthFlow
from app.db.rollup_models import RequestLogDaily

assert RequestContextParts.metadata is Base.metadata
assert OAuthFlow.metadata is Base.metadata
assert RequestLogDaily.metadata is Base.metadata

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _sync_database_url() -> str:
    configured = config.get_main_option("sqlalchemy.url")
    if configured:
        return configured
    return to_sync_database_url(get_settings().database_url)


def run_migrations_offline() -> None:
    url = _sync_database_url()
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))

    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        render_as_batch=url.startswith("sqlite"),
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    section = config.get_section(config.config_ini_section, {})
    url = _sync_database_url()
    section["sqlalchemy.url"] = url

    connectable = engine_from_config(
        section,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        future=True,
    )
    if url.startswith("sqlite"):
        enable_wal = ":memory:" not in url

        @event.listens_for(connectable, "connect")
        def _set_migration_sqlite_pragmas(dbapi_connection, _: object) -> None:
            cursor = dbapi_connection.cursor()
            try:
                if enable_wal:
                    cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=NORMAL")
                cursor.execute("PRAGMA temp_store=MEMORY")
                cursor.execute("PRAGMA cache_size=-65536")
            finally:
                cursor.close()

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            render_as_batch=connection.dialect.name == "sqlite",
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

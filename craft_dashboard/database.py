"""Database connection and session management."""

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)


def timeout_server_settings(
    statement_timeout_ms: int, lock_timeout_ms: int
) -> dict[str, str]:
    """Translate millisecond timeouts into asyncpg `server_settings`.

    Args:
        statement_timeout_ms: Per-statement Postgres timeout in milliseconds;
            0 or negative omits it.
        lock_timeout_ms: Per-statement lock-wait timeout in milliseconds;
            0 or negative omits it.

    Returns:
        A dict suitable for asyncpg's `server_settings` connect argument.
        Postgres GUCs are string-valued even for integer settings.

    """
    server_settings: dict[str, str] = {}
    if statement_timeout_ms > 0:
        server_settings["statement_timeout"] = str(statement_timeout_ms)
    if lock_timeout_ms > 0:
        server_settings["lock_timeout"] = str(lock_timeout_ms)
    return server_settings


def get_engine(
    database_url: str,
    pool_size: int = 2,
    max_overflow: int = 3,
    pool_recycle: int = 300,
    pool_timeout: int = 30,
    statement_timeout_ms: int = 0,
    lock_timeout_ms: int = 0,
) -> AsyncEngine:
    """Create an async SQLAlchemy engine.

    Args:
        database_url: PostgreSQL connection URL with asyncpg driver.
        pool_size: Number of persistent connections in the pool.
        max_overflow: Number of connections allowed beyond pool_size.
        pool_recycle: Recycle connections older than this many seconds.
        pool_timeout: Seconds to wait before timing out on pool checkout.
        statement_timeout_ms: Per-statement Postgres timeout passed via
            asyncpg server_settings; 0 (the default) leaves Postgres's
            setting untouched.
        lock_timeout_ms: How long a statement may wait for a row or table
            lock, via asyncpg server_settings; 0 leaves Postgres untouched.

    Returns:
        An AsyncEngine instance.

    """
    connect_args: dict[str, dict[str, str]] = {}
    server_settings = timeout_server_settings(statement_timeout_ms, lock_timeout_ms)
    if server_settings and database_url.startswith("postgresql"):
        # Only asyncpg understands server_settings; a non-Postgres URL (test
        # doubles) would fail at connect time on the unknown kwarg.
        connect_args = {"server_settings": server_settings}

    return create_async_engine(
        database_url,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_recycle=pool_recycle,
        pool_timeout=pool_timeout,
        pool_pre_ping=True,
        connect_args=connect_args,
        echo=False,
    )


def get_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Create an async session factory bound to the given engine.

    Args:
        engine: The async SQLAlchemy engine.

    Returns:
        An async_sessionmaker that produces AsyncSession instances.

    """
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

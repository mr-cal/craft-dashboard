"""Tests for database connection management."""

import pytest
from craft_dashboard.database import (
    get_engine,
    get_session_factory,
    timeout_server_settings,
)
from sqlalchemy.ext.asyncio import create_async_engine


class TestGetEngine:
    """Tests for get_engine."""

    def test_creates_async_engine(self) -> None:
        """get_engine returns an AsyncEngine with the given URL."""
        engine = get_engine("postgresql+asyncpg://localhost/test_db")

        assert str(engine.url) == "postgresql+asyncpg://localhost/test_db"

    def test_engine_uses_pool_settings(self) -> None:
        """Engine has reasonable pool settings."""
        engine = get_engine("postgresql+asyncpg://localhost/test_db")

        assert engine.pool.size() == 2
        assert engine.pool._max_overflow == 3
        assert engine.pool._recycle == 300
        assert engine.pool.timeout() == 30

    def test_engine_custom_pool_settings(self) -> None:
        """get_engine honors custom pool parameters."""
        engine = get_engine(
            "postgresql+asyncpg://localhost/test_db",
            pool_size=4,
            max_overflow=6,
            pool_recycle=600,
            pool_timeout=15,
        )

        assert engine.pool.size() == 4
        assert engine.pool._max_overflow == 6
        assert engine.pool._recycle == 600
        assert engine.pool.timeout() == 15

    @pytest.mark.parametrize(
        ("statement_ms", "lock_ms", "expected"),
        [
            pytest.param(0, 0, {}, id="no-timeouts"),
            pytest.param(
                30_000, 0, {"statement_timeout": "30000"}, id="statement-only"
            ),
            pytest.param(0, 5_000, {"lock_timeout": "5000"}, id="lock-only"),
            pytest.param(
                30_000,
                5_000,
                {"statement_timeout": "30000", "lock_timeout": "5000"},
                id="both",
            ),
        ],
    )
    def test_engine_forwards_server_settings_to_asyncpg(
        self, mocker, statement_ms: int, lock_ms: int, expected: dict
    ) -> None:
        """Timeout settings reach asyncpg as string-valued server_settings."""
        fake = mocker.patch(
            "craft_dashboard.database.create_async_engine",
            wraps=create_async_engine,
        )

        get_engine(
            "postgresql+asyncpg://localhost/test_db",
            statement_timeout_ms=statement_ms,
            lock_timeout_ms=lock_ms,
        )

        assert fake.call_args.kwargs["connect_args"] == (
            {"server_settings": expected} if expected else {}
        )

    def test_non_postgres_url_never_receives_server_settings(self, mocker) -> None:
        """A non-Postgres URL drops server_settings instead of failing at connect."""
        # Mocked rather than wrapped: aiosqlite rejects the pool kwargs this
        # test's caller would pass, and the construction itself isn't what's
        # under test — only whether server_settings would reach the dialect.
        fake = mocker.patch("craft_dashboard.database.create_async_engine")

        get_engine(
            "sqlite+aiosqlite:///:memory:",
            statement_timeout_ms=30_000,
            lock_timeout_ms=5_000,
        )

        assert fake.call_args.kwargs["connect_args"] == {}


class TestTimeoutServerSettings:
    """Tests for timeout_server_settings."""

    def test_zero_disables_both(self) -> None:
        """Both zero means an empty server_settings dict."""
        assert timeout_server_settings(0, 0) == {}

    def test_negative_disables_too(self) -> None:
        """Negative values are treated like 0, not passed to Postgres."""
        assert timeout_server_settings(-1, -1) == {}

    def test_values_are_strings(self) -> None:
        """Postgres GUCs are string-valued even for integer settings."""
        assert timeout_server_settings(30_000, 5_000) == {
            "statement_timeout": "30000",
            "lock_timeout": "5000",
        }


class TestGetSessionFactory:
    """Tests for get_session_factory."""

    def test_creates_session_factory(self) -> None:
        """get_session_factory returns an async session maker."""
        engine = get_engine("postgresql+asyncpg://localhost/test_db")
        session_factory = get_session_factory(engine)

        assert session_factory is not None

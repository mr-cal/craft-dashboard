"""Tests for application settings."""

import pytest
from craft_dashboard.settings import Settings

_EXPECTED_GITHUB_TOKEN = "ghp_test123"
_EXPECTED_ADMIN_TOKEN = "admin-secret"


class TestSettings:
    """Tests for Settings."""

    def test_default_settings(self, monkeypatch) -> None:
        """Settings load with defaults when env vars are not set."""
        monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://localhost/test")

        settings = Settings()

        assert settings.database_url == "postgresql+asyncpg://localhost/test"
        assert settings.debug is False
        assert settings.host == "127.0.0.1"
        assert settings.port == 8000
        assert settings.eval_min_worker_version == "0.4.0"

    def test_eval_min_worker_version_ignores_environment_override(
        self, monkeypatch
    ) -> None:
        """eval_min_worker_version is code-only and ignores environment variable overrides."""
        monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://localhost/test")
        monkeypatch.setenv("EVAL_MIN_WORKER_VERSION", "0.9.9")

        settings = Settings()
        assert settings.eval_min_worker_version == "0.4.0"

    def test_settings_from_env(self, monkeypatch) -> None:
        """Settings load from environment variables."""
        monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://db:5432/dashboard")
        monkeypatch.setenv("GITHUB_TOKEN", _EXPECTED_GITHUB_TOKEN)
        monkeypatch.setenv("EMBEDDING_API_KEY", "sk-or-embed456")
        monkeypatch.setenv("ADMIN_TOKEN", _EXPECTED_ADMIN_TOKEN)
        monkeypatch.setenv("DEBUG", "true")

        settings = Settings()

        assert settings.database_url == "postgresql+asyncpg://db:5432/dashboard"
        assert settings.github_token == _EXPECTED_GITHUB_TOKEN
        assert settings.embedding_api_key == "sk-or-embed456"
        assert settings.admin_token == _EXPECTED_ADMIN_TOKEN
        assert settings.debug is True

    def test_ignores_removed_local_llm_environment_variables(self, monkeypatch) -> None:
        """Removed local LLM env vars no longer appear in server settings."""
        monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://localhost/test")
        monkeypatch.setenv("LLM_BACKEND", "local")
        monkeypatch.setenv("LOCAL_LLM_URL", "http://192.168.1.10:11434/v1")
        monkeypatch.setenv("LOCAL_LLM_SUMMARY_MODEL", "qwen2.5")
        monkeypatch.setenv("LOCAL_LLM_EVALUATION_MODEL", "llama3.2")
        monkeypatch.setenv("LOCAL_LLM_API_KEY", "my-bearer-token")
        monkeypatch.setenv("LOCAL_LLM_CA_CERT", "/etc/ssl/local-llm/cert.pem")
        monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test123")
        monkeypatch.setenv("OPENROUTER_MODEL_SUMMARY", "test-model")

        settings = Settings()

        assert not hasattr(settings, "llm_backend")
        assert not hasattr(settings, "local_llm_url")
        assert not hasattr(settings, "local_llm_summary_model")
        assert not hasattr(settings, "local_llm_evaluation_model")
        assert not hasattr(settings, "local_llm_api_key")
        assert not hasattr(settings, "local_llm_ca_cert")
        assert not hasattr(settings, "openrouter_api_key")
        assert not hasattr(settings, "openrouter_model_summary")
        monkeypatch.setenv("LOCAL_LLM_URL", "http://192.168.1.10:11434/v1")
        monkeypatch.setenv("LOCAL_LLM_SUMMARY_MODEL", "qwen2.5")
        monkeypatch.setenv("LOCAL_LLM_EVALUATION_MODEL", "llama3.2")
        monkeypatch.setenv("LOCAL_LLM_API_KEY", "my-bearer-token")
        monkeypatch.setenv("LOCAL_LLM_CA_CERT", "/etc/ssl/local-llm/cert.pem")

        settings = Settings()

        assert not hasattr(settings, "llm_backend")
        assert not hasattr(settings, "local_llm_url")
        assert not hasattr(settings, "local_llm_summary_model")
        assert not hasattr(settings, "local_llm_evaluation_model")
        assert not hasattr(settings, "local_llm_api_key")
        assert not hasattr(settings, "local_llm_ca_cert")

    def test_validate_required_secrets_returns_warnings_for_missing_tokens(
        self, monkeypatch
    ) -> None:
        """Missing admin and GitHub tokens return startup warnings."""
        monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://localhost/test")
        monkeypatch.delenv("ADMIN_TOKEN", raising=False)
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        monkeypatch.delenv("EVAL_API_TOKEN", raising=False)
        monkeypatch.delenv("EMBEDDING_API_KEY", raising=False)

        settings = Settings(_env_file=None)

        assert settings.validate_required_secrets() == [
            "ADMIN_TOKEN is not set. Admin endpoints will reject all requests.",
            "GITHUB_TOKEN is not set. Data collection will fail.",
            "EVAL_API_TOKEN is not set. Eval API endpoints will reject all requests.",
            "EMBEDDING_API_KEY is not set. Semantic search and summary embeddings will fail.",
        ]

    def test_validate_required_secrets_returns_empty_list_when_tokens_present(
        self, monkeypatch
    ) -> None:
        """Configured admin and GitHub tokens produce no warnings."""
        monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://localhost/test")
        monkeypatch.setenv("ADMIN_TOKEN", _EXPECTED_ADMIN_TOKEN)
        monkeypatch.setenv("GITHUB_TOKEN", _EXPECTED_GITHUB_TOKEN)
        monkeypatch.setenv("EVAL_API_TOKEN", "eval-token")
        monkeypatch.setenv("EMBEDDING_API_KEY", "embed-key")

        settings = Settings()

        assert settings.validate_required_secrets() == []


class TestValidateRequiredSecrets:
    def test_no_warnings_when_all_set(self, monkeypatch) -> None:
        """No warnings when all secrets are set."""
        monkeypatch.setenv("ADMIN_TOKEN", "secret")
        monkeypatch.setenv("GITHUB_TOKEN", "ghp_test")
        monkeypatch.setenv("EVAL_API_TOKEN", "eval-token")
        monkeypatch.setenv("EMBEDDING_API_KEY", "embed-key")
        monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://localhost/test")
        settings = Settings()
        assert settings.validate_required_secrets() == []

    def test_warnings_when_empty(self, monkeypatch) -> None:
        """Warnings for empty admin token and github token."""
        monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://localhost/test")
        monkeypatch.setenv("ADMIN_TOKEN", "")
        monkeypatch.setenv("GITHUB_TOKEN", "")
        monkeypatch.setenv("EMBEDDING_API_KEY", "")
        settings = Settings(_env_file=None, eval_api_token="")
        warnings = settings.validate_required_secrets()
        assert len(warnings) == 4
        assert any("ADMIN_TOKEN" in warning for warning in warnings)
        assert any("GITHUB_TOKEN" in warning for warning in warnings)
        assert any("EVAL_API_TOKEN" in warning for warning in warnings)
        assert any("EMBEDDING_API_KEY" in warning for warning in warnings)


class TestEmbeddingSettings:
    """Tests for embedding and related-issues settings."""

    def test_embedding_settings_have_defaults(self, monkeypatch) -> None:
        monkeypatch.delenv("EMBEDDING_API_KEY", raising=False)
        s = Settings(_env_file=None)
        assert s.embedding_api_key == ""
        assert s.related_issues_top_n == 10
        assert s.related_issues_similarity_threshold == 0.70

    def test_embedding_settings_read_from_env(self, monkeypatch) -> None:
        monkeypatch.setenv("EMBEDDING_API_KEY", "sk-embed-key")
        monkeypatch.setenv("RELATED_ISSUES_TOP_N", "5")
        monkeypatch.setenv("RELATED_ISSUES_SIMILARITY_THRESHOLD", "0.80")
        s = Settings(_env_file=None)
        assert s.embedding_api_key == "sk-embed-key"
        assert s.related_issues_top_n == 5
        assert s.related_issues_similarity_threshold == 0.80


class TestDatabasePoolSettings:
    """Tests for database pool settings."""

    def test_default_pool_settings(self, monkeypatch) -> None:
        monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://localhost/test")
        settings = Settings(_env_file=None)
        assert settings.db_pool_size == 2
        assert settings.db_max_overflow == 3
        assert settings.db_pool_recycle == 300
        assert settings.db_pool_timeout == 30

    def test_pool_settings_from_env(self, monkeypatch) -> None:
        monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://localhost/test")
        monkeypatch.setenv("DB_POOL_SIZE", "4")
        monkeypatch.setenv("DB_MAX_OVERFLOW", "8")
        monkeypatch.setenv("DB_POOL_RECYCLE", "600")
        monkeypatch.setenv("DB_POOL_TIMEOUT", "45")
        settings = Settings(_env_file=None)
        assert settings.db_pool_size == 4
        assert settings.db_max_overflow == 8
        assert settings.db_pool_recycle == 600
        assert settings.db_pool_timeout == 45


class TestEvalTranscriptRetentionDays:
    def test_rejects_negative_retention_days(self) -> None:
        with pytest.raises(ValueError, match="eval_transcript_retention_days"):
            Settings(_env_file=None, eval_transcript_retention_days=-1)

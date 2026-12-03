"""Application settings loaded from environment variables."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings

# Minimum worker version required to claim or submit evaluations.
# Code-only: tied to release tags and intentionally not overridable via env.
EVAL_MIN_WORKER_VERSION: str = "0.5.0"


class Settings(BaseSettings):
    """Application settings, loaded from environment variables or .env file."""

    database_url: str = "postgresql+asyncpg://localhost/craft_dashboard"
    github_token: str = ""
    embedding_api_key: str = ""
    admin_token: str = ""
    debug: bool = False
    host: str = "127.0.0.1"
    port: int = 8000
    config_file: str = "craft-dashboard.toml"
    log_level: str = "INFO"

    # Eval API token for /api/eval/* endpoints (pull-based evaluation)
    eval_api_token: str = ""

    # Minimum worker version required to claim or submit evaluations.
    _eval_min_worker_version: str = EVAL_MIN_WORKER_VERSION

    @property
    def eval_min_worker_version(self) -> str:
        """Minimum worker version required to claim or submit evaluations."""
        return self._eval_min_worker_version

    @eval_min_worker_version.setter
    def eval_min_worker_version(self, value: str) -> None:
        self._eval_min_worker_version = value

    # The 20-minute open pass collects dependencies, releases, and CI failures
    # only when this much time has passed since that phase last succeeded for
    # a project (watermarks "github:deps" / "github:releases" / "github:ci").
    # Open issues are collected on every pass. A full refresh (rotation, or
    # --mode all) ignores the gates and always collects every phase.
    collect_dependencies_interval_hours: int = 24
    collect_releases_interval_hours: int = 24
    collect_ci_interval_hours: int = 1

    # How many projects a GitHub pass collects concurrently. The sync
    # PyGithub/GraphQL page fetches run in worker threads, so concurrency
    # hides their HTTP latency without blocking the event loop. 2 is the
    # safe value for the 1GB VPS; raise on bigger hosts.
    collect_project_concurrency: int = 2

    # Retention window (days) for evaluation transcripts belonging to
    # superseded (non-latest) evaluations. latest=True transcripts are kept
    # indefinitely regardless.
    eval_transcript_retention_days: int = Field(default=30, ge=0)

    # Superseded evaluations are audit-only: every read path filters on
    # `latest`. They are deleted once older than this, which bounds a table
    # that otherwise grows by hundreds of thousands of rows a month.
    eval_retention_days: int = Field(default=90, ge=0)
    eval_daily_spend_cap_usd: float = 0.0
    """Auto-pause evaluation once today's summed cost_usd exceeds this many USD."""

    # Related issues — shown on the issue detail page.
    related_issues_top_n: int = 10
    related_issues_similarity_threshold: float = 0.70

    # Semantic issue search — shown on the issues list page, appended after
    # literal ILIKE matches. Uses the same OpenRouter embedding model as
    # Issue.search_embedding/LLMEvaluation.summary_embedding so query
    # embeddings live in the same vector space.
    #
    # Note: text-embedding-3-small cosine similarities for genuinely related
    # (but non-duplicate) issue text typically land around 0.30-0.45 in
    # practice, not the ~0.70+ one might expect from a "similarity" score.
    # We use a low floor mainly to filter out totally unrelated noise, and
    # rely on cosine-distance ranking + semantic_search_top_n to surface the
    # best matches rather than a high absolute cutoff.
    semantic_search_embedding_model: str = "openai/text-embedding-3-small"
    semantic_search_top_n: int = 10
    semantic_search_similarity_threshold: float = 0.25

    # Database pool settings
    db_pool_size: int = 2
    db_max_overflow: int = 3
    db_pool_recycle: int = 300
    db_pool_timeout: int = 30

    # Per-statement Postgres guards (milliseconds, as Postgres expects them;
    # 0 disables). The web app's pool holds only db_pool_size + db_max_overflow
    # connections, and a statement blocked on a row lock held by a long-running
    # collector transaction waits forever at the default of 0 — a handful of
    # blocked eval-worker claims once queued behind a 40-minute Launchpad
    # collection transaction and 500'd every page (2026-12-03 outage). The
    # 1-minute idle_in_transaction_session_timeout can't catch these: the
    # blocked sessions are lock-waiters, not idle. Failing fast releases the
    # pool connection; the eval worker simply re-polls.
    db_statement_timeout_ms: int = 30_000
    db_lock_timeout_ms: int = 5_000

    # How many days before re-fetching an issue from GitHub
    refresh_age_days: int = 7

    # Bare git mirror storage for the deep-evaluation git tools.
    # Named with the CRAFT_DASHBOARD_ prefix (unlike this file's other env
    # vars) because it must remain stable across both the VPS mount path
    # and a developer's default cache directory, and is referenced by name
    # in mr-cal/vps-infra's compose files.
    mirror_dir: str = Field(
        default="~/.cache/craft-dashboard/mirrors",
        validation_alias="CRAFT_DASHBOARD_MIRROR_DIR",
    )

    # Max concurrent git subprocesses, independent of eval concurrency.
    # Bounded because a `git grep` across the full mirror set is the peak
    # memory consumer on a 1 vCPU VPS. A dev machine can raise it.
    git_concurrency: int = Field(
        default=2,
        validation_alias="CRAFT_DASHBOARD_GIT_CONCURRENCY",
    )

    # Commit scanner tuning: semantic candidates per commit, minimum cosine
    # similarity to invalidate, and the admin-page warning threshold for one
    # day's total invalidations.
    commit_scanner_top_k: int = 10
    commit_scanner_similarity_threshold: float = 0.70
    commit_scanner_daily_invalidation_warn_threshold: int = 200

    @property
    def config_path(self) -> Path:
        """Return the validated path to the dashboard config file."""
        config_path = Path(self.config_file)
        if not config_path.exists():
            raise ValueError(f"config_file does not exist: {self.config_file}")
        return config_path

    @property
    def mirror_dir_path(self) -> Path:
        """Return mirror_dir as an expanded, absolute Path.

        `.resolve()` follows `.expanduser()` so a relative override (e.g.
        CRAFT_DASHBOARD_MIRROR_DIR=mirrors during local testing) becomes
        absolute — the git mirror layer and its `git -C <mirror>` calls must
        never depend on the process's current working directory.
        """
        return Path(self.mirror_dir).expanduser().resolve()

    @classmethod
    def validate_config(cls, settings: Settings) -> None:
        """Validate derived configuration requirements."""
        if not settings.embedding_api_key:
            raise ValueError(
                "EMBEDDING_API_KEY is required for server-side embedding generation"
            )
        _ = settings.config_path

    def validate_required_secrets(self) -> list[str]:
        """Return a list of warning messages for missing secrets."""
        warnings: list[str] = []
        if not self.admin_token:
            warnings.append(
                "ADMIN_TOKEN is not set. Admin endpoints will reject all requests."
            )
        if not self.github_token:
            warnings.append("GITHUB_TOKEN is not set. Data collection will fail.")
        if not self.eval_api_token:
            warnings.append(
                "EVAL_API_TOKEN is not set. Eval API endpoints will reject all requests."
            )
        if not self.embedding_api_key:
            warnings.append(
                "EMBEDDING_API_KEY is not set. Semantic search and summary embeddings will fail."
            )
        return warnings

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8", "extra": "ignore"}

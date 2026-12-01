"""Tests for the CLI entry point."""

from unittest.mock import AsyncMock, MagicMock, patch

from click.testing import CliRunner
from craft_dashboard.cli import craft_main, main


class TestCLI:
    """Tests for the CLI."""

    def test_main_help(self) -> None:
        """The --help flag shows usage information."""
        runner = CliRunner()

        result = runner.invoke(main, ["--help"])

        assert result.exit_code == 0
        assert "craft-dashboard" in result.output

    def test_main_version(self) -> None:
        """The --version flag reports craft-dashboard version."""
        runner = CliRunner()
        result = runner.invoke(main, ["--version"])
        assert result.exit_code == 0
        assert "craft-dashboard, version" in result.output

    def test_craft_version(self) -> None:
        """The 'craft --version' command reports version."""
        runner = CliRunner()
        result = runner.invoke(craft_main, ["--version"])
        assert result.exit_code == 0
        assert "craft, version" in result.output

    def test_craft_dashboard_eval_status_help(self) -> None:
        """The 'craft dashboard eval status --help' command works."""
        runner = CliRunner()
        result = runner.invoke(craft_main, ["dashboard", "eval", "status", "--help"])
        assert result.exit_code == 0
        assert "--llm-url" in result.output
        assert "Check connectivity" in result.output

    def test_craft_dashboard_alias_on_main(self) -> None:
        """The 'dashboard' alias on main works."""
        runner = CliRunner()
        result = runner.invoke(main, ["dashboard", "eval", "status", "--help"])
        assert result.exit_code == 0
        assert "--llm-url" in result.output

    def test_serve_command_exists(self) -> None:
        """The 'serve' subcommand exists."""
        runner = CliRunner()

        result = runner.invoke(main, ["serve", "--help"])

        assert result.exit_code == 0
        assert "--host" in result.output
        assert "--port" in result.output

    def test_collect_command_exists(self) -> None:
        """The 'collect' subcommand exists."""
        runner = CliRunner()

        result = runner.invoke(main, ["collect", "--help"])

        assert result.exit_code == 0

    def test_mirrors_sync_help(self) -> None:
        """The 'mirrors sync' subcommand exists."""
        runner = CliRunner()

        result = runner.invoke(main, ["mirrors", "sync", "--help"])

        assert result.exit_code == 0
        assert "Clone or fetch" in result.output

    def test_commit_scanner_run_help(self) -> None:
        """The 'commit-scanner run' subcommand exists."""
        runner = CliRunner()

        result = runner.invoke(main, ["commit-scanner", "run", "--help"])

        assert result.exit_code == 0
        assert "--dry-run" in result.output
        assert "--top-k" in result.output
        assert "--threshold" in result.output

    def test_commit_scanner_run_uses_embedding_key_without_fallback(
        self,
    ) -> None:
        """The commit scanner strictly uses embedding_api_key."""
        runner = CliRunner()
        mock_scan = AsyncMock(return_value=[])
        mock_embedding_client = MagicMock()

        # Case 1: No embedding key.
        # embed_client should be None.
        with (
            patch.dict(
                "os.environ",
                {
                    "DATABASE_URL": "sqlite+aiosqlite:///:memory:",
                    "EMBEDDING_API_KEY": "",
                },
            ),
            patch(
                "craft_dashboard.commit_scanner.scanner.scan_all_projects",
                mock_scan,
            ),
            patch(
                "craft_dashboard.llm.embeddings.EmbeddingClient",
                mock_embedding_client,
            ),
            patch("craft_dashboard.cli._load_project_orgs", AsyncMock(return_value={})),
        ):
            result = runner.invoke(main, ["commit-scanner", "run", "--dry-run"])
            assert result.exit_code == 0
            assert mock_embedding_client.call_count == 0
            _, kwargs = mock_scan.call_args
            assert kwargs["embed_client"] is None

        # Case 2: EMBEDDING_API_KEY is set.
        # Should initialize EmbeddingClient with EMBEDDING_API_KEY.
        mock_scan.reset_mock()
        mock_embedding_client.reset_mock()
        mock_client_instance = AsyncMock()
        mock_embedding_client.return_value = mock_client_instance

        with (
            patch.dict(
                "os.environ",
                {
                    "DATABASE_URL": "sqlite+aiosqlite:///:memory:",
                    "EMBEDDING_API_KEY": "embed-secret-key",
                },
            ),
            patch(
                "craft_dashboard.commit_scanner.scanner.scan_all_projects",
                mock_scan,
            ),
            patch(
                "craft_dashboard.llm.embeddings.EmbeddingClient",
                mock_embedding_client,
            ),
            patch("craft_dashboard.cli._load_project_orgs", AsyncMock(return_value={})),
        ):
            result = runner.invoke(main, ["commit-scanner", "run", "--dry-run"])
            assert result.exit_code == 0
            assert mock_embedding_client.call_count == 1
            _, client_kwargs = mock_embedding_client.call_args
            assert client_kwargs["api_key"] == "embed-secret-key"

    def test_eval_group_exists(self) -> None:
        """The eval subcommand group exists and lists subcommands."""
        runner = CliRunner()
        result = runner.invoke(main, ["eval", "--help"])
        assert result.exit_code == 0
        assert "status" in result.output
        assert "run" in result.output
        assert "clear" in result.output

    def test_eval_run_command_exists(self) -> None:
        """The eval run subcommand exposes runner flags."""
        runner = CliRunner()
        result = runner.invoke(main, ["eval", "run", "--help"])
        assert result.exit_code == 0
        assert "--concurrency" in result.output
        assert "--llm-backend" in result.output
        assert "--open-only" in result.output
        assert "--all-issues" not in result.output

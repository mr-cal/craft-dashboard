"""Tests for the Launchpad data collector."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

from craft_dashboard.collectors.launchpad import (
    _WATERMARK_OVERLAP,
    LaunchpadCollector,
    _fetch_bug_comments,
    _map_lp_status,
)
from craft_dashboard.llm.content_hash import compute_content_hash
from sqlalchemy import create_engine, text


class TestMapLpStatus:
    """Tests for _map_lp_status."""

    def test_open_statuses(self) -> None:
        """Various Launchpad open statuses map to 'open'."""
        for status in ["New", "Confirmed", "Triaged", "In Progress", "Incomplete"]:
            assert _map_lp_status(status) == "open"

    def test_all_open_statuses_comprehensive(self) -> None:
        """All documented open statuses map correctly."""
        for status in [
            "Incomplete (with response)",
            "Incomplete (without response)",
        ]:
            assert _map_lp_status(status) == "open"

    def test_closed_statuses(self) -> None:
        """Various Launchpad closed statuses map to 'closed'."""
        for status in [
            "Fix Released",
            "Fix Committed",
            "Invalid",
            "Won't Fix",
            "Expired",
            "Opinion",
        ]:
            assert _map_lp_status(status) == "closed"

    def test_unknown_status_defaults_to_open(self) -> None:
        """Unknown statuses default to 'open'."""
        assert _map_lp_status("SomeUnknownStatus") == "open"

    def test_empty_string_defaults_to_open(self) -> None:
        """Empty string defaults to open."""
        assert _map_lp_status("") == "open"


class TestLaunchpadCollector:
    """Tests for LaunchpadCollector."""

    def test_init(self) -> None:
        """LaunchpadCollector initializes with project list."""
        collector = LaunchpadCollector(projects=["snapcraft"])

        assert collector.projects == ["snapcraft"]

    def test_init_no_args(self) -> None:
        """LaunchpadCollector with no args has empty defaults."""
        collector = LaunchpadCollector()

        assert collector.projects == []
        assert collector._maintainers == set()

    def test_init_with_launchpad_maintainers(self) -> None:
        """LaunchpadCollector stores launchpad_maintainers as a set."""
        collector = LaunchpadCollector(
            projects=["snapcraft"],
            launchpad_maintainers=["mr-cal", "kyrofa"],
        )

        assert collector._maintainers == {"mr-cal", "kyrofa"}

    def test_init_normalizes_tilde_prefixed_maintainers(self) -> None:
        """Tilde-prefixed config entries are accepted and normalized to bare."""
        collector = LaunchpadCollector(
            launchpad_maintainers=["~mr-cal", "kyrofa"],
        )
        assert collector._maintainers == {"mr-cal", "kyrofa"}

    def test_init_defaults_empty_maintainers(self) -> None:
        """LaunchpadCollector defaults to empty maintainers set."""
        collector = LaunchpadCollector(projects=["snapcraft"])

        assert collector._maintainers == set()


class TestCollectBugs:
    """Tests for LaunchpadCollector.collect_bugs()."""

    def _make_mock_task(self, owner_link: str) -> MagicMock:
        """Create a mock Launchpad bug task with the given owner_link."""
        mock_bug = MagicMock()
        mock_bug.id = 123
        mock_bug.title = "Test bug"
        mock_bug.description = "Bug description"
        mock_bug.tags = []
        mock_bug.date_created = datetime(2024, 1, 1, tzinfo=UTC)
        mock_bug.date_last_updated = datetime(2024, 1, 2, tzinfo=UTC)
        mock_bug.web_link = "https://bugs.launchpad.net/bugs/123"

        mock_task = MagicMock()
        mock_task.bug = mock_bug
        mock_task.status = "New"
        mock_task.owner_link = owner_link
        mock_task.importance = "Low"
        mock_task.date_closed = None
        return mock_task

    def _make_mock_lp(self, tasks: list) -> MagicMock:
        """Create a mock Launchpad client returning the given tasks."""
        mock_project = MagicMock()
        mock_project.searchTasks.return_value = tasks

        mock_lp = MagicMock()
        mock_lp.projects.__getitem__.return_value = mock_project
        return mock_lp

    def _make_insert_patch(self, captured: dict):
        """Return a fake insert function that captures values() kwargs."""

        def fake_insert(table):
            chain = MagicMock()
            chain.on_conflict_do_update.return_value = MagicMock()

            def capture_values(**kw):
                captured.update(kw)
                return chain

            stmt = MagicMock()
            stmt.values = capture_values
            return stmt

        return fake_insert

    async def test_collect_bugs_author_is_maintainer(self, mocker) -> None:
        """Bugs whose author is in the maintainers list set author_is_maintainer=True."""
        collector = LaunchpadCollector(
            projects=["snapcraft"],
            launchpad_maintainers=["~mr-cal"],
        )
        mock_task = self._make_mock_task("https://api.launchpad.net/1.0/~mr-cal")
        mocker.patch.object(
            collector, "_get_launchpad", return_value=self._make_mock_lp([mock_task])
        )

        captured: dict = {}
        mocker.patch(
            "sqlalchemy.dialects.postgresql.insert",
            side_effect=self._make_insert_patch(captured),
        )

        count = await collector.collect_bugs("snapcraft", 1, AsyncMock())

        assert count == 1
        assert captured["author_is_maintainer"] is True

    async def test_collect_bugs_author_not_maintainer(self, mocker) -> None:
        """Bugs whose author is not in the maintainers list set author_is_maintainer=False."""
        collector = LaunchpadCollector(
            projects=["snapcraft"],
            launchpad_maintainers=["~mr-cal"],
        )
        mock_task = self._make_mock_task("https://api.launchpad.net/1.0/~other-user")
        mocker.patch.object(
            collector, "_get_launchpad", return_value=self._make_mock_lp([mock_task])
        )

        captured: dict = {}
        mocker.patch(
            "sqlalchemy.dialects.postgresql.insert",
            side_effect=self._make_insert_patch(captured),
        )

        count = await collector.collect_bugs("snapcraft", 1, AsyncMock())

        assert count == 1
        assert captured["author_is_maintainer"] is False


class TestCollectBugsAuthorExtraction:
    """Tests for author extraction from owner_link."""

    def _make_mock_task(self, owner_link):
        mock_bug = MagicMock()
        mock_bug.id = 456
        mock_bug.title = "Another bug"
        mock_bug.description = ""
        mock_bug.tags = ["ui"]
        mock_bug.date_created = datetime(2024, 6, 1, tzinfo=UTC)
        mock_bug.date_last_updated = datetime(2024, 6, 2, tzinfo=UTC)
        mock_bug.web_link = "https://bugs.launchpad.net/bugs/456"
        mock_task = MagicMock()
        mock_task.bug = mock_bug
        mock_task.status = "Confirmed"
        mock_task.owner_link = owner_link
        mock_task.importance = "Medium"
        mock_task.date_closed = None
        return mock_task

    def _make_mock_lp(self, tasks):
        mock_project = MagicMock()
        mock_project.searchTasks.return_value = tasks
        mock_lp = MagicMock()
        mock_lp.projects.__getitem__.return_value = mock_project
        return mock_lp

    def _make_insert_patch(self, captured):
        def fake_insert(table):
            chain = MagicMock()
            chain.on_conflict_do_update.return_value = MagicMock()

            def capture_values(**kw):
                captured.update(kw)
                return chain

            stmt = MagicMock()
            stmt.values = capture_values
            return stmt

        return fake_insert

    async def test_author_extracted_from_url(self, mocker) -> None:
        """Author username is extracted from the last segment of owner_link."""
        collector = LaunchpadCollector(projects=["snapcraft"])
        mock_task = self._make_mock_task("https://api.launchpad.net/1.0/~john-doe")
        mocker.patch.object(
            collector, "_get_launchpad", return_value=self._make_mock_lp([mock_task])
        )
        captured = {}
        mocker.patch(
            "sqlalchemy.dialects.postgresql.insert",
            side_effect=self._make_insert_patch(captured),
        )
        await collector.collect_bugs("snapcraft", 1, AsyncMock())
        # The '~' is Launchpad's URL form; stored usernames are bare so
        # Launchpad authors display and compare exactly like GitHub authors.
        assert captured["author"] == "john-doe"

    async def test_author_is_bot_always_false(self, mocker) -> None:
        """Launchpad issues always have author_is_bot=False."""
        collector = LaunchpadCollector(projects=["snapcraft"])
        mock_task = self._make_mock_task("https://api.launchpad.net/1.0/~someone")
        mocker.patch.object(
            collector, "_get_launchpad", return_value=self._make_mock_lp([mock_task])
        )
        captured = {}
        mocker.patch(
            "sqlalchemy.dialects.postgresql.insert",
            side_effect=self._make_insert_patch(captured),
        )
        await collector.collect_bugs("snapcraft", 1, AsyncMock())
        assert captured["author_is_bot"] is False

    async def test_comment_authors_stripped_of_tilde(self, mocker) -> None:
        """Comment authors stored in issue comments are bare usernames."""
        collector = LaunchpadCollector(projects=["snapcraft"])
        mock_task = self._make_mock_task("https://api.launchpad.net/1.0/~john-doe")
        description_msg = MagicMock(
            owner_link="https://api.launchpad.net/1.0/~john-doe",
            content="the description",
            date_created=datetime(2024, 1, 1, tzinfo=UTC),
        )
        comment_msg = MagicMock(
            owner_link="https://api.launchpad.net/1.0/~jane-doe",
            content="a reply",
            date_created=datetime(2024, 1, 2, tzinfo=UTC),
        )
        mock_task.bug.messages = [description_msg, comment_msg]
        mocker.patch.object(
            collector, "_get_launchpad", return_value=self._make_mock_lp([mock_task])
        )
        captured = {}
        mocker.patch(
            "sqlalchemy.dialects.postgresql.insert",
            side_effect=self._make_insert_patch(captured),
        )
        await collector.collect_bugs("snapcraft", 1, AsyncMock())
        assert [c["author"] for c in captured["comments"]] == ["jane-doe"]

    async def test_none_owner_link(self, mocker) -> None:
        """None owner_link results in None author."""
        collector = LaunchpadCollector(projects=["snapcraft"])
        mock_task = self._make_mock_task(None)
        mocker.patch.object(
            collector, "_get_launchpad", return_value=self._make_mock_lp([mock_task])
        )
        captured = {}
        mocker.patch(
            "sqlalchemy.dialects.postgresql.insert",
            side_effect=self._make_insert_patch(captured),
        )
        await collector.collect_bugs("snapcraft", 1, AsyncMock())
        assert captured["author"] is None
        assert captured["author_is_maintainer"] is False


class TestCollectBugsIncremental:
    """Tests for incremental Launchpad bug fetching using modified_since."""

    def _make_mock_task(self) -> MagicMock:
        mock_bug = MagicMock()
        mock_bug.id = 999
        mock_bug.title = "Incremental bug"
        mock_bug.description = ""
        mock_bug.tags = []
        mock_bug.date_created = datetime(2024, 1, 1, tzinfo=UTC)
        mock_bug.date_last_updated = datetime(2024, 6, 1, tzinfo=UTC)
        mock_bug.web_link = "https://bugs.launchpad.net/bugs/999"
        mock_task = MagicMock()
        mock_task.bug = mock_bug
        mock_task.status = "New"
        mock_task.owner_link = None
        mock_task.importance = "Low"
        mock_task.date_closed = None
        return mock_task

    async def test_first_run_fetches_all_no_modified_since(self, mocker) -> None:
        """On first run (no prior data), searchTasks is called WITHOUT modified_since."""
        collector = LaunchpadCollector(projects=["snapcraft"])
        mock_project = MagicMock()
        mock_project.searchTasks.return_value = [self._make_mock_task()]
        mock_lp = MagicMock()
        mock_lp.projects.__getitem__.return_value = mock_project
        mocker.patch.object(collector, "_get_launchpad", return_value=mock_lp)

        mock_session = AsyncMock()
        mock_session.scalar.return_value = None  # No prior data

        mocker.patch("sqlalchemy.dialects.postgresql.insert", return_value=MagicMock())

        await collector.collect_bugs("snapcraft", 1, mock_session)

        call_kwargs = mock_project.searchTasks.call_args.kwargs
        assert "modified_since" not in call_kwargs, (
            "First run should not pass modified_since"
        )

    async def test_subsequent_run_passes_watermark_minus_overlap(self, mocker) -> None:
        """Subsequent runs pass modified_since = watermark - overlap window.

        B7: the floor comes from `collection_watermarks` (written only after a
        project finishes successfully), not from `max(Issue.last_fetched_at)`,
        which a partially-failed run would advance.
        """
        collector = LaunchpadCollector(projects=["snapcraft"])
        mock_project = MagicMock()
        mock_project.searchTasks.return_value = []
        mock_lp = MagicMock()
        mock_lp.projects.__getitem__.return_value = mock_project
        mocker.patch.object(collector, "_get_launchpad", return_value=mock_lp)

        last_collected = datetime(2024, 5, 1, 12, 0, 0, tzinfo=UTC)
        mock_session = AsyncMock()
        mock_session.scalar.return_value = last_collected

        await collector.collect_bugs("snapcraft", 1, mock_session)

        call_kwargs = mock_project.searchTasks.call_args.kwargs
        assert "modified_since" in call_kwargs, (
            "Subsequent run should pass modified_since"
        )
        assert call_kwargs["modified_since"] == last_collected - _WATERMARK_OVERLAP

    async def test_full_refresh_ignores_the_watermark(self, mocker) -> None:
        """R1: `--full-refresh` re-fetches everything, repairing prior gaps."""
        collector = LaunchpadCollector(projects=["snapcraft"])
        mock_project = MagicMock()
        mock_project.searchTasks.return_value = []
        mock_lp = MagicMock()
        mock_lp.projects.__getitem__.return_value = mock_project
        mocker.patch.object(collector, "_get_launchpad", return_value=mock_lp)

        mock_session = AsyncMock()
        mock_session.scalar.return_value = datetime(2024, 5, 1, tzinfo=UTC)

        await collector.collect_bugs("snapcraft", 1, mock_session, full_refresh=True)

        assert "modified_since" not in mock_project.searchTasks.call_args.kwargs
        mock_session.scalar.assert_not_called()

    async def test_watermark_is_read_from_collection_watermarks(self, mocker) -> None:
        """B7: the incremental floor must not come from Issue.last_fetched_at."""
        collector = LaunchpadCollector(projects=["snapcraft"])
        mock_project = MagicMock()
        mock_project.searchTasks.return_value = []
        mock_lp = MagicMock()
        mock_lp.projects.__getitem__.return_value = mock_project
        mocker.patch.object(collector, "_get_launchpad", return_value=mock_lp)

        mock_session = AsyncMock()
        mock_session.scalar.return_value = None

        await collector.collect_bugs("snapcraft", 1, mock_session)

        rendered = str(mock_session.scalar.call_args.args[0])
        assert "collection_watermarks" in rendered
        assert "max(" not in rendered.lower()


def _make_mock_message(owner_link: str | None, content: str, created: datetime):
    """Create a mock Launchpad bug message (comment)."""
    message = MagicMock()
    message.owner_link = owner_link
    message.content = content
    message.date_created = created
    return message


class TestFetchBugComments:
    """Tests for _fetch_bug_comments()."""

    def test_skips_first_message_as_description(self) -> None:
        """The first bug.messages entry (the description) is excluded."""
        mock_bug = MagicMock()
        mock_bug.messages = [
            _make_mock_message(
                "https://api.launchpad.net/1.0/~author",
                "Original description",
                datetime(2024, 1, 1, tzinfo=UTC),
            ),
            _make_mock_message(
                "https://api.launchpad.net/1.0/~commenter",
                "A reply",
                datetime(2024, 1, 2, tzinfo=UTC),
            ),
        ]

        comments = _fetch_bug_comments(mock_bug)

        assert len(comments) == 1
        assert comments[0]["author"] == "commenter"
        assert comments[0]["body"] == "A reply"
        assert comments[0]["type"] == "comment"

    def test_no_messages_beyond_description_returns_empty(self) -> None:
        """A bug with only the description message has no comments."""
        mock_bug = MagicMock()
        mock_bug.messages = [
            _make_mock_message(
                "https://api.launchpad.net/1.0/~author",
                "Original description",
                datetime(2024, 1, 1, tzinfo=UTC),
            ),
        ]

        assert _fetch_bug_comments(mock_bug) == []

    def test_keeps_only_last_50_comments(self) -> None:
        """Only the most recent 50 comments (after the description) are kept."""
        mock_bug = MagicMock()
        description = _make_mock_message(
            "https://api.launchpad.net/1.0/~author",
            "Original description",
            datetime(2024, 1, 1, tzinfo=UTC),
        )
        replies = [
            _make_mock_message(
                "https://api.launchpad.net/1.0/~commenter",
                f"Reply {i}",
                datetime(2024, 1, 2, tzinfo=UTC),
            )
            for i in range(60)
        ]
        mock_bug.messages = [description, *replies]

        comments = _fetch_bug_comments(mock_bug)

        assert len(comments) == 50
        # Should keep the most recent 50, i.e. replies 10..59.
        assert comments[0]["body"] == "Reply 10"
        assert comments[-1]["body"] == "Reply 59"

    def test_truncates_long_comment_body(self) -> None:
        """A comment body longer than 1000 chars is truncated."""
        mock_bug = MagicMock()
        mock_bug.messages = [
            _make_mock_message(
                "https://api.launchpad.net/1.0/~author",
                "Original description",
                datetime(2024, 1, 1, tzinfo=UTC),
            ),
            _make_mock_message(
                "https://api.launchpad.net/1.0/~commenter",
                "x" * 2000,
                datetime(2024, 1, 2, tzinfo=UTC),
            ),
        ]

        comments = _fetch_bug_comments(mock_bug)

        assert len(comments[0]["body"]) == 1000

    def test_none_owner_link_defaults_to_unknown(self) -> None:
        """A message with no owner_link is attributed to 'unknown'."""
        mock_bug = MagicMock()
        mock_bug.messages = [
            _make_mock_message(
                "https://api.launchpad.net/1.0/~author",
                "Original description",
                datetime(2024, 1, 1, tzinfo=UTC),
            ),
            _make_mock_message(None, "A reply", datetime(2024, 1, 2, tzinfo=UTC)),
        ]

        comments = _fetch_bug_comments(mock_bug)

        assert comments[0]["author"] == "unknown"

    def test_none_date_created_stores_none(self) -> None:
        """A message with no date_created stores created_at=None."""
        mock_bug = MagicMock()
        mock_bug.messages = [
            _make_mock_message(
                "https://api.launchpad.net/1.0/~author",
                "Original description",
                datetime(2024, 1, 1, tzinfo=UTC),
            ),
            _make_mock_message(
                "https://api.launchpad.net/1.0/~commenter", "A reply", None
            ),
        ]

        comments = _fetch_bug_comments(mock_bug)

        assert comments[0]["created_at"] is None


class TestCollectBugsComments:
    """Tests for comment fetching/storage/hashing inside collect_bugs()."""

    def _make_mock_task(self, messages: list) -> MagicMock:
        mock_bug = MagicMock()
        mock_bug.id = 789
        mock_bug.title = "Bug with comments"
        mock_bug.description = "Original description"
        mock_bug.tags = []
        mock_bug.date_created = datetime(2024, 1, 1, tzinfo=UTC)
        mock_bug.date_last_updated = datetime(2024, 1, 2, tzinfo=UTC)
        mock_bug.web_link = "https://bugs.launchpad.net/bugs/789"
        mock_bug.messages = messages

        mock_task = MagicMock()
        mock_task.bug = mock_bug
        mock_task.status = "New"
        mock_task.owner_link = "https://api.launchpad.net/1.0/~author"
        mock_task.importance = "Low"
        mock_task.date_closed = None
        return mock_task

    def _make_mock_lp(self, tasks: list) -> MagicMock:
        mock_project = MagicMock()
        mock_project.searchTasks.return_value = tasks
        mock_lp = MagicMock()
        mock_lp.projects.__getitem__.return_value = mock_project
        return mock_lp

    def _make_insert_patch(self, captured: dict):
        def fake_insert(table):
            chain = MagicMock()
            chain.on_conflict_do_update.return_value = MagicMock()

            def capture_values(**kw):
                captured.update(kw)
                return chain

            stmt = MagicMock()
            stmt.values = capture_values
            return stmt

        return fake_insert

    async def test_comments_stored_on_issue(self, mocker) -> None:
        """Fetched comments (excluding the description) are stored on the Issue."""
        collector = LaunchpadCollector(projects=["snapcraft"])
        messages = [
            _make_mock_message(
                "https://api.launchpad.net/1.0/~author",
                "Original description",
                datetime(2024, 1, 1, tzinfo=UTC),
            ),
            _make_mock_message(
                "https://api.launchpad.net/1.0/~commenter",
                "A reply",
                datetime(2024, 1, 2, tzinfo=UTC),
            ),
        ]
        mock_task = self._make_mock_task(messages)
        mocker.patch.object(
            collector, "_get_launchpad", return_value=self._make_mock_lp([mock_task])
        )

        captured: dict = {}
        mocker.patch(
            "sqlalchemy.dialects.postgresql.insert",
            side_effect=self._make_insert_patch(captured),
        )

        await collector.collect_bugs("snapcraft", 1, AsyncMock())

        assert captured["comments"] == [
            {
                "author": "commenter",
                "body": "A reply",
                "created_at": "2024-01-02T00:00:00+00:00",
                "type": "comment",
            }
        ]

    async def test_no_comments_beyond_description_stores_empty_list(
        self, mocker
    ) -> None:
        """A bug with no replies (only the description) stores comments=[]."""
        collector = LaunchpadCollector(projects=["snapcraft"])
        messages = [
            _make_mock_message(
                "https://api.launchpad.net/1.0/~author",
                "Original description",
                datetime(2024, 1, 1, tzinfo=UTC),
            ),
        ]
        mock_task = self._make_mock_task(messages)
        mocker.patch.object(
            collector, "_get_launchpad", return_value=self._make_mock_lp([mock_task])
        )

        captured: dict = {}
        mocker.patch(
            "sqlalchemy.dialects.postgresql.insert",
            side_effect=self._make_insert_patch(captured),
        )

        await collector.collect_bugs("snapcraft", 1, AsyncMock())

        assert captured["comments"] == []

    async def test_new_comment_changes_content_hash(self, mocker) -> None:
        """Adding a new comment to an otherwise-unchanged bug changes content_hash."""
        collector = LaunchpadCollector(projects=["snapcraft"])
        description_message = _make_mock_message(
            "https://api.launchpad.net/1.0/~author",
            "Original description",
            datetime(2024, 1, 1, tzinfo=UTC),
        )

        async def _run_with_messages(messages: list) -> str:
            mock_task = self._make_mock_task(messages)
            mocker.patch.object(
                collector,
                "_get_launchpad",
                return_value=self._make_mock_lp([mock_task]),
            )
            captured: dict = {}
            mocker.patch(
                "sqlalchemy.dialects.postgresql.insert",
                side_effect=self._make_insert_patch(captured),
            )
            await collector.collect_bugs("snapcraft", 1, AsyncMock())
            return captured["content_hash"]

        hash_without_comment = await _run_with_messages([description_message])
        hash_with_comment = await _run_with_messages(
            [
                description_message,
                _make_mock_message(
                    "https://api.launchpad.net/1.0/~commenter",
                    "A new reply",
                    datetime(2024, 1, 3, tzinfo=UTC),
                ),
            ]
        )

        assert hash_without_comment != hash_with_comment

    async def test_comment_fetch_failure_does_not_abort_collection(
        self, mocker
    ) -> None:
        """A bug whose comments fail to fetch still gets collected, with comments=[]."""
        collector = LaunchpadCollector(projects=["snapcraft"])
        mock_task = self._make_mock_task([])
        # Force _fetch_bug_comments (called with this bug) to raise.
        mocker.patch(
            "craft_dashboard.collectors.launchpad._fetch_bug_comments",
            side_effect=RuntimeError("boom"),
        )
        mocker.patch.object(
            collector, "_get_launchpad", return_value=self._make_mock_lp([mock_task])
        )

        captured: dict = {}
        mocker.patch(
            "sqlalchemy.dialects.postgresql.insert",
            side_effect=self._make_insert_patch(captured),
        )

        count = await collector.collect_bugs("snapcraft", 1, AsyncMock())

        assert count == 1
        assert captured["comments"] == []


class TestCollectBugsIssueActivity:
    """Tests for IssueActivity creation during Launchpad bug collection."""

    def _make_mock_task(self, bug_id: int = 123, status: str = "New") -> MagicMock:
        mock_bug = MagicMock()
        mock_bug.id = bug_id
        mock_bug.title = "Activity test bug"
        mock_bug.description = "Test description"
        mock_bug.tags = []
        mock_bug.date_created = datetime(2024, 1, 1, tzinfo=UTC)
        mock_bug.date_last_updated = datetime(2024, 1, 2, tzinfo=UTC)
        mock_bug.web_link = f"https://bugs.launchpad.net/bugs/{bug_id}"

        mock_task = MagicMock()
        mock_task.bug = mock_bug
        mock_task.status = status
        mock_task.owner_link = "https://api.launchpad.net/1.0/~user"
        mock_task.importance = "Medium"
        mock_task.date_closed = (
            datetime(2024, 1, 3, tzinfo=UTC)
            if status in ("Fix Released", "Fix Committed")
            else None
        )
        return mock_task

    async def test_activity_recorded_for_new_bug(self, mocker) -> None:
        """First time seeing a bug records change_type='created'."""
        collector = LaunchpadCollector(projects=["snapcraft"])
        mock_task = self._make_mock_task(123, status="New")
        mocker.patch.object(
            collector,
            "_get_launchpad",
            return_value=MagicMock(
                projects={
                    "snapcraft": MagicMock(
                        searchTasks=MagicMock(return_value=[mock_task])
                    )
                }
            ),
        )
        mocker.patch(
            "craft_dashboard.collectors.launchpad._fetch_bug_comments", return_value=[]
        )

        mock_result = MagicMock()
        mock_result.one_or_none.return_value = None

        session = AsyncMock()
        session.scalar.return_value = None
        session.execute.return_value = mock_result

        await collector.collect_bugs("snapcraft", 1, session, collection_run_id=99)

        activities = [
            arg[0]
            for arg, _ in session.add.call_args_list
            if hasattr(arg[0], "change_type")
        ]
        assert len(activities) == 1
        assert activities[0].change_type == "created"
        assert activities[0].issue_number == 123
        assert activities[0].collection_run_id == 99

    async def test_activity_recorded_for_closed_bug(self, mocker) -> None:
        """Closing a previously open bug records change_type='closed'."""
        collector = LaunchpadCollector(projects=["snapcraft"])
        mock_task = self._make_mock_task(123, status="Fix Released")
        mocker.patch.object(
            collector,
            "_get_launchpad",
            return_value=MagicMock(
                projects={
                    "snapcraft": MagicMock(
                        searchTasks=MagicMock(return_value=[mock_task])
                    )
                }
            ),
        )
        mocker.patch(
            "craft_dashboard.collectors.launchpad._fetch_bug_comments", return_value=[]
        )

        mock_result = MagicMock()
        mock_result.one_or_none.return_value = (
            datetime(2024, 1, 1, tzinfo=UTC),
            None,
            "previous-hash",
        )

        session = AsyncMock()
        session.scalar.return_value = None
        session.execute.return_value = mock_result

        await collector.collect_bugs("snapcraft", 1, session, collection_run_id=99)

        activities = [
            arg[0]
            for arg, _ in session.add.call_args_list
            if hasattr(arg[0], "change_type")
        ]
        assert len(activities) == 1
        assert activities[0].change_type == "closed"

    async def _run_with_existing(self, mocker, existing_row) -> list:
        """Collect one unchanged-content bug against a given stored row."""
        collector = LaunchpadCollector(projects=["snapcraft"])
        mock_task = self._make_mock_task(123, status="New")
        mocker.patch.object(
            collector,
            "_get_launchpad",
            return_value=MagicMock(
                projects={
                    "snapcraft": MagicMock(
                        searchTasks=MagicMock(return_value=[mock_task])
                    )
                }
            ),
        )
        mocker.patch(
            "craft_dashboard.collectors.launchpad._fetch_bug_comments", return_value=[]
        )

        mock_result = MagicMock()
        mock_result.one_or_none.return_value = existing_row

        session = AsyncMock()
        session.scalar.return_value = None
        session.execute.return_value = mock_result

        await collector.collect_bugs("snapcraft", 1, session, collection_run_id=99)

        return [
            arg[0]
            for arg, _ in session.add.call_args_list
            if hasattr(arg[0], "change_type")
        ]

    async def test_no_activity_when_content_is_unchanged(self, mocker) -> None:
        """B13: re-fetching a bug whose content did not change records nothing.

        The incremental query re-returns bugs for reasons we do not store (and
        always re-covers the overlap window), so an unconditional insert would
        fabricate 'updated' events and grow the table without bound.
        """
        unchanged_hash = compute_content_hash(
            "Activity test bug", "Test description", "open", [], comments=[]
        )
        activities = await self._run_with_existing(
            mocker, (datetime(2024, 1, 1, tzinfo=UTC), None, unchanged_hash)
        )

        assert activities == []

    async def test_activity_recorded_when_content_changed(self, mocker) -> None:
        """B13: a genuine content change still records change_type='updated'."""
        activities = await self._run_with_existing(
            mocker, (datetime(2024, 1, 1, tzinfo=UTC), None, "stale-hash")
        )

        assert len(activities) == 1
        assert activities[0].change_type == "updated"

    async def test_no_activity_when_existing_is_sqlalchemy_row(self, mocker) -> None:
        """SQLAlchemy Row objects (which do not inherit from tuple) unpack correctly."""
        unchanged_hash = compute_content_hash(
            "Activity test bug", "Test description", "open", [], comments=[]
        )
        engine = create_engine("sqlite:///:memory:")
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT '2024-01-01T00:00:00+00:00' AS last_fetched_at, NULL AS closed_at, :h AS content_hash"
                ),
                {"h": unchanged_hash},
            ).one()

        activities = await self._run_with_existing(mocker, row)
        assert activities == []


class TestCollectBugsCommitCadence:
    """Regression tests for mid-run commits in collect_bugs()."""

    def _make_mock_task(self) -> MagicMock:
        """Create a minimal mock Launchpad bug task."""
        mock_bug = MagicMock()
        mock_bug.id = 123
        mock_bug.title = "Test bug"
        mock_bug.description = "Bug description"
        mock_bug.tags = []
        mock_bug.date_created = datetime(2024, 1, 1, tzinfo=UTC)
        mock_bug.date_last_updated = datetime(2024, 1, 2, tzinfo=UTC)
        mock_bug.web_link = "https://bugs.launchpad.net/bugs/123"

        mock_task = MagicMock()
        mock_task.bug = mock_bug
        mock_task.status = "New"
        mock_task.owner_link = None
        mock_task.importance = "Low"
        mock_task.date_closed = None
        return mock_task

    def _make_mock_lp(self, tasks: list) -> MagicMock:
        """Create a mock Launchpad client returning the given tasks."""
        mock_project = MagicMock()
        mock_project.searchTasks.return_value = tasks

        mock_lp = MagicMock()
        mock_lp.projects.__getitem__.return_value = mock_project
        return mock_lp

    def _make_insert_patch(self):
        """Return a fake insert function standing in for the postgres upsert."""

        def fake_insert(table):
            chain = MagicMock()
            chain.on_conflict_do_update.return_value = MagicMock()
            stmt = MagicMock()
            stmt.values.return_value = chain
            return stmt

        return fake_insert

    def _make_session(self) -> AsyncMock:
        """Create a session mock behaving like a first-run collect_bugs pass."""
        session = AsyncMock()
        # No stored watermark: the run is a full fetch, like the first run.
        session.scalar.return_value = None
        # Every session.execute() — the existing-row lookup and the upsert —
        # reports no prior row.
        session.execute.return_value = MagicMock()
        session.execute.return_value.one_or_none.return_value = None
        return session

    async def test_commits_periodically_not_once_at_the_end(self, mocker) -> None:
        """A run longer than one batch commits between batches.

        One transaction spanning the whole run held `issues` row locks while
        each iteration performed slow Launchpad fetches, starving the web
        app's connection pool behind it (2026-12-03 outage).
        """
        collector = LaunchpadCollector(projects=["snapcraft"])
        mocker.patch.object(
            collector,
            "_get_launchpad",
            return_value=self._make_mock_lp([self._make_mock_task() for _ in range(5)]),
        )
        mocker.patch(
            "sqlalchemy.dialects.postgresql.insert",
            side_effect=self._make_insert_patch(),
        )
        mocker.patch("craft_dashboard.collectors.launchpad._COMMIT_EVERY_N_BUGS", 2)
        session = self._make_session()

        count = await collector.collect_bugs("snapcraft", 1, session)

        assert count == 5
        # Batches of 2 upserts commit after the 2nd and the 4th; the final
        # commit covers the 5th — 3 commits, not 1.
        assert session.commit.call_count == 3

    async def test_small_run_commits_once_at_the_end(self, mocker) -> None:
        """A run shorter than one batch still gets its final commit."""
        collector = LaunchpadCollector(projects=["snapcraft"])
        mocker.patch.object(
            collector,
            "_get_launchpad",
            return_value=self._make_mock_lp([self._make_mock_task()]),
        )
        mocker.patch(
            "sqlalchemy.dialects.postgresql.insert",
            side_effect=self._make_insert_patch(),
        )
        session = self._make_session()

        count = await collector.collect_bugs("snapcraft", 1, session)

        assert count == 1
        assert session.commit.call_count == 1

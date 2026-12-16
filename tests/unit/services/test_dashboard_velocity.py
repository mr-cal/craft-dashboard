"""Tests for the dashboard velocity helpers."""

from datetime import UTC, datetime

from craft_dashboard.services.dashboard.velocity import _had_maintainer_response_by

_CHECKPOINT = datetime(2024, 6, 15, 12, 0, tzinfo=UTC)
_MAINTAINERS = {"alice"}


class TestHadMaintainerResponseBy:
    """A maintainer comment counts only when its timestamp is valid and on time."""

    def test_maintainer_comment_before_checkpoint(self) -> None:
        comments = [{"author": "alice", "created_at": "2024-06-01T00:00:00+00:00"}]
        assert _had_maintainer_response_by(comments, _MAINTAINERS, _CHECKPOINT) is True

    def test_maintainer_comment_after_checkpoint_does_not_count(self) -> None:
        comments = [{"author": "alice", "created_at": "2024-07-01T00:00:00+00:00"}]
        assert _had_maintainer_response_by(comments, _MAINTAINERS, _CHECKPOINT) is False

    def test_non_maintainer_comment_does_not_count(self) -> None:
        comments = [{"author": "bob", "created_at": "2024-06-01T00:00:00+00:00"}]
        assert _had_maintainer_response_by(comments, _MAINTAINERS, _CHECKPOINT) is False

    def test_unparseable_maintainer_timestamp_is_skipped_not_counted(self) -> None:
        """Regression: an unparseable timestamp used to return True, silently
        clearing the waiting flag. It must be skipped instead."""
        comments = [{"author": "alice", "created_at": "not-a-timestamp"}]
        assert _had_maintainer_response_by(comments, _MAINTAINERS, _CHECKPOINT) is False

    def test_valid_comment_still_counts_alongside_unparseable(self) -> None:
        comments = [
            {"author": "alice", "created_at": "garbage"},
            {"author": "alice", "created_at": "2024-06-01T00:00:00+00:00"},
        ]
        assert _had_maintainer_response_by(comments, _MAINTAINERS, _CHECKPOINT) is True

    def test_no_comments(self) -> None:
        assert _had_maintainer_response_by([], _MAINTAINERS, _CHECKPOINT) is False

"""Tests for the Launchpad project-name conventions."""

from craft_dashboard.project_names import (
    is_launchpad_db_name,
    is_launchpad_slug,
    launchpad_base_name,
    launchpad_db_name,
    launchpad_slug,
)


class TestLaunchpadDetection:
    def test_db_name_detected(self) -> None:
        assert is_launchpad_db_name("snapcraft (launchpad)") is True

    def test_slug_detected(self) -> None:
        assert is_launchpad_slug("snapcraft-launchpad") is True

    def test_plain_name_is_neither(self) -> None:
        assert is_launchpad_db_name("snapcraft") is False
        assert is_launchpad_slug("snapcraft") is False

    def test_slug_is_not_a_db_name(self) -> None:
        assert is_launchpad_db_name("snapcraft-launchpad") is False

    def test_db_name_is_not_a_slug(self) -> None:
        assert is_launchpad_slug("snapcraft (launchpad)") is False


class TestLaunchpadConversions:
    def test_slug_to_db_name(self) -> None:
        assert launchpad_db_name("snapcraft-launchpad") == "snapcraft (launchpad)"

    def test_db_name_to_slug(self) -> None:
        assert launchpad_slug("snapcraft (launchpad)") == "snapcraft-launchpad"

    def test_round_trip(self) -> None:
        assert launchpad_slug(launchpad_db_name("rockcraft-launchpad")) == (
            "rockcraft-launchpad"
        )

    def test_base_name_from_db_name(self) -> None:
        assert launchpad_base_name("snapcraft (launchpad)") == "snapcraft"

    def test_base_name_from_slug(self) -> None:
        assert launchpad_base_name("snapcraft-launchpad") == "snapcraft"

    def test_base_name_keeps_org_prefix(self) -> None:
        # A qualified ref prefix keeps its org segment; only the LP suffix is
        # stripped, matching the external-URL builder's prior behaviour.
        assert launchpad_base_name("canonical/snapcraft (launchpad)") == (
            "canonical/snapcraft"
        )

    def test_base_name_passthrough_for_non_launchpad(self) -> None:
        assert launchpad_base_name("snapcraft") == "snapcraft"

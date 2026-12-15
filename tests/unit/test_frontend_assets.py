"""Tests for frontend asset configuration."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class TestFrontendAssets:
    def test_trends_js_supports_dark_mode_chart_updates(self) -> None:
        """The trends script adapts chart colors when the theme changes,
        via the shared chart-common.js module it imports."""
        trends_contents = (ROOT / "craft_dashboard/static/js/trends.js").read_text()
        common_contents = (
            ROOT / "craft_dashboard/static/js/chart-common.js"
        ).read_text()

        assert "chart-common.js" in trends_contents
        assert (
            'document.documentElement.classList.contains("is-dark")' in common_contents
        )
        assert "Chart.defaults.color" in common_contents
        assert "Chart.defaults.borderColor" in common_contents
        assert "MutationObserver" in common_contents
        assert "dataset.theme" in common_contents
        assert "data-darkreader-scheme" in common_contents
        assert "data-darkreader-mode" in common_contents

    def test_custom_css_dark_mode_overrides_are_site_specific(self) -> None:
        """Vanilla's .is-dark palette carries the dark theme; custom.css only
        overrides site-specific components (pills, deltas, badges) on top.

        Component-level rewrites of Vanilla classes would drift from the
        upstream palette — the previous hand-rolled remap did exactly that.
        """
        contents = (ROOT / "craft_dashboard/static/css/custom.css").read_text()

        assert "html.is-dark .dash-pill--green" in contents
        assert "html.is-dark .kpi-delta--positive" in contents
        assert "html.is-dark .similarity-fill" in contents
        assert "html.is-dark .multiselect__badge" in contents
        # No legacy marker class, no Vanilla variable remaps, no
        # prefers-color-scheme duplication, no paper-theme dependency.
        assert "is-dark-theme" not in contents
        assert "--vf-color-" not in contents
        assert "prefers-color-scheme" not in contents
        assert "is-paper" not in contents

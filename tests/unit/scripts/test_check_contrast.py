"""Tests for the WCAG contrast checker."""

from __future__ import annotations

import pytest
from scripts.check_contrast import (
    CSS_PATH,
    _contrast,
    _parse_blocks,
    _relative_luminance,
    _resolve,
    main,
)


class TestContrastMath:
    def test_white_on_black_is_21_to_1(self) -> None:
        assert _contrast("#ffffff", "#000000") == 21.0

    def test_identical_colors_are_1_to_1(self) -> None:
        assert _contrast("#262626", "#262626") == 1.0

    def test_luminance_is_symmetric_in_channel_order(self) -> None:
        # Red-dominant vs blue-dominant: red contributes more luminance.
        assert _relative_luminance("#ff0000") > _relative_luminance("#0000ff")

    def test_three_digit_colors_expand(self) -> None:
        assert _relative_luminance("#fff") == _relative_luminance("#ffffff")


class TestParsing:
    def test_both_theme_blocks_are_parsed(self) -> None:
        blocks = _parse_blocks(CSS_PATH.read_text())
        assert "html" in blocks
        assert "html.is-dark" in blocks
        assert "--app-background" in blocks["html"]
        assert "--app-background" in blocks["html.is-dark"]

    def test_resolve_follows_var_references(self) -> None:
        vars_ = {"--app-a": "var(--app-b)", "--app-b": "#123456"}
        assert _resolve("--app-a", vars_) == "#123456"

    def test_resolve_rejects_non_hex(self) -> None:
        with pytest.raises(ValueError, match="does not resolve"):
            _resolve("--app-a", {"--app-a": "var(--app-b)", "--app-b": "inherit"})


class TestGate:
    def test_all_pairs_in_the_stylesheet_pass(self) -> None:
        """The shipped color pairs meet their WCAG thresholds.

        Running the full check here keeps the gate inside `make test`, so a
        token change that breaks a pair fails the suite instead of waiting
        for someone to rerun the script.
        """
        assert main() == 0

"""Check WCAG contrast for the color pairs the UI actually renders.

Token-level ratios are not enough: a color that passes on one surface can
fail on another (the accent on the sort-active background is the known
trap). This script asserts every foreground/background pair the styles
combine, using the values from custom.css so the check cannot drift from
the stylesheets.

Usage: uv run python scripts/check_contrast.py
Exits non-zero when any pair is below its threshold.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

CSS_PATH = Path(__file__).resolve().parents[1] / "craft_dashboard/static/css/custom.css"

_RGB6_LEN = 6
_SRGB_LINEAR_THRESHOLD = 0.04045

AA_TEXT = 4.5
AA_UI = 3.0

# Each entry: (foreground, background, threshold, theme, label) where
# foreground/background name CSS custom properties resolved per theme.
PAIRS = [
    ("--app-text", "--app-background", AA_TEXT, "dark", "body text on page"),
    ("--app-text", "--app-surface", AA_TEXT, "dark", "body text on cards"),
    ("--app-text-muted", "--app-background", AA_TEXT, "dark", "muted text on page"),
    ("--app-text-muted", "--app-surface", AA_TEXT, "dark", "muted text on cards"),
    ("--app-accent", "--app-background", AA_TEXT, "dark", "accent as text on page"),
    ("--app-accent", "--app-surface", AA_TEXT, "dark", "accent as text on cards"),
    (
        "--app-text",
        "--app-sort-active",
        AA_TEXT,
        "dark",
        "active sort link on highlight",
    ),
    (
        "--app-status-error-text",
        "--app-background",
        AA_TEXT,
        "dark",
        "error text on page",
    ),
    (
        "--app-status-warning-text",
        "--app-background",
        AA_TEXT,
        "dark",
        "warning text on page",
    ),
    (
        "--app-status-success-text",
        "--app-background",
        AA_TEXT,
        "dark",
        "success text on page",
    ),
    (
        "--app-score-high-text",
        "--app-score-high",
        AA_TEXT,
        "dark",
        "text on high score badge",
    ),
    (
        "--app-score-medium-text",
        "--app-score-medium",
        AA_TEXT,
        "dark",
        "text on medium score badge",
    ),
    (
        "--app-score-low-text",
        "--app-score-low",
        AA_TEXT,
        "dark",
        "text on low score badge",
    ),
    ("--app-accent-contrast", "--app-accent", AA_TEXT, "dark", "text on accent fill"),
    (
        "--app-status-on",
        "--app-status-success",
        AA_TEXT,
        "dark",
        "text on success fill",
    ),
    ("--app-notice-text", "--app-notice-background", AA_TEXT, "dark", "notice text"),
    ("--app-text", "--app-background", AA_TEXT, "light", "body text on page"),
    ("--app-text", "--app-surface", AA_TEXT, "light", "body text on cards"),
    ("--app-text-muted", "--app-background", AA_TEXT, "light", "muted text on page"),
    ("--app-text-muted", "--app-surface", AA_TEXT, "light", "muted text on cards"),
    ("--app-accent", "--app-background", AA_TEXT, "light", "accent as text on page"),
    (
        "--app-status-error-text",
        "--app-background",
        AA_TEXT,
        "light",
        "error text on page",
    ),
    (
        "--app-status-warning-text",
        "--app-background",
        AA_TEXT,
        "light",
        "warning text on page",
    ),
    (
        "--app-status-success-text",
        "--app-background",
        AA_TEXT,
        "light",
        "success text on page",
    ),
    (
        "--app-score-high-text",
        "--app-score-high",
        AA_TEXT,
        "light",
        "text on high score badge",
    ),
    (
        "--app-score-medium-text",
        "--app-score-medium",
        AA_TEXT,
        "light",
        "text on medium score badge",
    ),
    (
        "--app-score-low-text",
        "--app-score-low",
        AA_TEXT,
        "light",
        "text on low score badge",
    ),
    ("--app-accent-contrast", "--app-accent", AA_TEXT, "light", "text on accent fill"),
    (
        "--app-status-on",
        "--app-status-success",
        AA_TEXT,
        "light",
        "text on success fill",
    ),
    ("--app-notice-text", "--app-notice-background", AA_TEXT, "light", "notice text"),
    ("--app-tooltip-text", "--app-tooltip-background", AA_TEXT, "dark", "tooltip text"),
    (
        "--app-tooltip-text",
        "--app-tooltip-background",
        AA_TEXT,
        "light",
        "tooltip text",
    ),
    ("--app-chip-text", "--app-chip-background", AA_TEXT, "dark", "chip text"),
    ("--app-chip-text", "--app-chip-background", AA_TEXT, "light", "chip text"),
    ("--app-accent", "--app-sort-active", AA_UI, "dark", "accent UI on sort highlight"),
]


def _relative_luminance(hex_color: str) -> float:
    """WCAG 2.x relative luminance of a hex color like #rrggbb."""
    value = hex_color.lstrip("#")
    if len(value) == _RGB6_LEN // 2:
        value = "".join(ch * 2 for ch in value)
    r, g, b = (int(value[i : i + 2], 16) / 255 for i in (0, 2, 4))

    def linearize(channel: float) -> float:
        # The 0.04045/12.92 split and 2.4 gamma are the sRGB transfer
        # function from the WCAG 2.x definition.
        return (
            channel / 12.92
            if channel <= _SRGB_LINEAR_THRESHOLD
            else ((channel + 0.055) / 1.055) ** 2.4
        )

    return 0.2126 * linearize(r) + 0.7152 * linearize(g) + 0.0722 * linearize(b)


def _contrast(fg: str, bg: str) -> float:
    l1, l2 = _relative_luminance(fg), _relative_luminance(bg)
    if l1 < l2:
        l1, l2 = l2, l1
    return (l1 + 0.05) / (l2 + 0.05)


def _parse_blocks(css: str) -> dict[str, dict[str, str]]:
    """Return {selector: {var-name: value}} for the html / html.is-dark blocks."""
    blocks: dict[str, dict[str, str]] = {}
    for match in re.finditer(r"(html(?:\.is-dark)?)\s*\{([^}]*)\}", css):
        selector, body = match.group(1), match.group(2)
        vars_: dict[str, str] = {}
        for var_match in re.finditer(r"(--app-[a-z0-9-]+)\s*:\s*([^;]+);", body):
            vars_[var_match.group(1)] = var_match.group(2).strip()
        blocks[selector] = vars_
    return blocks


def _resolve(token: str, theme_vars: dict[str, str]) -> str:
    """Follow var() references until a literal color remains."""
    value = theme_vars.get(token, token)
    for _ in range(10):
        ref = re.fullmatch(r"var\((--app-[a-z0-9-]+)\)", value.strip())
        if not ref:
            break
        value = theme_vars[ref.group(1)]
    if not re.fullmatch(r"#[0-9a-fA-F]{3,6}", value.strip()):
        raise ValueError(f"{token!r} does not resolve to a hex color: {value!r}")
    return value.strip()


def main() -> int:
    """Check every pair and exit non-zero on the first failure."""
    css = CSS_PATH.read_text()
    blocks = _parse_blocks(css)
    theme_selectors = {"light": "html", "dark": "html.is-dark"}

    failures = []
    for fg_token, bg_token, threshold, theme, label in PAIRS:
        try:
            fg = _resolve(fg_token, blocks[theme_selectors[theme]])
            bg = _resolve(bg_token, blocks[theme_selectors[theme]])
        except (KeyError, ValueError) as exc:
            failures.append(f"{theme}: {label} — cannot resolve: {exc}")
            continue
        ratio = _contrast(fg, bg)
        status = "ok" if ratio >= threshold else "FAIL"
        marker = "" if status == "ok" else "  <-- FAIL"
        print(f"{theme:5} {ratio:5.2f}:1 (min {threshold:.1f}) {label}{marker}")
        if ratio < threshold:
            failures.append(
                f"{theme}: {label} — {fg_token} on {bg_token} = {ratio:.2f}:1, "
                f"needs {threshold}:1"
            )

    if failures:
        print("\nContrast failures:")
        for failure in failures:
            print(f"  - {failure}")
        return 1
    print("\nAll contrast pairs pass.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

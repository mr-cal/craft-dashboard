"""End-to-end tests for the day/night theme plumbing.

The theme system has three signals that must stay in sync: the
``is-dark-theme`` class on <html>, the ``data-theme`` attribute, and the
``<meta name="color-scheme">`` declaration (Dark Reader reads a strict
``dark``/``light`` value from it). The toggle also persists the choice
and updates ``<meta name="theme-color">``.
"""

from __future__ import annotations

import pytest

from tests.end_to_end.helpers import make_script, run_puppeteer

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.slow,
]

READ_STATE = """\
    const read = () => page.evaluate(() => ({
      is_dark: document.documentElement.classList.contains('is-dark-theme'),
      data_theme: document.documentElement.dataset.theme,
      color_scheme_meta: document.querySelector('meta[name="color-scheme"]').content,
      theme_color_meta: document.querySelector('meta[name="theme-color"]').content,
      aria_pressed: document.getElementById('theme-toggle')
        ? document.getElementById('theme-toggle').getAttribute('aria-pressed')
        : null,
      stored: (() => { try { return localStorage.getItem('theme'); } catch (e) { return 'blocked'; } })(),
    }));
"""


class TestThemePlumbing:
    def test_toggle_updates_signals_and_persists(self, seeded_url: str) -> None:
        script = make_script(f"""\
    await page.setViewport({{width: 1440, height: 900}});
    await page.goto(`${{BASE}}/`, {{waitUntil: 'networkidle0', timeout: 30000}});
    await new Promise(r => setTimeout(r, 500));

{READ_STATE}
    const initial = await read();

    await page.click('#theme-toggle');
    await new Promise(r => setTimeout(r, 200));
    const after_toggle = await read();

    await page.reload({{waitUntil: 'networkidle0'}});
    await new Promise(r => setTimeout(r, 500));
    const after_reload = await read();

    console.log(JSON.stringify({{initial, after_toggle, after_reload}}));
""")
        result = run_puppeteer(script, base_url=seeded_url, timeout=30)

        initial = result["initial"]
        assert initial["data_theme"] == "light", (
            "Headless Chrome defaults to prefers-color-scheme: light"
        )
        assert not initial["is_dark"]
        assert initial["color_scheme_meta"] == "light"
        assert initial["aria_pressed"] == "false"
        assert initial["stored"] is None

        after_toggle = result["after_toggle"]
        assert after_toggle["data_theme"] == "dark"
        assert after_toggle["is_dark"]
        assert after_toggle["color_scheme_meta"] == "dark"
        assert after_toggle["theme_color_meta"] == "#13161b"
        assert after_toggle["aria_pressed"] == "true"
        assert after_toggle["stored"] == "dark"

        after_reload = result["after_reload"]
        assert after_reload["data_theme"] == "dark", "Toggle must survive reload"
        assert after_reload["color_scheme_meta"] == "dark"
        assert after_reload["theme_color_meta"] == "#13161b"

    def test_follows_emulated_color_scheme(self, seeded_url: str) -> None:
        script = make_script(f"""\
    await page.emulateMediaFeatures([
      {{name: 'prefers-color-scheme', value: 'dark'}},
    ]);
    await page.setViewport({{width: 1440, height: 900}});
    await page.goto(`${{BASE}}/`, {{waitUntil: 'networkidle0', timeout: 30000}});
    await new Promise(r => setTimeout(r, 500));

{READ_STATE}
    const dark = await read();

    await page.emulateMediaFeatures([
      {{name: 'prefers-color-scheme', value: 'light'}},
    ]);
    await page.reload({{waitUntil: 'networkidle0'}});
    await new Promise(r => setTimeout(r, 500));
    const light = await read();

    console.log(JSON.stringify({{dark, light}}));
""")
        result = run_puppeteer(script, base_url=seeded_url, timeout=30)

        assert result["dark"]["data_theme"] == "dark"
        assert result["dark"]["color_scheme_meta"] == "dark"
        assert result["light"]["data_theme"] == "light"
        assert result["light"]["color_scheme_meta"] == "light"

    def test_blocked_storage_does_not_break_the_page(self, seeded_url: str) -> None:
        script = make_script(f"""\
    const errors = [];
    page.on('pageerror', e => errors.push(String(e)));
    await page.evaluateOnNewDocument(() => {{
      Object.defineProperty(window, 'localStorage', {{
        get() {{ throw new Error('storage blocked'); }},
      }});
    }});
    await page.setViewport({{width: 1440, height: 900}});
    await page.goto(`${{BASE}}/`, {{waitUntil: 'networkidle0', timeout: 30000}});
    await new Promise(r => setTimeout(r, 500));

{READ_STATE}
    const loaded = await read();
    const has_header = await page.evaluate(
      () => !!document.getElementById('navigation'));
    const body_text = await page.evaluate(
      () => document.body.innerText.slice(0, 200));

    await page.click('#theme-toggle');
    await new Promise(r => setTimeout(r, 200));
    const after_toggle = await read();

    console.log(JSON.stringify({{errors, loaded, has_header, body_text, after_toggle}}));
""")
        result = run_puppeteer(script, base_url=seeded_url, timeout=30)

        assert result["has_header"], "Page must render with storage blocked"
        assert "Server error" not in result["body_text"]
        assert result["errors"] == [], (
            f"Blocked storage must not raise: {result['errors']}"
        )
        # The bootstrap falls back to the OS preference (light in headless).
        assert result["loaded"]["data_theme"] == "light"
        assert result["loaded"]["stored"] == "blocked"
        # Toggling still works; the choice simply is not persisted.
        assert result["after_toggle"]["data_theme"] == "dark"
        assert result["after_toggle"]["color_scheme_meta"] == "dark"

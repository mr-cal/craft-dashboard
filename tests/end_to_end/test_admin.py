"""End-to-end tests for the admin pages.

The admin UI renders without authentication; only its mutating POST
endpoints require the admin token. These tests cover the htmx flows the
suite would otherwise never touch: the system-status poller (the only
``load``/interval trigger on the site, feeding the ``htmx:afterRequest``
handler in base.html) and the HX-Trigger toast pipeline, which htmx
processes natively — response-header events fire even for ``swap: none``
requests.
"""

from __future__ import annotations

import pytest

from tests.end_to_end.helpers import make_script, run_puppeteer

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.slow,
]


class TestAdminOverview:
    def test_admin_page_renders_with_seeded_data(self, seeded_url: str) -> None:
        script = make_script("""\
    await page.setViewport({width: 1440, height: 900});
    await page.goto(`${BASE}/admin`, {waitUntil: 'networkidle0', timeout: 30000});
    await new Promise(r => setTimeout(r, 1000));

    const state = await page.evaluate(() => ({
      heading: document.querySelector('h2') ? document.querySelector('h2').textContent.trim() : null,
      has_tabs: Array.from(document.querySelectorAll('.p-tabs__link')).some(
        (a) => a.textContent.trim() === 'Ingestion'
      ),
      has_schedule_table: !!document.querySelector('table'),
      has_poller: !!document.querySelector('[data-system-status-poller]'),
      nav_visible: !!document.getElementById('navigation'),
    }));

    console.log(JSON.stringify(state));
""")
        result = run_puppeteer(script, base_url=seeded_url, timeout=30)

        assert result["nav_visible"], "Admin page must render inside the app shell"
        assert result["heading"] == "Admin", "Expected the Admin page heading"
        assert result["has_tabs"], "Expected the Ingestion/LLM Evaluations tabs"
        assert result["has_schedule_table"], "Expected the refresh-schedule table"
        assert result["has_poller"], "Expected the status poller element"

    def test_status_poller_updates_indicators(self, seeded_url: str) -> None:
        """The overview polls /admin/status on load; the htmx:afterRequest
        handler in base.html feeds the response to applySystemStatus, which
        marks each indicator idle/running. The seeded stack has never run
        collection or evaluation, so both dots must read idle."""
        script = make_script("""\
    await page.setViewport({width: 1440, height: 900});
    await page.goto(`${BASE}/admin`, {waitUntil: 'networkidle0', timeout: 30000});
    await new Promise(r => setTimeout(r, 1500));

    const state = await page.evaluate(() => {
      const kinds = {};
      document.querySelectorAll('[data-system-status-kind]').forEach((el) => {
        kinds[el.dataset.systemStatusKind] = {
          title: el.getAttribute('title'),
          running: !!el.querySelector('.system-status-dot.is-running'),
        };
      });
      return {
        kinds,
        has_poller: !!document.querySelector('[data-system-status-poller]'),
      };
    });

    console.log(JSON.stringify(state));
""")
        result = run_puppeteer(script, base_url=seeded_url, timeout=30)

        assert result["has_poller"], "Expected the status poller element"
        for kind in ("collection", "evaluation"):
            indicator = result["kinds"].get(kind)
            assert indicator is not None, f"Missing {kind} status indicator"
            assert kind.capitalize() in indicator["title"], (
                f"{kind} indicator title should be updated by the poller, "
                f"got: {indicator['title']!r}"
            )
            assert indicator["running"] is False, (
                "No collection runs in the seeded stack, so the dot must be idle"
            )


class TestAdminToastPipeline:
    def test_hx_trigger_response_shows_exactly_one_toast(self, seeded_url: str) -> None:
        """htmx processes the HX-Trigger response header natively; the admin
        endpoints use it to raise toasts. This pins the flow through htmx 4
        (where header events moved to after-swap) and guards against the
        dispatch helper being reintroduced alongside it — which would show
        two toasts. /admin/logout needs no admin token and only checks the
        origin, so a same-origin htmx request from the page is the one
        end-to-end path that exercises this without secrets.
        """
        script = make_script("""\
    await page.setViewport({width: 1440, height: 900});
    await page.goto(`${BASE}/admin`, {waitUntil: 'networkidle0', timeout: 30000});
    await new Promise(r => setTimeout(r, 500));

    const errors = [];
    page.on('pageerror', e => errors.push(String(e)));

    await page.evaluate(() => htmx.ajax('POST', '/admin/logout', {swap: 'none'}));
    await new Promise(r => setTimeout(r, 800));

    const state = await page.evaluate(() => {
      const toasts = Array.from(document.querySelectorAll('#toast-container .toast'));
      return {
        toast_count: toasts.length,
        texts: toasts.map(t => t.textContent.trim()),
      };
    });

    console.log(JSON.stringify({errors, ...state}));
""")
        result = run_puppeteer(script, base_url=seeded_url, timeout=30)

        assert result["errors"] == [], f"Page must not raise: {result['errors']}"
        assert result["toast_count"] == 1, (
            f"Expected exactly one toast, got {result['toast_count']}"
        )
        assert any("Logged out." in text for text in result["texts"]), (
            f"Expected the logout toast, got: {result['texts']}"
        )

"""End-to-end tests for issue detail related-work provenance."""

from __future__ import annotations

import pytest

from tests.end_to_end.helpers import make_script, run_puppeteer

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.slow,
]


class TestIssueDetailMarkdownRendering:
    """The issue body must render as Markdown and be sanitized.

    Seed issue rockcraft#2001 carries a body with structural Markdown
    (heading, table, fenced code, link) plus a raw <script> tag and an
    <img onerror=...> handler. Issue bodies come from anyone who can file
    an issue on a tracked repo, so nothing executable may survive.
    """

    def test_markdown_renders_and_hostile_payload_is_sanitized(
        self, seeded_url: str
    ) -> None:
        script = make_script("""\
    await page.goto(`${BASE}/issues/rockcraft/2001`, {waitUntil: 'networkidle0', timeout: 30000});
    await new Promise(r => setTimeout(r, 1000));

    const result = await page.evaluate(() => {
      const body = document.getElementById('issue-body');
      if (!body) return { has_body: false };
      return {
        has_body: true,
        has_heading: !!body.querySelector('h2'),
        heading_text: body.querySelector('h2') ? body.querySelector('h2').textContent.trim() : null,
        has_table: !!body.querySelector('table'),
        table_rows: body.querySelectorAll('table tr').length,
        has_code_block: !!body.querySelector('pre code'),
        code_text: body.querySelector('pre code') ? body.querySelector('pre code').textContent.trim() : null,
        has_link: !!body.querySelector('a[href="https://snapcraft.io/docs"]'),
        inline_code: Array.from(body.querySelectorAll('code')).some(c => c.textContent === 'craft init'),
        script_tags: body.querySelectorAll('script').length,
        onerror_attrs: body.querySelectorAll('[onerror]').length,
        page_pwned: window.__e2ePwned === true,
        page_onerror_fired: window.__e2eOnerror === true,
      };
    });

    console.log(JSON.stringify(result));
""")
        result = run_puppeteer(script, base_url=seeded_url, timeout=30)

        assert result["has_body"], "Expected #issue-body on the detail page"
        assert result["has_heading"], "Expected Markdown heading to render"
        assert result["heading_text"] == "Build summary"
        assert result["has_table"], "Expected Markdown table to render"
        assert result["table_rows"] == 3, "Expected header + 2 body rows"
        assert result["has_code_block"], "Expected fenced code block to render"
        assert result["code_text"] == "craft init my-snap"
        assert result["has_link"], "Expected Markdown link to render"
        assert result["inline_code"], "Expected inline code span to render"
        assert result["script_tags"] == 0, "Raw <script> must be stripped"
        assert result["onerror_attrs"] == 0, "onerror handler must be stripped"
        assert not result["page_pwned"], "Stripped <script> must not execute"
        assert not result["page_onerror_fired"], "Stripped onerror must not fire"


class TestIssueDetailRelatedWork:
    def test_issue_detail_shows_related_work_and_triage_indicator(
        self, seeded_url: str
    ) -> None:
        script = make_script("""\
    await page.goto(`${BASE}/issues/rockcraft/2001`, {waitUntil: 'networkidle0', timeout: 30000});
    await new Promise(r => setTimeout(r, 1000));

    const detail = await page.evaluate(() => {
      const panel = Array.from(document.querySelectorAll('section.issue-detail-card'))
        .find(section => section.textContent.includes('Related work'));
      const panelText = panel ? panel.textContent.replace(/\\s+/g, ' ').trim() : '';
      const link = panel ? panel.querySelector('a[href="/issues/rockcraft/2002"]') : null;
      return {
        has_panel: !!panel,
        panel_text: panelText,
        link_href: link ? link.getAttribute('href') : null,
        link_text: link ? link.textContent.trim() : null,
      };
    });

    await page.goto(`${BASE}/issues?project=rockcraft`, {waitUntil: 'networkidle0', timeout: 30000});
    await new Promise(r => setTimeout(r, 1000));

    const table = await page.evaluate(() => {
      const row = Array.from(document.querySelectorAll('table tbody tr'))
        .find(tr => tr.textContent.includes('#2001'));
      const indicator = row ? row.querySelector('.related-work-indicator') : null;
      return {
        has_row: !!row,
        indicator_text: indicator ? indicator.textContent.trim() : null,
      };
    });

    console.log(JSON.stringify({detail, table}));
""")
        result = run_puppeteer(script, base_url=seeded_url, timeout=30)

        assert result["detail"]["has_panel"], (
            "Expected related work panel on detail page"
        )
        assert "Likely Fixed By" in result["detail"]["panel_text"]
        assert "rockcraft#2" in result["detail"]["panel_text"]
        assert "80%" in result["detail"]["panel_text"]
        assert result["detail"]["link_href"] == "/issues/rockcraft/2002"
        assert result["detail"]["link_text"] == "rockcraft#2"
        assert result["table"]["has_row"], "Expected rockcraft issue row on triage page"
        assert result["table"]["indicator_text"] == "Related work"

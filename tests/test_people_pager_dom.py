"""Browser-DOM tests for the company people-list pager.

The unit suite mocks ``page.evaluate``, so ``PEOPLE_PAGER_PRESENT_JS`` and
``CLICK_PEOPLE_PAGER_JS`` never execute there. These cases run the real
programs against a synthetic listing in headless chromium.

The pager is the last visible ``main button`` after the last ``/in/`` link
that is not inside a person card. The button's text is locale-dependent, so
each case is asked in English, German and an opaque token and must answer
the same way.

Skipped automatically when chromium is not installed; run locally after
``uv run patchright install chromium --no-shell``.
"""

from __future__ import annotations

import pytest
from patchright.async_api import async_playwright

from linkedin_mcp_server.scraping.capture import (
    CLICK_PEOPLE_PAGER_JS,
    PEOPLE_PAGER_PRESENT_JS,
)

pytestmark = [
    pytest.mark.browser_dom,
    pytest.mark.xdist_group("browser_runtime"),
]

PAGER_LABELS = ("Show more results", "Mehr Ergebnisse anzeigen", "q7n2p1")


@pytest.fixture
async def dom_page():
    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch(
                channel="chromium", headless=True
            )
            page = await browser.new_page()
        except Exception as exc:  # pragma: no cover - environment dependent
            pytest.skip(f"chromium unavailable: {exc}")
        try:
            yield page
        finally:
            await browser.close()


def _listing(*, pager: str | None, extra: str = "") -> str:
    pager_html = ""
    if pager is not None:
        pager_html = (
            f'<button type="button" onclick="'
            f"document.body.setAttribute('data-clicked','pager')"
            f'">{pager}</button>'
        )
    return f"""<!DOCTYPE html><html><body><main>
      <div class="card">
        <a href="/in/ada-lovelace/">Ada</a>
        <button type="button"
          onclick="document.body.setAttribute('data-clicked','card')"
          >Follow</button>
      </div>
      <div class="card">
        <a href="/in/grace-hopper/">Grace</a>
      </div>
      {pager_html}
      {extra}
    </main></body></html>"""


class TestPeoplePager:
    @pytest.mark.parametrize("label", PAGER_LABELS)
    async def test_the_button_after_the_last_person_is_the_pager(self, dom_page, label):
        await dom_page.set_content(_listing(pager=label))
        assert await dom_page.evaluate(PEOPLE_PAGER_PRESENT_JS) is True
        assert await dom_page.evaluate(CLICK_PEOPLE_PAGER_JS) is True
        assert (
            await dom_page.evaluate("document.body.getAttribute('data-clicked')")
            == "pager"
        )

    async def test_a_button_inside_a_person_card_is_not_the_pager(self, dom_page):
        await dom_page.set_content(_listing(pager=None))
        assert await dom_page.evaluate(PEOPLE_PAGER_PRESENT_JS) is False
        assert await dom_page.evaluate(CLICK_PEOPLE_PAGER_JS) is False
        assert (
            await dom_page.evaluate("document.body.getAttribute('data-clicked')")
            is None
        )

    async def test_a_button_before_the_last_person_is_not_the_pager(self, dom_page):
        html = """<!DOCTYPE html><html><body><main>
          <button type="button">Filter</button>
          <div class="card"><a href="/in/ada-lovelace/">Ada</a></div>
        </main></body></html>"""
        await dom_page.set_content(html)
        assert await dom_page.evaluate(PEOPLE_PAGER_PRESENT_JS) is False

    async def test_a_hidden_button_is_not_the_pager(self, dom_page):
        html = _listing(
            pager=None,
            extra='<button type="button" style="display:none">Show more</button>',
        )
        await dom_page.set_content(html)
        assert await dom_page.evaluate(PEOPLE_PAGER_PRESENT_JS) is False

    async def test_the_last_of_two_buttons_after_the_list_is_clicked(self, dom_page):
        html = _listing(
            pager="Show more",
            extra=(
                '<button type="button" onclick="'
                "document.body.setAttribute('data-clicked','later')"
                '">Later</button>'
            ),
        )
        await dom_page.set_content(html)
        assert await dom_page.evaluate(CLICK_PEOPLE_PAGER_JS) is True
        assert (
            await dom_page.evaluate("document.body.getAttribute('data-clicked')")
            == "later"
        )

    async def test_no_people_means_no_pager(self, dom_page):
        await dom_page.set_content(
            "<!DOCTYPE html><html><body><main>"
            "<button type='button'>Show more</button>"
            "</main></body></html>"
        )
        assert await dom_page.evaluate(PEOPLE_PAGER_PRESENT_JS) is False

    async def test_a_pager_inside_the_list_wrapper_is_still_the_pager(self, dom_page):
        """A section around the cards also holds /in/ links. That wrapper is
        the list, not a person card, so the pager after the last card still
        counts."""
        html = """<!DOCTYPE html><html><body><main>
          <section>
            <div class="card">
              <a href="/in/ada-lovelace/">Ada</a>
              <button type="button"
                onclick="document.body.setAttribute('data-clicked','card')"
                >Follow</button>
            </div>
            <div class="card"><a href="/in/grace-hopper/">Grace</a></div>
            <button type="button"
              onclick="document.body.setAttribute('data-clicked','pager')"
              >Show more results</button>
          </section>
        </main></body></html>"""
        await dom_page.set_content(html)
        assert await dom_page.evaluate(PEOPLE_PAGER_PRESENT_JS) is True
        assert await dom_page.evaluate(CLICK_PEOPLE_PAGER_JS) is True
        assert (
            await dom_page.evaluate("document.body.getAttribute('data-clicked')")
            == "pager"
        )

    async def test_a_pager_after_list_items_is_still_the_pager(self, dom_page):
        html = """<!DOCTYPE html><html><body><main>
          <ul>
            <li>
              <a href="/in/ada-lovelace/">Ada</a>
              <button type="button"
                onclick="document.body.setAttribute('data-clicked','card')"
                >Follow</button>
            </li>
            <li><a href="/in/grace-hopper/">Grace</a></li>
          </ul>
          <button type="button"
            onclick="document.body.setAttribute('data-clicked','pager')"
            >Show more results</button>
        </main></body></html>"""
        await dom_page.set_content(html)
        assert await dom_page.evaluate(PEOPLE_PAGER_PRESENT_JS) is True
        assert await dom_page.evaluate(CLICK_PEOPLE_PAGER_JS) is True
        assert (
            await dom_page.evaluate("document.body.getAttribute('data-clicked')")
            == "pager"
        )

    async def test_a_one_person_list_still_finds_the_pager(self, dom_page):
        html = """<!DOCTYPE html><html><body><main>
          <section>
            <div class="card"><a href="/in/ada-lovelace/">Ada</a></div>
            <button type="button"
              onclick="document.body.setAttribute('data-clicked','pager')"
              >Show more results</button>
          </section>
        </main></body></html>"""
        await dom_page.set_content(html)
        assert await dom_page.evaluate(PEOPLE_PAGER_PRESENT_JS) is True
        assert await dom_page.evaluate(CLICK_PEOPLE_PAGER_JS) is True
        assert (
            await dom_page.evaluate("document.body.getAttribute('data-clicked')")
            == "pager"
        )

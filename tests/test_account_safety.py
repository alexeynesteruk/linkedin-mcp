"""Exercise the public tool boundary with synthetic pages and a private local ledger."""

import asyncio
import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from mcp.types import TextContent

from linkedin_mcp_server import account_safety as safety
from linkedin_mcp_server.core.auth import raise_if_auth_route
from linkedin_mcp_server.core.throttle import watch_responses
from linkedin_mcp_server.core.utils import detect_rate_limit
from linkedin_mcp_server.linkedin.capture import (
    CaptureMode,
    CapturePlan,
    SectionCapture,
)
from linkedin_mcp_server.linkedin.connection_actions import ConnectionActions
from linkedin_mcp_server.linkedin.contracts import (
    RATE_LIMITED_SECTION_TEXT,
    ExtractedSection,
)
from linkedin_mcp_server.linkedin.person import PersonReader
from linkedin_mcp_server.linkedin.session import PageSession
from linkedin_mcp_server.server import create_mcp_server


@pytest.fixture
def extractor(monkeypatch):
    mock = AsyncMock()
    for module in ("person", "job", "company"):
        monkeypatch.setattr(
            f"linkedin_mcp_server.tools.{module}.get_ready_extractor", mock
        )
    return mock


@pytest.mark.parametrize("mode", [None, "paused", "typo"])
async def test_default_refuses_before_browser_but_allows_local_calls(
    monkeypatch, extractor, mode
):
    if mode is None:
        monkeypatch.delenv("LINKEDIN_ACCESS_MODE")
    else:
        monkeypatch.setenv("LINKEDIN_ACCESS_MODE", mode)
    mcp = create_mcp_server()
    result = await mcp.call_tool("search_jobs", {"keywords": "synthetic"})
    assert result.is_error
    assert isinstance(result.content[0], TextContent)
    assert re.search(r"paused", result.content[0].text)
    extractor.assert_not_awaited()
    for name in (
        "linkedin_ping",
        "linkedin_health",
        "get_session_status",
        "close_session",
    ):
        result = await mcp.call_tool(name, {})
        assert not result.is_error
        if name == "linkedin_health":
            assert result.structured_content is not None
            assert result.structured_content["account_safety"]["mode"] == "paused"


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("get_company_employees", {"company_name": "sample"}),
        ("get_sidebar_profiles", {"linkedin_username": "sample"}),
        (
            "get_person_profile",
            {"linkedin_username": "sample", "sections": "contact_info"},
        ),
        (
            "get_person_profile",
            {"linkedin_username": "sample", "sections": "experience,skills"},
        ),
        ("search_people", {"keywords": "sample", "max_pages": 2}),
        ("search_people", {"keywords": "sample", "max_pages": "3"}),
        ("search_people", {"keywords": " "}),
        ("search_people", {"keywords": "sample", "connection_of": "ACoAAA"}),
    ],
)
async def test_bulk_discovery_refused_even_via_alias(
    monkeypatch, extractor, name, args
):
    monkeypatch.setenv("LINKEDIN_ACCESS_MODE", "targeted")
    monkeypatch.setenv("LINKEDIN_MCP_TOOL_ALIASES", "true")
    mcp = create_mcp_server()
    for tool in (name, "linkedin_" + name):
        result = await mcp.call_tool(tool, args)
        assert result.is_error
        assert isinstance(result.content[0], TextContent)
        assert re.search(
            r"Bulk member|Only the main|requires keywords", result.content[0].text
        )
    extractor.assert_not_awaited()


async def test_opt_in_search_drops_bios_and_query_from_both_representations(
    monkeypatch, extractor
):
    mcp = create_mcp_server()
    result = await mcp.call_tool("search_people", {"keywords": "private-query"})
    assert result.is_error
    assert isinstance(result.content[0], TextContent)
    assert re.search(r"operator opt-in", result.content[0].text)
    extractor.assert_not_awaited()
    monkeypatch.setenv("LINKEDIN_ACCESS_MODE", "targeted")
    extractor.return_value.search_people.return_value = {
        "url": "https://www.linkedin.com/search/results/people/?keywords=private-query",
        "sections": {"search_results": "private-bio"},
        "references": {
            "search_results": [
                {
                    "kind": "person",
                    "url": f"/in/example-{i}/?private-tag",
                    "text": "private-name",
                    "context": "private-bio",
                }
                for i in [1, 1, 2, 3, 4]
            ]
        },
    }
    result = await mcp.call_tool("search_people", {"keywords": "private-query"})
    assert result.structured_content is not None
    assert [
        ref["url"] for ref in result.structured_content["references"]["search_results"]
    ] == ["/in/example-1/", "/in/example-2/", "/in/example-3/"]
    for payload in (str(result.content), str(result.structured_content)):
        assert "private-" not in payload and "example-4" not in payload
    database = safety._path().read_bytes()
    assert b"private-query" not in database and b"example-" not in database


async def test_replies_share_the_person_limit_with_other_sends():
    for name in ("send_message", "reply_to_conversation", "linkedin_send_message"):
        async with safety.browser_access(name, {"thread_id": "2-example"}):
            pass
    with pytest.raises(safety.AccessBlocked, match="limit reached"):
        async with safety.browser_access(
            "linkedin_reply_to_conversation", {"thread_id": "2-example"}
        ):
            pytest.fail("fourth send was admitted")
    safety._admit("get_conversation", {"thread_id": "2-example"})


async def test_failed_calls_share_the_person_limit_across_tools_and_processes(
    monkeypatch,
):
    monkeypatch.setenv("LINKEDIN_ACCESS_MODE", "targeted")
    for name in ("get_person_profile", "linkedin_search_people", "connect_with_person"):
        with pytest.raises(RuntimeError):
            async with safety.browser_access(name, {"keywords": "sample"}):
                raise RuntimeError("synthetic failure")
    check = subprocess.run(
        [
            sys.executable,
            "-c",
            "from linkedin_mcp_server.account_safety import _admit; _admit('send_message', {})",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert check.returncode != 0 and "request limit reached" in check.stderr
    async with safety.browser_access("search_jobs", {}):
        pass


def test_parallel_reservations_and_rolling_windows(monkeypatch):
    now = 100000
    monkeypatch.setattr(safety, "time", SimpleNamespace(time=lambda: now))

    def try_job(_):
        try:
            safety._admit("search_jobs", {})
        except safety.AccessBlocked as exc:
            assert "limit reached" in str(exc)
            return False
        return True

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(try_job, range(12))) == 5
    for _ in range(5):
        now += 60
        assert sum(map(try_job, range(6))) == 5
    now += 60
    assert not try_job(None)
    now = 100000 + 86400
    assert try_job(None)


def _respond(status, host="www.linkedin.com", wait="120", **headers):
    page = MagicMock()
    watch_responses(page)
    handlers = {c.args[0]: c.args[1] for c in page.on.call_args_list}
    request = MagicMock()
    handlers["request"](request)
    handlers["response"](
        SimpleNamespace(
            status=status,
            url=f"https://{host}/feed/",
            headers={"retry-after": wait, **headers},
            request=request,
        )
    )


def test_late_challenge_sets_hold_without_reporting_a_throttle():
    from linkedin_mcp_server.core.throttle import browser_call_record, throttled_count

    with browser_call_record():
        _respond(403)
        _respond(403, "notlinkedin.com", **{"cf-mitigated": "challenge"})
        assert not safety.status()["hold"]
        _respond(403, **{"cf-mitigated": "challenge"})
        assert safety.status()["hold"]
        assert throttled_count() == 0


@pytest.mark.parametrize("status", [429, 999])
async def test_refusal_stops_in_flight_call_and_outlasts_restart(monkeypatch, status):
    now = 10000
    monkeypatch.setattr(safety, "time", SimpleNamespace(time=lambda: now))
    ran = []
    with pytest.raises(safety.AccessBlocked, match="Do not retry"):
        async with safety.browser_access("search_jobs", {}):
            _respond(429, "notlinkedin.com")
            await asyncio.sleep(0)
            ran.append("before")
            asyncio.get_running_loop().call_soon(
                _respond, status, "www.linkedin.com", "90000"
            )
            await asyncio.sleep(0.05)
            ran.append("after")
    assert ran == ["before"]
    with pytest.raises(safety.AccessBlocked, match="hold"):
        safety._admit("get_feed", {})
    now += 86400
    with pytest.raises(safety.AccessBlocked):
        safety.acknowledge()
    now += 3601
    with pytest.raises(safety.AccessBlocked):
        safety._admit("get_feed", {})
    safety.acknowledge()
    safety._admit("get_feed", {})


@pytest.mark.parametrize(
    "path",
    [
        "/checkpoint/challenge/",
        "/challenge",
        "/login/login-restriction/",
        "/uas/consumer-email-challenge",
    ],
)
async def test_challenge_blocks_automatic_sign_in_and_later_tools(path):
    with pytest.raises(safety.AccessBlocked):
        async with safety.browser_access("get_feed", {}):
            raise_if_auth_route("https://www.linkedin.com" + path)
    assert safety.status()["hold"]


async def test_warning_dialog_over_main_stops_the_next_tool():
    page = MagicMock(url="https://www.linkedin.com/in/checkpoint/")
    page.locator.return_value.count = AsyncMock(return_value=1)
    notices = AsyncMock(return_value=[])
    page.locator.return_value.all_inner_texts = notices
    async with safety.browser_access("get_person_profile", {}):
        await detect_rate_limit(page)
    notices.return_value = ["You have reached your Commercial   Use Limit."]
    with pytest.raises(safety.AccessBlocked):
        async with safety.browser_access("search_jobs", {}):
            await detect_rate_limit(page)
    assert safety.status()["hold"]


async def test_suspected_limit_never_retries_a_section(monkeypatch):
    capture = SectionCapture(MagicMock(), MagicMock(), MagicMock())
    once = AsyncMock(
        return_value=ExtractedSection(text=RATE_LIMITED_SECTION_TEXT, references=[])
    )
    monkeypatch.setattr(capture, "_capture_once", once)
    with pytest.raises(safety.AccessBlocked):
        async with safety.browser_access("get_person_profile", {}):
            await capture.capture(
                "https://www.linkedin.com/in/sample/",
                "main_profile",
                CapturePlan(CaptureMode.STANDARD),
            )
    once.assert_awaited_once()
    assert safety.status()["hold"]


async def test_cannot_read_state_fails_closed(extractor):
    path = safety._path()
    path.parent.mkdir()
    path.write_text("bad state")
    mcp = create_mcp_server()
    result = await mcp.call_tool("search_jobs", {"keywords": "secret"})
    assert result.is_error
    assert isinstance(result.content[0], TextContent)
    assert re.search(r"safety state unavailable", result.content[0].text)
    extractor.assert_not_awaited()
    assert "secret" not in json.dumps(safety.status())
    assert safety.status()["hold"]


async def test_late_refusal_closes_idle_tab_without_interrupting_teardown(monkeypatch):
    from linkedin_mcp_server.drivers import browser

    close = AsyncMock(return_value=True)
    monkeypatch.setattr(browser, "_close_unless_a_call_arrived", close)
    monkeypatch.setattr(browser, "_browser", MagicMock())
    monkeypatch.setattr(browser, "_browser_lease", MagicMock())
    monkeypatch.setattr(browser, "_calls_in_flight", 1)
    _respond(999)
    assert not await browser.release_profile_if_idle_or_requested()
    close.assert_not_awaited()
    monkeypatch.setattr(browser, "_calls_in_flight", 0)
    assert await browser.release_profile_if_idle_or_requested()
    close.assert_awaited_once()


async def test_mcp_discards_a_response_after_throttle_and_never_replays(extractor):
    mcp = create_mcp_server()

    async def refused(*args, **kwargs):
        _respond(429)
        return {"url": "synthetic", "sections": {"search_results": "private"}}

    extractor.return_value.search_jobs.side_effect = refused
    result = await mcp.call_tool("search_jobs", {"keywords": "sample"})
    assert result.is_error
    assert isinstance(result.content[0], TextContent)
    assert re.search(r"Do not retry", result.content[0].text)
    result = await mcp.call_tool("get_person_profile", {"linkedin_username": "sample"})
    assert result.is_error
    assert isinstance(result.content[0], TextContent)
    assert re.search(r"on hold", result.content[0].text)
    extractor.assert_awaited_once()
    result = await mcp.call_tool("linkedin_health", {})
    assert (
        result.structured_content
        and result.structured_content["account_safety"]["hold"]
    )


async def test_withdraw_and_username_resolution_share_the_person_budget():
    for name in (
        "withdraw_invitation",
        "linkedin_withdraw_invitation",
        "get_conversation",
    ):
        async with safety.browser_access(name, {"linkedin_username": "sample"}):
            pass
    with pytest.raises(safety.AccessBlocked, match="limit reached"):
        async with safety.browser_access("get_person_profile", {}):
            pytest.fail("A fourth member lookup was admitted")


async def test_profile_and_search_never_scroll_even_with_high_requested_limit(
    monkeypatch, extractor
):
    extractor.return_value.read_person.return_value = {
        "url": "sample",
        "sections": {"main_profile": "sample"},
    }
    await create_mcp_server().call_tool(
        "get_person_profile", {"linkedin_username": "sample", "max_scrolls": 50}
    )
    assert extractor.return_value.read_person.await_args.kwargs["max_scrolls"] == 0

    monkeypatch.setenv("LINKEDIN_ACCESS_MODE", "targeted")
    session = MagicMock()
    session.monotonic.return_value = 1
    session.check_rate_limit = AsyncMock()
    session.dismiss_modal = AsyncMock()
    session.page.wait_for_selector = AsyncMock()
    session.page.wait_for_function = AsyncMock()
    session.scroll_body = AsyncMock()
    content = AsyncMock()
    content._extract_root_content.return_value = {"text": "", "references": []}
    navigator = AsyncMock()
    capture = SectionCapture(session, navigator, content)
    scraper = PersonReader(session, navigator, capture, MagicMock())
    async with safety.browser_access("search_people", {"keywords": "sample"}):
        await scraper.search_people("sample")
    content._extract_root_content.assert_awaited_once()
    session.scroll_body.assert_not_awaited()
    assert session.check_rate_limit.await_count >= 2


@pytest.mark.parametrize("tool", ["connect_with_person", "withdraw_invitation"])
async def test_invitation_profile_reads_do_not_scroll(tool):
    session = MagicMock(spec=PageSession)
    session.page = MagicMock(url="https://www.linkedin.com/in/sample/")
    session.page.wait_for_selector = AsyncMock()
    session.page.evaluate = AsyncMock(return_value=None)
    navigator = AsyncMock()
    content = AsyncMock()
    content._extract_root_content.return_value = {"text": "", "references": []}
    capture = SectionCapture(session, navigator, content)
    person = PersonReader(session, navigator, capture, AsyncMock())
    actions = ConnectionActions(
        session, navigator, lambda name: person.read_person(name, {"main_profile"})
    )
    async with safety.browser_access(tool, {}):
        result = await getattr(actions, tool)("sample")
    assert result["status"] == "unavailable"
    content._extract_root_content.assert_awaited_once()
    session.scroll_body.assert_not_awaited()


async def test_warning_arriving_during_contact_overlay_wait_stops_extraction():
    page = MagicMock(url="https://www.linkedin.com/in/me/overlay/contact-info/")
    page.locator.return_value.count = AsyncMock(return_value=1)
    notices = []
    page.locator.return_value.all_inner_texts = AsyncMock(return_value=notices)
    page.wait_for_selector = AsyncMock(
        side_effect=lambda selector: notices.append("Automated activity detected")
    )
    content = AsyncMock()
    content._extract_root_content.return_value = {
        "source": "root",
        "text": "Automated activity detected",
        "references": [],
    }
    capture = SectionCapture(PageSession(page), AsyncMock(), content)
    with pytest.raises(safety.AccessBlocked):
        async with safety.browser_access(
            "get_my_profile", {"sections": "contact_info"}
        ):
            await capture.capture(
                page.url, "contact_info", CapturePlan(CaptureMode.OVERLAY)
            )
    content._extract_root_content.assert_not_awaited()
    assert safety.status()["hold"]


@pytest.mark.parametrize("dialog", ["invitation", "profile", "withdrawal", "dismiss"])
async def test_warning_blocks_connection_dialog_actions(dialog):
    page = MagicMock(url="https://www.linkedin.com/in/sample/")
    page.locator.return_value.first.wait_for = AsyncMock()
    page.locator.return_value.all_inner_texts = AsyncMock(
        return_value=["Automated activity detected"]
    )
    page.locator.return_value.count = AsyncMock(return_value=0)
    page.keyboard.press = AsyncMock()
    page.evaluate = AsyncMock(return_value=True)
    page.wait_for_selector = AsyncMock()
    actions = ConnectionActions(PageSession(page), AsyncMock(), AsyncMock())
    tool = "withdraw_invitation" if dialog == "withdrawal" else "connect_with_person"
    with pytest.raises(safety.AccessBlocked):
        async with safety.browser_access(tool, {}):
            if dialog == "invitation":
                await actions._dialog_is_open()
            elif dialog == "profile":
                await actions._submit_profile_invite_dialog()
            elif dialog == "withdrawal":
                await actions._click_confirm_dialog_primary()
            else:
                await actions._dismiss_dialog()
    page.keyboard.press.assert_not_awaited()
    page.evaluate.assert_not_awaited()
    assert safety.status()["hold"]


@pytest.mark.parametrize(
    "notice",
    ["Automated activity detected", "Verify you’re human", "PROVE  YOU’RE HUMAN"],
)
async def test_delayed_warning_not_dismissed(notice):
    from linkedin_mcp_server.core.utils import handle_modal_close

    page = MagicMock(url="https://www.linkedin.com/feed/")
    page.locator.return_value.first.is_visible = AsyncMock(return_value=True)
    page.locator.return_value.all_inner_texts = AsyncMock(return_value=[notice])
    with pytest.raises(safety.AccessBlocked):
        async with safety.browser_access("get_feed", {}):
            await handle_modal_close(page)
    page.locator.return_value.first.element_handle.assert_not_called()
    assert safety.status()["hold"]


async def test_navigation_failure_omits_personal_diagnostics(caplog):
    from linkedin_mcp_server.linkedin.navigation import PageNavigator

    session = MagicMock()
    secret = "https://www.linkedin.com/in/private-name/"
    session.page.url = secret
    await PageNavigator(session)._log_navigation_failure(
        secret, "load", RuntimeError(secret), [secret]
    )
    assert "hops=1" in caplog.text
    assert "private-name" not in caplog.text
    session.page.evaluate.assert_not_called()

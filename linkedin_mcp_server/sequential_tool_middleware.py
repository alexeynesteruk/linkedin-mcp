"""Middleware that serializes MCP tool execution across server processes."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

import mcp.types as mt
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import ToolResult

from linkedin_mcp_server import account_safety
from linkedin_mcp_server.account_safety import AccessBlocked, browser_access
from linkedin_mcp_server.config import get_config
from linkedin_mcp_server.config.schema import configured_cdp_url
from linkedin_mcp_server.daemon.liveness import (
    UNKNOWN_OUTCOME_STATUS,
    abandoned_before_browser_work,
    abandoned_call_error,
    browser_work_begins,
)
from linkedin_mcp_server.error_handler import CodedToolError, ErrorCode, error_result
from linkedin_mcp_server.exceptions import BrowserBusyError
from linkedin_mcp_server.login_view import LOGIN_VIEW_TOOLS
from linkedin_mcp_server.profile_lease import ProfileLease, get_profile_lease
from linkedin_mcp_server.remote_tools import is_remote

if TYPE_CHECKING:
    from linkedin_mcp_server.daemon.discovery import Unanswered

logger = logging.getLogger(__name__)


async def _reset_quietly(
    reset: Callable[..., Awaitable[str | None]], *args: BaseException
) -> str | None:
    """Run one of the driver's lost-browser resets; a failure is not a reset.

    The close it performs settles the profile in a ``finally`` and swallows its
    own teardown errors, so this is only a backstop. It still matters where it
    sits: on the failure path the tool's own error is what the client should get
    if the reset itself cannot run.
    """
    try:
        return await reset(*args)
    except Exception:
        logger.warning("Could not reset a lost browser", exc_info=True)
        return None


def _lost_browser_message(
    tool_name: str,
    reason: str,
    *,
    recovered: bool,
    could_change_something: bool,
    discarded_result: bool = False,
) -> str:
    """What a client is told when the browser died under its call."""
    lead = (
        f"The LinkedIn browser session was lost while {tool_name} was running "
        f"({reason})"
    )
    if not recovered:
        # The close could not prove Chromium exited, so the profile is kept and
        # nothing can launch on it until the process restarts.
        lead += (
            ", and the browser did not shut down cleanly, so it may still be "
            "running on the profile. Restart the server to recover."
        )
    elif discarded_result:
        lead += (
            ", so what the call read cannot be trusted and was discarded. The "
            "browser has been reset and the saved login was kept."
        )
    else:
        lead += ". The browser has been reset and the saved login was kept."
    if could_change_something:
        return (
            f"{lead} Whether the action reached LinkedIn is unknown. Check "
            "LinkedIn before calling again, because a repeat may perform the "
            "action a second time."
        )
    if not recovered:
        return lead
    return f"{lead} Retry the call; the next one starts a fresh browser."


#: These probes never touch the browser. Health can query the shared
#: safety ledger while another client holds the browser lease.
LOCK_FREE_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "linkedin_health",
        "linkedin_ping",
        "get_session_status",
        "linkedin_get_session_status",
    }
)


class SequentialToolExecutionMiddleware(Middleware):
    """Ensure only one tool call at a time drives the shared LinkedIn browser.

    Two layers, because one is not enough:

    * an ``asyncio.Lock`` serializes calls inside this process, where several MCP
      sessions can share one server;
    * the profile lease serializes calls across processes, where each MCP client
      instance spawns its own server against the same Chromium profile.

    Without the second layer two processes open that profile simultaneously and
    the last one to close silently overwrites the other's cookies.
    """

    def __init__(self, *, silent_owner: Unanswered | None = None) -> None:
        """*silent_owner* is the shared owner a Direct server fell back from.

        Its silence was seen once, at startup, so it explains only a lease wait
        that fails, and only until this process first gets the lease: after
        that, whoever holds the browser is not explained by it.
        """
        self._lock = asyncio.Lock()
        self._silent_owner = silent_owner

    async def _report_progress(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        *,
        message: str,
    ) -> None:
        fastmcp_context = context.fastmcp_context
        if fastmcp_context is None or fastmcp_context.request_context is None:
            return

        await fastmcp_context.report_progress(
            progress=0,
            total=100,
            message=message,
        )

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        tool_name = context.message.name
        # The sign-in view's tools reach only the browser a running login
        # published (`login_view.published`), never the runtime browser, and
        # that login holds the profile for its whole run. Serialized, every
        # frame poll would queue behind a tool call and count as activity.
        if tool_name in LOCK_FREE_TOOL_NAMES or is_remote(tool_name):
            return await call_next(context)
        if tool_name in LOGIN_VIEW_TOOLS:
            state = await asyncio.to_thread(account_safety.status)
            if state["hold"] or state["mode"] == "paused":
                raise CodedToolError(
                    "LinkedIn access is paused or on hold. Do not retry.",
                    ErrorCode.ACCOUNT_RESTRICTED,
                )
            return await call_next(context)
        wait_started = time.perf_counter()
        logger.debug("Waiting for browser lock for tool '%s'", tool_name)
        await self._report_progress(
            context,
            message="Queued waiting for the browser lock",
        )

        async with self._lock:
            wait_seconds = time.perf_counter() - wait_started
            logger.debug(
                "Acquired browser lock for tool '%s' after %.3fs",
                tool_name,
                wait_seconds,
            )
            await self._report_progress(
                context,
                message="Browser lock acquired, starting tool",
            )
            return await self._run_owning_the_profile(context, call_next, tool_name)

    def _busy_because(self) -> str | None:
        """The busy text for a silent owner, or ``None`` for the default.

        Worded as history, since nothing has asked the owner since startup.
        """
        silent = self._silent_owner
        if silent is None:
            return None
        return (
            "When this server started, the shared browser process "
            f"(pid {silent.pid} at startup) did not respond in time. It may "
            "still be holding the browser, so restarting only your MCP client "
            "may not release it."
        )

    async def _run_owning_the_profile(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
        tool_name: str,
    ) -> ToolResult:
        """Run the tool while this process owns the browser profile."""
        # Imported here so the module stays importable without the driver.
        # `core.throttle` needs no driver itself, but reaching it runs
        # `core/__init__`, which imports patchright.
        from linkedin_mcp_server.core.throttle import browser_call_record
        from linkedin_mcp_server.drivers.browser import (
            note_activity,
            note_call_started,
            release_profile_if_idle_or_requested,
            renew_tab_after_call,
            reset_browser_if_lost,
            reset_browser_lost_in,
        )

        lease = get_profile_lease()
        acquired = lease.try_acquire()
        if not acquired:
            await self._report_progress(
                context,
                message=(
                    "Another LinkedIn MCP client is using the browser; "
                    "waiting for it to hand over"
                ),
            )
            budget = get_config().browser.browser_wait_seconds
            acquired = await lease.acquire(timeout=budget)

        if not acquired:
            # Raised as a ToolError here, not via error_handler: an exception
            # thrown in middleware does not pass through raise_tool_error, and
            # mask_error_details would otherwise hide the explanation.
            logger.info("Tool '%s' gave up waiting for the shared browser", tool_name)
            raise CodedToolError(
                str(BrowserBusyError(self._busy_because())), ErrorCode.BROWSER_BUSY
            )
        # For good: the startup observation no longer describes the holder.
        self._silent_owner = None

        # After every wait this call can spend queued, and before the browser is
        # touched: the last point at which an owner can still decline work its
        # client has given up on. Nothing awaits between here and the body.
        # Only the reference taken above is returned, and the browser-call count
        # is left alone, because the body never began.
        if abandoned_before_browser_work():
            lease.release()
            logger.info("Tool '%s' was abandoned before it began", tool_name)
            raise abandoned_call_error()
        renew = False
        hold_started = time.perf_counter()
        try:
            # Marks the browser as in use so the background handoff poll cannot
            # close it out from under this call. Inside the try so the finally
            # always balances it, including if the call is cancelled.
            note_call_started()
            # Evidence is per call: the throttled requests of the call before
            # this one would otherwise be offered as the diagnosis of a
            # failure they had nothing to do with.
            try:
                arguments = getattr(context.message, "arguments", None)
                async with browser_access(
                    tool_name, arguments if isinstance(arguments, dict) else {}
                ):
                    # Admission can wait for the shared ledger.
                    if abandoned_before_browser_work():
                        raise abandoned_call_error()
                    browser_work_begins()
                    renew = configured_cdp_url(get_config().browser) is None
                    with browser_call_record():
                        result = await call_next(context)
            except AccessBlocked as exc:
                renew = False
                raise CodedToolError(str(exc), ErrorCode.ACCOUNT_RESTRICTED) from None
            except Exception as exc:
                # A browser that died under this call would fail every call after
                # it, so it is closed here, before the lease is released. Never
                # replayed: the call may have acted before the browser went.
                lost = await _reset_quietly(reset_browser_lost_in, exc)
                if lost is None:
                    raise
                return await self._answer_a_lost_browser(
                    context, tool_name, lost, lease, cause=exc
                )
            # A call can also *return* over a dead browser: a helper that
            # swallows its errors reads an empty page as an answer. Asked of
            # Patchright's state only, so a healthy browser costs nothing here.
            lost = await _reset_quietly(reset_browser_if_lost)
            if lost is not None:
                return await self._answer_a_lost_browser(
                    context, tool_name, lost, lease, returned=result
                )
            return result
        finally:
            # Still in flight and still holding the lock and the lease: no
            # close or other call can reach the browser while the tab is
            # swapped. A call that timed out needs this most, since its tab
            # may be the one stuck.
            cancel = await renew_tab_after_call() if renew else None
            hold_seconds = time.perf_counter() - hold_started
            logger.debug(
                "Released browser lock for tool '%s' after %.3fs",
                tool_name,
                hold_seconds,
            )
            note_activity()
            lease.release()
            # Hand the browser over now if someone is waiting, rather than
            # holding it for the rest of this process's lifetime.
            # A handoff close holds back the same cancel and raises its own
            # once the browser is gone; the one the renewal kept is the one
            # the request's cancel scope can recognise.
            try:
                await release_profile_if_idle_or_requested()
            except asyncio.CancelledError:
                if cancel is None:
                    raise
            except Exception:
                logger.debug("Profile handoff check failed", exc_info=True)
            if cancel is not None:
                raise cancel

    async def _answer_a_lost_browser(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        tool_name: str,
        reason: str,
        lease: ProfileLease,
        *,
        cause: BaseException | None = None,
        returned: ToolResult | None = None,
    ) -> ToolResult:
        """Answer a call whose browser was lost, after it has been closed.

        Which answer depends on whether running the tool again could repeat an
        effect, read from its annotations the way every replay decision here is
        (``daemon.auth_repair.a_repeat_could_change_something``):

        * a read is safe to repeat, so it fails with an error that says so. A
          result it *returned* is discarded too: it was read from a page that
          died mid-read, and an empty page is exactly what that looks like.
        * anything else may have acted before the browser went, so the client is
          told the outcome is unknown, in the ``outcome_unknown`` shape the
          daemon uses for the same uncertainty. A result such a tool returned is
          its own account of what it saw, and is kept.

        *recovered* comes from the lease rather than from the close: a close
        that could not prove Chromium exited keeps the profile marked open, and
        then no call can succeed until the process restarts.
        """
        from linkedin_mcp_server.daemon.auth_repair import (
            a_repeat_could_change_something,
        )

        could_change_something = await a_repeat_could_change_something(context)
        if returned is not None and could_change_something:
            return returned
        recovered = not lease.browser_open
        message = _lost_browser_message(
            tool_name,
            reason,
            recovered=recovered,
            could_change_something=could_change_something,
            discarded_result=returned is not None,
        )
        logger.warning("Tool '%s' lost its browser: %s", tool_name, reason)
        if could_change_something:
            answer = {
                "status": UNKNOWN_OUTCOME_STATUS,
                "message": message,
                "retry_safe": False,
            }
            return error_result(
                message, ErrorCode.OUTCOME_UNKNOWN, structured_content=answer
            )
        raise CodedToolError(message, ErrorCode.BROWSER_UNAVAILABLE) from cause

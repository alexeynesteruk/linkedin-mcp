"""Account-wide MCP admission and warning holds. No search terms or member IDs."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import time
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, closing, contextmanager
from pathlib import Path
from typing import Any

import anyio

from linkedin_mcp_server import safety_mysql
from linkedin_mcp_server.config import get_config
from linkedin_mcp_server.config.schema import configured_cdp_url

_DAY = 86400
_PERSON = {
    "search_people",
    "get_person_profile",
    "connect_with_person",
    "withdraw_invitation",
    "send_message",
    "reply_to_conversation",
}
_STOP = (
    "LinkedIn access is on hold. Do not retry or switch tools. "
    "The account owner must review the warning manually after at least 24 hours. "
    "If the call could make a change, its outcome is unknown."
)
_STORAGE_ERROR = (
    "LinkedIn safety state unavailable. Stop and ask the operator to check it."
)
# Only one call owns the browser. Its response callbacks can run in a
# different task, so a ContextVar would miss refusals on a reused page.
_active: anyio.CancelScope | None = None
_storage_failed = False
_next_idle_probe = 0.0


class AccessBlocked(Exception):
    """A client-safe refusal, with no arguments or page contents."""


def _mode() -> str:
    mode = os.environ.get("LINKEDIN_ACCESS_MODE", "").strip().lower()
    return mode if mode in {"limited", "targeted"} else "paused"


def _path() -> Path:
    root = os.environ.get("LINKEDIN_SAFETY_DIR")
    folder = Path(root) if root else Path.home() / ".linkedin-mcp-safety"
    if not folder.is_absolute():
        raise AccessBlocked(_STORAGE_ERROR)
    return folder / "account.sqlite3"


def _use_mysql() -> bool:
    # The router cannot fall back to a new, empty ledger on configuration
    # loss. Only an explicitly configured local development store can use SQLite.
    backend = os.environ.get("LINKEDIN_SAFETY_BACKEND", "mysql")
    if backend == "mysql":
        return True
    if (
        backend == "sqlite"
        and os.environ.get("LINKEDIN_SAFETY_DIR")
        and "LINKEDIN_SAFETY_DATABASE_URL" not in os.environ
        and not os.environ.get("LINKEDIN_CDP_URL")
        # CLI flags and the detached owner can select CDP without an env var.
        and not configured_cdp_url(get_config().browser)
    ):
        return False
    raise AccessBlocked(_STORAGE_ERROR)


class _Ledger:
    def __init__(self, cursor: Any, held_until: float, *, mysql: bool):
        self._cursor = cursor
        self._mysql = mysql
        self.held_until = held_until

    def _execute(self, sql: str, *args: float) -> Any:
        self._cursor.execute(sql.replace("?", "%s") if self._mysql else sql, args)
        return self._cursor

    def now(self) -> float:
        if self._mysql:
            return float(
                self._execute("SELECT UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6))").fetchone()[
                    0
                ]
            )
        return time.time()

    def hold_until(self, deadline: float) -> None:
        self._execute("UPDATE safety_state SET hold_until = ? WHERE id = 1", deadline)

    def reserve(self, personal_call: bool) -> None:
        if self.held_until:
            raise AccessBlocked(_STOP)
        now = self.now()
        self._execute("DELETE FROM safety_attempts WHERE attempted_at <= ?", now - _DAY)
        total, recent, personal = self._execute(
            "SELECT COUNT(*), COALESCE(SUM(attempted_at > ?), 0), COALESCE(SUM(personal), 0) FROM safety_attempts",
            now - 60,
        ).fetchone()
        if total >= 30 or recent >= 5 or (personal_call and personal >= 3):
            raise AccessBlocked(
                "Local LinkedIn request limit reached. Stop. Do not retry automatically."
            )
        self._execute(
            "INSERT INTO safety_attempts (attempted_at, personal) VALUES (?, ?)",
            now,
            personal_call,
        )


@contextmanager
def _transaction(*, read_only: bool = False) -> Generator[_Ledger]:
    try:
        if _use_mysql():
            with safety_mysql.transaction(read_only=read_only) as (cursor, until):
                yield _Ledger(cursor, until, mysql=True)
            return
        path = _path()
        if read_only and not path.exists():
            yield _Ledger(None, 0, mysql=False)
            return
        if not read_only:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        uri = path.as_uri() + ("?mode=ro" if read_only else "?mode=rwc")
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db, db:
            if not read_only:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "CREATE TABLE IF NOT EXISTS safety_state (id INTEGER PRIMARY KEY, hold_until REAL NOT NULL)"
                )
                db.execute(
                    "CREATE TABLE IF NOT EXISTS safety_attempts (attempted_at REAL, personal INTEGER)"
                )
                db.execute("INSERT OR IGNORE INTO safety_state VALUES (1, 0)")
            row = db.execute(
                "SELECT hold_until FROM safety_state WHERE id=1"
            ).fetchone()
            if row is None:
                raise AccessBlocked(_STORAGE_ERROR)
            yield _Ledger(db.cursor(), row[0], mysql=False)
    except AccessBlocked:
        raise
    except Exception:  # noqa: BLE001
        # Drivers may include the host, credentials or SQL in the exception.
        raise AccessBlocked(_STORAGE_ERROR) from None


def _admit(name: str, args: dict[str, Any]) -> None:
    mode = _mode()
    if mode == "paused":
        raise AccessBlocked(
            "LinkedIn browser tools are paused by the operator. Do not retry."
        )
    if _storage_failed:
        raise AccessBlocked(_STORAGE_ERROR)
    if name in {"get_company_employees", "get_sidebar_profiles"}:
        raise AccessBlocked(
            "Bulk member discovery is disabled. Do not try another route."
        )
    if name == "search_people":
        keywords = args.get("keywords")
        if mode != "targeted":
            raise AccessBlocked(
                "People search requires operator opt-in. Do not try another route."
            )
        if (
            not isinstance(keywords, str)
            or not keywords.strip()
            or args.get("max_pages", 1) not in (1, "1")
            or args.get("connection_of") is not None
        ):
            raise AccessBlocked(
                "People search requires keywords, one page and no network expansion."
            )
    if name == "get_person_profile" and args.get("sections") not in (
        None,
        "",
        "main_profile",
    ):
        raise AccessBlocked("Only the main profile of a known person may be requested.")
    personal_call = name in _PERSON or (
        name == "get_conversation"
        and bool(args.get("linkedin_username"))
        and not args.get("thread_id")
    )
    # Commit before browser setup. Failed, interrupted and uncertain writes count.
    with _transaction() as ledger:
        ledger.reserve(personal_call)


def _hold(seconds: int = 0) -> None:
    with _transaction() as ledger:
        deadline = ledger.now() + max(_DAY, seconds)
        ledger.hold_until(max(deadline, ledger.held_until))


def report_refusal(seconds: int = 0) -> None:
    """Called even for late responses, when the initiating tool has finished."""
    global _storage_failed, _next_idle_probe
    _next_idle_probe = 0.0
    try:
        _hold(seconds)
    except AccessBlocked:
        # Never raise inside the driver's event dispatcher.
        _storage_failed = True
    if _active is not None:
        _active.cancel()


def guarded() -> bool:
    return _active is not None


def stop_on_warning() -> None:
    """Stop before a fallback navigation, auth repair or second attempt."""
    if guarded():
        from linkedin_mcp_server.core.exceptions import RateLimitError

        report_refusal()
        # Scrapers propagate this through fallbacks that would otherwise
        # convert a refused page into a partial section and continue.
        raise RateLimitError(_STOP, suggested_wait_time=_DAY)


@asynccontextmanager
async def browser_access(tool: str, args: dict[str, Any]) -> AsyncGenerator[None]:
    global _active
    name = tool.removeprefix("linkedin_")
    if name == "close_session":
        yield
        return
    with anyio.CancelScope() as scope:
        _active = scope
        try:
            if _use_mysql():
                await anyio.to_thread.run_sync(_admit, name, args)
                await anyio.lowlevel.checkpoint_if_cancelled()
            else:
                _admit(name, args)
            yield
        finally:
            _active = None
            if scope.cancel_called:
                raise AccessBlocked(
                    _STORAGE_ERROR if _storage_failed else _STOP
                ) from None


def status() -> dict[str, Any]:
    """Check the guard without opening the browser or creating database objects."""
    try:
        if _storage_failed:
            raise AccessBlocked(_STORAGE_ERROR)
        with _transaction(read_only=True) as ledger:
            result: dict[str, Any] = {"mode": _mode(), "hold": bool(ledger.held_until)}
            if ledger.held_until:
                result["earliest_review_unix"] = ledger.held_until
            return result
    except AccessBlocked:
        return {"mode": "paused", "hold": True, "error": _STORAGE_ERROR}


async def idle_hold() -> bool:
    """Only throttle background probes. Admission always checks the database."""
    global _next_idle_probe
    try:
        if not _use_mysql():
            return status()["hold"]
    except AccessBlocked:
        return True
    if _storage_failed:
        return True
    now = asyncio.get_running_loop().time()
    if now < _next_idle_probe:
        return False
    _next_idle_probe = now + 30
    result = await asyncio.to_thread(status)
    return result["hold"]


def acknowledge() -> None:
    """Operator-only. No MCP tool can shorten the hold or reset usage."""
    with _transaction() as ledger:
        if ledger.held_until > ledger.now():
            raise AccessBlocked(_STOP)
        ledger.hold_until(0)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("status", "hold", "acknowledge"))
    action = parser.parse_args().action
    try:
        if action == "hold":
            _hold()
        elif action == "acknowledge":
            acknowledge()
        print(status())
    except AccessBlocked as error:
        parser.error(str(error))

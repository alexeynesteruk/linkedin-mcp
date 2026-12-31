"""MySQL account admission. Real database tests require a dedicated loopback fixture."""

import os
import ssl
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock

import pymysql
import pytest

from linkedin_mcp_server import account_safety as safety
from linkedin_mcp_server import safety_mysql

URL = "mysql://mcp_linkedin_app:s%40mple%2F%21@127.0.0.1:3307/mcp_linkedin"


@pytest.fixture
def mysql(monkeypatch):
    monkeypatch.setenv("LINKEDIN_SAFETY_BACKEND", "mysql")
    monkeypatch.setenv("LINKEDIN_SAFETY_DATABASE_URL", URL)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "mysql://other:password@db/mcp_linkedin",
        URL.replace("/mcp_linkedin", "/mcp_whatsapp"),
        URL.replace(":3307", ":oops"),
        URL + "?ssl=false",
        URL + "?ssl_ca=relative",
        URL + "?ssl=true&ssl=false",
        URL + "#fragment",
        "sqlite://ledger",
    ],
)
def test_invalid_config_has_no_database_or_file_fallback(monkeypatch, mysql, url):
    connect = MagicMock()
    monkeypatch.setattr(pymysql, "connect", connect)
    monkeypatch.setenv("LINKEDIN_SAFETY_DATABASE_URL", url)
    with pytest.raises(safety.AccessBlocked, match="unavailable"):
        safety._admit("search_jobs", {})
    assert safety.status()["hold"]
    assert not safety._path().exists()
    connect.assert_not_called()


@pytest.mark.parametrize(
    "flags", [["--attach-cdp"], ["--cdp-url", "http://localhost:9222"]]
)
def test_cli_attachment_cannot_use_a_local_ledger(flags):
    from linkedin_mcp_server.config import load_config, set_config

    set_config(load_config(flags))
    with pytest.raises(safety.AccessBlocked, match="unavailable"):
        safety._admit("get_feed", {})
    assert safety.status()["hold"]
    assert not safety._path().exists()


def test_cdp_never_uses_a_local_database(monkeypatch):
    monkeypatch.setenv("LINKEDIN_CDP_URL", "http://127.0.0.1:9222")
    with pytest.raises(safety.AccessBlocked):
        safety._admit("get_feed", {})
    assert not safety._path().exists()


@pytest.mark.parametrize("query", ["", "?ssl=true"])
def test_config_uses_encoded_password_and_dedicated_schema(query):
    options = safety_mysql._connection_options(URL + query)
    assert (options["database"], options["user"], options["password"]) == (
        "mcp_linkedin",
        "mcp_linkedin_app",
        "s@mple/!",
    )
    assert options["ssl"].verify_mode == ssl.CERT_REQUIRED
    assert options["ssl"].check_hostname
    assert options["port"] == 3307 and not options["autocommit"]


def test_lost_connection_masks_details_and_latches_a_failed_hold(monkeypatch, mysql):
    monkeypatch.setattr(safety, "_storage_failed", False)
    connect = MagicMock(side_effect=pymysql.OperationalError("secret-app-credential"))
    monkeypatch.setattr(pymysql, "connect", connect)
    safety.report_refusal()
    assert safety.status()["hold"]
    with pytest.raises(safety.AccessBlocked, match="unavailable") as blocked:
        safety._admit("search_jobs", {})
    assert "secret-app-credential" not in str(blocked.value)
    assert connect.call_count == 1


def test_missing_serialization_row_never_creates_an_allowance(monkeypatch, mysql):
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = None
    monkeypatch.setattr(pymysql, "connect", MagicMock(return_value=connection))
    with pytest.raises(safety.AccessBlocked):
        safety._admit("search_jobs", {})
    connection.commit.assert_not_called()
    connection.close.assert_called_once()


def test_mysql_concurrent_admission_and_persistent_hold(monkeypatch, mysql):
    # This test writes to a fresh, explicitly opted-in local schema only.
    url = os.environ.get("TEST_LINKEDIN_MYSQL_URL")
    if not url:
        pytest.skip("requires a fresh, disposable MySQL fixture")
    options = safety_mysql._connection_options(url)
    assert options["host"] == "127.0.0.1" and options["port"] != 3306
    monkeypatch.setenv("LINKEDIN_SAFETY_DATABASE_URL", url)
    monkeypatch.setenv("LINKEDIN_ACCESS_MODE", "targeted")
    with pymysql.connect(**options) as db, db.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) FROM safety_attempts")
        assert cursor.fetchone() == (0,)
        cursor.execute("SELECT hold_until FROM safety_state WHERE id=1")
        assert cursor.fetchone() == (0,)

    def attempt(_):
        try:
            safety._admit("search_people", {"keywords": "never-persist-this"})
        except safety.AccessBlocked as exc:
            assert "limit reached" in str(exc)
            return False
        return True

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(attempt, range(12))) == 3
    safety._admit("get_feed", {})
    safety._admit("get_feed", {})
    with pytest.raises(safety.AccessBlocked, match="limit reached"):
        safety._admit("get_feed", {})
    safety._hold(100000)
    first = safety.status()["earliest_review_unix"]
    safety._hold()
    assert safety.status()["earliest_review_unix"] == first
    with pytest.raises(safety.AccessBlocked, match="hold"):
        safety.acknowledge()
    with pytest.raises(safety.AccessBlocked, match="hold"):
        safety._admit("get_feed", {})
    with pymysql.connect(**options) as db, db.cursor() as cursor:
        cursor.execute("SELECT COUNT(*),SUM(personal) FROM safety_attempts")
        assert cursor.fetchone() == (5, 3)
        with pytest.raises(pymysql.MySQLError):
            cursor.execute("DELETE FROM safety_state WHERE id=1")
    assert not Path(safety._path()).exists()

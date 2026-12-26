"""Dedicated MySQL.Free store. Only the operator provisions tables and grants."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import closing, contextmanager
import os
from pathlib import Path
import ssl
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

import pymysql


def _connection_options(url: str) -> dict[str, Any]:
    target = urlsplit(url)
    options = parse_qsl(target.query, keep_blank_values=True, strict_parsing=True)
    if (
        target.scheme != "mysql"
        or not target.hostname
        or not target.password
        or target.username != "mcp_linkedin_app"
        or target.path != "/mcp_linkedin"
        or target.fragment
        or target.port == 0
        or any(c.isspace() for c in url)
        or len(options) > 1
    ):
        raise ValueError("Invalid LinkedIn safety database configuration")
    # TLS is mandatory. A private VCN endpoint can use its instance CA.
    # ssl=true selects hostname verification with the system CA bundle.
    if not options or options == [("ssl", "true")]:
        tls = ssl.create_default_context()
    else:
        key, value = options[0]
        if key != "ssl_ca" or not Path(value).is_absolute():
            raise ValueError("Invalid LinkedIn safety TLS configuration")
        # OCI private endpoints may use a dedicated instance CA and
        # certificates without a subject alternative name for the IP.
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        tls.load_verify_locations(cafile=value)
        tls.check_hostname = False
    return {
        "host": target.hostname,
        "port": target.port or 3306,
        "user": target.username,
        "password": unquote(target.password, errors="strict"),
        "database": "mcp_linkedin",
        "charset": "utf8mb4",
        "ssl": tls,
        "autocommit": False,
        "connect_timeout": 2,
        "read_timeout": 3,
        "write_timeout": 2,
        "init_command": "SET SESSION innodb_lock_wait_timeout=2",
    }


@contextmanager
def transaction(*, read_only: bool = False) -> Generator[tuple[Any, float]]:
    options = _connection_options(os.environ.get("LINKEDIN_SAFETY_DATABASE_URL", ""))
    with closing(pymysql.connect(**options)) as connection:
        with connection.cursor() as cursor:
            # Lock the same seeded row even for a brand new, empty attempt
            # log. Separate clients must never both spend the last slot.
            query = "SELECT hold_until FROM safety_state WHERE id = 1"
            cursor.execute(query if read_only else query + " FOR UPDATE")
            row = cursor.fetchone()
            if row is None:
                raise ValueError("Safety state missing")
            yield cursor, float(row[0])
        if not read_only:
            connection.commit()
        # Closing an uncommitted connection rolls back on refusal or failure.

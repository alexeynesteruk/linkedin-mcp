# LinkedIn access after a warning

**Keep automated activity paused while the warning is unresolved.** Review
the notice directly in LinkedIn. If access is restricted, use LinkedIn's
official account recovery or appeal process. Avoid test searches, automated
login attempts and switching clients. A warning seen in an email or another
tab is invisible to this server.

## Check the installed version

Use the build from this checkout. Public packages, older images and other
clients can have different policies. Call `linkedin_health` and look for
`account_safety`. A missing field means these controls have not been verified.
`ok` reports installation readiness. It cannot establish account standing.
`linkedin_ping`, `get_session_status` and `close_session` also work while paused.

## Apply a hold

Run the following with the same environment and operating-system user as
the browser owner. From the router, prefix each command with
`docker exec mcp-linkedin`. From source use the project's virtual environment.

```sh
python -m linkedin_mcp_server.account_safety hold
python -m linkedin_mcp_server.account_safety status
```

A hold blocks new browser tool calls across every process using the same
ledger. The owner closes its idle browser or its own attached tab. Another
process may already be executing a call. If a write was interrupted, check
its outcome manually before considering any further action.

Hold detection covers LinkedIn HTTP 429 and 999, responses marked
`cf-mitigated: challenge` on LinkedIn, recognized checkpoint,
challenge and account restriction routes, suspected throttled sections,
and selected short English alerts or error pages. A detected refusal
interrupts the active browser call. The tool does not retry the refused
page. Other languages, layouts and out-of-band notices can be missed.
A layout failure can also trigger a hold. Never automatically dismiss a
warning or automatically resume work.

## Leave the minimum access enabled

Set `LINKEDIN_ACCESS_MODE` in the browser owner's environment and restart
that owner after a configuration change. On the router use the service
environment file. Missing or unrecognized values mean `paused`.

| Mode | Browser access |
| --- | --- |
| `paused` | No browser tools except session cleanup. This is the default. |
| `limited` | Ordinary tools and the main page of an explicitly requested person. No people search. |
| `targeted` | Adds one page of people search with nonblank keywords. No connection expansion. Returns up to three profile paths. |

Both active modes block employee and sidebar listings, extra member profile
sections including contact details, and automatic scrolling on people
searches and other members' profiles. A search still loads a rendered page.
Only the returned paths are capped at three. A profile path itself is
personal data. Do not work through lists, automatically follow results,
record directories or use another tool to get around a refusal.

The local limits apply to attempts, including errors and cancellations.
They allow five browser calls in a rolling minute and 30 in 24 hours. Of
these, at most three in 24 hours can be people searches, profile reads,
connection requests, invitation withdrawals, `send_message` or
`reply_to_conversation` calls, or username-based conversation lookups combined. Use a known thread ID to read
a particular conversation. A call can involve several browser requests.
These numbers provide no assurance of account safety or permission.

## Set up shared storage before enabling access

Provision the dedicated `mcp_linkedin` database on Oracle MySQL.Free using
the umbrella repository's `ops/mysql/bootstrap-linkedin.py` and `docs/mysql.md`.
Keep all processes serving the same account on this database. The default
`LINKEDIN_SAFETY_BACKEND=mysql` requires `LINKEDIN_SAFETY_DATABASE_URL`.
Use the table-scoped `mcp_linkedin_app` user and percent-encode its password
once. See [the environment example](../.env.example). For the private
endpoint mount the trusted instance CA read-only and set `ssl_ca` to its
absolute path in the container. The driver checks the chain against that
CA. Omitting the option requires a system-trusted certificate and a matching
hostname.

Each attempt locks the same row using `SELECT ... FOR UPDATE` and uses
database time. The ledger holds timestamps, a personal-call flag and the
earliest review time. Expired attempts are pruned on admission. Keep debug
tracing off and treat service logs, browser profiles and results as sensitive.
Preserve the ledger across upgrades. Provisioning does not import earlier
attempts or warnings. Reconcile any existing ledger while paused.

Check `linkedin_health.account_safety` before enabling access. It reads
the ledger without contacting LinkedIn. Resolve any storage error first.
A failed hold write requires operator repair, recording the hold and
restarting the owner. Every admission checks the ledger. Idle processes
check for an external hold at 30-second intervals. A local refusal requests
cleanup on the next idle check.

Only isolated developer fixtures may explicitly select
`LINKEDIN_SAFETY_BACKEND=sqlite` with an absolute `LINKEDIN_SAFETY_DIR`.
Leave both the database URL and `LINKEDIN_CDP_URL` unset for these tests.
The `--attach-cdp` and `--cdp-url` flags also require MySQL.
MySQL failures never switch to SQLite.

## Review before resuming

Leave the hold in place for at least 24 hours after the last warning and
longer if LinkedIn directs it. A longer numeric Retry-After extends this
minimum. Even after the deadline, the owner must confirm the restriction
has cleared and the intended use is permitted. Only then run the following
locally, with the same environment as above.

```sh
python -m linkedin_mcp_server.account_safety acknowledge
python -m linkedin_mcp_server.account_safety status
```

Confirm `hold` is false. Acknowledging a hold preserves the attempt history
and leaves the configured mode unchanged. No MCP tool can clear a hold.

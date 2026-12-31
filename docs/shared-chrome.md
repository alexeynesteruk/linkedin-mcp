# Verify a shared Chrome connection

Use this guide with [`--attach-cdp`](../README.md) or the fork's
[`Dockerfile.cdp`](../Dockerfile.cdp). You need access to the running MCP
service, its logs and an existing Chrome with remote debugging on loopback.
Keep the debugging port private. Anyone who can control it can use the
signed-in browser.

## Keep authentication on the server

Deploy the MCP from this checkout with `Dockerfile.cdp`. Keep the signed-in
Chrome profile on a persistent volume owned by Chrome. Each client uses the
same MCP endpoint. CDP skips local browser import and never needs the Mac
Keychain. If the session expires, the operator signs in through that Chrome.

Set `TRANSPORT=streamable-http` or pass `--transport streamable-http`.
Without either, a noninteractive server defaults to stdio. Keep HTTP on
loopback behind an authenticated route. The CDP endpoint must be reachable
on loopback from the MCP container, for example through a shared network
namespace with Chrome.

Supply `LINKEDIN_MCP_HTTP_TOKEN`, `LINKEDIN_CDP_URL` and
`LINKEDIN_SAFETY_DATABASE_URL` through the service environment when starting
the container. Mount the database CA read-only. Keep secrets, profiles and
cookie exports out of source control and images. The HTTP token authenticates
MCP requests. Use at least 32 printable ASCII characters without spaces.
The legacy `LINKEDIN_HTTP_TOKEN` has the same minimum. Set only one
variable and rotate shorter tokens before upgrading. The database stores [attempts and holds](account-safety.md).
Neither replaces the browser session. Preserve both the profile and the
ledger when replacing the MCP container.

## Check the service first

1. Initialize an MCP client with the service's credentials. For HTTP, verify
   that a request without the required bearer token fails at the app boundary.
   Compare `tools/list` names and input schemas with the build you deployed.
   Refresh discovery if a client still shows an older tool list.
2. Call `linkedin_ping` and `linkedin_health`. Confirm the expected transport
   and CDP address. Loopback belongs to the server's network namespace.
   A tunnel on your laptop and a host-networked container can use different ports.
3. Treat readiness as a configuration check. Chrome owns the profile, so the
   server can report missing local cookies. `get_session_status` also works
   offline and omits paths. None of these calls checks LinkedIn sign-in.

## Confirm browser access

Stop here during any active warning or [account hold](account-safety.md). Never use an account call to test whether a restriction has cleared.

Prefer existing traffic. During a fresh attachment, look for these messages
from the same server process, in order.

| Log message | What succeeded |
| --- | --- |
| `Attached to existing Chrome over CDP` | Patchright connected and opened its own tab. |
| `Using existing Chrome at` | The LinkedIn feed passed the authentication check. |

A reused connection can skip both messages. If you have permission for a
live read and need fresh evidence, call `get_my_profile` once with no extra
sections. Check for nonempty profile text and inspect `section_errors`.
Keep personal data out of logs and tickets. Stop live checks for 24 hours
on a login challenge, CAPTCHA or rate limit. Leave sign-in to the account owner.

## Diagnose a timeout

[Connecting and opening a tab](../linkedin_mcp_server/core/browser.py) share
one 20-second deadline. Either timeout happens before the feed check.

- **Connecting to Chrome.** Check the configured endpoint and tunnel from
  the server's network. Patchright waits for existing pages during attachment.
  A separate browser client can work while one stalled tab blocks Patchright.
- **Opening a tab.** Chrome accepted the connection. Check browser resource
  pressure and whether Chrome can create another tab.
- **Sign-in required.** Ask the owner to sign in through the existing browser.
  Replacing a local profile will leave the shared session unchanged.

Coordinate with other users before closing tabs or restarting shared Chrome.
Preserve its profile. Repeat the checks above after recovery.

## Interpret partial results

If `section_errors.inbox` reports an incomplete list, keep the rows returned.
The pager may still have more conversations. An absent thread in this result
does not establish that the thread is missing. Check the intended thread
directly when its ID is known. Avoid blind retries of writes with an unknown
outcome. Opening `get_notifications` can clear the unread badge.

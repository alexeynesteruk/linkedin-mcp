# MCP Server for LinkedIn

A Model Context Protocol (MCP) server that connects AI assistants to LinkedIn. Access profiles, companies, and job postings through a Docker container.

> **Disclaimer:** This is an independent, community project. It is not affiliated with, authorized by, endorsed by, or sponsored by LinkedIn Corporation or Microsoft. "LinkedIn" is a registered trademark of LinkedIn Corporation and is used here only descriptively to identify the third-party service this software interoperates with.

## Features

This fork starts paused. Follow the [account safety guide](account-safety.md) to configure the shared MySQL.Free counter and verify its TLS connection before enabling browser access. Preserve holds across image replacements.

- **Profile Access** — Only the main page of an explicitly requested member.
- **Own Profile**: Fetch your profile and report unresolved profile names in section errors for detail pages
- **Profile Connections**: Send or accept connection requests. Omit the note or pass `""` to proceed without one. Whitespace-only notes and disallowed control characters are refused
- **Sidebar Profiles** — Disabled.
- **Messaging**: List the inbox, read a conversation by username or thread ID, search messages by a nonblank keyword, archive a conversation by thread ID, and send a message with explicit confirmation, either as a reply inside an existing thread (by `thread_id` or `reply_to_conversation`) or to a profile (profile-based send may open a separate DM rather than reply in an existing thread). An inbox list that stopped before `limit` is reported in `section_errors.inbox`
- **Company Profiles**: Extract comprehensive company data, including the LinkedIn company URN id (used by LinkedIn's people-search `currentCompany` URL facet)
- **Company Employees** — Disabled.
- **Company Search**: Search for companies by keyword
- **Job Details**: Read a posting by ID, posting URL, or a search or collection link with one selected job
- **Job Apply URL**: Read how a posting takes applications and the employer link for an external posting
- **Easy Apply Forms**: Read the questions of a job's Easy Apply form, with each field's type, options and prefilled value, without typing or submitting
- **Easy Apply Submission**: Answer an Easy Apply form by the labels the reader returned, and send it only with explicit confirmation. Both Easy Apply tools discard drafts when closing the form. Avoid jobs with drafts you want to keep. LinkedIn may retain answers even during previews. For file fields over HTTP or attached Chrome, choose a résumé already on LinkedIn
- **Job Search**: Search for jobs by keyword and place name or numeric LinkedIn geo ID. `start` continues from a previous offset, and `dismiss_ids` dismisses listed jobs
- **Saved Jobs**: List jobs on one job-tracker tab (`stage`: saved, in_progress, applied, archived)
- **Save Jobs**: Save a job posting to the authenticated user's saved jobs
- **Unsave Jobs**: Remove a job from the saved jobs through the job tracker
- **Archive Jobs**: Move a job to the job tracker's archived tab
- **Dismiss Jobs**: Dismiss a job from job search so later searches no longer show it
- **People Search** — Requires targeted mode and returns at most three profile paths from one page.
- **Company Posts**: Get recent posts from a company's LinkedIn feed. `max_scrolls` bounds how far the posts list is scrolled
- **Notifications**: Read recent notifications and links with up to 12 scrolls (default 4). Opening the list may clear the unread badge
- **Home Feed**: Get recent posts from the authenticated user's LinkedIn home feed. `max_scrolls` bounds how far the feed is scrolled
- **Post Search**: Search posts/content globally by keyword (the "Posts" tab) with optional recency, content-type, and sort filters
- **Compact References**: Return typed per-section links alongside readable text without shipping full-page markdown
- **Session Status**: Report whether a session is stored and what this process is doing, without opening the browser or naming paths

## Quick Start

The commands below use the upstream Docker Hub image. To use this fork's
account controls, build from this checkout and follow the [shared Chrome
guide](shared-chrome.md) for the CDP image. It uses the server's existing
session and requires a bearer token and the shared MySQL ledger.

The image ships full Chromium. Log in once through a browser the container shows you in your own browser tab.

macOS / Linux:

```bash
# Create the directory first so the container can save your session into it
mkdir -p ~/.linkedin-mcp
docker run -it --rm \
  --hostname linkedin-mcp \
  -v ~/.linkedin-mcp:/home/pwuser/.linkedin-mcp \
  -p 127.0.0.1:6080:6080 \
  stickerdaniel/linkedin-mcp-server:latest \
  --login --login-viewer
```

PowerShell (Windows):

```powershell
$sessionDir = Join-Path $env:USERPROFILE ".linkedin-mcp"
New-Item -ItemType Directory -Force -Path $sessionDir | Out-Null
docker run -it --rm `
  --hostname linkedin-mcp `
  -v "${sessionDir}:/home/pwuser/.linkedin-mcp" `
  -p 127.0.0.1:6080:6080 `
  stickerdaniel/linkedin-mcp-server:latest `
  --login --login-viewer
```

Open the full URL the command prints (it carries the access token) and sign in. The viewer closes itself afterwards; let the command exit on its own so the session is stored completely. It gives up after 30 minutes.

Keep the same host directory mounted at `/home/pwuser/.linkedin-mcp` on every later `docker run`. A session created on the host with `uvx mcp-server-linkedin@latest --login` works too, and the container then rebuilds its own profile from those cookies on each start.

Keep `--hostname linkedin-mcp` on every run as well. Chromium's profile lock records the container's host name, Docker gives each new container a new one, and a lock left by a killed container then blocks every later start until it is deleted by hand.

If an older rootful Docker run left that host directory owned by root, repair it with `sudo chown -R "$(id -u):$(id -g)" ~/.linkedin-mcp`.

**Configure Claude Desktop with Docker**

**macOS / Linux (absolute path in JSON):**

```json
{
  "mcpServers": {
    "mcp-server-linkedin": {
      "command": "docker",
      "args": [
        "run", "--rm", "-i",
        "--hostname", "linkedin-mcp",
        "-v", "/absolute/path/to/.linkedin-mcp:/home/pwuser/.linkedin-mcp",
        "stickerdaniel/linkedin-mcp-server:latest"
      ]
    }
  }
}
```

Spell that first path out in full. A client runs `docker` directly rather than through a shell, so a leading `~` reaches Docker unexpanded and it refuses the mount.

**PowerShell (Windows):** use a forward-slash JSON path. A backslash path like
`C:\Users\Alice\.linkedin-mcp` fails JSON parsing because `\U` is an invalid
escape. Replace `Alice` with your username.

```json
{
  "mcpServers": {
    "mcp-server-linkedin": {
      "command": "docker",
      "args": [
        "run", "--rm", "-i",
        "--hostname", "linkedin-mcp",
        "-v", "C:/Users/Alice/.linkedin-mcp:/home/pwuser/.linkedin-mcp",
        "stickerdaniel/linkedin-mcp-server:latest"
      ]
    }
  }
}
```

Use `$env:USERPROFILE\.linkedin-mcp` when constructing the host path outside JSON.

> **Note:** Plain `--login` does not publish a viewer. Use `--login --login-viewer` only for the one-shot login container, with port 6080 published to loopback.
>
> **Note:** `stdio` is the default transport. Add `--transport streamable-http` only when you specifically want HTTP mode.
>
> **Note:** For bearer authentication set `LINKEDIN_HTTP_TOKEN` in the container
> and send `Authorization: Bearer <token>`. Blank tokens prevent startup. Direct
> HTTP allows unauthenticated access by default. The CDP image requires a token.
> For a bridged container, publish to loopback with `-p 127.0.0.1:8080:8080`
> and listen on `--host 0.0.0.0` inside the container. With host networking,
> bind the server directly to `127.0.0.1` and omit `-p`.
> Only expose it more widely behind something that authenticates.
>
> **Note:** Only one process uses the browser at a time; others wait briefly
> and take over when it finishes a call. That coordination does not reach
> between the host and a container sharing the mounted `~/.linkedin-mcp`
> directory, so do not run `--login` or `--logout` on the host while a
> container is running.

The fork's `Dockerfile.cdp` image needs an existing Chrome instance reachable
on loopback from the container. Keep the debugging port private. The image
uses the signed-in browser profile and opens its own tab. A successful
`linkedin_health` call checks configuration only. See the
[shared Chrome verification guide](https://github.com/alexeynesteruk/linkedin-mcp/blob/main/docs/shared-chrome.md)
before troubleshooting a login.

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `USER_DATA_DIR` | `~/.linkedin-mcp/profile` | Browser profile directory. Use a dedicated parent. Empty or recognized session roots are claimed automatically. Review any other parent before using `--claim-profile-root`. |
| `LOG_LEVEL` | `WARNING` | Logging level: DEBUG, INFO, WARNING, ERROR |
| `TIMEOUT` | `5000` | Browser timeout in milliseconds |
| `TOOL_TIMEOUT` | `180` | Timeout for a whole tool call, in seconds. Raise it for heavy scrapes, slow networks, or a cold-start browser. |
| `LOGIN_TIMEOUT` | `1800` | How long the login browser waits for you to finish signing in, in seconds (`0` = no limit). The Docker viewer ends the login after 30 minutes either way. |
| `LOGIN_INLINE_WAIT` | `25` | How long a tool call waits for a login to finish, in seconds (max 45). Not used in Docker, where `--login --login-viewer` is the login path. |
| `BROWSER_WAIT` | `25` | How long to wait for another server process to hand over the shared browser, in seconds (max 45; `0` = report busy at once). |
| `BROWSER_MIN_HOLD` | `20` | Shortest time a process keeps the shared browser before handing it over, in seconds. Clamped to 3 seconds below `BROWSER_WAIT`, so raise that one along with it. Higher means fewer browser restarts but longer waits for other clients. |
| `BROWSER_IDLE_TIMEOUT` | `600` | Close an idle browser and release the profile after this many seconds without a tool call (`0` = keep it open). |
| `AUTO_IMPORT_FROM_BROWSER` | on | Import a session from a signed-in local browser on the first tool call that needs one. Skipped in containers, which have no host browser or keychain. |
| `TRANSPORT` | `stdio` | Transport mode: stdio, streamable-http |
| `HOST` | `127.0.0.1` | HTTP server host (for streamable-http transport) |
| `PORT` | `8000` | HTTP server port (for streamable-http transport) |
| `HTTP_PATH` | `/mcp` | HTTP server path (for streamable-http transport) |
| `SLOW_MO` | `0` | Delay between browser actions in ms (debugging) |
| `HEADLESS` | `false` | Docker runs full headed Chromium on a virtual display. Set `true` only for Chromium's real headless mode, which identifies itself as `HeadlessChrome`. |
| `DAEMON_ENABLED` | `false` | The experimental shared-browser daemon is ignored in Docker. |
| `VIEWPORT` | `1280x720` | Viewport size as WIDTHxHEIGHT. Only applies with `HEADLESS=true`; a headed Docker run uses its real window size. |
| `CHROME_PATH` | - | Path to Chrome/Chromium executable (rarely needed in Docker) |
| `LINKEDIN_EXPERIMENTAL_PERSIST_DERIVED_SESSION` | `false` | Experimental: keep the container's derived profile across restarts instead of rebuilding it on each start |
| `LINKEDIN_TRACE_MODE` | `on_error` | Trace retention: `on_error` keeps artifacts only from failed runs, `always` keeps every run, `off` keeps none |

**Example with custom timeouts (macOS / Linux):**

```json
{
  "mcpServers": {
    "mcp-server-linkedin": {
      "command": "docker",
      "args": [
        "run", "-i", "--rm",
        "--hostname", "linkedin-mcp",
        "-v", "/absolute/path/to/.linkedin-mcp:/home/pwuser/.linkedin-mcp",
        "-e", "TIMEOUT=10000",
        "-e", "TOOL_TIMEOUT=300",
        "stickerdaniel/linkedin-mcp-server"
      ]
    }
  }
}
```

**Example with custom timeouts (Windows):**

```json
{
  "mcpServers": {
    "mcp-server-linkedin": {
      "command": "docker",
      "args": [
        "run", "-i", "--rm",
        "--hostname", "linkedin-mcp",
        "-v", "C:/Users/Alice/.linkedin-mcp:/home/pwuser/.linkedin-mcp",
        "-e", "TIMEOUT=10000",
        "-e", "TOOL_TIMEOUT=300",
        "stickerdaniel/linkedin-mcp-server"
      ]
    }
  }
}
```

## Repository

- **Source**: <https://github.com/stickerdaniel/linkedin-mcp-server>
- **License**: Apache 2.0

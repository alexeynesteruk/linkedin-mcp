---
name: linkedin-mcp
description: Use LinkedIn data for profile, company, job, post, feed, inbox, recruiting, and outreach work through the bundled LinkedIn MCP server. Use only for an explicit LinkedIn request.
---

# LinkedIn MCP

Use the bundled `linkedin` MCP server only when the user explicitly asks for
LinkedIn data or an action on LinkedIn. Do not call LinkedIn tools for unrelated
work, health checks, or background maintenance.

## Operating rules

- Start with the smallest read operation that can answer the request.
- Treat profile, company, job, post, feed, and message results as live LinkedIn
  evidence. Distinguish retrieved facts from inference.
- Keep searches and result pages modest. Do not bulk scrape or spam.
- Never enable the plugin or its MCP server, edit Codex configuration, or start
  a login flow merely because LinkedIn might be useful. If either component is
  disabled, explain that state and stop.
- Write actions change LinkedIn. Use them only when the user explicitly
  authorizes the exact recipient and action, including the posting or thread when relevant. Confirm
  the final message, connection note, or Easy Apply answers unless the user
  has already supplied them. Writes include `connect_with_person`,
  `withdraw_invitation`, `send_message`, `reply_to_conversation`,
  `archive_conversation`, `save_job`, `unsave_job`, `archive_job`,
  `dismiss_job`, and `submit_easy_apply`.
- Do not retry a failed write action unless the result proves it was not sent.
- `dismiss_job` cannot be undone. `submit_easy_apply` sends the application
  only when `confirm_submit` is true. Treat `search_jobs` with `dismiss_ids`
  as a write. Both Easy Apply tools can discard an existing draft. Confirm
  that risk before opening the form. HTTP and attached Chrome sessions
  cannot upload local files.

## Browser and authentication

The server uses a managed Chromium browser and the user's own LinkedIn session.
Installing or enabling the plugin does not sign in. The first LinkedIn data
request may prepare the browser, import an existing local session, or require a
visible login window. If LinkedIn presents a captcha, two-factor prompt, or
other user-owned authentication step, stop and ask the user to complete it.

If browser setup or authentication is still in progress, report that exact
state and retry once after it finishes. Do not loop, launch extra browser
instances, clear profiles, or replace the user's browser session.

## Tool selection

- Profiles: `get_my_profile`, `get_person_profile`, `search_people`, and
  `get_sidebar_profiles`.
- Companies: `get_company_profile`, `get_company_posts`, `search_companies`,
  and `get_company_employees`.
- Jobs: `search_jobs`, `get_saved_jobs`, `get_job_details`,
  and `get_job_apply_url`. `get_saved_jobs` reads one
  tracker tab (`stage`: saved, in_progress, applied, archived). `search_jobs`
  continues with `start` from a previous `pagination.next_offset`.
- Content: `get_feed`, `search_posts`, and `get_post_comments`.
  Use `get_notifications` only on request. It may clear the unread badge.
- Messages: `get_inbox`, `get_conversation`, and `search_conversations`.
  An inbox or employee list that stopped early reports `section_errors`.
- Writes, subject to the explicit authorization rules above:
  `connect_with_person`, `withdraw_invitation`, `send_message`,
  `reply_to_conversation`, `archive_conversation`, `save_job`, `unsave_job`,
  `archive_job`, `dismiss_job`, `get_easy_apply_form`, and `submit_easy_apply`. To answer an existing
  conversation, recruiter and InMail threads included, pass its `thread_id` to
  `send_message` or call `reply_to_conversation`. Sending to a profile may
  start a separate DM instead.
- Session: `get_session_status` reports whether a session is stored and what
  this process is doing, without opening the browser or naming paths.
  `linkedin_health` is the path-bearing diagnostic. Use either only when the
  user asks about the session.
- Cleanup: use `close_session` only when the user asks to end the managed
  browser session or when the current LinkedIn task is finished and no follow-up
  call is expected.

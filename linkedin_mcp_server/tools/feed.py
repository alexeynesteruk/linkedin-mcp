"""
LinkedIn feed scraping tool.

Fetches posts from the authenticated user's LinkedIn home feed using
innerText extraction. Scrolls until the requested number of post
permalinks have been observed in SDUI pagination responses — a
locale-independent progress signal, since the feed DOM exposes no
stable per-post container selector.
"""

import logging
from typing import Annotated, Any

from fastmcp import Context, FastMCP
from pydantic import Field

from linkedin_mcp_server.config.schema import DEFAULT_TOOL_TIMEOUT_SECONDS
from linkedin_mcp_server.core.exceptions import AuthenticationError
from linkedin_mcp_server.dependencies import get_ready_extractor, handle_auth_error
from linkedin_mcp_server.error_handler import raise_tool_error
from linkedin_mcp_server.scraping.contracts import RATE_LIMITED_SECTION_TEXT
from linkedin_mcp_server.scraping.contracts import rate_limited_section_error
from linkedin_mcp_server.scraping.identifiers import normalize_post_url
from linkedin_mcp_server.scraping.link_metadata import Reference

logger = logging.getLogger(__name__)


def register_feed_tools(
    mcp: FastMCP, *, tool_timeout: float = DEFAULT_TOOL_TIMEOUT_SECONDS
) -> None:
    """Register feed-related tools with the MCP server."""

    @mcp.tool(
        timeout=tool_timeout,
        title="Get Feed",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"feed", "scraping"},
    )
    async def get_feed(
        ctx: Context,
        num_posts: Annotated[int, Field(ge=1, le=50)] = 10,
        max_scrolls: Annotated[int, Field(ge=1, le=12)] | None = None,
    ) -> dict[str, Any]:
        """
        Get posts from the authenticated user's LinkedIn feed.

        The optional posts list pairs visible excerpts with their permalinks.
        Unresolved cards have a null permalink. Never match page-wide links by
        position or automatically open a result.

        Args:
            ctx: FastMCP context for progress reporting
            num_posts: Number of posts to fetch (1-50, default 10).
                       Posts are loaded in batches of ~5 as the page scrolls,
                       so the actual count may slightly exceed the target.
            max_scrolls: Maximum feed scrolls before returning what has loaded
                (1-12). Default (None) uses 12. Each scroll can wait up to
                ~12 s for a new batch, so a lower value returns sooner with
                fewer posts.

        Returns:
            Dict with url, sections (name -> raw text), and optional keys:
            - references["feed"]: list of {kind: "feed_post", url, ...}
              entries. URLs are relative paths and may carry either
              ``/feed/update/<urn>/`` (DOM-anchor-derived) or
              ``/posts/<slug>`` (SDUI-derived) shape — both are valid
              LinkedIn permalinks.
            - section_errors: present when the feed is rate-limited, extraction
              fails or the scroll time budget expires before the target.

        """
        try:
            extractor = await get_ready_extractor(ctx, tool_name="get_feed")
            logger.info(
                "Scraping feed (num_posts=%d, max_scrolls=%s)", num_posts, max_scrolls
            )

            await ctx.report_progress(
                progress=0, total=100, message="Starting feed scrape"
            )

            extracted = await extractor.extract_feed(
                num_posts=num_posts, max_scrolls=max_scrolls
            )

            url = "https://www.linkedin.com/feed/"
            sections: dict[str, str] = {}
            references: dict[str, list[Reference]] = {}
            section_errors: dict[str, dict[str, Any]] = {}
            if extracted.text and extracted.text != RATE_LIMITED_SECTION_TEXT:
                sections["feed"] = extracted.text
                if extracted.references:
                    references["feed"] = extracted.references
            if extracted.text == RATE_LIMITED_SECTION_TEXT:
                section_errors["feed"] = rate_limited_section_error()
            elif extracted.error:
                section_errors["feed"] = extracted.error

            await ctx.report_progress(progress=100, total=100, message="Complete")

            result: dict[str, Any] = {"url": url, "sections": sections}
            if sections and extracted.posts:
                result["posts"] = extracted.posts
            if references:
                result["references"] = references
            if section_errors:
                result["section_errors"] = section_errors
            return result

        except AuthenticationError as e:
            try:
                await handle_auth_error(e, ctx)
            except Exception as relogin_exc:
                raise_tool_error(relogin_exc, "get_feed")
        except Exception as e:
            raise_tool_error(e, "get_feed")

    @mcp.tool(
        timeout=tool_timeout,
        title="Get Post Comments",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"feed", "scraping"},
    )
    async def get_post_comments(
        post_url: str,
        ctx: Context,
        max_scrolls: Annotated[int, Field(ge=1, le=50)] | None = None,
    ) -> dict[str, Any]:
        """
        Get a single LinkedIn post with its full comment thread.

        Use this to read the comments (and nested replies) other people left on
        a post, for example on the authenticated user's own posts. Obtain post
        URLs from references["feed"] (get_feed), the posts sections of
        get_person_profile / get_my_profile, or get_company_posts. Read-only:
        nothing is liked, replied to or posted.

        Args:
            post_url: Post permalink: a full or relative URL in either
                /feed/update/<urn>/ or /posts/<slug> form, or a bare
                urn:li:activity:<id>. Any other address is refused.
            ctx: FastMCP context for progress reporting
            max_scrolls: Maximum comment pagination rounds (1-50, default 5).
                Increase for posts with long comment threads.

        Returns:
            Dict with url and sections["post"] holding the post body and comment
            thread as raw text, plus optional references["post"] (commenter
            profiles and linked posts) and section_errors when the page is
            rate-limited or extraction fails. The LLM should parse the raw
            text; the comment thread follows the post body.
        """
        try:
            # Before the browser: a value that names no post costs nothing.
            post_url = normalize_post_url(post_url)
            extractor = await get_ready_extractor(ctx, tool_name="get_post_comments")
            logger.info("Scraping post comments: %s", post_url)

            await ctx.report_progress(
                progress=0, total=100, message="Loading post and comments"
            )

            result = await extractor.get_post_comments(post_url, max_scrolls)

            await ctx.report_progress(progress=100, total=100, message="Complete")
            return result

        except AuthenticationError as e:
            try:
                await handle_auth_error(e, ctx)
            except Exception as relogin_exc:
                raise_tool_error(relogin_exc, "get_post_comments")
        except Exception as e:
            raise_tool_error(e, "get_post_comments")

    @mcp.tool(
        timeout=tool_timeout,
        title="Get Notifications",
        annotations={
            "readOnlyHint": False,
            "destructiveHint": False,
            "openWorldHint": True,
        },
        tags={"feed", "notifications", "scraping"},
    )
    async def get_notifications(
        ctx: Context,
        max_scrolls: Annotated[int, Field(ge=1, le=12)] = 4,
    ) -> dict[str, Any]:
        """Read recent notifications for the signed-in LinkedIn member.

        Opening the notifications page may clear the unread badge. This tool
        does not open individual notifications or click their action buttons.

        Args:
            ctx: FastMCP context for progress reporting
            max_scrolls: Maximum scrolls through the list (1-12, default 4).

        Returns:
            The page URL, sections["notifications"] as text, and optional
            references["notifications"] with links from the list. Check
            section_errors["notifications"] for partial or failed reads.
        """
        try:
            extractor = await get_ready_extractor(ctx, tool_name="get_notifications")
            await ctx.report_progress(
                progress=0, total=100, message="Loading notifications"
            )
            result = await extractor.get_notifications(max_scrolls=max_scrolls)
            await ctx.report_progress(progress=100, total=100, message="Complete")
            return result
        except AuthenticationError as e:
            try:
                await handle_auth_error(e, ctx)
            except Exception as relogin_exc:
                raise_tool_error(relogin_exc, "get_notifications")
        except Exception as e:
            raise_tool_error(e, "get_notifications")

"""
LinkedIn person profile scraping tools.

Uses innerText extraction for resilient profile data capture
with configurable section selection.
"""

import json
import logging
from typing import Annotated, Any

from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from pydantic import BeforeValidator, Field

from linkedin_mcp_server.account_safety import guarded
from linkedin_mcp_server.callbacks import MCPContextProgressCallback
from linkedin_mcp_server.config.schema import DEFAULT_TOOL_TIMEOUT_SECONDS
from linkedin_mcp_server.core.exceptions import (
    AuthenticationError,
    InvalidReferenceError,
)
from linkedin_mcp_server.dependencies import get_ready_extractor, handle_auth_error
from linkedin_mcp_server.error_handler import raise_tool_error
from linkedin_mcp_server.scraping import parse_person_sections
from linkedin_mcp_server.scraping.contracts import (
    FilterValidationError,
    invalid_note_reason,
)
from linkedin_mcp_server.scraping.identifiers import normalize_person_identifier
from linkedin_mcp_server.scraping.search_urls import build_people_search_url

logger = logging.getLogger(__name__)


def _coerce_str_list(value: Any) -> Any:
    """Accept a string where a list of strings is declared.

    ``network`` is published as ``anyOf: [array, null]``, which is a correct
    JSON Schema. Some MCP clients collapse an ``anyOf``-with-null union to an
    untyped ``{}`` and then transmit the value as a string, so the array the
    caller wrote never arrives as one and pydantic rejects it (#739).

    Coercing at the tool boundary keeps the transport quirk here and leaves
    ``LinkedInExtractor.search_people`` strictly ``list[str]``. Only the
    container shape is repaired; token values are still validated downstream,
    so an invalid token fails with the same message it always did.

    Clients also send numeric ids (``geo_urn``) as JSON numbers, e.g. the
    string ``'[101728296]'``. Integers become their decimal string; a bool,
    float, null or nested value is left as it is so pydantic still rejects it.
    """
    if isinstance(value, list):
        return _stringify_ids(value)
    if not isinstance(value, str):
        return value

    text = value.strip()
    if text.startswith("["):
        try:
            decoded = json.loads(text)
        except ValueError:
            pass
        else:
            if isinstance(decoded, list):
                return _stringify_ids(decoded)

    return [part.strip() for part in text.split(",") if part.strip()]


def _stringify_ids(items: list[Any]) -> list[Any]:
    """Turn integer elements into strings; leave everything else untouched."""
    return [
        str(item) if isinstance(item, int) and not isinstance(item, bool) else item
        for item in items
    ]


StrList = Annotated[list[str], BeforeValidator(_coerce_str_list)]


def _minimal_people_result(result: dict[str, Any]) -> dict[str, Any]:
    # Rebuild both representations before FastMCP serializes them. Dropping
    # only references would still expose every biography in the raw text.
    paths: list[str] = []
    for ref in result.get("references", {}).get("search_results", []):
        if ref.get("kind") != "person":
            continue
        path = ref.get("url", "").split("?", 1)[0].split("#", 1)[0]
        if path.startswith("/in/") and path not in paths:
            paths.append(path)
        if len(paths) == 3:
            break
    answer: dict[str, Any] = {
        "url": "https://www.linkedin.com/search/results/people/",
        "sections": {
            "search_results": "\n".join(paths) or "No profile links returned."
        },
        "references": {
            "search_results": [{"kind": "person", "url": path} for path in paths]
        },
    }
    if result.get("section_errors"):
        answer["warnings"] = ["Incomplete search. Do not repeat automatically."]
    return answer


def register_person_tools(
    mcp: FastMCP, *, tool_timeout: float = DEFAULT_TOOL_TIMEOUT_SECONDS
) -> None:
    """Register all person-related tools with the MCP server."""

    @mcp.tool(
        timeout=tool_timeout,
        title="Get Person Profile",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"person", "scraping"},
    )
    async def get_person_profile(
        linkedin_username: str,
        ctx: Context,
        sections: str | None = None,
        max_scrolls: Annotated[int, Field(ge=1, le=50)] | None = None,
    ) -> dict[str, Any]:
        """
        Get a specific person's LinkedIn profile. The account policy allows
        only the main page of an explicitly requested person, no extra sections.

        Args:
            linkedin_username: LinkedIn username (e.g., "stickerdaniel", "williamhgates"). A full profile URL is accepted too and is reduced to the username.
            ctx: FastMCP context for progress reporting
            sections: Omit this field. Only main_profile is available for another person.
            max_scrolls: Retained for compatibility. The server never scrolls this profile.

        Returns:
            The main page and any section errors. Do not repeat an incomplete read.
        """
        try:
            linkedin_username = normalize_person_identifier(linkedin_username)
            extractor = await get_ready_extractor(ctx, tool_name="get_person_profile")
            requested, unknown = parse_person_sections(sections)

            logger.info("Reading profile")

            cb = MCPContextProgressCallback(ctx)
            result = await extractor.scrape_person(
                linkedin_username,
                requested,
                callbacks=cb,
                max_scrolls=0 if guarded() else max_scrolls,
            )

            if unknown:
                result["unknown_sections"] = unknown

            return result

        except AuthenticationError as e:
            try:
                await handle_auth_error(e, ctx)
            except Exception as relogin_exc:
                raise_tool_error(relogin_exc, "get_person_profile")
        except Exception as e:
            raise_tool_error(e, "get_person_profile")  # NoReturn

    @mcp.tool(
        timeout=tool_timeout,
        title="Search People",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"person", "search"},
    )
    async def search_people(
        keywords: str,
        ctx: Context,
        location: str | None = None,
        network: StrList | None = None,
        current_company: str | None = None,
        geo_urn: StrList | None = None,
        connection_of: str | None = None,
        max_pages: Annotated[int, Field(ge=1, le=1)] = 1,
    ) -> dict[str, Any]:
        """
        Search for people on LinkedIn. This server requires targeted mode,
        nonblank keywords and one page. No connection expansion. Returns
        at most three profile paths. Never follow the results automatically.

        Args:
            keywords: A specific, nonblank query requested by the user.
            ctx: FastMCP context for progress reporting.
            location: Optional free-text filter. Prefer geo_urn for location filtering.
            network: Optional connection-degree filter. Each element is one of
                "F" (1st-degree), "S" (2nd-degree), "O" (3rd-degree and beyond).
                Example: ["F"] to only return 1st-degree connections. A single
                token ("F") or a comma-separated string ("F,S") is also
                accepted, for clients that cannot transmit an array.
            current_company: Optional numeric company ID.
            geo_urn: Optional numeric location identifiers.
            connection_of: Network expansion is disabled. Omit this field.
            max_pages: Only one page is permitted. The server does not scroll for more results.

        Returns:
            Up to three profile paths without search text, biographies or contact details.
        """
        try:
            # The builder refuses a filter LinkedIn would ignore. Doing it here
            # keeps that refusal off the browser: get_ready_extractor can install
            # Chromium or rotate a login before this call would have failed.
            # Inside this try, so a refusal that quotes a proxy secret still
            # passes through raise_tool_error.
            try:
                build_people_search_url(
                    keywords,
                    location=location,
                    network=network,
                    current_company=current_company,
                    geo_urn=geo_urn,
                    connection_of=connection_of,
                )
            except FilterValidationError as e:
                raise ToolError(str(e)) from e

            extractor = await get_ready_extractor(ctx, tool_name="search_people")
            logger.info("Starting people search")

            await ctx.report_progress(
                progress=0, total=100, message="Starting people search"
            )

            try:
                result = await extractor.search_people(
                    keywords,
                    location,
                    network=network,
                    current_company=current_company,
                    geo_urn=geo_urn,
                    connection_of=connection_of,
                    max_pages=max_pages,
                    tool_timeout=tool_timeout,
                )
            except FilterValidationError as e:
                # Validation messages carry actionable detail; surface
                # them as ToolError so mask_error_details doesn't reduce
                # them to "Error calling tool 'search_people'".
                raise ToolError(str(e)) from e

            await ctx.report_progress(progress=100, total=100, message="Complete")

            return _minimal_people_result(result) if guarded() else result

        except AuthenticationError as e:
            try:
                await handle_auth_error(e, ctx)
            except Exception as relogin_exc:
                raise_tool_error(relogin_exc, "search_people")
        except Exception as e:
            raise_tool_error(e, "search_people")  # NoReturn

    @mcp.tool(
        timeout=tool_timeout,
        title="Connect With Person",
        annotations={"destructiveHint": True, "openWorldHint": True},
        tags={"person", "actions"},
    )
    async def connect_with_person(
        linkedin_username: str,
        ctx: Context,
        note: str | None = None,
    ) -> dict[str, Any]:
        """
        Send a LinkedIn connection request or accept an incoming one.

        The tool is annotated with destructiveHint so MCP clients will
        prompt for user confirmation before execution.

        Args:
            linkedin_username: LinkedIn username (e.g., "stickerdaniel", "williamhgates"). A full profile URL is accepted too and is reduced to the username.
            ctx: FastMCP context for progress reporting
            note: Optional note to include with the invitation. LinkedIn takes at most 200 characters without Premium and 300 with it (an emoji counts as two); a longer note is refused as note_too_long and nothing is sent.

        Returns:
            Dict with url, status, message, and note_sent, plus note_limit
            when the invite dialog said how long a note it takes.
            Statuses: pending, already_connected, follow_only,
            connect_unavailable, unavailable, send_failed,
            note_not_supported, custom_note_limit_reached, note_required,
            note_too_long, incoming_request_ambiguous, connected, or
            accepted.

            ``connected`` means this call submitted the invitation and the
            re-read profile no longer exposes Connect; it does not mean a
            1st-degree connection. The ``message`` names the state read after
            the send, normally pending. ``pending`` means an invitation was
            already outstanding before the call, and ``accepted`` means an
            incoming invitation was accepted.

            When status is ``custom_note_limit_reached`` LinkedIn rejected
            personalized invite notes because the free note quota for the
            account is exhausted. The ``message`` is the raw Premium dialog
            text read from LinkedIn.

            ``note_required`` means LinkedIn only takes an invitation with a
            note for this profile: the invite dialog kept Send disabled while
            its note field was empty. Nothing was sent; call again with a
            note.

            ``note_too_long`` means the note did not fit. Over 300 characters
            it is refused before any page is opened. Otherwise the invite
            dialog's note field kept only part of it (LinkedIn cuts a note
            to the account's limit without a sound), so the dialog was
            closed without sending and ``note_limit`` gives the limit to
            shorten to. ``note_sent`` is only ever True for a note the field
            held whole.

            ``incoming_request_ambiguous`` means the profile looks like an
            incoming request but a note was given. Accept takes no note, and
            a creator-mode profile's Follow button has the same shape, so
            nothing was clicked. Call again without a note to accept.

            A status of ``outcome_unknown`` comes from the transport rather
            than the page: the browser process went away with the call in
            flight, so whether the invitation was sent is unknown. It carries
            ``retry_safe: False`` and no ``note_sent``; check the profile
            before calling again, because a repeat may invite twice.
        """
        try:
            linkedin_username = normalize_person_identifier(linkedin_username)
            if note and (reason := invalid_note_reason(note)):
                raise InvalidReferenceError(reason)
            extractor = await get_ready_extractor(ctx, tool_name="connect_with_person")
            logger.info("Starting connection request")

            await ctx.report_progress(
                progress=0,
                total=100,
                message="Starting LinkedIn connection flow",
            )

            result = await extractor.connect_with_person(
                linkedin_username,
                note=note,
            )

            await ctx.report_progress(progress=100, total=100, message="Complete")

            return result

        except AuthenticationError as e:
            try:
                await handle_auth_error(e, ctx)
            except Exception as relogin_exc:
                raise_tool_error(relogin_exc, "connect_with_person")
        except Exception as e:
            raise_tool_error(e, "connect_with_person")  # NoReturn

    @mcp.tool(
        timeout=tool_timeout,
        title="Get Sidebar Profiles",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"person", "scraping"},
    )
    async def get_sidebar_profiles(
        linkedin_username: str,
        ctx: Context,
    ) -> dict[str, Any]:
        """
        Disabled by account policy. Do not call or attempt alternative member discovery.

        Args:
            linkedin_username: LinkedIn username of the profile page to scrape; a full profile URL is accepted too
                (e.g., "stickerdaniel", "williamhgates")
            ctx: FastMCP context for progress reporting

        Returns:
            Dict with url and sidebar_profiles mapping section key to a list of
            /in/username/ paths. Only sections present on the page are included.
        """
        try:
            linkedin_username = normalize_person_identifier(linkedin_username)
            extractor = await get_ready_extractor(ctx, tool_name="get_sidebar_profiles")
            logger.info("Reading sidebar")

            await ctx.report_progress(
                progress=0, total=100, message="Extracting sidebar profiles"
            )

            result = await extractor.get_sidebar_profiles(linkedin_username)

            await ctx.report_progress(progress=100, total=100, message="Complete")

            return result

        except AuthenticationError as e:
            try:
                await handle_auth_error(e, ctx)
            except Exception as relogin_exc:
                raise_tool_error(relogin_exc, "get_sidebar_profiles")
        except Exception as e:
            raise_tool_error(e, "get_sidebar_profiles")  # NoReturn

    @mcp.tool(
        timeout=tool_timeout,
        title="Get My Profile",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"person", "scraping"},
    )
    async def get_my_profile(
        ctx: Context,
        sections: str | None = None,
        max_scrolls: Annotated[int, Field(ge=1, le=50)] | None = None,
    ) -> dict[str, Any]:
        """
        Get the authenticated user's own LinkedIn profile.

        Resolves /in/me/ from the redirect or the profile's own links. If it
        stays unresolved, returns the main profile and reports extra sections
        in section_errors with error_type unresolved_self_alias.

        Args:
            ctx: FastMCP context for progress reporting
            sections: Comma-separated list of extra sections to scrape.
                The main profile page is always included.
                Available sections: experience, education, interests, honors, volunteering, languages, certifications, skills, projects, contact_info, posts, comments
                Examples: "experience,education", "contact_info", "skills,projects"
                Default (None) scrapes only the main profile page.
            max_scrolls: Maximum pagination attempts per section (same as get_person_profile).

        Returns:
            Dict with url, sections (name -> raw text), and optional references and section_errors.
            The url field is the resolved profile URL when available, otherwise /in/me/.
            Sections may be absent if extraction yielded no content for that page.
            contact_info is read only from an accepted contact-overlay root. If no such root
            is found, the section is omitted and section_errors explains the failure;
            underlying profile text and links are never substituted. Existing suspected
            rate-limit retry and stop behavior is retained.
            Includes unknown_sections when unrecognised names are passed.
        """
        try:
            extractor = await get_ready_extractor(ctx, tool_name="get_my_profile")
            requested, unknown = parse_person_sections(sections)

            logger.info("Scraping own profile (sections=%s)", sections)

            cb = MCPContextProgressCallback(ctx)
            result = await extractor.get_my_profile(
                sections=requested,
                callbacks=cb,
                max_scrolls=max_scrolls,
            )

            if unknown:
                result["unknown_sections"] = unknown

            return result

        except AuthenticationError as e:
            try:
                await handle_auth_error(e, ctx)
            except Exception as relogin_exc:
                raise_tool_error(relogin_exc, "get_my_profile")
        except Exception as e:
            raise_tool_error(e, "get_my_profile")  # NoReturn

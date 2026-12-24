"""
LinkedIn job scraping tools with search and detail extraction.

Uses innerText extraction for resilient job data capture.
"""

import logging
import time
from typing import Annotated, Any, Literal

from fastmcp import Context, FastMCP
from pydantic import Field

from linkedin_mcp_server.config.schema import DEFAULT_TOOL_TIMEOUT_SECONDS
from linkedin_mcp_server.core.exceptions import AuthenticationError
from linkedin_mcp_server.dependencies import get_ready_extractor, handle_auth_error
from linkedin_mcp_server.error_handler import raise_tool_error
from linkedin_mcp_server.result_export import apply_output_mode, check_output_target
from linkedin_mcp_server.scraping.identifiers import normalize_job_id
from linkedin_mcp_server.scraping.job_policy import (
    JobsTrackerStage,
    normalize_dismiss_ids,
)

logger = logging.getLogger(__name__)


def register_job_tools(
    mcp: FastMCP, *, tool_timeout: float = DEFAULT_TOOL_TIMEOUT_SECONDS
) -> None:
    """Register all job-related tools with the MCP server."""

    @mcp.tool(
        timeout=tool_timeout,
        title="Get Job Details",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"job", "scraping"},
    )
    async def get_job_details(
        job_id: str,
        ctx: Context,
        output_path: str | None = None,
        output_mode: Literal["display", "file", "both"] = "display",
    ) -> dict[str, Any]:
        """
        Get job details for a specific job posting on LinkedIn.

        Args:
            job_id: LinkedIn job ID (e.g., "4252026496", "3856789012")
            ctx: FastMCP context for progress reporting
            output_path: File to write the result to when output_mode is "file"
                or "both". Relative paths resolve under
                ~/.linkedin-mcp/exports; absolute paths must stay inside that
                directory ("~" is expanded first). Parent folders are created.
                An existing file is never overwritten. A .json name receives
                the full result; any other name receives url, sections and
                job ids as text.
            output_mode: "display" (default) returns the result and writes
                nothing; "file" writes it and returns only saved_path, url,
                job_ids, total, promoted_job_ids, section_errors, empty_scrape, warnings and
                section_names; "both" returns the full result plus saved_path.
                The path is checked before the browser starts.

        Returns:
            Dict with url, sections (name -> raw text), and optional references.
            The LLM should parse the raw text to extract job details. Jobs in
            the posting's "More jobs" list are references with context
            "similar job"; their ids work with get_job_details.
            section_errors.job_posting.error_type "description_missing" means
            the captured text lacks the expected "About the job" heading.
            The text is kept but may be incomplete; calling again may return more.
            A posting that shows it was applied to or has closed also carries
            apply: {type: "applied" | "closed"}; no apply key means neither
            was read, not that the posting is open.
        """
        try:
            job_id = normalize_job_id(job_id)
            check_output_target(output_path, output_mode)
            extractor = await get_ready_extractor(ctx, tool_name="get_job_details")
            logger.info("Scraping job: %s", job_id)

            await ctx.report_progress(
                progress=0, total=100, message="Starting job scrape"
            )

            result = await extractor.scrape_job(job_id)

            await ctx.report_progress(progress=100, total=100, message="Complete")

            return apply_output_mode(
                result, output_path, output_mode, tool_name="get_job_details"
            )

        except AuthenticationError as e:
            try:
                await handle_auth_error(e, ctx)
            except Exception as relogin_exc:
                raise_tool_error(relogin_exc, "get_job_details")
        except Exception as e:
            raise_tool_error(e, "get_job_details")  # NoReturn

    @mcp.tool(
        timeout=tool_timeout,
        title="Search Jobs",
        # Not read-only: dismiss_ids dismisses jobs from the account's
        # searches, which LinkedIn offers no way to undo.
        annotations={
            "readOnlyHint": False,
            "destructiveHint": True,
            "openWorldHint": True,
        },
        tags={"job", "search"},
    )
    async def search_jobs(
        keywords: str,
        ctx: Context,
        location: str | None = None,
        max_pages: Annotated[int, Field(ge=1, le=10)] = 3,
        date_posted: str | None = None,
        job_type: str | None = None,
        experience_level: str | None = None,
        work_type: str | None = None,
        easy_apply: bool = False,
        sort_by: str | None = None,
        start: Annotated[int, Field(ge=0)] = 0,
        dismiss_ids: list[str] | None = None,
        output_path: str | None = None,
        output_mode: Literal["display", "file", "both"] = "display",
    ) -> dict[str, Any]:
        """
        Search for jobs on LinkedIn.

        Returns job_ids that can be passed to get_job_details for full info.

        Args:
            keywords: Search keywords (e.g., "software engineer", "data scientist")
            ctx: FastMCP context for progress reporting
            location: A place name (e.g., "San Francisco") or numeric LinkedIn
                geo ID (e.g., "103644278"). The redesigned search may drop
                place names. Numeric IDs are sent as geoId.
            max_pages: Maximum number of result pages to load (1-10, default 3)
            date_posted: Filter by posting date (past_hour, past_24_hours, past_week, past_month)
            job_type: Filter by job type, comma-separated (full_time, part_time, contract, temporary, volunteer, internship, other)
            experience_level: Filter by experience level, comma-separated (internship, entry, associate, mid_senior, director, executive)
            work_type: Filter by work type, comma-separated (on_site, remote, hybrid)
            easy_apply: Only show Easy Apply jobs (default false)
            sort_by: Sort results (date, relevance)
            start: Result offset to begin at (default 0). Pass a previous
                call's pagination.next_offset, with the same search
                arguments, to continue where it stopped.
            dismiss_ids: Job ids to dismiss from LinkedIn job search wherever
                this search meets them. IRREVERSIBLE. At most 10 per call.
            output_path: File to write the result to when output_mode is "file"
                or "both". Relative paths resolve under
                ~/.linkedin-mcp/exports; absolute paths must stay inside that
                directory ("~" is expanded first). Parent folders are created.
                An existing file is never overwritten. A .json name receives
                the full result; any other name receives url, sections and
                job ids as text.
            output_mode: "display" (default) returns the result and writes
                nothing; "file" writes it and returns only saved_path, url,
                job_ids, total, promoted_job_ids, section_errors, empty_scrape, warnings and
                section_names; "both" returns the full result plus saved_path.
                The path is checked before the browser starts.

        Returns:
            Dict with url, sections (name -> raw text), job_ids (list of
            numeric job ID strings usable with get_job_details), and optional references.
            total ({count, exact}) is the result count LinkedIn advertises,
            with exact false for a lower bound such as "1,000+".
            promoted_job_ids is the subset of job_ids LinkedIn marks as
            promoted, present only when every page could be read.
            A search with no matches returns empty job_ids and a
            section_errors entry of type no_matching_jobs, rather than the
            unrelated recommendations LinkedIn shows in its place.
            pagination ({pages_fetched, next_offset, reason}) says why paging
            stopped. dismissed, present when dismiss_ids was passed, maps each
            id the search met to its outcome.
        """
        try:
            # Before the browser, because FastMCP is already timing this call
            # and the extractor's budget is a fraction of the same figure. A
            # cold start that spends three of ten seconds left it planning
            # against eight it no longer had, and the call was cancelled with
            # every page it had gathered.
            check_output_target(output_path, output_mode)
            if dismiss_ids is not None:
                dismiss_ids = normalize_dismiss_ids(dismiss_ids)
            started = time.monotonic()
            extractor = await get_ready_extractor(ctx, tool_name="search_jobs")
            logger.info(
                "Searching jobs: keywords='%s', location='%s', max_pages=%d",
                keywords,
                location,
                max_pages,
            )

            await ctx.report_progress(
                progress=0, total=100, message="Starting job search"
            )

            result = await extractor.search_jobs(
                keywords,
                location=location,
                max_pages=max_pages,
                date_posted=date_posted,
                job_type=job_type,
                experience_level=experience_level,
                work_type=work_type,
                easy_apply=easy_apply,
                sort_by=sort_by,
                start=start,
                dismiss_ids=dismiss_ids,
                # What is left of the figure FastMCP cancels this call on.
                tool_timeout=max(0.0, tool_timeout - (time.monotonic() - started)),
            )

            await ctx.report_progress(progress=100, total=100, message="Complete")

            return apply_output_mode(
                result, output_path, output_mode, tool_name="search_jobs"
            )

        except AuthenticationError as e:
            try:
                await handle_auth_error(e, ctx)
            except Exception as relogin_exc:
                raise_tool_error(relogin_exc, "search_jobs")
        except Exception as e:
            raise_tool_error(e, "search_jobs")  # NoReturn

    @mcp.tool(
        timeout=tool_timeout,
        title="Get Saved Jobs",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"job", "scraping"},
    )
    async def get_saved_jobs(
        ctx: Context,
        max_pages: Annotated[int, Field(ge=1, le=10)] = 3,
        stage: JobsTrackerStage = "saved",
        output_path: str | None = None,
        output_mode: Literal["display", "file", "both"] = "display",
    ) -> dict[str, Any]:
        """
        List the authenticated user's jobs at one stage of LinkedIn's job tracker.

        Returns job_ids that can be passed to get_job_details for full info.

        Args:
            ctx: FastMCP context for progress reporting
            max_pages: Maximum number of tracker pages to load (1-10, default 3)
            stage: Tracker tab: saved (default), in_progress, applied or archived.
            output_path: File to write the result to when output_mode is "file"
                or "both". Relative paths resolve under
                ~/.linkedin-mcp/exports; absolute paths must stay inside that
                directory ("~" is expanded first). Parent folders are created.
                An existing file is never overwritten. A .json name receives
                the full result; any other name receives url, sections and
                job ids as text.
            output_mode: "display" (default) returns the result and writes
                nothing; "file" writes it and returns only saved_path, url,
                job_ids, total, promoted_job_ids, section_errors, empty_scrape, warnings and
                section_names; "both" returns the full result plus saved_path.
                The path is checked before the browser starts.

        Returns:
            Dict with url, sections (name -> raw text), job_ids (list of
            numeric job ID strings usable with get_job_details), and optional references.
        """
        try:
            check_output_target(output_path, output_mode)
            extractor = await get_ready_extractor(ctx, tool_name="get_saved_jobs")
            logger.info("Fetching %s jobs (max_pages=%d)", stage, max_pages)

            await ctx.report_progress(
                progress=0, total=100, message="Loading saved jobs"
            )

            result = await extractor.get_saved_jobs(max_pages=max_pages, stage=stage)

            await ctx.report_progress(progress=100, total=100, message="Complete")

            return apply_output_mode(
                result, output_path, output_mode, tool_name="get_saved_jobs"
            )

        except AuthenticationError as e:
            try:
                await handle_auth_error(e, ctx)
            except Exception as relogin_exc:
                raise_tool_error(relogin_exc, "get_saved_jobs")
        except Exception as e:
            raise_tool_error(e, "get_saved_jobs")  # NoReturn

    @mcp.tool(
        timeout=tool_timeout,
        title="Get Job Apply URL",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"job", "scraping"},
    )
    async def get_job_apply_url(job_id: str, ctx: Context) -> dict[str, Any]:
        """
        Get how a job posting takes applications, and the employer's application link.

        Reads the posting without clicking anything.

        Args:
            job_id: LinkedIn job ID (e.g., "4252026496", "3856789012")
            ctx: FastMCP context for progress reporting

        Returns:
            Dict with url and apply: {type, url?}. type is easy_apply,
            external, applied, closed or unknown. url is the employer's
            application link as LinkedIn gives it, for external postings.
        """
        try:
            job_id = normalize_job_id(job_id)
            extractor = await get_ready_extractor(ctx, tool_name="get_job_apply_url")
            logger.info("Reading apply link: %s", job_id)
            await ctx.report_progress(
                progress=0, total=100, message="Opening job posting"
            )
            result = await extractor.get_job_apply_url(job_id)
            await ctx.report_progress(progress=100, total=100, message="Complete")
            return result
        except AuthenticationError as e:
            try:
                await handle_auth_error(e, ctx)
            except Exception as relogin_exc:
                raise_tool_error(relogin_exc, "get_job_apply_url")
        except Exception as e:
            raise_tool_error(e, "get_job_apply_url")  # NoReturn

    @mcp.tool(
        timeout=tool_timeout,
        title="Get Easy Apply Form",
        annotations={
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        tags={"job", "scraping"},
    )
    async def get_easy_apply_form(job_id: str, ctx: Context) -> dict[str, Any]:
        """
        Read the questions of a job posting's Easy Apply form, without answering them.

        Avoid jobs with a saved draft you want to keep. Closing the form
        discards the draft, including any draft LinkedIn resumes. The tool
        clicks Next only while LinkedIn accepts the prefilled values. It
        never enters answers or clicks Review or Submit.

        Args:
            job_id: LinkedIn job ID (e.g., "4252026496", "3856789012")
            ctx: FastMCP context for progress reporting

        Returns:
            Dict with url and apply: {type}. Easy Apply postings add
            form: {steps, complete}.
        """
        try:
            job_id = normalize_job_id(job_id)
            extractor = await get_ready_extractor(ctx, tool_name="get_easy_apply_form")
            logger.info("Reading Easy Apply form: %s", job_id)
            await ctx.report_progress(
                progress=0, total=100, message="Opening job posting"
            )
            result = await extractor.get_easy_apply_form(job_id)
            await ctx.report_progress(progress=100, total=100, message="Complete")
            return result
        except AuthenticationError as e:
            try:
                await handle_auth_error(e, ctx)
            except Exception as relogin_exc:
                raise_tool_error(relogin_exc, "get_easy_apply_form")
        except Exception as e:
            raise_tool_error(e, "get_easy_apply_form")  # NoReturn

    @mcp.tool(
        timeout=tool_timeout,
        title="Submit Easy Apply",
        annotations={
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        tags={"job", "scraping"},
    )
    async def submit_easy_apply(
        job_id: str,
        ctx: Context,
        answers: dict[str, str | bool | list[str]] | None = None,
        follow_company: bool = False,
        confirm_submit: bool = False,
    ) -> dict[str, Any]:
        """
        Answer a job posting's Easy Apply form, and send it when asked to.

        Use the exact field labels returned by get_easy_apply_form. Only
        confirm_submit=True sends the application. Even without submitting,
        LinkedIn may save answers and uploaded files to your account. Closing
        the form discards the draft, including any draft LinkedIn resumes.
        Over HTTP or an attached Chrome, select a résumé already on LinkedIn.
        File uploads require local stdio with a managed browser.

        Args:
            job_id: LinkedIn job ID (e.g., "4252026496", "3856789012")
            ctx: FastMCP context for progress reporting
            answers: Field label to answer
            follow_company: Leave the follow-the-company checkbox checked
            confirm_submit: Send the application. Submitting cannot be undone

        Returns:
            Dict with url, apply: {type} and submitted.
        """
        try:
            job_id = normalize_job_id(job_id)
            extractor = await get_ready_extractor(ctx, tool_name="submit_easy_apply")
            logger.info(
                "Answering Easy Apply form: %s (submit=%s)", job_id, confirm_submit
            )
            await ctx.report_progress(
                progress=0, total=100, message="Opening job posting"
            )
            result = await extractor.submit_easy_apply(
                job_id, answers, follow_company, confirm_submit
            )
            await ctx.report_progress(progress=100, total=100, message="Complete")
            return result
        except AuthenticationError as e:
            try:
                await handle_auth_error(e, ctx)
            except Exception as relogin_exc:
                raise_tool_error(relogin_exc, "submit_easy_apply")
        except Exception as e:
            raise_tool_error(e, "submit_easy_apply")  # NoReturn

    @mcp.tool(
        timeout=tool_timeout,
        title="Save Job",
        annotations={
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
        tags={"job", "scraping"},
    )
    async def save_job(job_id: str, ctx: Context) -> dict[str, Any]:
        """
        Save a job posting to the authenticated user's saved jobs.

        Args:
            job_id: LinkedIn job ID (e.g., "4252026496", "3856789012")
            ctx: FastMCP context for progress reporting

        Returns:
            Dict with url, job_id, saved (true) and already_saved.
        """
        try:
            job_id = normalize_job_id(job_id)
            extractor = await get_ready_extractor(ctx, tool_name="save_job")
            logger.info("Saving job %s", job_id)
            await ctx.report_progress(
                progress=0, total=100, message="Opening job posting"
            )
            result = await extractor.save_job(job_id)
            await ctx.report_progress(progress=100, total=100, message="Complete")
            return result
        except AuthenticationError as e:
            try:
                await handle_auth_error(e, ctx)
            except Exception as relogin_exc:
                raise_tool_error(relogin_exc, "save_job")
        except Exception as e:
            raise_tool_error(e, "save_job")  # NoReturn

    @mcp.tool(
        timeout=tool_timeout,
        title="Unsave Job",
        annotations={
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": True,
            "openWorldHint": True,
        },
        tags={"job", "scraping"},
    )
    async def unsave_job(job_id: str, ctx: Context) -> dict[str, Any]:
        """
        Remove a job from the authenticated user's saved jobs.

        Args:
            job_id: LinkedIn job ID (e.g., "4252026496", "3856789012")
            ctx: FastMCP context for progress reporting

        Returns:
            Dict with url, job_id, saved (false) and already_unsaved.
        """
        try:
            job_id = normalize_job_id(job_id)
            extractor = await get_ready_extractor(ctx, tool_name="unsave_job")
            logger.info("Unsaving job: %s", job_id)
            await ctx.report_progress(
                progress=0, total=100, message="Opening saved jobs"
            )
            result = await extractor.unsave_job(job_id)
            await ctx.report_progress(progress=100, total=100, message="Complete")
            return result
        except AuthenticationError as e:
            try:
                await handle_auth_error(e, ctx)
            except Exception as relogin_exc:
                raise_tool_error(relogin_exc, "unsave_job")
        except Exception as e:
            raise_tool_error(e, "unsave_job")  # NoReturn

    @mcp.tool(
        timeout=tool_timeout,
        title="Archive Job",
        annotations={
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
        tags={"job", "scraping"},
    )
    async def archive_job(
        job_id: str,
        ctx: Context,
        stage: Literal["saved", "in_progress", "applied"] = "applied",
    ) -> dict[str, Any]:
        """
        Move a job to the archived tab of LinkedIn's job tracker.

        Args:
            job_id: LinkedIn job ID (e.g., "4252026496", "3856789012")
            ctx: FastMCP context for progress reporting
            stage: Tracker tab the job is in now: applied (default), saved or
                in_progress.

        Returns:
            Dict with url, job_id, stage, archived (true) and already_archived.
        """
        try:
            job_id = normalize_job_id(job_id)
            extractor = await get_ready_extractor(ctx, tool_name="archive_job")
            logger.info("Archiving %s job: %s", stage, job_id)
            await ctx.report_progress(
                progress=0, total=100, message="Opening job tracker"
            )
            result = await extractor.archive_job(job_id, stage=stage)
            await ctx.report_progress(progress=100, total=100, message="Complete")
            return result
        except AuthenticationError as e:
            try:
                await handle_auth_error(e, ctx)
            except Exception as relogin_exc:
                raise_tool_error(relogin_exc, "archive_job")
        except Exception as e:
            raise_tool_error(e, "archive_job")  # NoReturn

    @mcp.tool(
        timeout=tool_timeout,
        title="Dismiss Job",
        annotations={
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": True,
            "openWorldHint": True,
        },
        tags={"job", "scraping"},
    )
    async def dismiss_job(job_id: str, ctx: Context) -> dict[str, Any]:
        """
        Dismiss a job from LinkedIn job search so later searches never show it.

        Irreversible: LinkedIn offers no undo after a reload.

        Args:
            job_id: LinkedIn job ID (e.g., "4252026496", "3856789012")
            ctx: FastMCP context for progress reporting

        Returns:
            Dict with url, job_id, keywords, dismissed (true) and
            already_dismissed.
        """
        try:
            job_id = normalize_job_id(job_id)
            extractor = await get_ready_extractor(ctx, tool_name="dismiss_job")
            logger.info("Dismissing job %s", job_id)
            await ctx.report_progress(
                progress=0, total=100, message="Opening job posting"
            )
            result = await extractor.dismiss_job(job_id)
            await ctx.report_progress(progress=100, total=100, message="Complete")
            return result
        except AuthenticationError as e:
            try:
                await handle_auth_error(e, ctx)
            except Exception as relogin_exc:
                raise_tool_error(relogin_exc, "dismiss_job")
        except Exception as e:
            raise_tool_error(e, "dismiss_job")  # NoReturn

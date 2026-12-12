"""arq worker. Start it with: arq app.worker.WorkerSettings"""

import asyncio
import logging
import random
import time
from datetime import UTC, datetime, timedelta

import httpx
from arq import Retry, cron, func

from app.agent.verify import AgentResult, verify_findings
from app.config import get_settings
from app.db.models import FailureKind, RunStatus
from app.db.queries import (
    claim_run,
    finish_run,
    get_or_create_run,
    mark_posted,
    record_findings,
    release_run,
)
from app.db.session import make_engine, make_sessionmaker
from app.github.client import GitHubClient
from app.github.diff import Hunk, parse_patch
from app.github.http import NonRetryableError, RetryableError
from app.github.webhooks import PullRequestPayload
from app.llm.groq import GroqClient
from app.log import bind_log_context, set_log_context, setup_logging
from app.pipeline.aggregate import aggregate
from app.pipeline.chunking import Chunk, build_chunks, is_test_path, skip_reason
from app.pipeline.lanes import SUGGESTION_CATEGORIES, lane_models
from app.pipeline.orchestrator import nothing_reviewed_for_daily_budget, run_lanes
from app.pipeline.review import inline_comment, summary
from app.queue import JOB_TIMEOUT_SECONDS, REVIEW_PR_JOB, arq_redis_settings
from app.reconciler import (
    MAX_AUTO_RETRIES,
    RECONCILE_EVERY_MINUTES,
    RECONCILE_TIMEOUT_SECONDS,
    reconcile,
)
from app.static.collect import attach_hints, collect_tool_findings

logger = logging.getLogger(__name__)
settings = get_settings()

JOB_MAX_TRIES = 5
# Seconds after the job starts by which the lanes must finish (chunks not reached are listed
# as skipped), and by which the verification agent must finish (findings not reached are
# "not verified"). The rest of the timeout covers fetching and posting. The lane deadline is
# the same with the agent off, so "pipeline only" and "pipeline + agent" review the same.
LANES_DEADLINE_SECONDS = 300
AGENT_DEADLINE_SECONDS = 720
# Two reviews at once already use up Groq's tokens-per-minute limit; more would just queue
# inside the worker and use memory.
MAX_JOBS = 2
# A deferred job runs this long after midnight UTC, when the daily budget has reset.
DAILY_RESET_MARGIN_SECONDS = 300
BACKOFF_BASE_SECONDS = 5
BACKOFF_MAX_SECONDS = 300
# A cancellation this close to the job timeout is the timeout, not a shutdown.
TIMEOUT_MARGIN_SECONDS = 10


class LaneCallsFailed(Exception):
    """A lane call failed after its own retries, so the review would be partial."""


def run_marker(run_id: int) -> str:
    """Hidden HTML comment in everything we post for a run. If a worker dies after GitHub
    accepted the post but before we saved that in the DB, the retry finds this marker on
    the PR and doesn't post again."""
    return f"<!-- pr-review-agent run:{run_id} -->"


def retry_delay(job_try: int, retry_after: float | None) -> float:
    """Exponential backoff with jitter, unless GitHub told us how long to wait."""
    if retry_after is not None:
        return retry_after + 1
    backoff = min(BACKOFF_BASE_SECONDS * 2 ** (job_try - 1), BACKOFF_MAX_SECONDS)
    # Jitter spreads out retries so jobs that failed together don't all retry together.
    return random.uniform(backoff / 2, backoff)


async def review_pr(ctx: dict, event: dict, delivery_id: str) -> str:
    """Review one commit of a PR and post the result as one GitHub review."""
    payload = PullRequestPayload.model_validate(event)
    pr = payload.pull_request
    set_log_context(
        delivery_id=delivery_id, repo=payload.repository.full_name, pr=pr.number, sha=pr.head.sha
    )
    sessionmaker = ctx["sessionmaker"]
    job_try = ctx.get("job_try", 1)
    # arq's job timeout counts from here, so the shutdown-or-timeout check below must too: a
    # slow database before the try would make a real timeout look like a shutdown.
    started = time.monotonic()

    async with sessionmaker() as session:
        run = await get_or_create_run(session, payload)
        bind_log_context(run_id=run.id)
        # Only a `completed` run, or one a live worker is on, stops this attempt.
        if not await claim_run(session, run.id, stale_after_seconds=JOB_TIMEOUT_SECONDS):
            logger.info(
                "run is completed or in progress elsewhere, nothing to do",
                extra={"fields": {"run_status": run.status}},
            )
            return run.status
        # The claim counts a takeover from a dead worker as a retry, so read the count again.
        await session.refresh(run, ["auto_retries"])
    logger.info("job started", extra={"fields": {"job_try": job_try}})

    try:
        # No automatic retries left: post what the lanes found, even if a call failed.
        last_retry = run.auto_retries >= MAX_AUTO_RETRIES
        status, review_id = await _review(ctx, payload, run.id, started, last_retry)
    except RetryableError as exc:
        if job_try >= JOB_MAX_TRIES:
            error = f"gave up after {job_try} tries: {exc}"
            logger.error(error)
            # The reconciler retries it later (fix for Phase 6 G2: an outage outlasts 5 tries).
            await _finish(
                ctx, run.id, RunStatus.FAILED, error=error, failure_kind=FailureKind.TRANSIENT
            )
            return RunStatus.FAILED
        delay = retry_delay(job_try, exc.retry_after)
        logger.warning(
            "transient error, will retry: %s",
            exc,
            extra={"fields": {"job_try": job_try, "retry_in_s": round(delay, 1)}},
        )
        async with sessionmaker() as session:
            await release_run(session, run.id)
        raise Retry(defer=delay) from exc
    except LaneCallsFailed as exc:
        logger.error("%s; not posting a partial review", exc)
        await _finish(
            ctx, run.id, RunStatus.FAILED, error=str(exc), failure_kind=FailureKind.TRANSIENT
        )
        return RunStatus.FAILED
    except NonRetryableError as exc:
        logger.error("permanent error, not retrying: %s", exc)
        await _finish(
            ctx, run.id, RunStatus.FAILED, error=str(exc), failure_kind=FailureKind.PERMANENT
        )
        return RunStatus.FAILED
    except asyncio.CancelledError:
        # On shutdown (SIGTERM, e.g. a deploy) arq cancels running jobs and queues them to run
        # again at once. Hand the run back, or that re-run finds it `running` and leaves it to
        # go stale (measured: 17 minutes). A job timeout cancels too, but arq doesn't run the
        # job again then, so that run is left to go stale for the reconciler, as before.
        if time.monotonic() - started < JOB_TIMEOUT_SECONDS - TIMEOUT_MARGIN_SECONDS:
            await _release_after_cancel(sessionmaker, run.id)
        raise
    except Exception as exc:
        # A bug, not a GitHub problem: record it, then let arq log the traceback.
        await _finish(
            ctx,
            run.id,
            RunStatus.FAILED,
            error=f"unexpected error: {exc!r}",
            failure_kind=FailureKind.PERMANENT,
        )
        raise

    await _finish(ctx, run.id, status, github_review_id=review_id)
    logger.info("job finished", extra={"fields": {"status": status}})
    return status


async def _review(
    ctx: dict, payload: PullRequestPayload, run_id: int, started: float, last_retry: bool
) -> tuple[RunStatus, int | None]:
    github: GitHubClient = ctx["github"]
    installation_id = payload.installation.id
    repo = payload.repository.full_name
    number = payload.pull_request.number
    sha = payload.pull_request.head.sha

    # The webhook may be stale by the time the job runs; GitHub has the current state.
    if await _moved_on(github, installation_id, repo, number, sha):
        return RunStatus.SKIPPED, None

    # Before any LLM spend: did an earlier attempt already post (and then die)?
    marker = run_marker(run_id)
    posted = await _find_our_review(github, installation_id, repo, number, marker)
    if posted:
        logger.info("review already posted by an earlier try")
        return RunStatus.COMPLETED, posted["id"]

    chunks, hunks_by_file, skipped_files = await load_chunks(
        github, installation_id, repo, number, sha
    )
    models = lane_models(settings.groq_model, settings.groq_small_model)
    lanes = await run_lanes(
        ctx["groq"],
        ctx["sessionmaker"],
        models,
        payload.repository.id,
        run_id,
        chunks,
        started + LANES_DEADLINE_SECONDS,
    )
    if nothing_reviewed_for_daily_budget(lanes):
        # Nothing worth posting: wait for the budget to reset instead of posting an empty review.
        raise RetryableError(
            "daily token budget used up; reviewing after it resets at midnight UTC",
            retry_after=seconds_until_utc_midnight() + DAILY_RESET_MARGIN_SECONDS,
        )
    if lanes.failed_calls and not last_retry:
        # Fail it as transient instead of posting a partial review: the reconciler retries it,
        # and the lane cache means only the failed calls are paid for again. On the last
        # automatic retry the partial review is posted, and its summary says it's incomplete.
        # Budget and deadline skips aren't failures: those always post, listed as not reviewed.
        raise LaneCallsFailed(f"{lanes.failed_calls} lane call(s) failed after their retries")
    candidates = aggregate(lanes.candidates, hunks_by_file)
    # Saved before the agent runs: its steps and verdicts are stored per finding as they happen.
    async with ctx["sessionmaker"]() as session:
        finding_ids = await record_findings(session, run_id, candidates, settings.agent_enabled)
    kept = [(fid, c) for fid, c in zip(finding_ids, candidates, strict=True) if not c.drop_reason]

    # to_post holds (finding ID, candidate, evidence) per comment. With the agent, only
    # confirmed findings; without it (pipeline only), every finding that passed aggregation.
    agent: AgentResult | None = None
    if settings.agent_enabled and kept:
        # The lanes take minutes, and the agent can take many more: if a new commit arrived
        # meanwhile, don't spend the agent's tokens on this one. The findings are already saved.
        if await _moved_on(github, installation_id, repo, number, sha):
            return RunStatus.SKIPPED, None
        agent = await verify_findings(
            ctx["groq"],
            github,
            ctx["sessionmaker"],
            settings.groq_model,
            installation_id,
            repo,
            sha,
            run_id,
            kept,
            chunks,
            started + AGENT_DEADLINE_SECONDS,
        )
        to_post = [
            (check.finding_id, check.candidate, check.evidence)
            for check in agent.checks
            if check.verdict == "confirmed"
        ]
    else:
        to_post = [(fid, c, []) for fid, c in kept]
    # Style findings go in the summary's collapsed "Suggestions" section, not inline, and
    # aren't marked posted: inline comments are for behaviour findings only.
    suggestions = [c for _, c, _ in to_post if c.category in SUGGESTION_CATEGORIES]
    to_post = [item for item in to_post if item[1].category not in SUGGESTION_CATEGORIES]
    # Findings in test files also go in a collapsed section: tests break things on purpose,
    # and all 4 of v3's real-world inline comments on test files were wrong
    # (docs/plans/agent-v4.md).
    in_tests = [c for _, c, _ in to_post if is_test_path(c.file)]
    to_post = [item for item in to_post if not is_test_path(item[1].file)]

    # A new commit may have arrived while the lanes and the agent ran; don't post a stale
    # review. The findings and verdicts are already saved.
    if await _moved_on(github, installation_id, repo, number, sha):
        return RunStatus.SKIPPED, None

    posted = [c for _, c, _ in to_post]
    body = summary(
        marker,
        sha,
        models,
        posted,
        list(hunks_by_file),
        skipped_files,
        lanes,
        agent,
        suggestions,
        in_tests,
    )
    comments = [inline_comment(c, evidence) for _, c, evidence in to_post]
    review = await github.create_review(installation_id, repo, number, sha, body, comments)
    async with ctx["sessionmaker"]() as session:
        await mark_posted(session, [fid for fid, _, _ in to_post])
    logger.info("review posted", extra={"fields": {"comments": len(comments)}})
    return RunStatus.COMPLETED, review["id"]


async def _moved_on(
    github: GitHubClient, installation_id: int, repo: str, number: int, sha: str
) -> bool:
    pull = await github.get_pull(installation_id, repo, number)
    moved_on = pull["state"] != "open" or pull["draft"] or pull["head"]["sha"] != sha
    if moved_on:
        logger.info(
            "PR moved on, skipping",
            extra={
                "fields": {
                    "state": pull["state"],
                    "draft": pull["draft"],
                    "current_sha": pull["head"]["sha"],
                }
            },
        )
    return moved_on


async def _find_our_review(
    github: GitHubClient, installation_id: int, repo: str, number: int, marker: str
) -> dict | None:
    """Only reviews authored by our App's bot account count. Anyone can paste a marker into
    their own review; only our App can post as "<slug>[bot]"."""
    bot = await github.bot_login()
    for review in await github.list_reviews(installation_id, repo, number):
        author = (review.get("user") or {}).get("login")
        if author == bot and marker in (review.get("body") or ""):
            return review
    return None


async def load_chunks(
    github: GitHubClient, installation_id: int, repo: str, number: int, sha: str
) -> tuple[list[Chunk], dict[str, list[Hunk]], dict[str, str]]:
    """Returns the chunks to review, the hunks of each reviewed file (for the hallucination
    guard), and the files not reviewed with the reason. The eval runner uses it too, to
    estimate a case's tokens and record the static-tool hints."""
    chunks: list[Chunk] = []
    hunks_by_file: dict[str, list[Hunk]] = {}
    skipped_files: dict[str, str] = {}
    contents: dict[str, str] = {}
    for file in await github.list_pull_files(installation_id, repo, number):
        path = file["filename"]
        reason = skip_reason(file)
        if reason:
            skipped_files[path] = reason
            continue
        hunks = parse_patch(file["patch"])
        if not hunks:  # only deletions: nothing on the new side to comment on
            continue
        content = await github.get_file_content(installation_id, repo, path, sha)
        hunks_by_file[path] = hunks
        contents[path] = content
        chunks.extend(build_chunks(path, hunks, content))

    # Static tools: findings on added lines become hints for the matching lane.
    added_lines = {
        path: set().union(*(h.added for h in hunks)) for path, hunks in hunks_by_file.items()
    }
    tool_findings = await collect_tool_findings(contents, added_lines, settings.semgrep_enabled)
    attach_hints(chunks, tool_findings)
    return chunks, hunks_by_file, skipped_files


def seconds_until_utc_midnight(now: datetime | None = None) -> float:
    now = now or datetime.now(UTC)
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return (midnight - now).total_seconds()


async def _release_after_cancel(sessionmaker, run_id: int) -> None:
    try:
        async with sessionmaker() as session:
            await release_run(session, run_id)
        logger.warning("job cancelled (worker shutting down); run released for the re-run")
    except Exception:
        # Not fatal: the run goes stale and the reconciler picks it up, as before this fix.
        logger.exception("job cancelled, and the run couldn't be released")


async def _finish(ctx: dict, run_id: int, status: RunStatus, **fields) -> None:
    async with ctx["sessionmaker"]() as session:
        await finish_run(session, run_id, status, **fields)


async def startup(ctx: dict) -> None:
    setup_logging(settings.log_level)
    engine = make_engine(str(settings.database_url))
    ctx["engine"] = engine
    ctx["sessionmaker"] = make_sessionmaker(engine)
    ctx["github"] = GitHubClient.from_settings(settings)
    ctx["groq"] = GroqClient(httpx.AsyncClient(), settings.groq_api_key.get_secret_value())


async def shutdown(ctx: dict) -> None:
    await ctx["github"].aclose()
    await ctx["groq"].aclose()
    await ctx["engine"].dispose()


class WorkerSettings:
    functions = [func(review_pr, name=REVIEW_PR_JOB)]
    cron_jobs = [
        # At startup too: on Render, the request that wakes the service may be the very
        # webhook that was lost. max_tries=1 (arq's default): the next cycle is the retry.
        cron(
            reconcile,
            minute=set(range(0, 60, RECONCILE_EVERY_MINUTES)),
            run_at_startup=True,
            timeout=RECONCILE_TIMEOUT_SECONDS,
        )
    ]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = arq_redis_settings(settings)
    max_tries = JOB_MAX_TRIES
    job_timeout = JOB_TIMEOUT_SECONDS
    max_jobs = MAX_JOBS
    # Don't keep finished jobs' results. arq refuses to enqueue a job ID whose result still
    # exists, which would block re-reviewing a commit (e.g. after close + reopen) for as long
    # as the result is kept. Postgres's unique (pr_id, head_sha) is the durable dedupe instead.
    keep_result = 0

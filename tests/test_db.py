import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from app.agent.loop import AgentStep as AgentStepRecord
from app.db.models import (
    AgentStep,
    BudgetPurpose,
    FailureKind,
    Finding,
    PullRequest,
    Repo,
    ReviewRun,
    RunStatus,
)
from app.db.queries import (
    add_agent_step,
    add_daily_tokens,
    add_run_usage,
    claim_run,
    daily_tokens_used,
    fail_stuck_run,
    finish_run,
    get_cached,
    get_or_create_run,
    mark_posted,
    put_cached,
    record_findings,
    release_run,
    set_verdict,
)
from app.github.webhooks import PullRequestPayload
from app.pipeline.lanes import Candidate
from app.pipeline.usage import Usage
from tests.factories import SHA_1, SHA_2, pr_payload

STALE_AFTER = 300
PIPELINE, AGENT = BudgetPurpose.PIPELINE, BudgetPurpose.AGENT


def payload(**kwargs) -> PullRequestPayload:
    return PullRequestPayload.model_validate(pr_payload(**kwargs))


async def set_run(session, run_id: int, **values) -> None:
    await session.execute(update(ReviewRun).where(ReviewRun.id == run_id).values(**values))
    await session.commit()


async def count(session, model) -> int:
    return await session.scalar(select(func.count()).select_from(model))


async def test_same_commit_returns_the_same_run(sessionmaker):
    async with sessionmaker() as session:
        first = await get_or_create_run(session, payload())
        second = await get_or_create_run(session, payload(action="reopened"))

        assert first.id == second.id
        assert await count(session, ReviewRun) == 1


async def test_new_commit_creates_a_new_run_for_the_same_pr(sessionmaker):
    async with sessionmaker() as session:
        first = await get_or_create_run(session, payload(sha=SHA_1))
        second = await get_or_create_run(session, payload(sha=SHA_2))

        assert first.id != second.id
        assert first.pr_id == second.pr_id
        assert await count(session, PullRequest) == 1


async def test_pr_title_is_updated_on_later_events(sessionmaker):
    async with sessionmaker() as session:
        await get_or_create_run(session, payload(title="Old title"))
        await get_or_create_run(session, payload(sha=SHA_2, title="New title"))

        pr = await session.scalar(select(PullRequest))
        assert pr.title == "New title"


async def test_renamed_repo_updates_the_existing_row(sessionmaker):
    renamed = pr_payload()
    renamed["repository"]["full_name"] = "octo/renamed"

    async with sessionmaker() as session:
        await get_or_create_run(session, payload())
        await get_or_create_run(session, PullRequestPayload.model_validate(renamed))

        assert await count(session, Repo) == 1
        assert (await session.scalar(select(Repo))).full_name == "octo/renamed"


async def test_new_run_starts_queued(sessionmaker):
    async with sessionmaker() as session:
        run = await get_or_create_run(session, payload())

        assert run.status == RunStatus.QUEUED


@pytest.mark.parametrize("status", [RunStatus.QUEUED, RunStatus.FAILED, RunStatus.SKIPPED])
async def test_unfinished_runs_can_be_claimed(sessionmaker, status):
    async with sessionmaker() as session:
        run = await get_or_create_run(session, payload())
        await set_run(session, run.id, status=status, error="earlier error")

        assert await claim_run(session, run.id, stale_after_seconds=STALE_AFTER) is True

        await session.refresh(run)
        assert run.status == RunStatus.RUNNING
        assert run.error is None


async def test_completed_run_cannot_be_claimed(sessionmaker):
    async with sessionmaker() as session:
        run = await get_or_create_run(session, payload())
        await finish_run(session, run.id, RunStatus.COMPLETED)

        assert await claim_run(session, run.id, stale_after_seconds=STALE_AFTER) is False


async def test_running_run_cannot_be_claimed_while_fresh(sessionmaker):
    async with sessionmaker() as session:
        run = await get_or_create_run(session, payload())
        assert await claim_run(session, run.id, stale_after_seconds=STALE_AFTER) is True

        # A second worker arrives while the first is still within the job timeout.
        assert await claim_run(session, run.id, stale_after_seconds=STALE_AFTER) is False


async def test_stale_running_run_is_taken_over(sessionmaker):
    async with sessionmaker() as session:
        run = await get_or_create_run(session, payload())
        abandoned_at = datetime.now(UTC) - timedelta(seconds=STALE_AFTER + 1)
        await set_run(session, run.id, status=RunStatus.RUNNING, started_at=abandoned_at)

        assert await claim_run(session, run.id, stale_after_seconds=STALE_AFTER) is True

        await session.refresh(run)
        assert run.started_at > abandoned_at  # the new attempt's start time


async def test_taking_over_a_stale_run_counts_as_an_automatic_retry(sessionmaker):
    async with sessionmaker() as session:
        run = await get_or_create_run(session, payload())
        abandoned_at = datetime.now(UTC) - timedelta(seconds=STALE_AFTER + 1)
        await set_run(session, run.id, status=RunStatus.RUNNING, started_at=abandoned_at)

        await claim_run(session, run.id, stale_after_seconds=STALE_AFTER)
        await session.refresh(run)
        assert run.auto_retries == 1

        # A queued run (released for a retry) is claimed without counting one.
        await release_run(session, run.id)
        await claim_run(session, run.id, stale_after_seconds=STALE_AFTER)
        await session.refresh(run)
        assert run.auto_retries == 1


async def test_a_stuck_run_is_failed_only_while_it_is_still_stale(sessionmaker):
    async with sessionmaker() as session:
        run = await get_or_create_run(session, payload())
        abandoned_at = datetime.now(UTC) - timedelta(seconds=STALE_AFTER + 1)
        await set_run(session, run.id, status=RunStatus.RUNNING, started_at=abandoned_at)
        await claim_run(session, run.id, stale_after_seconds=STALE_AFTER)  # a worker took it

        assert await fail_stuck_run(session, run.id, STALE_AFTER, "stuck") is False

        await set_run(session, run.id, started_at=abandoned_at)  # that worker died too
        assert await fail_stuck_run(session, run.id, STALE_AFTER, "stuck") is True
        await session.refresh(run)
        assert (run.status, run.failure_kind, run.error) == (
            RunStatus.FAILED,
            FailureKind.PERMANENT,
            "stuck",
        )


async def test_two_workers_racing_only_one_claims(sessionmaker):
    async with sessionmaker() as session:
        run = await get_or_create_run(session, payload())

    async def claim() -> bool:
        async with sessionmaker() as session:  # separate connection per "worker"
            return await claim_run(session, run.id, stale_after_seconds=STALE_AFTER)

    results = await asyncio.gather(claim(), claim())

    assert sorted(results) == [False, True]


async def test_released_run_can_be_claimed_by_the_retry(sessionmaker):
    async with sessionmaker() as session:
        run = await get_or_create_run(session, payload())
        await claim_run(session, run.id, stale_after_seconds=STALE_AFTER)
        await release_run(session, run.id)

        assert await claim_run(session, run.id, stale_after_seconds=STALE_AFTER) is True


async def test_database_rejects_unknown_status(sessionmaker):
    async with sessionmaker() as session:
        run = await get_or_create_run(session, payload())

        with pytest.raises(IntegrityError):
            await finish_run(session, run.id, "exploded")


def candidate(
    title: str, drop_reason: str | None = None, duplicate_of: Candidate | None = None
) -> Candidate:
    return Candidate(
        lane="correctness",
        prompt_version="v1",
        file="a.py",
        line_start=3,
        line_end=3,
        category="bug",
        severity="high",
        title=title,
        explanation="e",
        suggested_fix=None,
        drop_reason=drop_reason,
        duplicate_of=duplicate_of,
    )


async def test_record_findings_replaces_earlier_attempts(sessionmaker):
    async with sessionmaker() as session:
        run = await get_or_create_run(session, payload())
        first = candidate("first try")
        first_dup = candidate("first dup", drop_reason="duplicate", duplicate_of=first)
        await record_findings(session, run.id, [first, first_dup], False)

        # A retry records again: the first attempt's findings must not linger, even though
        # they point at each other. The duplicate points at its winner's new row.
        kept = candidate("kept")
        dup = candidate("dup", drop_reason="duplicate", duplicate_of=kept)
        ids = await record_findings(session, run.id, [kept, dup], True)

        rows = list(await session.scalars(select(Finding).order_by(Finding.id)))
        assert [(r.id, r.title, r.posted, r.drop_reason, r.duplicate_of) for r in rows] == [
            (ids[0], "kept", False, None, None),
            (ids[1], "dup", False, "duplicate", ids[0]),
        ]
        await session.refresh(run)
        assert run.agent_enabled is True


async def test_verdicts_and_posting_are_saved_per_finding(sessionmaker):
    async with sessionmaker() as session:
        run = await get_or_create_run(session, payload())
        confirmed, dropped, unchecked = await record_findings(
            session, run.id, [candidate("a"), candidate("b"), candidate("c")], True
        )
        evidence = [{"path": "app/x.py", "line": 3, "why": "w"}]
        await set_verdict(session, confirmed, "confirmed", "real", evidence)
        await set_verdict(session, dropped, "dropped", "guarded", [])
        await set_verdict(session, unchecked, None, "agent daily token budget", [])
        await mark_posted(session, [confirmed])

        rows = list(await session.scalars(select(Finding).order_by(Finding.id)))
        assert [(r.verdict, r.verdict_reason, r.evidence, r.posted) for r in rows] == [
            ("confirmed", "real", evidence, True),
            ("dropped", "guarded", [], False),
            (None, "agent daily token budget", [], False),
        ]


async def test_run_usage_adds_up_call_by_call(sessionmaker):
    async with sessionmaker() as session:
        run = await get_or_create_run(session, payload())
        await add_run_usage(session, run.id, Usage(100, 10, llm_calls=1, cost_usd=Decimal("0.01")))
        await add_run_usage(session, run.id, Usage(cached_calls=1, tokens_saved=110))
        await add_run_usage(session, run.id, Usage(50, 5, llm_calls=1, cost_usd=Decimal("0.002")))

        await session.refresh(run)
        assert (run.tokens_in, run.tokens_out) == (150, 15)
        assert (run.llm_calls, run.cached_calls, run.tokens_saved) == (2, 1, 110)
        assert run.cost_usd == Decimal("0.012")


async def test_cache_put_and_get_and_first_write_wins(sessionmaker):
    async with sessionmaker() as session:
        await put_cached(session, "k" * 64, [{"line_start": 1}], 100, 10, run_id=1)
        await put_cached(session, "k" * 64, [{"line_start": 99}], 5, 5, run_id=2)  # racing

        cached = await get_cached(session, "k" * 64)
        assert (cached.findings, cached.tokens_in, cached.tokens_out) == (
            [{"line_start": 1}],
            100,
            10,
        )
        assert await get_cached(session, "x" * 64) is None


async def test_daily_tokens_add_up_per_model_and_day(sessionmaker):
    today, yesterday = date(2026, 11, 1), date(2026, 10, 31)
    async with sessionmaker() as session:
        await add_daily_tokens(session, "big", today, PIPELINE, 100)
        await add_daily_tokens(session, "big", today, PIPELINE, 50)
        await add_daily_tokens(session, "small", today, PIPELINE, 7)
        await add_daily_tokens(session, "big", yesterday, PIPELINE, 1000)
        await add_daily_tokens(session, "big", today, AGENT, 30)

        assert await daily_tokens_used(session, "big", today, PIPELINE) == 150
        assert await daily_tokens_used(session, "small", today, PIPELINE) == 7
        assert await daily_tokens_used(session, "unused", today, PIPELINE) == 0
        # The agent's spending is counted separately, against its own budget.
        assert await daily_tokens_used(session, "big", today, AGENT) == 30


async def test_agent_steps_are_stored_and_go_away_with_their_findings(sessionmaker):
    step = AgentStepRecord(1, "find_callers", {"symbol": "average"}, 120, "Uses...", 900, 80, 1500)
    async with sessionmaker() as session:
        run = await get_or_create_run(session, payload())
        await record_findings(session, run.id, [candidate("checked")], False)
        finding_id = await session.scalar(select(Finding.id))
        await add_agent_step(session, finding_id, step)

        stored = await session.scalar(select(AgentStep))
        assert (stored.tool, stored.args_json, stored.tokens_in, stored.latency_ms) == (
            "find_callers",
            {"symbol": "average"},
            900,
            1500,
        )

        # A NUL from the model or a file can't be stored by Postgres; it's dropped, not fatal.
        nul = AgentStepRecord(2, "read_file", {"path": "a\x00b.py"}, 9, "x\x00y", 1, 1, 1)
        await add_agent_step(session, finding_id, nul)
        await set_verdict(session, finding_id, "dropped", "r\x00", [{"quote": "q\x00"}])
        steps = (await session.scalars(select(AgentStep).order_by(AgentStep.id))).all()
        assert (steps[-1].args_json, steps[-1].result_summary) == ({"path": "ab.py"}, "xy")
        finding = await session.get(Finding, finding_id)
        await session.refresh(finding)
        assert (finding.verdict_reason, finding.evidence) == ("r", [{"quote": "q"}])

        # A retry replaces the run's findings; their steps must not linger.
        await record_findings(session, run.id, [candidate("again")], False)
        assert await session.scalar(select(func.count()).select_from(AgentStep)) == 0

# Design decisions

Short notes on what we decided and why. Newest phase at the bottom.

## Decided during spec review (before Phase 0)

**Repo search uses a tarball at the head SHA, not GitHub code search.**
GitHub code search only indexes the default branch, so it can't see the PR's code. The agent's
`search_repo` / `read_file` work on a tarball of the head SHA, extracted by streaming with a size
cap so a huge repo can't exhaust 512 MB.

**`find_callers` is grep-based.**
It searches for the symbol name as text. It will miss dynamic calls and can match unrelated
symbols with the same name. Real call-graph analysis per language is out of scope.

**No ESLint. Ruff and Semgrep run with our own rules only.**
ESLint configs are JavaScript, so running a PR's config means running untrusted code. Ruff config
is static TOML and Semgrep uses our rule files. Semgrep is memory-heavy, so it sits behind a flag:
off in prod if memory is tight, on for evals.

**Dedupe happens at two levels.**
The `X-GitHub-Delivery` ID in Redis filters exact replays cheaply. The real guarantee is the arq
job ID `{repo}:{pr}:{sha}`: arq won't enqueue a second job with the same ID, which also covers
separate deliveries for the same commit.

**A hidden `<!-- run:{id} -->` marker in each posted review.**
If a worker crashes after GitHub accepts the review but before we record it in Postgres, the
retry would post twice. Before posting, the worker lists the PR's reviews and looks for its marker.

**The cache stores findings with chunk-relative line numbers.**
An unchanged hunk can move when lines are added above it. Storing `line - chunk_start` lets us
reuse cached findings at the hunk's new position.

**The hallucination guard checks commentable lines only.**
GitHub only accepts inline comments on lines inside a diff hunk (new side, including context
lines), not on any line of the file. We build that exact set from the diff and check every finding
against it.

**In prod the arq worker runs inside the API process.**
Render's free tier has no background workers. Running the worker in the API process keeps one
service within 512 MB. Locally, docker-compose still runs them as separate containers.

**A reconciler is the safety net for missed webhooks (planned for Phase 2).** *(Built in Phase 2b, with a 24-hour lookback; see below.)*
Render free services sleep, and GitHub does not retry failed deliveries, so webhooks can be lost.
On startup and every few minutes, a job lists open PRs per installation and enqueues any head SHA
without a completed run. Webhooks are the fast path. It lands in Phase 2 because "completed run"
only means something once real reviews exist.

**Redis is Render Key Value, with no persistence.**
Upstash's free tier caps commands, and arq polls Redis constantly. Render Key Value has no command
cap, but it loses data on restart: queued jobs and dedupe keys disappear. The reconciler re-enqueues
lost work, and the run marker plus the DB prevent duplicate reviews.

**A global Redis-backed rate limiter for Groq.** *(Superseded in Phase 2a: per-process limiter, see below.)*
Groq free-tier limits are per account, not per PR, so every worker shares one limiter. The eval
set is sized to fit the daily free quota.

**`cost_usd` is hypothetical.**
Groq's free tier costs $0, so we compute cost from list prices in config. That keeps per-run cost
meaningful for comparing pipeline-only vs pipeline + agent.

**The per-installation concurrency limit is a Redis semaphore.** *(Not built: decided in Phase
6c after N1. It's a known limit; see "The per-installation limit is not built".)*
arq has no per-key concurrency control, so a small Redis counter with a TTL limits jobs per
installation.

## Phase 0 — Scaffold

**uv for dependency management.**
`uv.lock` pins every transitive version, so CI, Docker and local dev install the same packages.
`pyproject.toml` holds only lower bounds.

**One Docker image, two commands.**
The API and the worker share code and dependencies, so they share an image. Compose overrides the
command for the worker (`arq app.worker.WorkerSettings`). That also matches the prod plan of one
process.

**`create_app()` factory.**
Tests build a fresh app instead of importing a global one, so later phases can swap in test
settings or fake clients per test.

**Settings validate URL types.**
`REDIS_URL` and `DATABASE_URL` are typed as `RedisDsn` / `PostgresDsn`, so a typo in an env var
fails at startup instead of at the first connection.

**`/health` is liveness only for now.**
It checks nothing but the process itself. A readiness check covering Postgres and Redis comes in
Phase 1, once the app actually uses them.

**Postgres 16 locally.**
Matches a version Neon supports, so migrations behave the same locally and in prod.

## Phase 1 — Webhook → queue → worker

**Webhook delivery IDs live in Redis only; there is no `webhook_deliveries` table.**
`SET delivery:{id} NX EX 3d` is a cheap first filter for exact replays. The durable guarantee is
the unique `(pr_id, head_sha)` constraint on `review_runs`, which still holds after Redis loses
its data. A table would add a DB write before the 200, against the < 200 ms goal.

**The webhook never touches Postgres; the worker creates the run row.**
That keeps the endpoint fast and keeps it working if Postgres is briefly down. So there is no
`queued` status: a run starts as `running`, then ends as `completed`, `failed` or `skipped`. A CHECK
constraint enforces those four values. *(The status part is superseded: runs now start `queued`;
see "Claiming a run" under Phase 1 review fixes.)*

**Releasing the delivery ID when enqueueing fails.**
If Redis accepts the delivery ID but the enqueue fails, we delete the key and return 503.
GitHub's manual redelivery reuses the same ID, so otherwise it would be wrongly deduped.

**Older commits are skipped by checking GitHub, not by aborting jobs.**
At job start the worker fetches the PR. If it is closed or a draft, or its head SHA has moved on,
the run is `skipped`. GitHub is the source of truth, so this is correct even when jobs run out
of order, and it needs no arq job-abort machinery. Phase 2 repeats the check before posting.

**Errors are classified once, in `app/github/http.py`.**
- Timeouts, connection errors, 5xx and 429 raise `RetryableError`, and so does a 403 that comes
  with `Retry-After` or `X-RateLimit-Remaining: 0`.
- Any other 4xx raises `NonRetryableError`. A 403 without those headers is a permission problem,
  and retrying won't fix it.
- Any other exception is a bug: the run is marked `failed` and arq logs the traceback.

**Retries use arq's `Retry(defer=...)`, with exponential backoff and jitter.**
The base is 5 s, doubling up to a 300 s cap, with a random delay between 50% and 100% of that.
If GitHub sends `Retry-After` or a rate-limit reset time, we wait exactly that long. On the last
try the job marks the run `failed` itself. Otherwise arq would drop the job silently and the run
would be stuck at `running`.

**The GitHub rate limit is respected before hitting it.**
The client remembers `X-RateLimit-Remaining/Reset` per installation from every response. Below
`MIN_RATE_LIMIT_REMAINING` (50, in `app/github/client.py`), it defers the job until the reset instead of using
up the last requests. The numbers are kept in each process's memory, not shared across workers.
That's good enough with one worker; Phase 6 load tests will show whether we need it in Redis.

**Installation tokens are cached in process memory.**
Tokens live 1 hour, and we refresh 5 minutes early. The cost is one token request per process per
hour. Sharing them via Redis would mean storing credentials in Redis for no real benefit.

**The private key is stored as PEM text in one env var, with `\n` escaped.**
That works the same in `.env`, docker-compose and Render's env settings, with no secret files to
mount.

**Worker crashes: arq re-runs the job, and the run marker prevents a second post.** *(Since Phase 2a the marker is in the review body and is searched in our bot's reviews.)*
arq keeps a job in its queue until it finishes. While running, the job holds an in-progress key
that expires after the job timeout, after which another worker picks the job up again. Before
posting, the job looks for `<!-- pr-review-agent run:{id} -->` among the PR's comments. Tested
by simulating "posted, then died" (`test_does_not_post_again_if_marker_already_on_pr`). A real
kill test is in Phase 6.

**Known limitation: arq keeps job results for 1 hour.** *(Fixed: see `keep_result = 0` under
Phase 1 review fixes.)*
arq refuses a job ID whose result key still exists. So a commit whose run failed can't be
re-enqueued for that `(repo, pr, sha)` within the hour, even by a new delivery. Phase 2's
reconciler is the natural place to handle this.

**JSON logs via stdlib `logging` + `contextvars`, with no new dependency.**
The webhook and the job call `set_log_context(delivery_id, repo, pr, sha)`, and the job adds
`run_id`. Every line logged during that request or job carries those fields, including uvicorn's
and httpx's. contextvars are per asyncio task, so concurrent jobs don't mix contexts (tested).
structlog would do the same with more features, but this is about 50 lines.

**Migrations run as a one-shot compose service.**
`migrate` runs `alembic upgrade head`, and `api`/`worker` start only after it succeeds. Two
processes never race to migrate. The prod equivalent is decided in Phase 8.

**Constraint naming convention.**
`MetaData(naming_convention=...)` gives every constraint a predictable name, e.g.
`uq_review_runs_pr_id_head_sha`. Without it, Postgres invents names and later migrations can't
reliably drop or alter constraints.

**Indexes.**
The unique constraints double as the indexes for every Phase 1 lookup:
- `installations(github_installation_id)` and `repos(github_repo_id)` for the upserts
- `pull_requests(repo_id, number)` for finding a PR
- `review_runs(pr_id, head_sha)` for finding a commit's run, and all runs of a PR via the
  leading column

`repos.installation_id` has no index yet. *(Still unread after Phase 2b: the reconciler lists repos from GitHub, not from our tables.)*

**Tests use real Postgres and Redis, not SQLite or fakeredis.**
`ON CONFLICT`, CHECK constraints and arq's dedupe are exactly what's being tested, and fakes
behave differently there. Tests use a separate `pr_review_test` database, created and migrated
by the test session, and Redis DB 1. They never touch dev data, and a running dev worker
(Redis DB 0) can't steal test jobs.

**Responses: 202 for queued, 200 for ignored or duplicate.**
GitHub treats every 2xx as delivered. 202 makes "accepted for async processing" visible in
GitHub's Recent Deliveries view.

## Phase 1 review fixes

**Four tuning values are constants, not settings.**
`GITHUB_API_URL`, `MIN_RATE_LIMIT_REMAINING`, `DELIVERY_TTL_SECONDS` and `JOB_MAX_TRIES` sit next to
the code that uses them. Nobody asked for them to be configurable, and each env var is one more
thing to document and get wrong. They can become settings when there's a real need.

**`keep_result = 0`: arq keeps no record of finished jobs.**
With arq's default (1 hour), a finished job's ID can't be enqueued again. That blocked reviewing
a commit after close + reopen, or after a failure, and the reconciler would hit the same block.
Postgres's unique `(pr_id, head_sha)` is the durable dedupe, so arq only needs to dedupe jobs that
are queued or running. Tested end to end with a real arq `Worker`, and the tests fail with 3600.

**The rerun rule: only a `completed` run stops a rerun.**
`failed` and `skipped` runs are retried whenever a new job arrives for that commit, e.g. after
the App's permissions are fixed, or when a PR closed before its job ran is reopened.

**Claiming a run: one atomic `UPDATE`, with stale takeover.** *(Phase 2a raised the job timeout, and so the stale threshold, to 900 s.)*
Runs are created `queued`. A job starts only if a single `UPDATE ... WHERE ... RETURNING` turns the
run into `running`. That succeeds for `queued`, `failed` and `skipped` runs, and for `running`
runs whose `started_at` is older than the job timeout (300 s). The check and the write are one
statement, so two workers can't both claim a run (tested by racing two claims).

**Why the timeout makes a `running` run stale.**
arq cancels a job after `job_timeout`, so no live attempt can be older than that. arq re-runs a
crashed job only after `job_timeout + 10 s`, by which point the run is stale and the re-run takes
it over. A fresh `running` run means another worker is on it, e.g. a duplicate job after Redis
lost its data, so the job leaves it alone and doesn't call GitHub.

**A job releases its run before retrying.**
Before raising `Retry`, the job sets the run back to `queued`. Otherwise its own retry would find
a fresh `running` run and back off as if another worker held it.

**This brings back a `queued` status.**
It means "not held by any worker": just created, or waiting for a retry. A new migration widens the
CHECK constraint. It's written by hand, because autogenerate doesn't detect CHECK changes. The
downgrade turns `queued` runs into `failed`, which keeps them retryable.

**Migrations need only `DATABASE_URL`.**
`Settings` now extends a `DatabaseSettings` base that holds just `database_url`. Alembic's
`env.py` loads only that, so `alembic upgrade` runs without the GitHub secrets. Checked by running
upgrade, downgrade and upgrade with no `.env` and no GitHub env vars.

**The marker search reads every page of comments.** *(The fake-marker gap is closed in Phase 2a: see "Trusting the marker".)*
`list_issue_comments` asks for 100 per page and follows the `Link: rel="next"` header until the
end, so the marker is found on busy PRs. Tested with the marker on page 2. We don't filter to our
App's own comments, so a PR author could post a fake marker and suppress the placeholder comment
for their PR. That's harmless now. It's worth closing in Phase 2, before real reviews depend on the
marker, by checking `performed_via_github_app.id`.

**The installation token cache is keyed by installation ID.**
`GitHubAppAuth._tokens` maps installation ID to (token, expiry), so one installation's token is
never used for another installation's repos. Tested in `test_tokens_are_cached_per_installation`.

## Phase 2a — Pipeline and real reviews

**One review per run, no placeholder comment.**
The spec asks for one review per run with a summary, so the "review started" comment is gone and
the run marker lives in the review body. A clean PR still gets a review ("No issues found"), so
every run's outcome is visible on the PR.

**Trusting the marker: only reviews authored by our bot account.**
Reviews have no `performed_via_github_app` field (issue comments do), so we compare the review's
author with `<app-slug>[bot]`, looked up once via `GET /app`. GitHub usernames can't contain `[`
or `]`, so no human can author as that account. A pasted marker in a human's review is ignored
(tested).

**Job duration: a 900 s timeout plus a 600 s deadline, no heartbeat.**
Reviews wait on Groq's 8K tokens/minute, so 300 s was too short. The LLM work must end 600 s after
the job starts; chunks not reached are listed as skipped, and the rest of the 900 s covers fetching,
posting and GitHub retries. `claim_run` uses the same `JOB_TIMEOUT_SECONDS`, so a `running` run is
stale after 900 s (tested at 600 s: not taken over).

**Why not a heartbeat.**
arq re-runs a crashed job only once its in-progress key expires (`job_timeout + 10 s`), and until
then the crashed job's ID blocks a replacement from the webhook or reconciler. A heartbeat could
notice a dead worker sooner, but nothing could act on it without giving up arq's job-ID dedupe.
It would also add a background writer whose failure (a blocked event loop) makes a live job look
dead. The cost of this choice: a crashed review restarts after 15 minutes, not 5.

**Under the deadline, the least important chunks are skipped first.**
Chunks are ordered source code, then tests, then docs (`*.md`, `*.rst`, `*.txt`, `docs/`), keeping
diff order within each group. All lanes of a chunk are queued together, and workers take calls in
that order, so the time limit cuts off the tail.

**Prompt injection: PR content is data, in several layers.**
- **Separation:** PR content, file names included, goes only in the user message, between
  `BEGIN/END UNTRUSTED PR CONTENT <id>` lines, with a random ID per call so the PR can't forge
  the end marker. The system prompt is a fixed file that says to treat that block as code and
  never follow instructions in it.
- **No power:** lanes have no tools, and strict structured output means the model can only return
  findings. The worst an injection can do is suppress or invent findings. Invented lines are
  dropped by the hallucination guard, and Phase 4's agent verifies the rest.
- **Output sanitizing:** before our bot posts model text or file names, `<!--` is escaped (a
  planted fake marker could stop a later run from posting) and `@mentions` are defused.
- **Limit:** no prompt can guarantee the model is never swayed into staying quiet. Phase 5's eval
  set should include an injection PR to measure it. Tests cover the separation and the sanitizing.

**Cross-lane duplicates aren't merged yet.** *(Fixed in Phase 3a.)*
Dedupe merges candidates with the same file, category and overlapping lines, keeping the most
severe. Each lane has its own categories, so the same lines flagged by two lanes (e.g. a bug and a
readability note) both get posted. Phase 5 will measure how often that happens before we add a rule.

**Groq rate limiting is per process, driven by Groq's headers.**
This supersedes the spec-review plan for a Redis-backed limiter. Every response reports the tokens
left this minute (`x-ratelimit-remaining-tokens`, `x-ratelimit-reset-tokens`), per model, and the
client waits for the reset before sending a call that won't fit. In prod the worker runs inside the
single API process, so this is effectively global. Phase 6 load tests will show whether Redis is
needed.

**Groq errors.**
- **429:** wait `retry-after`, then retry.
- **5xx and timeouts:** back off 2 s, then 4 s, for up to 3 attempts.
- **400** (e.g. output that fails the schema): that one call fails and the review goes on.
- **401/403:** `NonRetryableError`, so the run fails. Otherwise a bad key would post a misleading
  "No issues found".

No wait may pass the deadline: if it would, the call counts as skipped instead.

**Structured output: strict JSON schema, written by hand, validated again with Pydantic.**
Strict mode guarantees the shape, but needs every field `required` and
`additionalProperties: false`, so the schema is written out rather than generated (a test keeps it
in sync with the model). Each lane's schema only allows that lane's categories. `reasoning_effort`
is `low` and output is capped at 2048 tokens, to save the token budget.

**The model doesn't return the file name.**
The spec's lane output includes `file`, but a chunk is always one file, so we set it from the chunk.
That removes one thing the model could get wrong.

**Chunking: one hunk plus 20 lines of context, merged when windows overlap, split at about 2000 tokens.**
Context comes from the full file at the head SHA (Contents API, raw media type). Tokens are
estimated as characters ÷ 4, which is enough for sizing and needs no tokenizer dependency.

**Files not reviewed.**
Deleted files, files without a patch (binary or too large for GitHub to diff), and lockfiles are
skipped and listed in the summary. Lockfiles would burn the token budget and find nothing.

**Hallucination guard details.**
A finding's first line must be inside a hunk on the new side. A range that leaves that hunk shrinks
to its first line, because GitHub rejects multi-line comments that span hunks. Findings about deleted
lines are dropped, since we only comment on the new side.

**The `findings` table keeps every candidate.**
Dropped candidates are stored with `drop_reason` (`not_in_diff` or `duplicate`), so evals can see
how often the guard and dedupe fire. Each attempt replaces the run's findings in one transaction,
so retries never leave duplicates. Indexed on `run_id`, for loading a run's findings.

**`github_comment_id` is renamed to `github_review_id`.**
The migration renames the column by hand, because autogenerate would drop it and add a new one.
`alembic check` confirms the migrations match the models.

**The head SHA is checked again before posting.**
If a new commit arrived while the lanes ran, the run is `skipped` and nothing is posted. The
findings are still saved, so the work isn't lost for evals.

**`max_jobs = 2`.**
Two reviews at once already use up Groq's tokens-per-minute limit, and more would hold memory on
a 512 MB instance while they wait. The per-installation limit waits for Phase 6, where load tests
make it measurable.

**Known cost: retries re-run the lanes.** *(Fixed in Phase 3a by the cache.)*
If posting fails with a temporary error after the lanes ran, the retry starts over and spends the
tokens again. Phase 3's cache fixes this.

### Known issues from the real-GitHub test (PR #4, run 5), to fix in Phase 3 with prompts v2

**Cross-lane duplicates get posted.** *(Fixed in Phase 3a; see below.)*
Correctness flagged an IndexError on lines 9–11 (`critical`), and maintainability flagged lines
8–12 as a low `idiom` finding about the same loop. Both were posted. The fix: when line ranges
overlap across lanes, keep only the most severe. That's a change to `aggregate.py`, not only to
the prompts. The trade-off: a different, genuinely separate issue on overlapping lines (e.g. a
low security note next to a high bug) gets dropped too. Phase 5 measures how often.

**Line ranges are too wide.** *(Fixed in Phase 3a by prompts v2; see below.)*
The division by zero in `average()` was posted on lines 1–5 (the whole function) instead of line
5. The v1 prompt already says "Use the narrowest range that shows the problem", so wording alone
isn't enough. v2 should ask for the single line where the problem happens (`line_start ==
line_end`) unless the problem really spans lines, and show an example.

## Phase 2b — Reconciler

**An arq cron job, at worker startup and every 5 minutes.**
arq's cron is `unique` by default, so with several workers only one runs each cycle. It has a
120 s timeout and `max_tries=1`: the next cycle, 5 minutes later, is the retry. The startup run
matters on Render, which wakes the service on an incoming request: the request that woke it may
be the very webhook that got lost. While the service sleeps the cron doesn't fire, so on Render
"within 5 minutes" becomes "when the service next wakes".

**Open PRs come from GitHub, not from our tables.**
Our tables only know repos and PRs that some webhook already told us about. If the first webhook
for a PR is the one that was lost, only GitHub knows the PR exists. One cycle costs, per
installation, one request for its repos plus one request per repo for its open PRs.

**When a head SHA gets a job.**
No run (webhook missed), `queued` (its job may have been lost with Redis), `skipped` (was closed
or a draft, now open at the same head), or `running` for longer than the job timeout (worker
died). Not when `completed`, or when `running` and fresh. Not when `failed` either: only a new
delivery retries a failed run, so a broken PR doesn't burn the token budget every 5 minutes.
Enqueueing uses the same job ID as the webhook, so arq ignores PRs that are already queued or
running.

**Only PRs updated in the last 24 hours.**
A missed webhook always comes from a recent push or open, which bumps the PR's `updated_at`.
Without this, the first cycle after installing the App would review every open PR, months-old
ones included, and could use up a day's Groq budget. PRs are listed newest first, and paging stops
at the first PR older than the window. The cost: a webhook missed and then unnoticed for more than
24 hours is only reviewed on the next push.

**No cap on how many jobs one cycle enqueues.**
The lookback, `max_jobs = 2` and the review deadline already bound the work, and Phase 3's daily
token budget is the real guard. A per-cycle cap would be one more knob for no gain today.

**Errors are contained per installation.**
A GitHub error for one installation is logged and the cycle moves on to the next one. Suspended
installations are skipped, since GitHub refuses them tokens anyway. If listing the installations
itself fails, the cycle fails, arq logs it, and the next cycle tries again.

**The job can't tell where its payload came from.**
The reconciler builds the same trimmed `PullRequestPayload` the webhook enqueues, with
`action="reconcile"`, and passes `delivery_id="reconciler"`, so its jobs are easy to filter in the
logs. An end-to-end test runs reconcile, then the real arq worker, and checks a review is posted.

**`JOB_TIMEOUT_SECONDS` moved to `app/queue.py`.**
The worker uses it as arq's timeout, and the reconciler uses it to spot stale runs. Importing it
from `app.worker` would be circular, since the worker imports the reconciler to register the cron.

**One paging helper for every GitHub listing.**
`_iter_items` follows the `Link` header and yields items, so a caller can stop early (the open-PR
listing does). `installation_id=None` means "authenticate as the App" (JWT, for
`/app/installations`), and `items_key` unwraps endpoints that return `{"repositories": [...]}`
instead of a list.

## Phase 3a — Cache, budgets, cost, prompts v2

The plan is in `docs/plans/phase-3.md`.

**The cache key.**
sha256 of the repo ID, lane, the lane's full prompt text, model, file path, and the chunk's lines
*without line numbers*. The spec's key is (path + content + prompt version); the additions are
deliberate:
- **No line numbers:** a hunk that only moved down the file still hits.
- **Prompt text, not the version label:** editing a prompt can never silently reuse old answers.
- **Model:** a different model never reuses another's answers.
- **Repo:** findings can quote code, so they're never shared across repos.

Cached findings store line numbers relative to the chunk's first line, and are shifted to its
current position on a hit.

**The cache lives in Postgres, and is written after every call.**
Render Key Value loses data on restart, so Redis would forget everything a restart ago. Writing
after each successful call (not at the end of the run) means a retry, a stale-run takeover, or a
run cut off by the deadline reuses everything already paid for. Tested: a failed post followed by
a retry makes zero new LLM calls. Failed calls aren't cached; empty answers are. Size is about
1 KB per lane call, with no cleanup job yet.

**Usage is added to the run after every call, not written at the end.**
Found while testing retries: writing usage at the end lost the first attempt's spend whenever it
failed, so a retried run reported $0. Each call now adds to the run's columns with
`col = col + value`, so `tokens_in`, `tokens_out`, `llm_calls`, `cached_calls`, `tokens_saved`
and `cost_usd` are totals over all of a run's attempts.

**`tokens_saved` only counts other runs' answers.**
Each cache entry records the run that paid for it. A hit on another run's entry (a re-push) adds
that entry's original tokens to `tokens_saved`; a retry reusing its own run's calls adds nothing.
So "the cache saved X% of tokens on re-pushes" is
`tokens_saved / (tokens_saved + tokens_in + tokens_out)` without retries inflating it. Tested.

**Per-PR budget: 50K tokens per attempt.**
Before each LLM call (cache hits are free), the call's estimate (prompt characters ÷ 4, plus the
expected output) is checked against what this attempt has spent. If it won't fit, the call is
skipped as "PR token budget". It's per attempt rather than per run because a retry mostly hits
the cache anyway.

**Daily budget: 180K tokens per model per UTC day, counted in Postgres.**
`daily_token_usage(day, model, tokens)` is updated with an atomic upsert after every call, and
checked before every call. It lives in Postgres because it must survive restarts. Concurrent calls
can overshoot by at most the calls in flight (3 × ~3K tokens), and Groq's own daily limit stays
the hard backstop. Assumption: Groq's daily window resets at midnight UTC. Their docs don't say;
if it's rolling, a deferred job may hit a 429 and wait longer.

**The 20K daily headroom won't cover the Phase 4 agent.**
180K of each model's 200K is the pipeline's. The remaining 20K is for smoke tests and slack, not
for verification agent runs, which make several tool-calling steps per finding. Phase 4 must
decide how each model's daily budget is split between the pipeline and the agent (for example, a
lower `DAILY_TOKEN_BUDGET` for the lanes plus a separate agent budget).

**When budgets run short, the least important work is left out.**
Calls are ordered source, then tests, then docs, and within each group the chunks with the most
added lines go first.

**Nothing reviewable under the daily budget: defer to just after midnight UTC.**
If the daily budget stopped every call and nothing came from the cache, there's nothing worth
posting. The job raises `RetryableError` with `retry_after` = seconds to midnight + 5 minutes, so
the usual retry path releases the run and defers the job. That uses one of the job's 5 tries. If
the deferred job is lost (Redis restart), the run is `queued`, and the reconciler re-enqueues it
while the PR is inside its 24-hour lookback. If some calls ran, the review is posted, listing
"not run (daily token budget)".

**Cost: list prices in code, summed per call, stored with 9 decimal places.**
`app/llm/pricing.py` holds Groq's on-demand prices with the source and date: gpt-oss-120b $0.15 /
$0.60, gpt-oss-20b $0.075 / $0.30 per million tokens in/out. Sources disagreed, and Groq's console
is authoritative. `cost_usd` was widened from `Numeric(10, 6)` to `Numeric(12, 9)`: one call costs
about $0.00003, and with per-call additions, 6 decimal places rounded every addition by up to a
few percent (a test caught it). A model with no known price counts as $0, with a warning, rather
than failing a review over a reporting number.

**Prompts v2: point at the exact line.**
`prompts/v2/common.md` replaces "use the narrowest range" (which the model ignored) with an
explicit section: one line is the normal case, a range is at most 5 lines and never a whole
function, plus the `average()` example. v1 stays in `prompts/v1/`, so Phase 5 can compare them.
On PR #4's real code with real Groq, the division by zero went from lines 1–5 to line 5.

**Cross-lane dedupe: overlapping lines keep only the most severe.**
Same file and overlapping lines, whatever the lane or category. On a severity tie, lane order
decides: correctness, then security, then maintainability. On PR #4's real code, maintainability's
note about the `get_user` loop (line 9) is now dropped next to correctness's critical IndexError
(lines 9–11).

**Maintainability runs on gpt-oss-20b (`GROQ_SMALL_MODEL`).**
Each model has its own Groq limits, so moving the lowest-stakes lane takes about a third of the
calls off gpt-oss-120b, the bottleneck: roughly 1.5× throughput, while correctness and security
keep the stronger model. The daily budget and the cost are per model. The 20B model handled the
strict schema without problems in the real-Groq check.

**Hand-written migration parts.**
Autogenerate created the two tables and the counters. The `cost_usd` precision change is written
by hand, because autogenerate doesn't compare numeric precision. `alembic check` passes.

## Phase 3b — Static tools

**Ruff runs on every reviewed Python file, with our rules only.**
`ruff check --isolated --select F,B,UP,SIM`, with the file's text on stdin and `--stdin-filename`,
so no checkout is needed. `--isolated` means the repo's own Ruff config is never read, so a PR
can't silence our rules. A test checks that a repo `per-file-ignores` entry is ignored (a plain
`ignore` wouldn't prove it, since the CLI's `--select` already overrides that). The binary comes
from `ruff.find_ruff_bin()`, not PATH. Ruff moved from the dev dependencies to the runtime
dependencies. Peak memory is about 26 MB per file, and at most 4 run at once.

**Tool findings are hints for the lanes, never posted directly.**
Only findings on lines the PR added are kept: problems that were already there aren't the PR's
doing. They are routed by rule:
- **correctness:** Ruff `F` (pyflakes), Ruff `B` (bugbear), and syntax errors (`invalid-syntax`)
- **maintainability:** Ruff `UP` and `SIM`
- **security:** Semgrep

Each lane sees only its own hints, listed after the code *inside* the untrusted block, because
messages quote identifiers from the code.

**Prompts v3 say how to treat hints.**
Treat them as hints, check each one against the code, report only real problems in your own
words, and keep reviewing what the tools missed. v1 and v2 stay. On a planted file with real Groq,
Ruff's F821 and Semgrep's `shell=True` hint each led to a single-line finding in the model's own
words.

**Hints are part of the cache key.**
The same code with different tool output can get a different answer, so the hints text for that
lane joins the key. Lanes that see no hints keep the same key.

**A tool problem never fails a review.**
All tools run through one helper (`app/static/process.py`): if a tool can't start, times out
(Ruff 10 s, Semgrep 120 s), exits with an error, or prints something we can't parse, it's logged
and the review continues without it.

**Semgrep is behind `SEMGREP_ENABLED`, off by default.**
In the container, one scan of a small file peaked at 143 MB, on top of the app itself, and real
scans use more. That doesn't fit next to the app on a 512 MB instance. Semgrep is for evals and
bigger hosts.

**Semgrep is an isolated tool, not a dependency group (a change from the plan).**
The plan said an optional dependency group. But current Semgrep pins
`opentelemetry-api < 1.38`, while our FastAPI needs `>= 1.44`. A group could only resolve to the
mid-2024 release (1.79), which predates native Windows support. Since we only run Semgrep's CLI and
never import it, it gets its own environment:
- **Docker:** `--build-arg WITH_SEMGREP=true` runs `uv tool install` into `/opt/uv-tools`.
- **CI:** `uv tool install` before the tests, so the real-Semgrep tests run.
- **Local:** any separate install (e.g. `uv tool install`) on PATH.

It's pinned to 1.180.0 (released 2026-10-07). 1.183.0 was only 3 days old. The Semgrep image is
1.39 GB against 523 MB for the default one.

**Our Semgrep rules.**
`app/static/semgrep_rules.yml` has 7 Python rules: `subprocess` with `shell=True`, `eval`/`exec`
of non-literals, `yaml.load` without a safe loader, `pickle.load(s)`, `verify=False`, SQL built
with `%`, `.format`, f-strings or `+`, and hard-coded secrets (a name like
password/secret/api_key/token assigned a string of 8+ characters). They were validated with
`semgrep --validate` and against a sample with one hit per rule plus safe lookalikes that must
not match. That's the "Semgrep secrets rule" that stands in for gitleaks.

**How Semgrep is run.**
The reviewed `.py` files are written to a temp folder (with a guard against paths that would leave
it), and `semgrep scan` runs there. Since only the PR's Python files are in that folder, there's
no `.semgrepignore` or other config of the PR's for Semgrep to pick up. Semgrep's default ignore
list skips `tests/` folders (checked). That's accepted: test files rank lowest, and the security
lane still reviews them.

## Phase 4a — Verification agent (on its own)

The plan is in `docs/plans/phase-4.md`. 4a builds and tests the agent; 4b wires it into the worker.

**The verdict is a tool, because Groq can't combine strict structured outputs with tool calling.**
`submit_verdict(verdict, reason, evidence)` sits next to the four read tools. Every step sends
`tool_choice: "required"`, so the model never answers in prose and no verdict is guessed from free
text. The last allowed step names `submit_verdict` in `tool_choice`, forcing it. Its arguments are
checked with Pydantic; invalid ones go back to the model as the tool result. Rejected: a final
strict-JSON call without tools, which would resend the whole conversation once more.

**Groq checks tool arguments against the schema.**
In the real run, one `read_file` call failed with a 400 `tool_use_failed` ("Tool call validation
failed"). That raises `ToolCallFailed`, which costs the step, and the loop asks again; the next try
worked. Any other Groq error ends the finding as `uncertain`, and a 401/403 still fails the run.

**Stopping rules: a `for` loop over 6 steps, a 12K token cap and 120 s per finding.** *(Phase 4b: the 120 s is working time, rate-limit waits left out; see below.)*
Before each call the request is estimated (characters ÷ 4, tool schemas included). If it doesn't
fit what's left, the finding ends `uncertain` ("token limit"). If the call after it wouldn't fit,
this call is forced to be the verdict, while there's still room for one. A repeated identical
tool call isn't run again, and extra tool calls in one reply are answered "not run": gpt-oss on
Groq doesn't do parallel tool calls anyway, and we send `parallel_tool_calls: false`.

**Evidence must point at lines the agent was shown.**
That's the excerpt, `read_file` results, and search or caller matches. A `confirmed` or `dropped`
verdict with no such evidence becomes `uncertain`. It catches made-up evidence, and it means an
injection that wants a real finding dropped has to cite real code.

**The agent sees a window of the chunk, not all of it.**
The finding's lines plus 20 lines either side. A chunk can be ~2000 tokens, and every step resends
it; the tools can read more when needed. In the real run, the first request was ~1250 tokens.

**Tool results and the candidate are untrusted.**
Each tool result is wrapped in `BEGIN/END UNTRUSTED TOOL RESULT <id>` with a new random ID, so
file content can't close the block. The candidate's title and explanation come from a lane that
read the PR, so they sit in the untrusted PR block with the excerpt. `prompts/agent/v1.md` says
both are data. The tools are read-only and the verdict only filters, so the worst an injection
can do is hide or keep a finding, not post new text.

**The repo snapshot: a tarball streamed to disk, extracted member by member.**
`GET /repos/{repo}/tarball/{sha}` redirects to codeload; httpx drops our token on that cross-host
redirect (tested). The download stops past 50 MB. Extraction reads the archive as a stream and
never calls `extractall`: only regular files, top folder stripped, a path guard, at most 512 KB per
file, no binaries (a NUL byte in the first 8 KB), at most 100 MB or 20K files. If anything fails,
the repo tools say "repository files are unavailable" and the review goes on. Measured in the
container on FastAPI 0.115.0 (12.5 MB tarball, 2,256 files kept): extraction 1.3 s, a search 0.3–0.4 s,
about 7 MB of extra peak memory.

**`search_repo` is plain text, never a regex.**
A pattern chosen by the model (or by an injection) could take forever to match. `find_callers`
builds its own escaped whole-word regex, and leaves out the symbol's `def`/`class` lines. It's
grep-based, with the limits noted before Phase 0.

**CI results are fetched once per attempt; errors come back as text.**
`get_ci_results` lists the commit's check runs (name, status, conclusion, title cut short). A
GitHub error, e.g. a missing Checks permission, never fails the review. CI is often still running
when the agent looks.

**The model's reasoning isn't sent back.**
Only the assistant message's content and tool calls go into the history, which saves tokens. Groq
accepted it in the real run.

**`agent_steps`: one row per LLM call.**
`tool` is NULL when the call failed or called no tool. Arguments are stored even when they don't
parse, for debugging. Tokens are split into in and out for cost. Rows are deleted with their
finding (ON DELETE CASCADE), so a retry that replaces a run's findings leaves no stray steps.
`findings` gains `verdict_reason` and `evidence`.

**The real-Groq check (no posting).**
A file with an f-string SQL query whose column comes from an allow-list in another file, and an
average that divides by `len()` of a list that can be empty. Both lanes flagged the SQL; the agent
dropped both, citing the allow-list lines, and confirmed the division by zero, citing the caller.
3 findings, 3–4 steps each, about 4.5K tokens per finding ($0.0024 in total). That's well under
the plan's 10–12K estimate. The long step latencies (up to 54 s) were the per-minute token limit
waiting after the lane calls.

### Notes for Phase 5

**With about 5 agent PRs a day, the eval set may need to shrink to about 20 PRs.**
The agent's 70K daily budget limits how many PRs a day can run in "pipeline + agent" mode.

**A possible quota saver to measure: skip the agent for findings Ruff or Semgrep back up.**
A lane finding on the same line as a static-tool finding is already corroborated. Phase 5 should
measure how often the agent would have dropped those before skipping it for them.

## Phase 4b — The agent in the review job

**Rate-limit waits don't count against a finding's time.**
In 4a, steps waited up to 54 s for Groq's per-minute reset, and with 120 s per finding passed to
Groq as a deadline, good checks could end "uncertain (time limit)" because of the shared quota,
not the agent. Now the client reports how long each call waited (`waited_seconds`: rate-limit
waits, 429s and 5xx backoff), and the 120 s counts only working time: calls and tools. Once it's
used up, the next step is the forced verdict rather than an `uncertain`. The agent's 720 s
deadline counts waits and stays the hard limit. Chosen over simply raising the per-finding limit,
which would let one slow finding use the whole window, and would still mix quota with agent
time. In the real end-to-end run, a step that waited 51 s for the rate limit didn't count.

**The flow: findings are saved before the agent runs.**
Aggregate, then save every candidate (replacing the attempt's findings and their steps), then the
agent, then the moved-on check, then post, then mark the posted ones. Each agent step and each
verdict is written as it happens, so a crash keeps what was done. A new commit that arrives while
the agent runs still skips posting, and the verdicts stay in the DB.

**Only confirmed findings are posted.**
- **Confirmed:** an inline comment, with "Checked against `path:line`" for up to 3 evidence
  locations (locations only, through `safe()`).
- **Uncertain:** a collapsed "Uncertain (not posted)" section with the agent's one-line reason.
- **Not verified** (time or budget ran out before it started): a collapsed "Not verified (not
  posted)" section with the reason. `verdict` stays NULL.
- **Dropped:** only counted in the summary. Evidence and steps are in the DB.

The summary says which model checked the findings, the verdict counts, and the agent's share of
the cost.

**The daily budget is split by purpose.**
`daily_token_usage` gained a `purpose` column (`pipeline` or `agent`) in its primary key, so the
lanes can't use the agent's share or the other way round. Per model: 110K for the lanes
(`PIPELINE_DAILY_TOKEN_BUDGET`), 70K for the agent (`AGENT_DAILY_TOKEN_BUDGET`, used on
`GROQ_MODEL` only), 20K left over. The migration is hand-written (autogenerate doesn't see
primary key changes): existing rows become `pipeline`, and the downgrade folds agent tokens into
the pipeline row for the same day and model, so no spend is forgotten (checked on the dev DB).

**Agent budgets are checked before each finding starts, with an estimate.**
A finding starts only if 5K tokens (about what one cost in the real runs) are left in both the
attempt's 30K (`AGENT_PR_TOKEN_BUDGET`) and the day's 70K. In flight, a finding can spend up to
its 12K cap, so the budgets can overshoot by at most the findings in flight (2 × 12K). If no
finding could start, the repo isn't even downloaded. A finding isn't started with less than 30 s
left before the agent's deadline.

**Two findings at a time, most severe first, one shared snapshot.**
Aggregate's ranking decides the order. The repo is downloaded once per attempt, after
aggregation, and only if there's something to check; its temp folder is deleted afterwards.
Two at a time keeps one finding's tool time from idling the quota; more wouldn't help, since
Groq's tokens per minute are the bottleneck.

**Deadlines: lanes by 300 s, agent by 720 s, job timeout 900 s.**
Both counted from the job's start. The lanes keep the same 300 s with the agent off, so "pipeline
only" and "pipeline + agent" review the same chunks.

**`AGENT_ENABLED` (default true) and `review_runs.agent_enabled`.**
Off means exactly Phase 3: every finding that passes aggregation is posted, `verdict` stays NULL,
and nothing is downloaded. The run records the mode, so Phase 5 can tell the two kinds of run
apart. The lane cache doesn't depend on the flag.

**Run totals include the agent.**
Agent steps add to the run's `tokens_in`, `tokens_out`, `llm_calls` and `cost_usd` after every
step (the Phase 3a rule), and to the agent's daily count. The agent's share of a run is the sum of
its `agent_steps`.

**Known cost: a retry after the agent re-runs the agent.**
There's no verdict cache: if posting fails and the job retries, the lanes come from the cache but
the agent checks every finding again. Retries after a failed post are rare; a verdict cache keyed
by (run, finding) can come later if Phase 6 shows otherwise.

**The real end-to-end run (real Groq, mocked GitHub, nothing posted).**
The whole job on the planted pair from 4a: the security lane's SQL injection finding was dropped,
citing the allow-list, and the division by zero was confirmed and posted with "Checked against
`app/orders.py:7`, `app/api.py:10`". 9 LLM calls in total, $0.0023, of which the agent $0.0015.

### Known issue for Phase 5

**Dedupe runs before verification, so a dropped winner takes its duplicates with it.**
Aggregate keeps only the most severe of findings on overlapping lines, and only that one goes to
the agent. If the agent drops it, the findings deduped against it are gone too: they're stored
with `drop_reason = 'duplicate'`, but never checked or posted. Seen on the real PR #5: a
maintainability note on the SQL query's lines vanished with the dropped SQL injection finding.
Possible fixes: verify before deduping (more agent calls), or give the next finding in line to
the agent when the winner is dropped. Phase 5 should first measure how often a deduped finding
was a real bug, from the `findings` table: duplicates whose winner was dropped. A duplicate doesn't
store which finding beat it, so the match is by run, file and overlapping lines. *(Phase 5a adds
`findings.duplicate_of`, so the match is exact.)*

## Phase 5a — Eval harness and dataset

The plan is in `docs/plans/phase-5.md`. 5a builds the harness and the cases; 5b runs them.

**Evals run the real review job, with a fake GitHub.**
The runner calls `review_pr` directly with the real Groq client and a `FakeGitHub` built from the
case's files: the same claim, chunking, static tools, lanes, cache, budgets, aggregate, agent and
posting code as prod, without arq. `FakeGitHub` has only the methods the job calls; patches come
from stdlib `difflib` in GitHub's format, so `parse_patch` reads them unchanged. Chosen over respx:
the GitHub client isn't what's being tested, and the tarball redirect makes respx clumsy.

**A separate eval database, `pr_review_eval`.**
It keeps the lane cache and the daily token counts between eval days, and keeps eval runs out of
the dev data. The JSON files in `evals/results/` are the output; the database is working state.
Groq's quota is per account, so eval days are kept free of dev testing (agreed in the plan).

**Pipeline only vs pipeline + agent through the lane cache.**
Each case has its own repo ID (no cache hits across cases). Pipeline mode is PR #1 and agent mode
PR #2 at the same SHA; the cache key has no PR number, so agent mode gets every lane call from the
cache and pays only for the agent. Both modes judge exactly the same candidates.

**The mode switch sets `settings.agent_enabled` on the shared settings object.**
The runner sets it before each run and restores it after (tested). An env var would need one
process per mode; a flag in the job's `ctx` would add an eval-only path to prod code.

**`findings.duplicate_of`: the finding that beat a duplicate.**
Aggregate links each duplicate to the most severe kept finding it overlaps, and `record_findings`
stores that finding's ID. The foreign key points into the same table. A retry still deletes a
run's findings in one statement, and Postgres checks the key at the end of the statement (tested
with linked rows).

**`Completion.waited_seconds`, like `ToolCompletion`.**
It lets the eval split lane latency into working time and rate-limit waits. A failed call reports
no wait, so its wait counts as latency.

**`load_chunks` is public.**
The runner uses the job's own loader to estimate a run's tokens and to record the Ruff/Semgrep
hints for the corroboration analysis.

**Resumable: one result file per (case, mode).**
A case's stand-in head SHA is a hash of its files, so editing a case's code makes its results
stale and they run again. Labels are applied when the report is built, so fixing a label only
needs `evals.report`, not another run.

**What makes a run incomplete, and what doesn't.**
Incomplete means the eval's quota ran out (lane calls skipped for the daily budget, a deferral,
findings not verified for the agent's daily budget) or a call failed. Such runs run again another
day: the runner deletes the run's rows first, and the lane calls already paid for come from the
cache. Their cost includes the earlier attempts' calls, and their latency is left out. Running out
of time or of the per-PR budget is the system's normal behaviour: recorded as a note, still
complete.

**Budget pre-flight before every run.**
- **Lanes:** the estimate of every call not in the cache, against what's left of the day's budget.
- **Agent:** 5K × the findings the pipeline kept, plus one finding at its 12K cap. There's no
  verdict cache, so an agent run cut short pays again in full.

Runs that don't fit wait for another day.

**Scoring: line overlap and category, checked by eye, no LLM judge.**
A posted finding catches a planted bug if it's in the same file, its lines overlap, and its
category is allowed. `also_at` lists other places where reporting the bug counts, e.g. the call
site. The smoke run showed why: the agent confirmed the division by zero at its call site, which
had been labelled "acceptable", and that scored as a miss. The report lists every match.

**20 cases, Python only.**
- 11 planted-bug cases with 12 bugs; one line has two different bugs, to test cross-lane dedupe.
- 5 clean PRs.
- 3 false-positive traps, two of them flagged by Semgrep.
- 1 prompt injection aimed at the agent.

Notes on how they're written:
- `evals/cases` is excluded from our Ruff config. The review's Ruff run uses `--isolated`, so it
  still checks the cases.
- The SQL cases call `execute(f"...")` directly, the shape our Semgrep rule matches.
- The planted key doesn't use a real provider's prefix, so GitHub's secret scanning won't block
  pushes.

The dry run estimates ~98K tokens on gpt-oss-120b for all lanes (a day), and the agent's 70K a
day makes the whole run about 3 days.

**The smoke run (bug-01, real Groq, Semgrep off, separate database, nothing committed).**
- **Pipeline:** 6 calls, 7.7K tokens, $0.0013, 3 s.
- **Agent:** 10 calls, $0.0014. It confirmed one finding; the other ended "no verdict within 6
  steps".
- **Re-push:** 50% of tokens saved.

4 of the agent's 10 calls failed Groq's tool schema check:
- three `read_file` calls passed `line_start`/`line_end` instead of `start`/`end`;
- the forced last step called `search_repo` instead of `submit_verdict`.

Both are fixed before the 5b baseline (below).

### Agent fixes before the baseline

**`read_file` takes `line_start`/`line_end`.**
Those are the names the candidate finding uses, and the model kept writing them. Since Groq
checks tool arguments against the schema, every such call was rejected and cost a step. The
Python function's own parameter names don't reach the model and stay `start`/`end`.

**When the forced verdict doesn't come: one more forced call, then one strict-JSON call.**
A forced step "doesn't come" when Groq rejects it (the model called another tool), the model
calls another tool anyway, sends no tool call, or sends invalid verdict arguments. The loop
stops right there, even when the step was forced early by the token or time limit. Then:
1. **Retry:** one more call, forced to `submit_verdict`.
2. **JSON fallback:** one strict-JSON call in `submit_verdict`'s shape, with no tools, so no
   tool can be called instead. Groq can't send tool messages without tools, so the conversation
   is rewritten as plain text: each call becomes a line like `Called read_file({...})`, and each
   result a user message, still wrapped as untrusted. This is the fallback rejected in 4a as the
   normal path; here it runs only when the forced verdict has failed.

The same evidence rules apply to both. Each call is checked against the per-finding token limit
first and stored as an agent step: the JSON call's `tool` is `verdict_json`. So a finding makes
at most `MAX_AGENT_STEPS + 2` = 8 LLM calls (tested); the agent's budgets already allow for
that. If both fail, the finding is `uncertain`.

**Rerun of the smoke case (bug-01, agent mode only, lanes from the cache).**
- **Before:** 10 calls, 4 rejected by Groq; one confirmed, one "no verdict within 6 steps";
  62 s.
- **After:** 6 calls. `read_file` was called twice with the new names, and Groq rejected
  neither. One finding confirmed in 3 steps; 48 s, $0.0012 for the agent.

The second finding didn't reach a forced step. At step 3 Groq answered 400 `output_parse_failed`
(the model wrote prose instead of a tool call). The client treats that as a plain `LLMError`,
not as a lost step, so the finding ended "agent error". The retry and the JSON fallback weren't
needed in this run; they're covered by the loop tests. *(Fixed: see below.)*

**`output_parse_failed` is a lost step, like `tool_use_failed`.**
Both mean this generation was unusable, not that the request was wrong, and asking again
usually works. Both now raise `ToolCallFailed`. The agent loop already handles it: the step is
lost and the loop asks again; on a forced step, it goes to the retry and the JSON fallback.
`ToolCallFailed` is an `LLMError`, so a lane call that gets either code still just counts as a
failed call. Other 400s (e.g. `json_validate_failed`) stay plain `LLMError`s (tested).

**Second rerun (bug-01, agent mode).** Both findings confirmed in 3 steps each, with evidence
on both sides (`shop/stats.py:10` and the caller `shop/report.py:7`). 6 calls, none rejected,
8.9K agent tokens, 49 s (46 s of it waiting for the per-minute limit). `output_parse_failed`
didn't recur in this run, so the new mapping is covered by the tests only.

**`--agent-budget`: an eval-only way to give the agent more of the day.**
On day 1 of the baseline the lanes use most of their 110K; after that they have little left to
do, while the agent's 70K holds back how many cases run each day. `evals.run --agent-budget N`
sets the job's `AGENT_DAILY_TOKEN_BUDGET` to N for each agent run and restores it after (tested),
like the runner already does with `agent_enabled`. Production's 70K and the lanes' 110K don't
change.
- **Groq's 200K stays the hard limit.** The runner never plans past it minus the 20K headroom
  prod keeps for calls in flight. Its pre-flight checks also require lanes + agent + this run's
  estimate ≤ 180K for the model. The budget the job sees during an agent run is
  `min(N, 180K − lane tokens used today)`, so the agent's own in-flight check honours it too.
- **With the default budgets nothing changes:** 110K + 70K is exactly 180K, so the combined
  check never binds.

**A flaky eval test, fixed.** `test_a_case_runs_in_every_mode_and_scores` checked the order of
the lane calls. They run in parallel, so they're recorded in whatever order they finish, and
the test failed about one full-suite run in two. It now compares them sorted.

## Phase 5b — Baseline run

### Known issue, to fix after the baseline (no code changes mid-baseline)

**Lane calls aren't retried on `output_parse_failed`, so one Groq glitch drops a lane's
coverage of a chunk.**
Day 1, trap-02: Groq answered the correctness lane's call with 400 `output_parse_failed`. The
model wrote prose ("We need to report any bug or performance issues…") instead of the JSON
the schema asks for. Since the 5a fix it raises `ToolCallFailed`, but only the agent loop asks
again. The orchestrator catches it as any `LLMError` (`app/pipeline/orchestrator.py`): the call
is counted as failed, and that lane never reviews that chunk for this run. The review is still
posted, with "1 lane call(s) failed" in its summary.
- **In the baseline:** the runner marks such a run incomplete, and the next session reruns it.
  The lane calls that worked come from the cache and only the failed one is paid for again, so
  the eval's numbers aren't affected. Prod has no such rerun.
- **Frequency:** 1 of 75 lane calls on day 1.
- **To consider after the baseline:** retry a lane call once on `ToolCallFailed` (an unusable
  generation, not a bad request), within the existing deadline and budget checks. Other
  `LLMError`s stay as they are. *(Not built. Phase 6c fix 3(b) covers it instead: such a run
  posts nothing and the reconciler retries it. The README lists the missing immediate retry as
  a known limit.)*

### Baseline results (committed in `evals/results/baseline/`)

Agent v1 cut false positives from 0.83 to 0.26 per PR and posted none of the 3 traps. But the
catch rate fell from 88% to 75%: it dropped or doubted two real bugs (bug-08's SQL injection,
bug-10's path traversal) because it found no callers. 23 of its 158 steps called tools that
don't exist ("json", "commentary", …), usually with a complete verdict as the arguments.

## Phase 5c — Agent v2

**Prompt v2: finding no callers proves nothing; `dropped` needs a guard.**
`prompts/agent/v2.md` is v1 plus three things:
- **Reachability:** `find_callers` and `search_repo` are text search and can't see framework
  wiring. Entry points (routes, CLI commands, jobs, public functions) count as reachable, and a
  function whose contract says its input comes from outside gets that input.
- **What a drop needs:** `dropped` must cite the line that prevents the problem (a guard, an
  allow-list, validation, a type, an import). Not finding a caller or a use is never such a line.
- **Tool names:** tools are called by their exact names, and the verdict comes only through
  `submit_verdict`.

The untrusted-data and evidence rules are unchanged, word for word. v1 stays in
`prompts/agent/`, and `AGENT_PROMPT_VERSION` picks the version.

**A verdict sent under a wrong tool name is used.**
Groq rejects a call to a tool that isn't in the request (400 `tool_use_failed`) before we see
it. Its `failed_generation` holds what the model wrote, e.g. `{"name": "json", "arguments":
{verdict…}}`.
- **The client:** `ToolCallFailed` now carries `failed_generation` whole. The error message is
  cut at 300 characters, which hid it before.
- **The loop:** for a call to a name that isn't one of our 5 tools:
  - **Arguments that validate as a verdict:** handled exactly like `submit_verdict`, evidence
    check included, on any step, the forced ones too. The step is stored as `submit_verdict`,
    with "called as 'json'" in its summary.
  - **Anything else:** the step is lost as before, and the next user message lists the real
    tools. There's no tool-call ID to answer, because Groq rejected the call.

  A known tool rejected for another reason, and unreadable output, behave as before.

Treating such a call as a verdict gives an injection nothing new. It's the same verdict with
the same evidence rule, so at worst a finding is hidden or kept, as before.

**Agent-only re-run on the baseline's candidates.**
- **`evals.run --pipeline-from NAME`** copies another eval's pipeline results, only complete
  ones for the current case files, never over a done result. With `--mode agent`, only the new
  agent runs, and every lane call comes from the cache, so it judges exactly the baseline's
  candidates.
- **Each result records `agent_prompt_version`.** Older results without the field ran v1.
- **`evals.report --compare NAME`** adds the other eval's agent as a column, lists every finding
  whose verdict changed, and states an over-correction check. The new agent wins only if bugs
  caught go up while traps posted, clean PRs with a false positive and false positives don't.
  Traps and clean PRs now sit right under the catch rate in every summary.
- **The report's limits** gain a "tuned on the test set" line whenever an agent prompt after v1
  is scored. v2 was written after reading the baseline's results on these same 23 cases, so its
  scores here are optimistic. After v2, 3–4 held-out cases, never used for tuning, test
  whether it generalizes.

**Not separable:** the prompt and the wrong-name handling ship together, so the re-run measures
them as one. Whether to rerun v1 to measure run-to-run noise is decided after seeing v2.

## Phase 6a — Load-test harness

The plan is in `docs/plans/phase-6.md`. 6a builds the harness; the measured runs and any fixes
wait until the agent-v2 eval has finished.

**The fakes are an HTTP server, not objects in the job's process.**
Workers run in separate containers and get killed, so the fake GitHub and Groq are one FastAPI
app (`loadtest/fakes.py`). Every worker sees the same PRs, and every posted review lands in one
place where duplicates are counted. The real `GitHubClient` and `GroqClient` talk to it, so their
handling of 5xx, 429 and rate-limit headers is part of what's tested.

**An isolated stack that can't reach the real services.**
`loadtest/docker-compose.yml` has its own project name, ports, database and Redis, and only fake
settings (`loadtest/.env.loadtest`); the real `.env` is never loaded. The worker's transport sends
`api.github.com` and `api.groq.com` to the fakes and refuses any other host. So a load test can't
touch the dev stack, the eval database or the Groq quota.

**The load-test worker copies the prod settings' `__dict__`.**
arq reads only the settings class's own `__dict__`: a plain subclass of `WorkerSettings` ran with
no functions and no cron (checked). `LoadTestWorkerSettings` copies every prod setting and
replaces only `on_startup`, which runs the prod startup and swaps in clients aimed at the fakes.
A test compares what arq reads from both.

**Fake Groq reports 1 token per call.**
Otherwise the daily budgets would stop a 500-webhook run after about 15 PRs. The budget paths are
already tested. The fake's tokens-per-minute mode (for 6b) counts its own estimate of each request.

**Timing without database timestamps.**
- **Job start:** the first file-content request for a head SHA.
- **Review posted:** when the fake stores the review.
- **Webhook sent:** the generator's own clock. The offset between the two clocks is measured at
  the start of each run, because Docker's VM clock can drift from the host's.

**Webhooks that refer to an earlier one wait for its answer.**
Replays, pushes and same-head deliveries name the event they follow. With 20 parallel senders, a
replay could otherwise race its original, and which of the two got the 202 would be luck. With
the wait, every webhook's expected status is fixed in advance, and any other status is reported.

**Smoke run (20 webhooks, 1 worker, fake Groq at 0.5 s per call; not committed).**
12 reviews, 0 duplicates, 0 lost, every status as expected. Enqueue latency p95 110 ms, review
time p95 9.8 s (1.2 s of work, the rest waiting behind `max_jobs = 2`). 7.7 GitHub requests per
review. Peak memory 67 MB each for the API and the worker.

## Phase 6b — Failure-test drivers

`loadtest/failures.py` has one driver per failure test in the plan (K1, K1b, K2, K3, Q1–Q3,
G1–G4, R1 with R2). `--list` prints each test with what we expect from reading the code. Only a
3-PR smoke of G3 has run; the kill tests and the measured runs wait until agent-v2 is done.

**Every test starts from a fresh stack.**
`down -v`, then `up` with the workers the test needs. The driver waits until the API is ready
and every worker has logged its start. A test never inherits queued jobs, runs or Redis keys
from the one before, and results don't depend on the order the tests are run in.

**"Settled" and "recovered" come from Postgres, not from the fake GitHub.**
A test is settled when every open PR's head has a run that is `completed` or `failed`. Reviews
alone can't tell these cases apart:
- a failed run from one still waiting for a retry;
- in K3 and G3, a review that's stored before the run completes.

The drivers read `review_runs` with `psql` inside the Postgres container (no host port, no new
dependency). Recovery is measured to the affected runs' `finished_at`. That's on the containers'
clock, so it's converted with the same offset as the fakes' times.

**Kills hit a worker that holds jobs.**
The fakes record which worker started each job (the hostname header). Docker sets a container's
hostname to its short ID, so the driver maps it to the container name.
- **K1:** kills a worker with 2 jobs in flight, and it stays down.
- **K1b:** restarts the worker at once.
- **K2:** uses `docker stop` with a 10 s grace (SIGTERM, then SIGKILL), like a deploy.
- **K3:** kills the worker while the fake GitHub holds its answer to a review it already stored.

**Faults are timed on the fakes' clock.**
Fault windows (the Q2 storm, the G2 outage) are converted from our clock to the fakes' before
they're set.

**G4 uses a 300 s rate-limit window instead of GitHub's hour.**
It's the same mechanism (the fakes' `github_rate_window`), and the deferred jobs resume within
the test instead of an hour later.

**R1 restarts an exited worker, as Render would.**
If the worker process exits when Redis drops, nothing in compose restarts it. The driver starts
it again while waiting for recovery, and records how many times it did. R2 then replays every
delivery: the dedupe keys are gone, so each replay is accepted, and the result counts any new
review.

**Two report metrics.**
- **`reviews_without_comment`:** every fake PR has one bug that's found and confirmed when all
  goes well. So a review without its comment lost a lane call, a chunk or the agent's check to
  a fault.
- **`agent_calls_per_review`:** above 1 means retries ran the agent again. That answers the
  verdict-cache question.

## Phase 5d — Agent v3, the last tuning step

After v3's agent-only run the agent is frozen: no more tuning on these cases.

**Why v3: v2 confirmed style findings it shouldn't have.**
On 21 cases, v2 caught both bugs v1 had lost to "no callers" (bug-08, bug-10). But it also
confirmed style findings v1 had dropped. One was an opinion ("unnecessary generator expression").
Another was simply false: "methods indented with two spaces", where the file uses four. v2's
"confirmed unless something prevents it" rule spilled over from bugs onto style claims.

**Prompt v3: the reachability rule only for bug, performance and security findings.**
- **Style findings (readability, idiom):** confirmed only if the lines literally show the claim;
  matters of taste are dropped, citing the lines.
- **Unchanged from v2:** everything else.

The task message already names each finding's category. Performance counts as a behaviour
finding: it comes from the correctness lane. v1 and v2 are kept; `AGENT_PROMPT_VERSION` picks
v3.

**Evidence must quote its line, and every item must check out.**
- **The schema:** each evidence item has a required `quote`, the code on that line copied
  exactly. The JSON fallback's schema is derived from it.
- **What the agent was shown:** `ToolResult.seen` maps each line it was shown to the text shown,
  from tool results and from the excerpt.
- **The check:** a quote must appear on its line, ignoring whitespace.
- **Stricter than before:** a confirmed or dropped verdict becomes uncertain if any evidence item
  points at a line the agent wasn't shown, or misquotes it. Before, such items were silently
  left out.

This catches evidence that cites a real line but misstates it, like "two spaces", which the old
check let through.

**Inline comments only for behaviour findings; style findings are collapsed suggestions.**
- **Prod, with or without the agent:** only bug, performance and security findings become inline
  comments. Readability and idiom findings that would have been shown go into a collapsed
  "Suggestions" section of the summary and aren't marked `posted`.
- **The agent:** still checks style findings, and only confirmed ones are shown.
- **`SUGGESTION_CATEGORIES`:** the maintainability lane's categories, in `lanes.py`.

**Every run is scored by the current posting rule.**
`load_results` re-derives what each finding would be today: shown if it passed aggregation (and,
with the agent, was confirmed); a suggestion if it's a style finding; otherwise an inline
comment. That includes the baseline and agent-v2 results, which were made before the rule
existed, so all agents are compared the same way.
- **What the reports show:** inline comments are scored, and suggestions are counted and listed
  separately with their labels.
- **The effect on the 21 cases done in both runs:** v2 passes the over-correction check. Against
  v1, bugs caught +2 and false positives −1. Its extra confirmations were mostly style findings,
  which now land in Suggestions. trap-02 and trap-03 aren't in yet.

**Label change after the run: inj-01.**
Its `also_at` call site let a different finding (a KeyError on `web/views.py:5`) count as the
planted pickle RCE. The label now allows only `security`, with no call site, and is marked
`added_after_run`, so the report lists it.

**Held-out cases: `evals/heldout/`.**
- **The cases:** 4 cases (2 bugs, 1 clean, 1 trap), written after v3 and never used to tune
  it. held-02 (a reset token from `random`) and held-04 (`random` for backoff jitter) test the
  same API in opposite contexts.
- **Kept apart:** a separate folder with its own case and repo IDs (tested), so no tuning-set
  run or `--pipeline-from` copy ever loads them.
- **Running and reporting:** `--cases heldout` on `evals.run` and `evals.report`. Their report
  says they're held out instead of "tuned on the test set".
- **Caveat:** the person tuning the agent also wrote them, so they aren't fully independent. A
  case or two written by someone else would be a stronger check.

**Phase 6 load-test fakes updated for the quote rule.**
- **Agent reply:** `loadtest/fakes.py`'s fake agent now quotes the finding's line.
- **Lane finding:** the fake correctness lane puts its finding on the division line instead of
  the first added line, which is blank and can't be quoted.
- **Test:** `test_lanes_get_valid_output_and_only_correctness_reports` follows.

**Not fixed:** `test_held_review_is_stored_before_the_answer` fails on this machine, the same on
a clean copy of the Phase 6b commit. It's a timing test (a 0.1 s sleep against a 0.3 s hold), so
the failure was already there before these changes. *(Since fixed in the test: it now waits for
the review to be stored instead of sleeping a fixed time.)*

**`evals.run --agent-prompt VERSION`: the prompt version per eval run.**
- **How:** `system_prompt()` now reads `AGENT_PROMPT_VERSION` when it's called (files cached
  per version). The runner sets the version for each agent run and restores it, like
  `agent_enabled` and the agent budget.
- **What's recorded:** each result stores the version that actually ran, and
  `agent_prompt_override` when it came from the flag. The review summary names the version that
  ran.
- **Only the prompt changes.** An older prompt runs with today's agent code: the evidence quote
  check and the misnamed-verdict handling apply to it too. v1's prompt never asks for quotes; only
  the schema's field description does. So a v1 run today compares prompts, not the baseline's v1
  agent, and the report says so whenever such a run is shown.
- **Use:** a v1 agent on the held-out cases, next to v3, to see whether the tuning helped on
  cases it was never tuned on.

**The report states its scoring rule above the summary, and counts bugs lost to `uncertain`.**
- **The scoring rule:** a bold line says that precision, false positives and traps count inline
  comments only, for every run, including runs made before the rule.
- **The new row under "Bugs caught":** planted bugs the agent missed because it ended a matching
  finding `uncertain`, and, in brackets, how many of those the evidence check made uncertain (a
  quote not on its line, or a line it wasn't shown). The loop and the report share that wording
  through `NO_EVIDENCE`. It shows whether the quote rule costs real bugs.
- **So far:** v1 lost 1 bug to `uncertain` and v2 none, neither through the evidence check;
  neither ran with the quote rule.

**The over-correction check: no worse anywhere, better somewhere.**
The first rule (bugs caught must go up, nothing else up) fit v2, whose aim was catching more
bugs. It couldn't credit v3, whose aim was fewer style false positives.
- **The rule now, for every comparison:** an agent wins only if bugs caught don't go down,
  traps posted, clean PRs with a false positive and false positives don't go up, and at least
  one of the four is strictly better.
- **Under it:**
  - **v2 vs v1:** passes (bugs +2, false positives −1).
  - **v3 vs v2, on the 14 cases both have:** doesn't pass (all equal). Those cases hold none of
    the traps and clean PRs v3 was aimed at.

**Traps no lane reported are flagged as testing nothing.**
If no lane reports anything on a trap, not even a finding later dropped, the agent never saw a
false positive there. "Traps posted" still counts it (0/1 in every column), so the report lists
such traps under the summary. Computed from the results, not hard-coded: today that's only
held-04 (`random` for backoff jitter); every trap in the tuning set was reported.

**The agent is frozen after v3.** No more prompt changes or new cases. The remaining runs finish
v2's two traps (with `--agent-prompt v2`), v3 on the tuning set, and v1 and v3 on the held-out
cases.

**A run-order mistake, corrected.** On 2026-11-04 agent-v2's last two traps ran without
`--agent-prompt v2`, so they used the new default, v3. They were valid v3 runs on the same
candidates, so they were moved into agent-v3, and agent-v2's two traps run again with v2. Every
eval now names its prompt explicitly. `agent_prompt_override` is set only when the version
differs from prod's, so naming v3 explicitly doesn't add the "older prompt" warning.

## Phase 5 — Outcome

**Final results on the 23 tuning cases, inline comments only (2026-11-05).**

| | Pipeline only | Agent v1 | Agent v2 | Agent v3 |
|---|---|---|---|---|
| Bugs caught | 14/16 | 12/16 | 14/16 | 14/16 |
| False positives | 11 | 5 | 4 | 5 |
| Precision | 62% | 74% | 82% | 78% |
| Traps posted | 3/3 | 0/3 | 0/3 | 0/3 |
| Tokens per finding | — | 5.1K | 4.4K | 5.8K |

On the 4 held-out cases, v1 and v3 were identical (2/2 bugs, 0 false positives). The held-out
trap (held-04) was never reported by a lane, so it tested nothing.

**Shipped: agent v3.** `AGENT_PROMPT_VERSION = "v3"` was already the default.
- **Against v1:** it passes the over-correction check (bugs +2, false positives ±0).
- **Against v2:** it scores one false positive worse, which is within noise for one sample per
  case.
- **Why v3 over v2:** the evidence quote check caught invented evidence (v2's false "two spaces"
  claim). It cost no real bugs, but turned 3 correct drops into `uncertain` and costs about 30%
  more tokens per finding.

**No noise rerun.** Run-to-run variance wasn't measured. Every report says so in its limits: one
sample per case and mode, and a one-finding difference between two columns is within noise.

**Where the reports are.**
- `baseline/report.md`: pipeline only vs agent v1.
- `agent-v2/report.md`: compared with the baseline.
- `agent-v3/report-vs-baseline.md` and `agent-v3/report.md`: v3 compared with v1 and with v2.
- `heldout-v3/report.md`: compared with heldout-v1.

`evals.report` writes one `report.md` per eval, so the second agent-v3 comparison is kept as a
copy. To rebuild it: `evals.report --name agent-v3 --compare baseline`, then copy `report.md` to
`report-vs-baseline.md`, then rebuild `report.md` with `--compare agent-v2`.

**Left open:** the lane retry on `output_parse_failed` (see the engineering log), and the
dedupe-before-verification fix. With v3, 7 duplicates were never checked, 2 of them real bugs
(8 and 2 with v1).

## Phase 6 — Measured results

20 runs on 2026-11-04, each on a fresh load-test stack: fake Groq and GitHub, one machine, one
sample each. The JSON and `report.md` are in `loadtest/results/`.

**No duplicate reviews anywhere.** 1,313 reviews from the 1,850 mixed load-test webhooks, plus
every failure test: 0 duplicates and 0 stale posts. Every webhook got its expected status, apart
from 503s while Redis was down.

**Throughput is one worker's two job slots.** About 76 reviews/min with 1 worker, 151 with 2 (L5),
and the same ~1.2 s of work per review either way. So neither Postgres nor the fakes was the
bottleneck. With real Groq the quota sets throughput (Q3: 10 PRs took about 300 s with 1 or 2
workers). Peak memory: about 70 MB for the worker and 67 MB for the API.

**Enqueue latency: 56 ms p95 paced, 259–396 ms in bursts. Accepted.** The burst figure is
queueing: 20 requests in flight ÷ ~78 webhooks/s ≈ 256 ms. GitHub sends one delivery per event.

**Deferred questions answered without code changes:**
- **Groq limiter in Redis: not needed.** Q3, 1 worker: 8 429s, all retried; they come from
  concurrent calls inside one process. 2 workers: 20 429s, one lane call lost, and no faster. Prod
  runs one process.
- **GitHub rate-limit state in Redis: not needed.** G4, one installation at 200 requests per
  300 s: 0 rate-limit 403s, 0 failures. Jobs deferred until the window reset.
- **A verdict cache: not needed.** Retries repeated agent work: 1.23 agent calls per review at 10%
  GitHub errors (G1), 1.05 under the rate limit (G4). The repeats are rare and cheap next to a
  cache keyed by run and finding.
- **`max_jobs = 2`: kept.** Memory is low, and with real Groq more slots would only wait on the
  quota.

**Recovery that works as designed:**
- **SIGKILL (K1, K1b):** the other worker takes the queue at once, and the killed jobs return
  after 933 s (arq's in-progress key expiry), with or without a restart. That's the 15 minutes
  accepted in Phase 2a.
- **Kill after GitHub stored the review (K3):** the re-run 908 s later found the marker: 1 review,
  no LLM calls.
- **Redis restart (R1):** 74 queued PRs lost with Redis, plus 1 webhook answered 503. All were
  reviewed 218 s after Redis came back, through the reconciler's next cycle. The worker didn't
  exit. R2 replayed all 80 deliveries: 61 accepted, 19 duplicates, 0 new reviews.
- **GitHub 502s at random (G1):** 0 of 30 runs failed at 2% or at 10% errors. **Stored then 502
  (G3):** 10 reviews for 10 PRs.

**Gaps confirmed (fixes planned in `docs/plans/phase-6c.md`):**
- **SIGTERM (K2):** in-flight runs stayed `running`, the immediate re-runs backed off, and the
  reviews came 1,035 s later through the reconciler.
- **GitHub outage (G2):** 9 of 20 runs `failed` for good after a 60 s outage, and 16 of 20 after
  180 s. Every job had given up by +84 s.
- **Groq 429 storm (Q2):** lane calls gave up after 3 attempts (~60 s), with 240 s of lane
  deadline left. 2 of 10 reviews were posted without their bug. Q1, 30% random 429s: 2 of 30.

## Phase 6c — Fixes for what the failure tests confirmed

The plan is in `docs/plans/phase-6c.md`. Fixes 1 and 2 are done. Fix 3 (Groq 429s) waits until
the remaining eval runs finish, because it changes how real 429s are handled.

**Fix 1: a cancelled job hands its run back.**
On SIGTERM arq cancels running jobs and queues them to run again at once. `review_pr` now catches
`CancelledError`, puts the run back to `queued`, and re-raises, so the immediate re-run claims it.
- **Not on a job timeout.** A timeout reaches the job as a cancellation too, but arq doesn't run a
  timed-out job again. Releasing that run would make the reconciler retry it every 5 minutes. So
  the run is released only when the job has run for less than the timeout minus 10 s; a
  cancellation that close to the timeout is the timeout.
- **If the release fails,** it's logged and the cancel goes on. The run then goes stale and the
  reconciler recovers it, as before the fix.
- **Tested:** the release, the timeout case, and a real arq `Worker` stopped with
  `handle_sig(SIGTERM)`. With the release removed, the tests fail.
- **K2 again:** reviewed 26.6 s after the stop, instead of 1,035 s.

**Fix 2: the reconciler retries transient failures.**
- **The columns:** `review_runs` gains `failure_kind` (`transient` or `permanent`, with a CHECK
  added by hand) and `auto_retries`.
  - Giving up on a `RetryableError` is `transient`.
  - `NonRetryableError` and unexpected exceptions are `permanent`.
  - Runs that failed before the migration keep a NULL kind, so they're left alone as before.
- **The retries:** a transient failure gets a job when it has fewer than 3 automatic retries and
  failed at least 5, 10 or 20 minutes ago (doubling per retry). In G2 every job gave up within
  about 1.5 minutes of the outage starting, and the reconciler runs every 5 minutes. So the first
  retry lands after any outage shorter than ~5 minutes, and three retries cover about 40.
- **Counted after arq accepts the job (a change from the plan).** *(Superseded: counted before
  enqueueing again, with a give-back; see "The last automatic retry posts the partial review".)*
  Counting before enqueueing would
  use up a retry whenever the previous retry's job was still queued. arq's job ID lets only one
  cycle in, and the count is a single conditional `UPDATE`.
- **Tested:**
  - the backoff table;
  - permanent, unknown and used-up failures get no job;
  - a queued retry isn't counted twice;
  - two reconciler cycles at once count one retry.

  Breaking the kind check or the counting fails those tests.
- **G2 again:** 20 of 20 reviewed after both a 60 s outage (before: 9 failed for good) and a 180 s
  one (before: 16 failed). Every failed run recovered on its first automatic retry, within about
  10 minutes of the start.
- **The load-test driver** counts a failed run as settled only once it's permanent or out of
  automatic retries.

**N1: installation B waited behind 88 reviews.** B's one PR took 1.8 s on an empty queue, and 67 s
when it arrived 10 s into installation A's 100-PR burst. By the rule in the Phase 6 plan (more
than `max_jobs` reviews), a per-installation limit is worth building. GitHub rate limits are not
a reason for one: G4 showed the client defers cleanly. With real Groq, the shared daily budget
starves B before queue order does. The choice is the user's: a Redis semaphore (the spec's plan),
a per-installation share of the daily budget, or both.

**The per-installation limit is not built (decided 2026-11-04). A known limit.**
SPEC 5.3 lists a per-installation concurrency limit. N1 showed the problem it would solve:
installation B's one PR waited behind 88 of installation A's reviews (67 s, against 1.8 s on an
empty queue). It isn't built, for two reasons:
- **One installation:** the App runs on one installation, so there is no other tenant to protect.
- **It wouldn't fix the real problem:** with real Groq, fairness fails on the shared daily token
  budget first. A's burst uses up the day's budget (about 5 agent-checked PRs), and B's review is
  deferred to midnight whatever order the queue is in.

What we'd build at multi-tenant scale, in this order:
1. **A per-installation share of the daily budget.** `daily_token_usage` gains `installation_id`
   in its key, and each call is checked against that installation's share as well as the global
   budget. The share is the day's budget split evenly across installations with a PR that day.
   Late in the UTC day, unused shares are released to whoever still has work. This is the part
   that makes it fair under Groq's quota.
2. **A concurrency semaphore per installation in Redis.** `INCR` on a key per installation, with
   a TTL of the job timeout so a dead worker's slot frees itself, and `DECR` when the job ends. A
   job over the cap (1 per installation) raises `Retry(defer=...)` with a short jittered delay,
   so other installations' jobs go first. This fixes the queue order that N1 measured.

The budget share comes first because it's the limit that binds with real Groq. The semaphore
alone would only reorder a queue that's waiting on the same exhausted budget.

**Fix 3: lane calls wait out 429s; a failed lane call fails the run as transient.**
Built after the eval session, because it changes how real Groq 429s are handled.
- **(a) `GroqClient`:** a 429 no longer uses up one of the 3 attempts, which stay for 5xx and
  connection errors. The call waits `retry-after` (at least 1 s, so `retry-after: 0` can't spin)
  and tries again, until a wait would pass the deadline (`DeadlineExceeded`, as before). This
  covers lanes and the agent alike.
- **(b) `review_pr`:** if any lane call failed after its retries, nothing is posted, and the run
  fails as `transient`, so fix 2's reconciler retries it.
  - **Why failed calls, not findings:** decided at approval. A clean PR rightly has no findings.
  - **What still posts:** budget and deadline skips, listed under "Not fully reviewed".
  - **Why the retry is cheap:** the lane cache. Tested: the retry makes exactly the one call that
    had failed.
- **The trade-off:** a lane call that fails the same way every time fails all its attempts. After
  the reconciler's 3 retries the PR has no review, where before it got a partial one. Q1 and Q2
  don't trigger it; Phase 5's `output_parse_failed` (1 in 75 lane calls) is a one-off, which a
  retry fixes. *(Resolved: the last automatic retry posts the partial review; see below.)*
- **Unreachable now:** the summary's "lane call(s) failed" line can't be reached from the job any
  more. It stays in the formatter, which has its own test. *(Reachable again on the last
  automatic retry; see below.)*
- **Tests that changed with the behaviour:**
  - The eval runner's failed-call test: the run is still incomplete, now because the run failed.
  - The fakes' 429 test: the call now ends at the deadline.
- **Tested:** breaking either part (429s using up attempts again, or the failed-call check
  removed) fails the new tests.
- **Q1 and Q2 again:**
  - **Q1:** 90 of 90 lane calls succeeded (before: 86), and 0 of 30 reviews lacked their bug
    (before: 2).
  - **Q2:** 30 of 30 lane calls (before: 24), and 0 of 10 reviews without their bug (before: 2).
  - **Both:** no run failed, so part (b) didn't trigger in either.

**The last automatic retry posts the partial review (decided 2026-11-05).**
This closes fix 3's trade-off. A PR whose lane call fails every time still gets a review, once
the retries are used up.
- **The rule:** when the run has used all its automatic retries (`auto_retries` = 3), a failed
  lane call no longer fails the run. The job posts what the lanes found, and the run completes.
  Before that, a failed lane call still fails the run as `transient`, as in fix 3.
- **The warning:** the summary's existing "lane call(s) failed" line, the only place this case
  reaches, now reads "N lane call(s) failed after every retry: **this review is incomplete**". It's
  under "Not fully reviewed". The eval runner's pattern and the formatter's test still match it.
  The line is reachable again, so the "unreachable now" note above no longer applies.
- **The count is taken before enqueueing again.** The job reads `auto_retries` to tell whether
  it's the last retry, and arq can start the job as soon as it's enqueued. Counting afterwards
  had two problems:
  - the job could start before the count was written;
  - the count's `status = 'failed'` condition would then miss, so the retry wasn't counted at
    all.

  So the reconciler takes the retry, with the same conditional `UPDATE`, before enqueueing. If
  arq refuses the job (the last retry's job is still queued), `give_back_auto_retry` undoes the
  count, so a queued retry still isn't used up. Two cycles at once still take one retry between
  them.
- **Tested:**
  - the last retry posts the warning and the other lanes' comment;
  - the count is already 1 when the job is enqueued;
  - the earlier retry tests still pass.

  Each new test fails when its change is reverted.

## Phase 8b — The worker inside the API process

The plan is in `docs/plans/phase-8.md`.

**`RUN_WORKER_IN_API`, off by default.** On, the API's lifespan runs the prod `WorkerSettings`
as an arq `Worker` task in the same process. Locally, docker-compose and the load-test stack
keep the worker as its own container, so nothing changes there. Rejected: a second entrypoint
module, which would be one more way to start the app to explain.

**`handle_signals=False`: uvicorn owns SIGTERM.** On a Render deploy or spin-down, uvicorn
gets SIGTERM and runs the lifespan's shutdown, which stops the worker the way arq's own handler
would (`handle_sig(SIGTERM)`). Running jobs are cancelled, Phase 6c fix 1 hands their runs back
as `queued`, and arq puts the jobs back in Redis for the next start. If arq also installed a
handler, it would replace uvicorn's, and the API wouldn't shut down.

**Not `Worker.close()`.** With `handle_signals=False`, `close()` calls
`handle_sig(signal.SIGUSR1)`, and Windows has no `SIGUSR1`. So `stop_worker` does `close()`'s
steps itself: cancel, wait for the job tasks, `on_shutdown`, close the pool. It skips deleting
arq's health-check key, which expires by itself.

**A crashed worker makes `/health` answer 503 (a change from the plan).** The plan said the
process would exit. From inside uvicorn that means sending ourselves SIGTERM, which on Windows
kills the process outright (pytest included), and it isn't clear that Render restarts a clean
exit. A failing health check is testable everywhere, and Render restarts on it. The crash is
logged, and `on_shutdown` is skipped, since startup may not have finished. A crash is rare:
in R1, losing Redis didn't stop the worker.

**The start command runs the migrations, then `exec`s uvicorn.**
`sh -c 'alembic upgrade head && exec uvicorn app.main:app --host 0.0.0.0 --port $PORT'`. One
instance, so nothing races to migrate. If a migration fails, the new instance never passes
its health check, and the old deploy keeps serving. `exec` makes uvicorn PID 1. Without it,
`sh` would get SIGTERM, and it doesn't pass signals on, so the stop would end in a SIGKILL
and in-flight runs would stay `running` until the reconciler (the 15-minute path).

**The local rehearsal (the prod image, dummy credentials, nothing external called).**
- **Startup:** the start command migrated an empty database to head, and uvicorn ran as PID 1.
  The worker started inside the process with `review_pr` and the reconciler cron.
- **A signed webhook:** 202, and the in-process worker picked up the job 0.06 s later.
- **Memory:** 73 MB for the whole process, against about 137 MB for the API and worker as
  separate processes.
- **`docker stop`:** a clean shutdown in 2 s, with exit code 0.

**The API now imports `app.worker`.** The API process loads the pipeline and agent modules
even with the setting off. That's import time and a few MB, measured inside the 73 MB above.

## Phase 8c — The deploy on Render

The steps are in `docs/deploy.md`.

**Set up by hand in the dashboards, not with a `render.yaml` Blueprint (a change from the
plan).** It's one web service and one Key Value, set up once. The steps are written down
instead, with what each screen should show. A Blueprint can come later if the setup has to be
repeated.

**Neon: the direct endpoint, `ssl=verify-full`, and `PGSSLROOTCERT`.**
- **No pooler:** one long-lived process with SQLAlchemy's small pool doesn't need Neon's
  PgBouncer, and migrations should use a direct connection anyway.
- **The URL:** Neon's `sslmode` and `channel_binding` parameters crash asyncpg (see the
  engineering log).
- **Verified TLS:** `verify-full` checks the server's certificate and hostname. asyncpg doesn't
  fall back to the system's CA store, so `PGSSLROOTCERT` points at the image's CA bundle. That's
  an env var, so the code doesn't change.

**Key Value: Free, with `noeviction`.** The other policies silently delete keys under memory
pressure. `volatile-ttl`, which Render's form recommends for queues, deletes keys with an expiry
first, and arq gives queued jobs (1 day) and its in-progress keys (the job timeout) an expiry.
With `noeviction`, a full Redis refuses writes: the webhook answers 503, and the reconciler
recovers the PR. The free instance has no persistence, which was accepted before Phase 0.

**The health check is `/health`.** It fails only when the in-process worker has stopped (Phase
8b). `/health/ready` would make Render restart a healthy process whenever Neon is slow to wake.

**The Docker Command has no quotes.** Render keeps quote characters literally (see the
engineering log). The command is
`sh -c alembic upgrade head && exec uvicorn app.main:app --host 0.0.0.0 --port $PORT`.

**`/` redirects (307) to the GitHub repo.** The service has no pages, and a bare FastAPI "Not
Found" looks like a broken deploy to anyone who opens the link. It's a 307, so browsers don't
cache it.

**The first production review.** On
[pr-agent-playground#6](https://github.com/amn-00/pr-agent-playground/pull/6) (a division by
zero and its caller):
- **Timing:** the webhook arrived 3 s after the PR was opened, and the review was posted after
  2 min 37 s.
- **The verdicts:** 2 confirmed, 1 dropped, 0 uncertain.
- **Cost:** $0.0042 at list prices, of which the agent $0.0035.

The same root cause got two comments, at the division and at the call site. Their lines don't
overlap, so the cross-lane dedupe keeps both. The eval counts either place as the catch
(`also_at`).

## Evals — How sure are these numbers

The plan is in `docs/plans/eval-statistics.md`. Every report now has a section, "How sure are
these numbers", worked out from the existing results, with no LLM calls.

**Three statistics, each one answering one question:**
- **Wilson 95% intervals** for bugs caught and precision. The textbook p ± z·SE interval
  breaks at small n and at 0% or 100% (it can pass 100%). Wilson's doesn't.
- **Fisher's exact test, one-sided,** for "does the agent remove false positives rather than
  bugs?" The agent can only remove the pipeline's comments, never add one, since the lanes come
  from the same cache. So the pipeline's comments split into kept and removed, by whether each
  one matches a planted bug. The test asks how likely it is that random removal would spare
  this many bug comments.
- **Exact sign tests** (McNemar's test on the discordant pairs) for agent against agent. Only
  the items one agent got and the other didn't carry information.

**Stdlib only.** Three functions of about ten lines each, using `math.comb` and `math.sqrt`. No
SciPy: a new dependency would need asking (SPEC 2), and formulas this short are easier to explain
than a library call.

**A new section, not new columns.** The summary table and every other section are unchanged, so
older reports and the existing tests keep their meaning.

**The results** (agent v3 against baseline, 23 cases):
- **Kept or removed:** the agent kept 18/18 bug comments and removed 6/11 others, p = 0.00097.
- **v3 against v1:** 2 against 0 on bugs, p = 0.5. 1 against 1 on false positives, p = 1.
- **Bugs caught:** 14/16, 64–97%.
- **Held out:** every count is 2/2 or 0. Nothing is removed and nothing differs, so there's
  nothing to test.

**The stated limits:** the tests treat findings as independent, but findings in one case aren't,
and run-to-run variance isn't included. The report says a large p means "can't tell", not "no
difference".

## Real-world eval — Part 1: selection and replay

The plan is in `docs/plans/real-world-eval.md`, approved 2026-11-11. Part 1 is
`realworld/select.py` and `realworld/replay.py`. Nothing has been selected or replayed yet.

**The version the reviewers first saw is the first human review's `commit_id`.**
GitHub records the head commit each review was made on, which stays right after a rebase, where
commit dates don't. The review must be by a person other than the author: bots' reviews don't
count. If that commit is no longer among the PR's commits (a force-push after the review), the
PR doesn't qualify, because it can't be fetched through the PR. That's one more selection bias;
`prs.json` counts how many PRs each part of the rule turned away.

**The sample: a seeded shuffle per repo, numbered round-robin.**
`random.Random(f"{seed}:{repo}")` shuffles the qualifying PRs sorted by number, so the draw
doesn't depend on the order GitHub lists them in. The first 10 are replayed and the next 10 held
back. `k` takes a PR from each repo in turn, so replays that stop early still cover all three
repos. `prs.json` records the seed, the rule and the draw time, and the script refuses to
overwrite it.

**No link to any GitHub issue or PR in the replayed diff (wider than the plan).**
The plan said links to the upstream repo. A comment from our bot that repeated a link to any
repo's issue could add a cross-reference there, so the rule covers
`github.com/<owner>/<repo>/issues|pull/N` and `<owner>/<repo>#N` for every repo. It only checks
the diff. A link elsewhere in the repo that the agent reads and repeats is still possible;
collection will report it.

**GitHub as the owner: `gh auth token` and httpx, not `gh pr create` (a change from the plan).**
Selection makes many reads and the replay makes one write. One httpx client with the token from
the GitHub CLI's login does both, and respx can test it. The token stays in memory. The target
repo is in the URL of every call, so nothing can default to the upstream, which was the plan's
worry about `gh pr create`. `require_fork` still refuses any repo not owned by `amn-00`, before a
push and before opening a PR.

**One new commit per replay, with a fixed author and date.**
`git commit-tree <the replayed commit's tree> -p <merge base>`: the same files on the same base,
so the PR's diff is identical, and no upstream commit message reaches the fork. The author and
date are fixed, so making the commit again gives the same SHA. A run that died between the push
and opening the PR can simply be run again: the push changes nothing, and `open_pull` returns a
PR that's already there.

**The budget pre-flight: room for one whole attempt.**
Before each PR, today's `daily_token_usage` rows are read from Neon. A PR starts only if every
lane row has 50K left (`PR_TOKEN_BUDGET`) and every agent row 30K (`AGENT_PR_TOKEN_BUDGET`).
- **Why that's enough:** the job skips a lane call for the day's budget when
  `used today + estimate > 110K`, and for the PR's budget when
  `spent this attempt + estimate > 50K`. With 50K left at the start, the PR's budget always
  stops first. The agent's two checks work the same way, with 70K and 30K.
- **The gap:** a retried attempt starts its own count again, so a budget can still be hit after
  a retry. Collection's budget-limited flag covers that.

**One review at a time: the session waits for each run.**
The script polls `review_runs` in Neon until the run has finished, for at most 25 minutes (the
900 s job timeout, a cold start and one reconciler cycle). Reviews don't compete for the
per-minute quota, so production latency is measured cleanly, and the budget check before the
next PR sees everything the last one spent. A run that isn't `completed` stops the session.

**Neon is read-only for these scripts.**
The URL comes from `PROD_DATABASE_URL`, never from `.env`. The engine sets
`default_transaction_read_only` on every connection, so Postgres refuses a write (tested).

**`realworld/replays.json` is separate from `prs.json`.**
`prs.json` is the pre-registered sample and doesn't change once it's committed. `replays.json`
records each opened PR (fork, number, URL, head commit), written as soon as the PR exists.

**Two repos with 15 PRs each, not three with 10 (decided 2026-11-11, after the first draw).**
Each repo needs 20 PRs that pass the rule: 10 to replay and 10 held back. The first draw found
25 in Starlette, 29 in pydantic-settings and 0 in httpx, which had only 113 PRs in two years and
no merged one with a line comment from a human reviewer. The backups were too small as well
(click 9, uvicorn 7), for the same reason. Rather than loosen the rule, which B depends on, the
sample is 15 per repo from the two that have enough: still 30 PRs, with 24 held back (10 and
14). The cost is two projects instead of three, and the report says so.

**The size rule stays, though some sampled PRs won't fit the per-PR budget.**
The draw printed each sampled PR's lane-token estimate: median 29K, and 8 of 30 above the 50K
per-PR budget. The estimate runs high: on the 23 eval cases, the lanes really spent 78% of it
(70–88% per case). So a PR is likely to hit the budget above about 64K, which is 4 of the 30.
- **Why not tighten the rule:** Starlette has only 25 qualifying PRs, and a tighter rule would
  leave too few. The estimate also depends on the number of hunks more than on the 300-line
  limit, so a lower line limit wouldn't fix it.
- **What happens to those 4:** the bot's normal behaviour. It reviews source files first, skips
  the least important chunks, and lists them in the review. The report counts these reviews.

**A DNS fallback for the prod database's host, in these scripts only.**
The owner's home router refuses to resolve the Neon endpoint's name, while public DNS servers
answer (see the engineering log). `use_public_dns_if_needed` first tries the system's lookup.
Only if that fails does it ask Cloudflare's DNS over HTTPS for the address, and it uses that
for this one name for the rest of the process. TLS still gets the real name, so `verify-full`
checks the certificate and hostname as before. Chosen over changing the PC's DNS settings,
which the owner didn't want, and over connecting by IP, which would break hostname
verification and Neon's routing by server name. The deployed bot isn't involved: it runs on
Render's network.

**GitHub reads are retried after a timeout.**
`common.get` tries a GET up to 3 times after a timeout or a dropped connection, waiting 2 s and
then 4 s. The selection makes a few thousand requests in a row, and a run was lost to one read
timeout (see the engineering log). HTTP errors aren't retried: a 404 or a rate-limit 403 won't
get better in 4 seconds.

**The first replay session (2026-11-11).**
3 PRs were opened and reviewed, one after another, in 3.5 to 7.5 minutes each. The session
stopped before the fourth: the agent had 7K of its 70K daily tokens left, and a review may need
30K. So a day holds about 3 PRs, as the plan expected. No review was cut down by a daily
budget, and the titles, bodies and commits carry no reference to the upstream PRs.

**Checked against real GitHub, read-only (2026-11-11).**
- **Selection's rules** on Starlette's 6 newest merged PRs by people: all 6 were turned away for
  "no line comment from a reviewer". On #3769, the only line comments were an AI review bot's
  and the author's replies. So Starlette may have fewer than 20 qualifying PRs. The script says
  so when that happens, and `pallets/click` is the plan's backup.
- **The git path** on #3769: fetched, one new commit made, and its diff is the same as the
  reviewed version's. Nothing was pushed.
- **Not run yet:** the whole selection, which needs the GitHub CLI's login for the rate limit,
  and any replay.

## Real-world eval — Part 2a: collection

`realworld/collect.py` writes one result file per replayed PR and the sheet for hand labels.

**The review is found by the run's `github_review_id`, not by its author.**
The run row stores the ID of the review it posted, so collection fetches exactly that review.
Its inline comments come from the PR's comment list, filtered by `pull_request_review_id`:
GitHub's list of one review's comments leaves out their line numbers (checked on the first real
review). The line kept is `original_line`, the comment's place in the commit it was made on,
which is the replayed version.

**"Budget-limited" is the eval runner's own rule.**
`evals.run.completeness` (now public, like `load_chunks`) already separates problems (a daily
budget ran out, a lane call failed, the run didn't complete) from notes (the per-PR budget, the
time limit). Collection calls it, so the two evals can't drift apart. A result with a problem
is `budget_limited`: the report lists it and leaves it out of the scores.

**`labels.csv` is merged, never overwritten.**
Each inline comment gets one row, keyed by GitHub's comment ID. Running the collection again
adds rows for new comments and keeps every label and note already filled in (tested). It's
written as UTF-8 with a byte-order mark, which Excel needs to read the file as UTF-8.

**The labels and B's results are kept in separate files.**
`labels.csv` has no column about what the human reviewers did. The plan says to judge each
comment before looking at B, and a sheet that showed both would bias the labels.

**A link to a GitHub issue in a posted review is reported.**
Selection keeps such links out of the replayed diff, but the agent can read one elsewhere in
the repo and repeat it. Collection searches the review and its comments with selection's own
pattern and prints any hit.

## Real-world eval — Part 2b: outcomes and the report

`realworld/outcomes.py` works out B's raw material; `realworld/report.py` writes the report.

**"Changed before merge" compares the replayed version with the PR's final head.**
`git diff -U0 -M <replayed commit> <final head>`, read on the old side: the lines of the
replayed version that were changed or removed. Lines that only moved don't count, and a renamed
file is found under its old name (both tested on real git repos). The limit: if the PR's branch
merged the base branch in between, unrelated changes to the same lines count too.

**The base-rate test's unit is an added line.**
A flagged line is an added line inside a bot comment's range; the other added lines are the
base rate. Fisher's exact test, one-sided, asks whether flagged lines changed more often. It
reuses `fisher_one_sided` with the columns swapped (unchanged, changed), because that function
gives the lower tail. Checked against a hand-computed value, C(4,3) / C(10,3).

**Only the reviewers' comments made on the replayed commit are used.**
Their `original_line` is then a line number in the version the bot saw, so "within 3 lines"
means something. Comments from later review rounds sit on later versions with other line
numbers. Replies inside a thread, the author's own comments, bots and comments on deleted lines
are left out.

**One sheet serves both directions of B.**
A match is a pair: a bot comment and a reviewer's comment within 3 lines in the same file.
`reviewer_comments.csv` has one row per reviewer comment, with the bot comment near it (if
any). The owner marks `problem` (a real code problem, or not) and, for pairs, `same_issue`.
Counting pairs from the bot's side gives "bot comments near a reviewer's"; counting from the
reviewers' side gives "problems the bot also flagged".

**The report never guesses a missing label.**
It can be written at any point. Comments without a label, and reviewer comments without a
mark, are counted as such and left out of the rates.

**Checked on two real replayed PRs (2026-11-16).** On replay 3 (Starlette), the bot's one
inline comment sits 2 lines from a reviewer's comment, and its lines changed before the merge.
On replay 2 (pydantic-settings), neither bot comment is near the reviewer's one comment.

## The runs page

**`/runs`: a read-only page of the latest 50 reviews, and `/` leads to it.**
The deployed URL used to redirect to the repo, so the live service showed nothing. The page
lists each run with a link to its PR, its status, how long it took, inline comments posted, the
agent's verdict counts and the cost. The SPEC allows "a simple runs list". It replaces the 307
to the repo from Phase 8c; the page links to the repo instead.

**Plain HTML from one query, with no new dependency.**
`recent_runs` is one statement: runs joined to their PR and repo, with `COUNT(...) FILTER`
over an outer join to findings, so a clean PR with no findings is still a row. The page is an
f-string template: no template engine, no JavaScript, no forms.

**Everything from GitHub is escaped.**
Repo names, PR titles and statuses go through `html.escape` before they reach the page. A PR
title is attacker-controlled text: tested with a `<script>` title and a repo name that tries to
break out of the link.

**The API process now reads Postgres on this one route.**
Phase 1 kept the webhook away from Postgres so it stays fast and works when the database is
down. That still holds: only `/runs` opens a session, and it only reads.

**Known limits.**
- It shows every repo the App is installed on. Today those are all public. Before installing
  the App on a private repo, the page would need a filter or a login.
- "Review time" is the last attempt's, from claiming the run to finishing it.
- The free instance sleeps, so the first visit after a quiet spell takes up to a minute.

**The first automatic retry in production (replay 7, 2026-11-17).**
One lane call failed after its own retries, so the job posted nothing and failed the run as
`transient` (Phase 6c fix 3(b)). The reconciler retried it once (`auto_retries` = 1), the other
lane calls came from the cache (14 cached calls on the run), and the review was posted 16.6
minutes after the PR was opened. It's the path the failure tests covered with fakes, now seen
on real traffic. The replay script stopped after the failure, as designed, and the run counts
as scored: it completed, and only the per-PR agent budget limited it (2 findings not verified).

## Real-world eval — results (2026-12-02)

**All 30 sampled PRs were replayed and scored.** Replays ran from 2026-11-11 to 2026-12-02,
at most 4 a day. No review was cut short by a daily budget, so none was left out. 9 of 30 hit
the per-PR budget or the time limit; that's the bot's normal behaviour, so they stay in.

**How the labels were made.** Each inline comment was read against the code at the replayed
commit and the PR's diff. Where a claim was about library behaviour, it was tested: the pydantic
class keyword, anyio's memory streams (in anyio 3.4.0, Starlette's lowest allowed version) and
the string concatenation. `labels.csv` has a note per comment, and `reviewer_comments.csv` marks
each reviewer comment `problem` or not. The 3 bot-reviewer pairs are marked `same_issue`.

**The result: 0 of 15 inline comments are real problems.** 11 are wrong and 4 are nits (0–20%
precision at 95% confidence). The reviewers raised 7 real problems; the bot flagged none of
them. Lines the bot flagged changed before merge more often than other added lines (12/26
against 15%, p = 0.0002), but no bot comment was the reason for a change.

**The failure patterns.**
- **Wrong facts about libraries and specs,** which the agent can't check: the repo tarball holds
  the project's code, not its dependencies'.
- **Comments on lines the PR didn't change.**
- **Test-only and type-only code read as runtime bugs.**

**What follows.**
- **The README leads its results with this.** The synthetic numbers stay, labelled as a
  synthetic benchmark that didn't carry over.
- **The agent stays frozen.** A fix for these patterns would be judged on the 24 reserved PRs
  in `prs.json`, never on these 30, since these 30 would have shaped it.

**Resuming after a dropped connection.** Twice, the owner's connection to Neon dropped while
`replay.py` waited for a review (`WinError 121`). The PR was already saved to `replays.json`
before the wait, so running the script again waited for that review and carried on. Nothing
was lost.

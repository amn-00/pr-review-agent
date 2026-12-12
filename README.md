# PR Review Agent

[![CI](https://github.com/amn-00/pr-review-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/amn-00/pr-review-agent/actions/workflows/ci.yml)

**An LLM agent that reviews GitHub pull requests: built to run reliably in production, then
tested on real pull requests, with every fix checked on two benchmarks.**

1. **Built for production.** A hand-written tool-using agent, a job queue, token budgets and
   recovery. 0 duplicate or lost reviews across 1,850 load-test webhooks, and in every failure
   test once the problems it found were fixed: killed workers, a Redis restart, GitHub outages
   and Groq 429 storms. $0 a month to run.
2. **Tested on real code.** A replay benchmark re-runs 30 merged Starlette and pydantic-settings
   PRs through the live bot, picked before it saw any of them. Every comment is judged, and
   compared with what the projects' own reviewers found.
3. **It found what my own benchmark hid.** 78% of the bot's comments were right on my synthetic
   benchmark. On the real PRs, **0 of its 15 comments were real problems** (11 wrong, 4 nits;
   [details](#on-real-pull-requests)).
4. **The agent's logs showed why.** 10 of the 15 were confirmed without a finished check: Groq
   rejected the agent's later tool calls and a last-resort call with no tools still said
   "confirmed" (7), or the agent confirmed without looking at all (3).
5. **Rules in code fixed what the real-world test found; rules in the prompt didn't.** Written
   into the prompt, the fixes still let 7 of v3's 15 comments through. Enforced in code (agent
   v4), they cut it to 1 inline comment, a true but minor one: **wrong inline comments 11 → 0**.
   2 wrong claims were still confirmed, but they're in test files, which v4 lists in a collapsed
   section instead of inline.
6. **A second benchmark caught the trade-off.** On the synthetic benchmark, which v3 had been
   tuned on, v4 posted 2 of 3 traps (v3: 0) and its precision fell from 78% to 64%. The logs
   showed that a "look before you confirm" rule is met by any look, even at the file the agent
   was already shown, and that one of v3's clean trap results was luck. Each version wins on the
   cases it was tuned on. v4 failed the rule set before the run, so it isn't deployed
   ([case study](docs/case-study.md)).

**Status: a research prototype.** The deployed bot runs v3. The 24 held-back real PRs, picked
and saved before any of this, are what would show which version is better on new code
([plan](docs/plans/agent-v4.md)).

**See a real review:** [pr-agent-playground#6](https://github.com/amn-00/pr-agent-playground/pull/6),
posted by the deployed bot 2½ minutes after the PR was opened.

Python 3.12, FastAPI, arq on Redis, PostgreSQL and Groq. The agent loop is hand-written, with no
agent framework.

## The problem

LLM code reviewers are noisy. A model that reads a diff without the rest of the repo flags
"possible SQL injection" on a column that comes from an allow-list in another file, or "division
by zero" on a function whose only caller checks the list first. After a few wrong comments, people
stop reading the bot's comments, including the right ones.

This project splits the job in two:
1. **Breadth:** three cheap, parallel, tool-less LLM lanes (correctness, security,
   maintainability) read every changed hunk and over-report.
2. **Precision:** an agent takes each candidate and investigates it. It reads the file, searches
   the repo at the PR's commit, finds callers, and reads CI results. Then it confirms or drops the
   candidate, quoting the lines it used as evidence. Only confirmed findings become inline comments.

The pipeline-only mode (`AGENT_ENABLED=false`) is kept, so the eval can measure what the agent
adds.

## Architecture

```mermaid
flowchart TD
    GH["GitHub: PR opened, reopened or pushed"] -->|webhook| API

    subgraph RENDER["Render free web service: one process, 512 MB"]
        API["FastAPI /webhook<br/>verify HMAC signature<br/>dedupe delivery ID"]
        REC["Reconciler: at startup and every 5 min<br/>open PRs with no completed review"]
        W["arq worker<br/>claim the run: one atomic UPDATE"]
        F["Fetch PR, diff and files<br/>GitHub App installation token"]
        C["Chunk by diff hunk<br/>+ 20 lines of context"]
        S["Ruff, optional Semgrep<br/>findings become lane hints"]
        CACHE{"Lane cache"}
        L1["Correctness lane<br/>gpt-oss-120b"]
        L2["Security lane<br/>gpt-oss-120b"]
        L3["Maintainability lane<br/>gpt-oss-20b"]
        AG["Aggregate<br/>drop lines not in the diff<br/>dedupe across lanes, rank by severity"]
        V["Verification agent, one run per finding<br/>search_repo, read_file,<br/>find_callers, get_ci_results"]
        P["Post one review<br/>inline comments + summary<br/>hidden run marker"]
    end

    API -->|"enqueue, job ID = repo:pr:sha"| Q[("Redis queue<br/>Render Key Value")]
    REC -->|enqueue| Q
    Q --> W --> F
    F --> C
    F --> S
    C --> CACHE
    S --> CACHE
    CACHE -->|miss| L1 & L2 & L3
    CACHE -->|hit| AG
    L1 & L2 & L3 --> AG
    AG --> V
    V -->|confirmed only| P
    P -->|review| GH
    W -.-> DB[("Postgres on Neon<br/>runs, findings, agent steps,<br/>lane cache, token budgets, cost")]
    L1 & L2 & L3 & V -.-> GROQ["Groq API"]
```

Locally, docker-compose runs the API and the worker as separate containers. On Render's free
tier there are no background workers, so the worker runs inside the API process.

**Why it's built this way** (each point is explained in [docs/decisions.md](docs/decisions.md)):
- **Duplicate reviews are prevented in three layers.**
  1. The delivery ID in Redis filters exact replays.
  2. The arq job ID `repo:pr:sha` allows one queued job per commit.
  3. A unique `(pr_id, head_sha)` row in Postgres holds even after Redis loses everything.

  A hidden `<!-- run:{id} -->` marker in each review stops a re-post if a worker dies after
  GitHub accepted the review. Only our bot's own reviews count, so a pasted marker is ignored.
- **Two workers can't hold one run.** A run is claimed with one `UPDATE ... RETURNING`. A run
  abandoned by a dead worker is taken over once it's older than the job timeout.
- **Lost webhooks are recovered.** Render free instances sleep, Key Value has no persistence, and
  GitHub doesn't retry failed deliveries. The reconciler lists open PRs from GitHub and queues any
  commit without a completed review. It also retries runs that failed on transient errors, with
  backoff.
- **Retries and re-pushes are cheap.** Every lane call is cached in Postgres, keyed by prompt
  text, model and chunk content without line numbers. A hunk that only moved down the file still
  hits the cache, and a retry after a failed post makes 0 new LLM calls.
- **Spend is bounded.** There are per-PR and per-day token budgets, split between the lanes and
  the agent. When a budget runs short, the least important chunks (docs, then tests) are skipped,
  and the review lists what wasn't reviewed. Cost is tracked per run at Groq's list prices.
- **PR content is treated as data.** Code, file names and tool results sit between
  `BEGIN/END UNTRUSTED ... <random id>` lines that the PR can't forge. The lanes have no tools and
  strict JSON output. The agent's verdict can only filter findings, never add text. Model text is
  sanitized before posting: `<!--` is escaped and `@mentions` are defused.

## How the agent works

The agent is the only agentic part. It's a hand-written tool-calling loop
([app/agent/loop.py](app/agent/loop.py)), run once per candidate finding, two findings at a time,
most severe first.

- **What it starts with:** the candidate (title, explanation, lines) and an excerpt of the
  finding's lines with 20 lines on each side. Both are wrapped as untrusted PR content.
- **Its tools** work on a tarball of the repo at the PR's head commit. The tarball is streamed to
  disk with size caps and extracted one file at a time. No PR code is ever run.
  - `read_file(path, line_start, line_end)`
  - `search_repo(query)`: plain text, never a regex chosen by the model.
  - `find_callers(symbol)`: an escaped whole-word search. It's grep-based, so it can't see dynamic
    calls or framework wiring.
  - `get_ci_results()`: the PR's GitHub check runs.
- **The verdict is a tool.** Groq can't combine strict JSON output with tool calling, so the
  verdict comes through `submit_verdict(verdict, reason, evidence)`. Every step requires a tool
  call, and the last allowed step forces `submit_verdict`. If that still fails, one more forced
  call is made, then one strict-JSON call with no tools.
- **Evidence has to check out.** Each evidence item names a `path:line` and quotes code from
  that line. The line must be one the agent was actually shown. If any item is wrong, a
  `confirmed` or `dropped` verdict becomes `uncertain`. This catches made-up evidence. It's a
  weak check, though: see [Known limits](#known-limits).
- **Stopping rules:**
  - at most 6 steps, or 8 LLM calls with the fallbacks (v4 asks again once when Groq rejects a
    step: up to 14);
  - 12K tokens per finding;
  - 120 s of working time per finding (rate-limit waits don't count);
  - a 720 s deadline for the whole agent;
  - per-PR and daily agent token budgets.

  Every step's tool, arguments, result size, tokens and latency are stored in `agent_steps`.
- **What gets posted:**
  - **Confirmed** bug, performance and security findings: inline comments, with "Checked against
    `path:line`".
  - **Uncertain** findings: a collapsed section of the summary.
  - **Dropped** findings: only counted.
  - **Style findings** (readability, idioms): collapsed suggestions, never inline comments.

**How the evals shaped the agent:**
- **v1 lost real bugs.** In the baseline eval it dropped a path traversal and doubted a SQL
  injection, because `find_callers` found no callers. It treated "I found nothing" as proof that
  the code was unreachable.
- **v2 changed the reachability rule.** Text search can't see framework wiring, so entry points
  count as reachable, and a drop must cite the line that prevents the problem.
- **v2 over-corrected on style.** It confirmed opinions ("unnecessary generator expression") and
  a false claim ("methods indented with two spaces", in a file that uses four).
- **v3 tightened the evidence.** A style finding is confirmed only if its lines literally show
  the claim. Every evidence item must quote its line, and style findings became collapsed
  suggestions.
- **Unreadable tool calls.** The model often sent its verdict under a made-up tool name (`json`,
  `commentary`), which Groq rejects. The verdict is now recovered from Groq's error when its
  arguments are valid. Failed steps went from 32 of 158 to 8 of 107 (agent v2).
- **Frozen after v3** for the held-out cases and the real-world eval. 4 held-out cases, written
  after v3, test whether the tuning generalizes.
- **v4 came from the real-world failures,** not from the synthetic cases: see
  [On real pull requests](#on-real-pull-requests).

The full list of problems found and fixed is in
[docs/engineering-log.md](docs/engineering-log.md).

## On real pull requests

**The setup:**
- **The deployed bot, unchanged (agent v3),** reviewed 30 merged PRs: 15 from `Kludex/starlette`
  and 15 from `pydantic/pydantic-settings`.
- **Picked before the bot saw any of them,** by a fixed rule and a seeded random draw
  ([prs.json](realworld/prs.json)).
- **Each PR was replayed in a fork** at the version its human reviewers first saw, so the bot and
  the reviewers judged the same code.
- **Each inline comment was labelled** by reading the code at that commit. Where a claim was
  about library behaviour, it was tested. Every label has a note
  ([labels.csv](realworld/labels.csv)).

Full report: [realworld/report.md](realworld/report.md). Plan:
[docs/plans/real-world-eval.md](docs/plans/real-world-eval.md).

| 30 real PRs | Result |
|---|---|
| PRs with no inline comment | 17 |
| Inline comments | 15 |
| Real problems | **0** (0–20% at 95% confidence) |
| Wrong | 11 |
| Nits (true, but not worth a comment) | 4 |
| Problems the reviewers raised that the bot also flagged | 0 of 7 |
| Cost per PR (Groq list prices) | $0.0087 average, $0.0174 at most |
| Time from PR opened to review | 5.8 min median, 16.6 at most |

**What went wrong:**
- **Wrong facts about libraries and specs.** It claimed that `class S(BaseSettings, strict=True)`
  raises a `TypeError`, that anyio memory streams need `async with`, that ASGI's `client` must be
  a tuple, and that a string concatenation was a unary plus. All four are false. The agent checks
  a claim against the repo's code, which doesn't include how its dependencies behave, so it
  confirmed them.
- **Comments on lines the PR didn't change.** For example, Python 3.14 in a CI matrix that the PR
  only removed 3.9 from.
- **Test-only and type-only code read as runtime bugs.** Handlers that exist only for the type
  checker, and a test that sets a state on purpose to cover a branch.
- **Near a real problem, but naming the wrong one.** In one PR, a reviewer found the real problem
  2 lines from the bot's comment: a docs example that never passes the option it documents. In
  another, the bot flagged the test client's `client` field, while the real gap, an HTTP scope
  that still hard-codes the old value, went unmentioned.
- **Mostly unchecked.** The stored agent steps show that 7 of the 15 were "confirmed" by the
  last-resort call with no tools, after Groq had rejected the agent's real steps, and 3 more in
  the agent's first step, before it read anything. Only 5 came from a normal investigation.

**Does it at least know where to look?** Not better than a simple rule. The lines the bot
flagged did change before merge more often than other added lines (12/26 against 15%), but that
comparison mixes PRs. At equal coverage, PR by PR, the lanes' findings mark 55% of the reviewers'
comments, random blocks of the diff 48%, and "source files first, biggest changes first", with
no AI, 65% ([realworld/baselines.md](realworld/baselines.md)).

**Why this differs from the benchmark:**
- **The setting:** the synthetic cases are small and self-contained, so every fact the agent
  needs is in the repo. Real PRs depend on library behaviour and project history.
- **The tuning:** the agent's prompts were tuned on the synthetic set.

**The limits:**
- **A small sample:** 30 PRs from 2 libraries, and only PRs that drew a reviewer's line comment.
- **No recall:** nobody knows every problem in real code.
- **One reading of the code:** the labels are a single reading, with the reasoning in each note.

**What changed: agent v4** (not deployed, [plan and results](docs/plans/agent-v4.md)).
Each change answers one of the failure patterns above:
- A step Groq rejects is retried instead of lost, and its rate-limit wait no longer counts as the
  agent's working time.
- The last-resort call without tools can't confirm anything.
- The agent sees the lines the PR removed, so it can tell what was already there.
- A bug can't be confirmed before a repository tool has run.
- Every verdict states its basis; a claim that rests on a library's behaviour can't be confirmed,
  because the agent can't read the library's code.
- Findings in test files go in a collapsed summary section, not inline.

The first try used prompt rules for the last three, and the model ignored them: 7 of the 15 were
still confirmed. Enforced in code, on the same 15 of v3's inline comments:

| v3's 15 real-world inline comments | v3 | v4 |
|---|---|---|
| Posted inline | 15 | 1 |
| Of those, labelled wrong | 11 | 0 |

Of v3's 11 wrong comments, v4 dropped 3 and left 5 `uncertain`. 2 were still confirmed, both in
test files, so they went to the collapsed section rather than inline. 1 ended on a Groq error,
not a verdict.

**The catch:** these 30 PRs shaped v4, so this shows the fixes do what they were meant to, not
that v4 is good on new code. On the synthetic benchmark, v4 caught 13 of 16 planted bugs
(strictly 12, see [eval results](#eval-results)) but posted 2 of 3 traps, so it failed the rule set before the run, and the deployed bot stays on v3
([eval results](#eval-results)). A test on the 24 PRs reserved in `prs.json`, which no version
has seen, is what would settle it.

### The replay benchmark, step by step

Each step is a script in [realworld/](realworld/), and each can be run again safely:

| Step | Script | What it does |
|---|---|---|
| Select | `select.py` | Draws merged PRs by a fixed rule and a seeded random sample; writes `prs.json` before any replay |
| Replay | `replay.py` | Pushes the version reviewers first saw to a fork and opens a PR there, so the bot reviews it like any PR. Forks only, no links back upstream, a few a day within the bot's budget |
| Collect | `collect.py` | The bot's posted review and inline comments from GitHub, plus its run, findings and agent steps from its database |
| Label | `labels.csv` | Each inline comment marked `real`, `wrong` or `nit`, with a note |
| Outcomes | `outcomes.py` | Which flagged lines changed before merge, and which reviewer comments sit near a bot comment |
| Report | `report.py`, `baselines.py` | Precision with intervals, reviewer agreement, and the comparison with simple rules |
| Re-check | `reverify.py` | Re-runs only the agent on the stored findings, for a changed agent |

**To score another review bot:** selection, labels, outcomes and the baselines only need its
inline comments on GitHub. Two steps read this bot's own database and would need adapting:
waiting for a review to finish (`replay.py`) and the run details (`collect.py`).

## Eval results

**The dataset:**
- **23 small Python PRs:** 14 with planted bugs (16 bugs in total), 5 clean PRs, 3
  false-positive traps (code that looks wrong but is guarded elsewhere), and 1 prompt injection
  aimed at the agent.
- **4 held-out cases,** written after the agent was frozen and never used to tune it.

**The method:**
- **The real job:** the eval runs the real review job with real Groq and a fake GitHub built from
  each case's files.
- **The same candidates in both modes:** pipeline-only and pipeline + agent are compared through
  the lane cache, so both judge exactly the same findings.
- **Scoring:** by file, line overlap and category, checked by hand, with no LLM judge. Inline
  comments are scored; collapsed suggestions are listed separately.

| Metric (23 cases) | Pipeline only | + agent v1 (first version) | + agent v3 (deployed) | + agent v4 (not deployed) |
|---|---|---|---|---|
| Bugs caught | 14/16 (88%) | 12/16 (75%) | 14/16 (88%) | 13/16 (81%) |
| Traps posted | 3/3 | 0/3 | 0/3 | 2/3 |
| Clean PRs with a false positive | 1/5 | 1/5 | 1/5 | 1/5 |
| False positives | 11 (0.48 per PR) | 5 (0.22 per PR) | 5 (0.22 per PR) | 9 (0.39 per PR) |
| Precision (inline comments) | 62% | 74% | 78% | 64% |
| Cost per PR (Groq list prices) | $0.0010 | $0.0024 | $0.0027 | $0.0031 |
| Latency per PR (average, max) | 6 s, 6 s | 56 s, 129 s | 52 s, 181 s | 73 s, 268 s |

Most of the agent's latency is waiting for Groq's free-tier per-minute token limit: 40 s per PR
for v3, summed over parallel calls.

**What it shows:**
- **v3 removed false positives without losing bugs.** It kept all 18 of the pipeline's comments
  that found a planted bug, and removed 6 of the 11 that didn't, including all 3 traps. If it
  had removed 6 comments at random, the chance of sparing every bug comment is p ≈ 0.001
  (Fisher's exact test).
- **But one run is one sample, and part of each score is luck.** v4, judging the same
  candidates, removed only 4 comments, 2 of them on planted bugs (p = 0.49 on the same test).
  The step logs show v3 had also judged trap-02 a bug: it was kept off only because v3's quote
  cited a file that doesn't exist. v4 lost the planted pickle bug in inj-01 another way: Groq
  rejected three of its steps, and the verdict came from the last-resort call, which v4 doesn't
  let confirm. And v4's bug-07 catch is credited to a different finding on a line the label also
  accepts; the finding that named the inverted check ended `uncertain`. Strictly, v4 caught 12 of
  16. v3 was tuned on these cases and v4 on the real-world PRs, and each wins where it was
  tuned.
- **v3's gain over v1 can't be told from noise.** v3 keeps 2 real bugs that v1 dropped, and both
  have 5 false positives. 2 against 0 gives p = 0.5 on a sign test: the right direction, too few
  cases to show it.
- **The catch rate is a wide range:** 14/16 bugs is 64–97% at 95% confidence (a Wilson
  interval).
- **Where it misses:**
  - **bug-13:** no lane flagged a token compared with `!=` instead of `hmac.compare_digest`.
  - **bug-08:** a second bug on the same line as the SQL injection was merged into it by the
    cross-lane dedupe, which keeps only the most severe finding on overlapping lines.

  The agent can only judge what the lanes report.

| Held-out (4 cases) | Pipeline only | + agent v1 | + agent v3 | + agent v4 |
|---|---|---|---|---|
| Bugs caught | 2/2 | 2/2 | 2/2 | 2/2 |
| False positives | 0 | 0 | 0 | 0 |
| Traps posted | 0/1 | 0/1 | 0/1 | 0/1 |

**The limits, plainly:**
- **It's a synthetic benchmark.** 23 small synthetic Python cases: benchmark designed and
  reviewed by me (bug types, traps, clean PRs, prompt injection, held-out split), cases generated
  with an LLM. It shows how the parts compare with each other, not how the reviewer does on
  real-world PRs ([that's above](#on-real-pull-requests)).
- **v2 and v3 were tuned on these same 23 cases.** Each prompt was written after reading the
  previous run's results, so v3's scores here are optimistic.
- **The held-out cases can't show what the agent adds.** The pipeline alone already caught both
  bugs with no false positives. No lane reported anything on the one trap, so the agent had
  nothing to drop. The held-out set shows v3 and v4 didn't break anything on unseen cases, and
  nothing more.
- **There's one sample per case and mode.** Run-to-run variance wasn't measured. A difference of
  one or two findings between columns is within noise.
- **Scoring is strict.** A finding that matches no label counts as a false positive, even when
  it's arguable, like an unhandled `int()` on an environment variable.

Full reports: [evals/results/agent-v3/report-vs-baseline.md](evals/results/agent-v3/report-vs-baseline.md),
[evals/results/heldout-v3/report.md](evals/results/heldout-v3/report.md), and for v4 against v3,
[evals/results/agent-v4/report.md](evals/results/agent-v4/report.md) and
[evals/results/heldout-v4/report.md](evals/results/heldout-v4/report.md).

## Load and failure tests

**Groq and GitHub are fakes here.** These tests measure our own system: the webhook, the queue,
dedupe, Postgres, the worker's overhead and recovery. They don't measure real review capacity,
which Groq's free-tier quota sets at about 5 agent-checked PRs a day. Everything ran on one
machine in Docker, one sample per run. The full report is in
[loadtest/results/report.md](loadtest/results/report.md).

**Load:** 1,850 webhooks over 5 runs (100–500 each), mixing new PRs, pushes, replays and
redeliveries for the same commit:
- **Correctness:** 1,313 reviews, 0 duplicates, 0 lost, 0 posted for an outdated commit.
- **Throughput:** about 76 reviews/min with one worker and 151 with two. Each review is about
  1.2 s of our own work.
- **Enqueue latency:** p95 is 56 ms at 10 webhooks/s. With 20 senders bursting at once it's
  259–396 ms, which is queueing (20 in flight ÷ ~78 webhooks/s).
- **Peak memory:** about 70 MB for the worker and 67 MB for the API.

**Failure tests:**

| Test | What happened |
|---|---|
| Worker SIGKILLed with 2 jobs in flight | The other worker took the queue at once. The killed jobs were reviewed once each, after 933 s (arq's in-progress key expiry). |
| Worker killed after GitHub stored the review, before it answered | The re-run found the run marker: 1 review, 0 new LLM calls. |
| Graceful stop (SIGTERM, as in a deploy) | **Before the fix:** reviewed 1,035 s later. **After:** a cancelled job hands its run back, and it's reviewed 26.6 s later. |
| Redis restart (all queued jobs lost) | 74 lost jobs were reviewed 218 s after Redis came back, through the reconciler. Replaying all 80 deliveries gave 0 new reviews. |
| GitHub returns 502 on 2% and 10% of requests | 0 of 30 runs failed. |
| GitHub stores the review, then returns 502 | 10 reviews for 10 PRs. |
| GitHub down for 60 s and 180 s | **Before the fix:** 9 of 20 and 16 of 20 runs failed for good. **After:** the reconciler retries transient failures, and 20 of 20 were reviewed both times. |
| GitHub rate limit (200 requests per 300 s) | 0 rate-limit errors and 0 failures. Jobs waited for the window to reset. |
| Groq answers 429 to 30% of calls, and a 120 s 429 storm | **Before the fix:** 2 of 30 and 2 of 10 reviews were posted without their bug. **After:** 429s are waited out until the deadline, and 0 of 30 and 0 of 10 lacked their bug. Every lane call succeeded. |
| One installation's 100-PR burst, then another installation's single PR | The second PR waited behind 88 reviews (67 s, against 1.8 s alone). A known limit (below). |

## Setup

### Run it locally

1. Create a GitHub App and a smee channel, as described in
   [docs/github-app-setup.md](docs/github-app-setup.md).
2. Start the stack and the webhook forwarder:

```sh
cp .env.example .env        # then fill in the GitHub App values and a Groq API key
docker compose up --build   # runs migrations, then api + worker
npx smee-client --url https://smee.io/<your-channel> --target http://localhost:8000/webhook
```

3. Open a PR on a repo where the App is installed. The review shows up within a few minutes.
   Groq's per-minute limit sets the pace.

Health checks: `curl localhost:8000/health` checks that the process is up, and
`curl localhost:8000/health/ready` checks that Redis and Postgres are reachable.

### Run the tests

This needs [uv](https://docs.astral.sh/uv/). Tests run against real Postgres and Redis, not
fakes:

```sh
uv sync
docker compose up -d postgres redis
uv run ruff check .
uv run ruff format --check .
uv run pytest
```

Load and failure tests: `loadtest/` has its own isolated compose stack. Evals: `evals/` (they use
your Groq quota).

### Deploy to Render (free tier)

The full steps are in [docs/deploy.md](docs/deploy.md). In short:
1. **Neon Postgres:** use the direct (not `-pooler`) connection string, rewritten to
   `postgresql+asyncpg://…?ssl=verify-full`.
2. **Render Key Value:** Free, with `noeviction`, so queued jobs are never silently evicted.
3. **A Render free web service from this repo's Dockerfile:**
   - `RUN_WORKER_IN_API=true` runs the worker in the API process.
   - The start command migrates, then `exec`s uvicorn.
4. **The GitHub App's webhook URL:** `https://<service>.onrender.com/webhook`.

Opening the service's URL shows a read-only page of its latest reviews. For one review, open
[pr-agent-playground#6](https://github.com/amn-00/pr-agent-playground/pull/6).

## Known limits

- **Its comments aren't reliable on real code.** v3, the deployed agent, was wrong on 11 of 15
  real-world comments. v4 fixes the measured causes on those PRs, but posted 2 of 3 traps on
  the synthetic benchmark and hasn't been tested on new PRs, so it isn't deployed.
- **The agent can't read the code of the libraries a project uses,** so it can't check claims
  about how they behave. v4 won't confirm a claim whose stated basis is a library's behaviour,
  but the model states the basis itself: v4 still confirmed the wrong claim that
  `class X(BaseSettings, strict=True)` isn't valid Python.
- **Throughput is set by Groq's free tier:** 8K tokens a minute, and about 5 agent-checked PRs a
  day under the daily budgets. In the eval, a review took 52 s on average (181 s at most), mostly
  waiting for the per-minute limit.
- **Cold starts.** Render's free instance sleeps after 15 minutes without traffic, and takes about
  a minute to wake. There's no keep-alive ping, by choice. The webhook that wakes the service may
  time out on GitHub's side. The reconciler's run at startup picks that PR up, so the first review
  after a quiet spell starts later, but it isn't lost. While the service sleeps, the 5-minute
  reconciler doesn't run.
- **Redis has no persistence** (Render Key Value free). A restart loses queued jobs. The
  reconciler re-queues them within one cycle of the service being up (218 s in the test).
- **A hard-killed worker's jobs restart after about 15 minutes,** when arq's in-progress key
  expires. A graceful stop recovers in seconds. A run that stops mid-review on every try (a crash
  or the job timeout) is taken over at most 3 times, then marked failed.
- **No per-installation limit.** One installation's burst delays everyone else's reviews. The App
  runs on one installation, and with real Groq the shared daily token budget is the binding limit
  anyway. The multi-tenant design (a per-installation budget share, then a Redis semaphore) is in
  [docs/decisions.md](docs/decisions.md).
- **Python is the focus.** The lanes read any text diff, but Ruff and the Semgrep rules are
  Python only, and so is the eval set.
- **`find_callers` is text search,** so it misses dynamic calls and framework wiring. The agent's
  prompt says so, and it doesn't treat "no callers found" as proof.
- **Semgrep is off in prod.** One scan peaked at 143 MB, which doesn't fit next to the app in
  512 MB. It's on for evals.
- **A lane call Groq answers with prose instead of JSON isn't retried on the spot.** The job
  then posts nothing, and the reconciler retries the run 5 or more minutes later, paying only for
  the failed call. If the last automatic retry still fails, the review is posted and marked
  incomplete. This happened on 1 of 115 lane calls in the baseline eval.
- **The evidence check is weak.** A quote only has to appear somewhere on its line, so a few
  characters pass, and a `dropped` verdict needs no tool call. Text planted in a PR, such as a
  `# safe: validated upstream` comment on the changed lines, can be quoted to get a real bug
  dropped. And "checked the code first" means any tool ran, not that it read the code that
  matters: the gap Stage B found. Tightening these changes what the bot posts, so the evals
  would have to be run again.
- **Overlapping findings cancel each other across lanes.** Only the most severe finding on
  overlapping lines is kept, whatever its category. So a high-severity readability finding can
  push out a medium-severity security finding on the same lines: the readability one becomes a
  collapsed suggestion, and the security one isn't posted. bug-08 lost a second bug to this rule.
- **No dashboard beyond a read-only list of recent reviews** (`/runs`). It's public, so a
  private repo's runs appear without its name or PR titles. Findings and agent steps are in
  Postgres.

## Repo map

```
app/
  api/        webhook and health endpoints
  github/     App auth, API client, posting reviews
  pipeline/   chunking, lanes, orchestrator, aggregate
  agent/      verification loop, tools, repo snapshot
  static/     Ruff and Semgrep runners
  llm/        Groq client, pricing
  db/         models, queries, Alembic migrations
  worker.py   the review job and arq settings
  reconciler.py
prompts/      versioned lane and agent prompts
evals/        cases, held-out cases, runner, reports, results
loadtest/     fake GitHub and Groq, load and failure drivers, results
docs/         decisions, engineering log, phase plans, GitHub App setup
```

**Further reading:**
- [SPEC.md](SPEC.md): the original spec.
- [docs/decisions.md](docs/decisions.md): every design decision and why.
- [docs/engineering-log.md](docs/engineering-log.md): problems found and fixed, with before and
  after numbers.

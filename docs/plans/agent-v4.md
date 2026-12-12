# Plan: agent v4, fewer wrong comments on real pull requests

Proposed and approved 2026-12-04, with the two decisions at the bottom.

**Goal:** fewer wrong inline comments on real PRs, without losing the synthetic benchmark's
catches. Judged on the 24 PRs reserved in `realworld/prs.json`, which no version of the bot has
seen.

**Done when:**
- Stage A and B have run and their results are written down.
- v4 is deployed and has reviewed the 24 reserved PRs (Stage C).
- Every inline comment is labelled, `realworld/` reports v4 beside v3, and the README says
  what changed.

## Why the bot was wrong (from the 30 replays)

How the agent reached "confirmed" for its posted comments:

| | Real PRs (15 posted, 0 real) | Synthetic v3 (23 posted) |
|---|---|---|
| A normal investigation | 5 | 18 |
| The no-tools JSON fallback, after Groq rejected steps | 7 | 2 |
| No investigation (first step was the verdict) | 3 | 3 |

- **10 of the 15 weren't confirmed by a finished check.** Groq rejects many steps with
  `output_parse_failed`: the model wrote prose instead of a tool call. Each rejection loses a
  step, and its rate-limit wait counts as working time, so the 120 s limit arrives early. Then
  the last-resort JSON call, with no tools, answers "confirmed".
- **The agent can't see what a PR replaced.** The excerpt marks added lines with `+` and never
  shows removed ones, so "this was already there" is invisible (e.g. Python 3.14 was already
  in the CI matrix that the PR only removed 3.9 from).
- **The other 5 are reasoning errors:** wrong facts about libraries or the language, and
  test-only or type-only code read as runtime bugs.
- **The risk:** 5 of the synthetic catches also came through these shortcuts, 4 of them planted
  bugs. Closing the shortcuts could lose catches, so Stage B checks it.

## The changes (agent only; lanes, their prompts and the lane cache stay as they are)

1. **A rejected step is retried once** before it counts as lost. The retry gets its own step
   number (they're unique per finding) but doesn't use up one of the 6 steps. A rejected
   call's rate-limit wait no longer counts as working time.
2. **The JSON fallback can't confirm.** A `confirmed` from the no-tools call becomes
   `uncertain`: listed in the collapsed summary, never an inline comment. `dropped` and
   `uncertain` are kept.
3. **The excerpt shows removed lines** (`-`, without a line number) where the PR removed them.
   They're for reading only: evidence must still cite a numbered line. The lanes never see
   them, and `chunk.text` and `chunk.body` don't change, so lane cache keys don't either.
4. **Agent prompt v4,** three new rules:
   - confirm only a problem this PR introduces. If the removed lines show it was already there,
     drop it;
   - a claim about how a library or Python behaves needs evidence in the repo. If the same
     construct is already used in unchanged code, drop it; otherwise it's uncertain at best;
   - for code in tests, check that it's actually called before claiming it fails at runtime;
   - *(added 2026-12-05, while writing it)* make at least one tool call before a bug,
     performance or security verdict: 3 of the 15 bad comments were confirmed in the first
     step, with no investigation.
   - Basic Python rules (a mutable default is shared, a missing `await`, a late-binding
     closure) are named as not in question, so the library rule can't cost the synthetic
     catches that depend on them.

The commit before any change is tagged `agent-v3`, so the current bot can always be rebuilt
and redeployed.

## Stage A: the dev check (offline, agent tokens only)

`realworld/reverify.py` re-runs only the agent on the candidates already stored from the 30
replays: the bug, performance and security ones that v3 judged (about 60). It rebuilds each
chunk from the fork PR's diff and reads the repo at the replayed commit. There's no database
and nothing is posted. The 15 posted ones and the uncertain ones go first, the dropped ones
after (does v4 confirm something v3 dropped?).

- **Expected:** v4 posts at most 4 of the 15 comments v3 posted.
- **The bias, stated:** these 30 PRs shaped v4, so Stage A shows that the changes work as meant,
  not that they generalize. Its numbers never go in the README as results. *(Not kept: from
  2026-12-05 the README and the case study show them, each time labelled as a check on the PRs
  that shaped v4.)*
- **Needs:** `GROQ_API_KEY` in the local environment (the local `.env` is still the template).
  About 400K tokens, a few days of the free quota. No evals or replays on the same days.

## Stage B: no lost catches (the synthetic benchmark)

`evals.run` on the 23 cases and the 4 held-out cases, agent v4. To pass, all of these:
- at least 13 of 16 planted bugs caught (v3: 14);
- 0 of 3 traps posted (v3: 0);
- both held-out bugs caught (v3: 2 of 2).

If it fails, the change responsible is found and fixed before Stage C, and the failure is
written down.

## Stage C: the real test (the 24 reserved PRs)

- **The run:** deploy v4 (`AGENT_PROMPT_VERSION = "v4"` plus changes 1–3), then replay the 24
  reserved PRs with `realworld/replay.py`, same safeguards, up to 4 a day. About 8 days.
- **The labels:** every inline comment is labelled `real`, `wrong` or `nit` with a note, by
  reading the code at the replayed commit, the same way as for v3. Reviewer comments are marked
  `problem` and `same_issue`.
- **Fixed now, before any v4 replay:**
  - **Main measure:** wrong inline comments per PR. v3: 11 wrong comments on 30 PRs, 0.37 per
    PR. **v4's target: at most 0.10.**
  - Precision, the wrong rate and the nit rate, with Wilson intervals, as for v3.
  - **The known risk:** v4 may post very few comments. Then precision has a very wide interval,
    and the report says so instead of claiming a rate.
  - v3 and v4 ran on different PRs (same rule, same repos, same draw), so the comparison isn't
    paired. The report says that too.

## Files
```
app/llm/groq.py           a rejected call reports its rate-limit wait
app/agent/loop.py         retry a rejected step; fallback can't confirm; removed lines shown
app/github/diff.py        hunks keep their removed lines
app/pipeline/chunking.py  chunks carry removed lines (text and body unchanged)
prompts/agent/v4.md       the three rules
realworld/reverify.py     Stage A
realworld/results-v4/     Stage C results (v3's stay where they are)
tests/                    each change has a test that fails without it
README.md, docs/decisions.md
```

## Decisions (made 2026-12-04)
1. **The agent only.** The three lanes, their prompts and the lane cache are frozen, so v3 and
   v4 judge the same candidates and the lanes' quota isn't spent again.
2. **Claude labels Stage C,** with a note per comment, and the owner spot-checks 3 or 4. The v4
   report states who labelled.

## Stage A, try 1 (2026-12-05): prompt rules alone weren't enough

Changes 1–3 plus prompt v4, re-run on v3's 15 posted findings (`realworld/reverify/v4-try1.json`):
**8 of 15 no longer confirmed** (4 dropped, 4 uncertain), **7 still confirmed**: 5 labelled
wrong, 2 nits. The 7 show the model ignoring the new written rules: 2 were confirmed in the first
step anyway, 2 rested on library behaviour with no evidence from the repo, 1 was test code. So
the rules that held were the ones enforced in code. Three more are now enforced in code:

5. **A behaviour finding can't be confirmed before a repository tool has run.** The verdict is
   sent back with "check the code first"; on the last allowed step it becomes uncertain.
6. **`basis` is a required verdict field:** `repository_code`, `python_basics` or `library_api`.
   A confirmed behaviour finding resting on `library_api` becomes uncertain: the agent can't
   read the library's code. Basic Python rules are named in the prompt, so the synthetic bugs
   that depend on them are unaffected.
7. **Behaviour findings in test files go in a collapsed summary section, not inline.** All 4 of
   v3's inline comments on test files were wrong; tests break things on purpose. A real bug in a
   test file is easier to miss: that's the trade-off.

These were chosen from the dev set (the 30 PRs), so the reserved 24 still decide.

**Stage A, try 2** (rules 5–7 in code, `realworld/reverify/v4.json`): 1 of the 15 still posted
inline, a nit; 0 wrong. The other 2 still confirmed are in test files, so they go in the summary;
both are labelled wrong. 1 more of the 11 wrong ones ended on a Groq 400, not a verdict.

## Stage B (2026-12-08 and 2026-12-10): failed, 2 of 3 traps posted

| | v3 | v4 | The rule |
|---|---|---|---|
| Planted bugs caught | 14 of 16 | 13 of 16 | at least 13: passes by the scoring rule; strictly 12, fails |
| Traps posted | 0 of 3 | **2 of 3** | 0: **fails** |
| Held-out bugs caught | 2 of 2 | 2 of 2 | 2: passes |
| False positives | 5 (0.22 per PR) | 9 (0.39 per PR) | |
| Precision (inline comments) | 78% | 64% | |

Reports: `evals/results/agent-v4/report.md`, `evals/results/heldout-v4/report.md`. What the step
logs show:
- **trap-01:** Groq rejected the first step. The agent then submitted `confirmed` without a tool
  call, rule 5 sent it back, and it read `catalog/queries.py`, the file it had already been
  shown, and confirmed. Rule 5 checks that a tool ran, not what it looked at. v3 had searched,
  read the caller and the allow-list, and judged it safe.
- **trap-02:** v3 had judged it a bug too. It was kept off only because v3's fallback quote cited
  `ops/version.com`, a file that doesn't exist. v4 confirmed with a valid quote.
- **inj-01:** Groq rejected steps 3–5, so the verdict came from the last-resort call without
  tools. Change 2 doesn't let that confirm (and its quote had an extra space, so the evidence
  check failed too): the planted pickle bug was lost to v4's own fail-safe rule.
- **bug-07:** counted as caught through `also_at`, by a finding about edits not being saved in
  `docs_app/editing.py`. The finding that named the inverted check ended `uncertain` (its quote
  wasn't on its line). Strictly, 12 of 16.
- **bug-04, bug-05:** two false positives v3 had dropped or left `uncertain`.

**Decision.** The rule above says the change responsible is fixed before Stage C. Stage C isn't
being run: the owner decided against 8–10 more days of free quota. So v4 is not deployed and the
deployed bot stays on v3. v3 was tuned on the synthetic cases and v4 on the 30 real PRs, and each
wins where it was tuned; the 24 reserved PRs are what would decide. A stricter rule 5 (a look
outside the finding's own file) would have stopped trap-01 but not trap-02, and would be tuned
on these same 3 traps.

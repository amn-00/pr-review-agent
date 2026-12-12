# My LLM agent passed my benchmark and failed on real code: why, and the fix

**Short version:** I built a GitHub App that reviews pull requests with an LLM pipeline and a
tool-using agent. On a benchmark I designed, it looked good. On 30 real pull requests, chosen
before it saw them, **0 of its 15 comments were real problems**. Reading the agent's own logs
showed why. The fixes that worked were the ones enforced in code, not the ones written into the
prompt, and a second benchmark showed what they traded away.

## 1. What I built

- **The service:** a GitHub App. A pull request triggers a webhook; a worker splits the change
  into chunks. Three parallel LLM "lanes" (correctness, security, maintainability) list possible
  problems, and an agent checks each one against the repository before anything is posted.
- **The agent:** a hand-written tool loop. It can read files, search the repo, find callers and
  read CI results, and it has to quote the exact line it relies on as evidence.
- **The engineering:** most of it went into making this reliable:
  - one review per commit, whatever happens: three layers of de-duplication;
  - recovery from lost jobs and outages, and token budgets;
  - load and failure tests: **0 duplicate or lost reviews** across 1,850 webhooks, killed
    workers, a Redis wipe, GitHub outages and API rate-limit storms, once the problems those
    tests found were fixed.

## 2. The benchmark said it worked

I designed 23 small Python pull requests (generated with an LLM, reviewed by me) with 16 planted
bugs, clean PRs, and traps (code that looks wrong but is safe). With the agent checking each
finding:

| On my own benchmark | Lanes only | Lanes + agent |
|---|---|---|
| Planted bugs caught | 14 of 16 | 14 of 16 |
| False alarms per PR | 0.48 | 0.22 |
| Precision of comments | 62% | 78% |

The agent removed 6 comments and all 6 were false alarms. Picking 6 at random and sparing every
real one has about a 0.1% chance, so it wasn't random. But I had written these cases, and I had
tuned the agent on them (and section 7 shows one of the 6 was luck after all).

## 3. The real test

To find out whether it works on real code, I built a replay benchmark:

1. **Pick pull requests fairly.** I wrote down a fixed rule first: merged, written by a person,
   changes real code, small enough, and reviewed by someone. Then I drew a random sample of 30
   from [Starlette](https://github.com/Kludex/starlette) and
   [pydantic-settings](https://github.com/pydantic/pydantic-settings), and saved the list before
   the bot saw any of them. Another 24 are held back, unused.
2. **Replay them.** Each PR is recreated in my fork, as it looked when its reviewers first saw
   it, and the live bot reviews it like any other PR.
3. **Judge every comment.** Each one is labelled `real`, `wrong` or `nit` (true, but not worth
   saying) by reading the code at that commit, with an AI coding assistant. Claims about library
   behaviour were tested by running the code, and every label has a written note. A blind second
   reading of 8 of them is set up but not done yet.
4. **Compare with the humans.** The projects' own reviewers left 31 comments on those versions,
   7 of them about real problems.

## 4. The result

| On 30 real pull requests | |
|---|---|
| PRs with no comment | 17 |
| Comments | 15 |
| Real problems | **0** (0–20% at 95% confidence) |
| Wrong | 11 |
| Nits | 4 |
| Real problems the reviewers found that the bot also found | 0 of 7 |

The 78% on my own benchmark didn't carry over at all.

## 5. Why it failed: read the logs, not just the score

Every agent step is stored, so I could see how each bad comment got through:

| How the agent reached "confirmed" | Real PRs (15 bad) | My benchmark (23 posted) |
|---|---|---|
| A normal investigation | 5 | 18 |
| **A fallback with no tools, after the API rejected its real steps** | **7** | 2 |
| **No investigation at all** | **3** | 3 |

**10 of the 15 were confirmed without a finished check.** The model often wrote text where the API expected a
tool call, and the step was thrown away. After enough lost steps, a last-resort call with no
tools answered "confirmed". On my small benchmark this path was rare, so I never saw it matter.

The other mistakes fell into three groups:
- **Wrong facts about libraries:** "anyio streams can't use `with`", "this pydantic class
  doesn't take `strict=True`". The agent reads the repository, not the libraries it imports, so
  it can't check these.
- **Blame for lines the PR didn't change:** it never saw what the PR removed.
- **Test code read as runtime bugs:** tests break things on purpose.

## 6. Does it at least know where to look?

The lines the bot flagged were changed before merge about three times as often as other lines.
That looked like a skill, so I compared it with simple rules marking the same amount of code:

| Method (same 27% of lines) | Reviewer comments caught |
|---|---|
| The bot's findings | 55% |
| Random blocks of the change | 48% |
| **No AI: source files first, then the biggest changes** | **65%** |

A one-line rule beats it. ([realworld/baselines.md](../realworld/baselines.md))

## 7. The fix

Each change answers one failure from section 5 (agent v4, [plan](plans/agent-v4.md)):
- retry a rejected step instead of losing it;
- the no-tools fallback can't confirm;
- show the agent the lines the PR removed;
- no confirming before reading the code;
- a claim that rests on a library's behaviour can't be confirmed;
- findings in test files go in the summary, not inline.

**First try:** the last three were rules in the prompt. Re-checked on the same 15 comments, 7
were still confirmed. The model had ignored the rules.

**Second try:** the same rules, enforced in code. The bot now refuses a verdict given before
any tool call, and the verdict must state its basis.

```mermaid
%%{init: {"xyChart": {"showDataLabel": true}, "themeVariables": {"xyChart": {"plotColorPalette": "#257de0"}}}}%%
xychart-beta
    title "Wrong inline comments, re-checking v3's 15 real-world comments"
    x-axis ["v3 (deployed)", "v4: rules in the prompt", "v4: rules in code"]
    y-axis "Wrong comments posted" 0 --> 12
    bar [11, 5, 0]
```

| v3's 15 real-world comments | v3 | v4, rules in the prompt | v4, rules in code |
|---|---|---|---|
| Still posted inline | 15 | 7 | **1** |
| Of those, wrong | 11 | 5 | **0** |

The one left is true, but minor. Two wrong claims were still confirmed, but both are in test
files, which v4 lists in a collapsed section instead of inline, and one ended on an API error.

**What this does and doesn't show:** these are the same PRs that shaped v4. It shows the fixes
do what they were meant to, not that v4 is good on new code.

**The second check, my synthetic benchmark.** Before running it, I wrote down what v4 had to
do: catch at least 13 of the 16 planted bugs, and post none of the 3 traps.

| My benchmark (23 cases) | v3 | v4 |
|---|---|---|
| Planted bugs caught | 14 of 16 | 13 of 16 (strictly 12) |
| Traps posted | 0 of 3 | **2 of 3** |
| Precision of comments | 78% | 64% |

v4 failed. The step logs showed two things:
- **A rule checks only what it says.** On one trap, Groq rejected v4's first step and it tried
  to confirm without looking. The "look first" rule made it look, and it read the file it had
  already been shown, then confirmed.
- **Part of v3's clean score was luck.** On another trap, v3 had also judged the safe code a
  bug. It was kept off only because its quote cited a file that doesn't exist. (v4's 13th bug
  is credited to a different finding on a line the label also accepts; strictly it caught 12.)

So **each version wins on the cases it was tuned on:** v3 on my benchmark, v4 on these 30 PRs.
On the 4 held-out cases they tie, but those are too easy to tell agents apart. By the rule I
set before the run, v4 isn't deployed. The 24 held-back real PRs, chosen before any of this,
are what would decide between them.

## 8. What I'd tell someone building one

1. **Your own benchmark is your best case.** You wrote it, and you tuned on it. Test on data you
   didn't choose, and decide how before you look.
2. **Read the traces, not just the score.** The biggest cause here was a fallback path, invisible
   in the totals and obvious in the step logs.
3. **A fallback has to fail safe.** "When in doubt, still answer" turned into "when in doubt,
   confirm".
4. **Enforce rules in code.** The model skipped rules written into its prompt. The same rules
   enforced by the code held, but only to the letter: "look before you confirm" was met by a
   look at the file it already had.
5. **Check every fix on a second benchmark, and set the pass rule first.** The fix for real
   code made my synthetic results worse. Each version won only where it was tuned, and the rule
   written before the run decided: not deployed.
6. **Compare with a dumb baseline.** "Three times more likely than other lines" sounded like
   skill. A one-line rule did better.
7. **Infrastructure is the part that worked.** Exactly-once processing, recovery and budgets
   held up under every failure test, after fixing what the tests found. That part transfers to
   any LLM agent.

The code, the data and every label are in this repository: [README](../README.md),
[the real-world report](../realworld/report.md), [the labels](../realworld/labels.csv).

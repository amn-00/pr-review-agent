# testproof: do a PR's new tests prove its change?

## Why

On 30 real PRs, 0 of the AI reviewer's 15 inline comments were real problems
([case study](../case-study.md)). It failed at judging whether code is wrong. This check makes
one claim that needs no judgment, because running the tests settles it:

> The new tests in this PR also pass without its code change, so they don't test the change.

It uses no LLM. The idea isn't new: SWE-bench picks its tasks by tests that fail before a fix and
pass after it. What's measured here is whether it's a useful review comment on real PRs.

**Where it came from, stated:** a first script ran on the 30 replayed PRs (2026-12-28). It flagged
4. One was Starlette #2962, whose reviewer had written "This test passes on master. We want some
condition that proves this PR actually solves the issue"; the merged version has a different test,
which does fail on the old code. The other 3 were noise: 2 PRs changed only comments, 1 only
edited existing tests. The rules below that drop those 3 were written after seeing them. So these
30 PRs are tuning data, and no result on them counts.

## The rule

Every doubt ends in no comment. A PR is flagged only if all of these hold
(`testproof/check.py`):
1. Its Python code changed, beyond comments, docstrings, type hints and formatting. PRs that change compiled
   code, a symlink or a submodule are skipped.
2. It adds at least one test function (not a moved, renamed or edited one).
3. On the PR's own code, every new test runs and passes. So does every other test in the test
   files it touched, unless that test and the rest of its file are unchanged.
4. With the PR's source files put back to their old version, every one of those test cases still
   passes. One case that fails, is skipped or no longer exists counts as proof.
5. Every changed file that isn't put back is known to be harmless: a readme, a licence, a lock
   file, tool settings in the root. A changed `conftest.py`, test helper, test data or example
   means silence, since the change under test could be in there.
6. Six runs of the old code and two of the new give the same answer, so luck can't cause a flag.
7. The lines it touched don't mention the Python version, the platform, type-checker assertions or
   doctests: the change may be real but invisible in this environment.

The first version of the rule was looser. Before it ran on any new PR, an AI agent was asked to
break it, three times, and found over a dozen ways to get a false claim out of it, each reproduced with
real git and pytest. Points 3, 5, 6 and 7 come from that.

## The sets

- **Dev (may be looked at, and the rule tuned on it):** PRs from Kludex/starlette,
  pydantic/pydantic-settings, Kludex/uvicorn and pallets/click. Never the 24 PRs held back in
  `realworld/prs.json`.
- **Test (run once, after the rule is frozen):** those 24, plus PRs from repos that aren't in dev.
  Which repos: pure Python, and their own test suite runs offline in the sandbox on
  default-branch commits from now to 2 years ago. Decided from that alone, before the check runs
  on any of their PRs.
- **Which PRs:** merged, opened in the 2 years before the draw, by a person, not a release; at
  most 300 changed lines in 10 files; changing at least one source `.py` file and one test file.
  A seeded random draw, at most 30 per repo.
- **Which version:** the commit of the first review by someone other than the author, since that's
  when a comment would help. If there was no review, or that commit is gone, the PR's last commit.

## The labels

Each flag on the test set is read twice, by two AI agents that don't see each other's label. The
owner decides where they differ and checks the rest. The report says who labelled.
- **useful:** the PR says it fixes, adds or changes behaviour, and nothing in its tests would
  notice if that change were taken out.
- **noise:** the claim is true, but there was nothing to prove: a refactor, a speed-up, a
  cleanup, typing, or tests added on purpose for behaviour that already worked.
- **wrong:** the claim is false. A test in the PR does fail without the change when run properly.

## Passing (fixed before the test run)

- **Main measure:** useful / all flags. It passes at **70% or more**, with **at least 10 flags**.
  With fewer than 10 the result is "too few to say", not a pass.
- **wrong: 0.** The check's only selling point is that its claim is true.
- **Also reported, whatever it shows:** the 95% interval; how many PRs it could check at all; and
  for flags at the first review, how often a reviewer asked for a better test, and how often the
  merged version has a test that does fail without the change.

If it fails, the README says so.

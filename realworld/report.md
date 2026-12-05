# The bot on real pull requests

Generated 2026-12-05 17:00 UTC from `realworld/`.

**Read this first.**
- **A small sample:** 30 real pull requests from 2 projects. Every rate below
  comes with a 95% interval, and the intervals are wide.
- **Libraries, not applications,** and only PRs that drew a human reviewer's line comment. Such
  PRs may be harder or easier than the average PR.
- **How the labels were made.** Each comment was labelled (`real`, `wrong`, `nit`) by reading the code at that commit with an AI coding assistant, with a written note for each (`labels.csv`). No second reading has been done yet. Part B doesn't depend on them: it compares the bot
  with what the projects' own reviewers did.
- **No recall.** On real code nobody knows the full list of problems, so this report can't say
  what share of them the bot finds. "Caught what reviewers caught" is the closest it gets, and
  reviewers miss things too.
- **The bot was not changed for this evaluation,** and it had never seen these PRs. They were
  chosen by a fixed rule and a seeded random draw before the first replay (`prs.json`).

## Coverage

- Replayed: 30 of 30 sampled PRs; collected: 30.
- Scored: 30. Left out as budget-limited (a daily token budget cut the review short, or the run didn't complete): 0.

## A: are the bot's comments right?

| Repo | PRs | PRs with no inline comment | Inline comments | Real | Wrong | Nit | Precision (real / labelled) | Wrong rate |
|---|---|---|---|---|---|---|---|---|
| Kludex/starlette | 15 | 6 | 10 | 0 | 8 | 2 | 0/10: 0–28% | 8/10: 49–94% |
| pydantic/pydantic-settings | 15 | 11 | 5 | 0 | 3 | 2 | 0/5: 0–43% | 3/5: 23–88% |
| All | 30 | 17 | 15 | 0 | 11 | 4 | 0/15: 0–20% | 11/15: 48–89% |

`real`: a genuine problem a maintainer would want to know about. `wrong`: the claim is false or misreads the code. `nit`: true, but not worth a comment. A PR with no inline comment isn't a failure: a quiet bot is right on a clean PR.

## B: does the bot agree with the human reviewers?

**Bot comments near a reviewer's comment** (same file, within 3 lines, on the version both saw): 3/15: 7–45%. Checked by hand to be about the same issue: 0.

**Did the lines the bot flagged change before the merge?** Of the lines these PRs added, the bot flagged 26.

| Added lines | Changed or removed before merge |
|---|---|
| Flagged by the bot | 12/26: 29–65% |
| Not flagged (the base rate) | 336/2181: 14–17% |

If the bot's lines were picked at random, the chance of this many or more changing is **p = 0.00023** (Fisher's exact test, one-sided). Lines in one PR aren't independent, so read p as a rough guide. A changed line isn't proof the bot was right: the hand labels in A say that.

**Did the bot catch what the reviewers caught?** The reviewers left 31 line comment(s) on the replayed versions; 7 are marked as a real code problem (the rest are style, questions or design talk). The bot commented within 3 lines of 1/7: 3–51% of those problems, and 0 of the matches are confirmed by hand to be the same issue. This isn't recall: reviewers miss things too.

## Production numbers

These are the deployed bot's own figures (Render free tier, Groq free tier), one PR at a time.

- **Cost per PR at Groq's list prices:** $0.0087 on average, $0.0174 at most.
- **Time from the PR being opened to the review:** 5.8 minutes (median), 16.6 at most. Most of it is waiting for the free tier's per-minute token limit.
- **The agent's verdicts on the candidates:** 53 dropped, 43 confirmed, 26 not verified, 19 uncertain.
- **Reviews that hit the per-PR token budget or the time limit:** 9 of 30. The bot then reviews source files first and lists what it skipped.

## Every inline comment

| Replay | Comment | What it says | Label | Near a reviewer's comment | Changed before merge |
|---|---|---|---|---|---|
| 2 | [`pydantic_settings/sources/providers/env.py:370`](https://github.com/amn-00/pydantic-settings/pull/1#discussion_r4541360093) | medium · bug · Swallows JSON decoding errors silently | wrong | no | no |
| 2 | [`tests/test_settings.py:3972`](https://github.com/amn-00/pydantic-settings/pull/1#discussion_r4541360104) | medium · bug · Invalid usage of strict parameter in BaseSettings subclass | wrong | no | no |
| 3 | [`starlette/middleware/gzip.py:183`](https://github.com/amn-00/starlette/pull/2#discussion_r4541444767) | medium · bug · Missing update of started flag may cause duplicate initial messages | nit | yes | yes |
| 5 | [`starlette/routing.py:401`](https://github.com/amn-00/starlette/pull/3#discussion_r4589049117) | medium · bug · Potential UnboundLocalError for non-HTTP/WebSocket scopes | wrong | no | no |
| 7 | [`.github/workflows/main.yml:17`](https://github.com/amn-00/starlette/pull/4#discussion_r4602292126) | medium · bug · Unsupported Python version may cause workflow failures | wrong | no | no |
| 8 | [`pydantic_settings/main.py:176`](https://github.com/amn-00/pydantic-settings/pull/4#discussion_r4616448122) | high · bug · New constructor argument `_env_prefix_target` not validated or stored | wrong | no | no |
| 11 | [`starlette/middleware/exceptions.py:22`](https://github.com/amn-00/starlette/pull/6#discussion_r4630912292) | medium · security · Unvalidated exception handlers may allow execution of attacker-controlled code | wrong | no | no |
| 11 | [`tests/test_exceptions.py:56`](https://github.com/amn-00/starlette/pull/6#discussion_r4630912305) | medium · bug · Catch-all handlers raise NotImplementedError instead of returning a response | wrong | no | yes |
| 14 | [`pydantic_settings/sources/providers/aws.py:70`](https://github.com/amn-00/pydantic-settings/pull/7#discussion_r4642891802) | medium · bug · Assumes 'SecretString' key always present in AWS Secrets Manager response | nit | no | no |
| 17 | [`starlette/testclient.py:292`](https://github.com/amn-00/starlette/pull/9#discussion_r4653274335) | medium · bug · ASGI `client` field should be a tuple, not a list | wrong | no | yes |
| 19 | [`starlette/middleware/base.py:176`](https://github.com/amn-00/starlette/pull/10#discussion_r4684585406) | high · bug · Using synchronous context manager on async streams | wrong | no | no |
| 21 | [`tests/test_formparsers.py:733`](https://github.com/amn-00/starlette/pull/11#discussion_r4719468857) | high · bug · Unary plus before string literal causes TypeError in second test | wrong | no | no |
| 23 | [`starlette/responses.py:142`](https://github.com/amn-00/starlette/pull/12#discussion_r4727217368) | medium · bug · delete_cookie may raise ValueError on unsupported Python versions | nit | no | no |
| 24 | [`docs/index.md:1926`](https://github.com/amn-00/pydantic-settings/pull/12#discussion_r4732732914) | high · bug · Unprotected access to environment variable may raise KeyError in example class | nit | yes | no |
| 25 | [`tests/test_websockets.py:621`](https://github.com/amn-00/starlette/pull/13#discussion_r4732744657) | medium · bug · Calling accept() on a WebSocket already in CONNECTED state | wrong | yes | yes |


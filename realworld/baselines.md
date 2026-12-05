# Does the bot know where to look?

Generated 2026-12-05 16:40 UTC by `realworld/baselines.py`.

Over 30 replayed PRs, every method marks the same 602 of 2207 added lines (27%), PR by PR: as many as the lanes' findings did (±3 lines). The reviewers left 31 line comments on the replayed versions, 7 of them real problems (marked by hand).

| Method | Reviewer comments within 3 lines | Real problems | Marked lines changed before merge |
|---|---|---|---|
| the lanes' findings | 17.0/31 (55%) | 4.0/7 | 25% |
| biggest changes first | 12.0/31 (39%) | 3.0/7 | 21% |
| source files first, then biggest | 20.0/31 (65%) | 4.0/7 | 25% |
| random blocks (average) | 15.0/31 (48%) | 2.7/7 | 23% |

**Reading it:** a simple rule with no AI (source files first, then the biggest blocks of change) marks at least as many reviewer comments as the lanes' findings, and the lanes are only a little ahead of random blocks. So the lanes' findings don't show that the bot knows where reviewers will look. The sample is small: one or two comments move a row by several points.

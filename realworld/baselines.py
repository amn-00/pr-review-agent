"""Does the bot know where to look? Its lanes' findings against simple rules with no AI.

    uv run python -m realworld.baselines

For each replayed PR, the lanes' candidate findings (every category and verdict, ±3 lines)
mark some of the added lines. Each rule below marks the same number of added lines in that PR,
so they're compared at equal coverage. Then, over all 30 PRs:
- how many of the reviewers' line comments on the replayed version fall within 3 lines of a
  marked line, and how many of the 7 they raised that were real problems;
- how many marked lines changed before the merge.

It reads the local clones and outcomes the way realworld.outcomes does, and the hand marks in
reviewer_comments.csv. No LLM, nothing posted. Writes realworld/baselines.md.
"""

import json
import random
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

from app.pipeline.chunking import priority
from realworld.collect import RESULTS_DIR
from realworld.common import read_rows
from realworld.outcomes import NEAR_LINES, REVIEWER_FILE, diff_lines
from realworld.replay import GITHUB_URL, WORK_DIR, fetch_upstream_pull

OUT_FILE = Path(__file__).parent / "baselines.md"
RANDOM_DRAWS = 200
SEED = 0

Line = tuple[str, int]
Run = tuple[str, list[int]]


def runs(added: dict[str, set[int]]) -> list[Run]:
    """The PR's added lines as contiguous runs, one per (file, block of consecutive lines)."""
    out = []
    for path, lines in added.items():
        block: list[int] = []
        for line in sorted(lines):
            if block and line != block[-1] + 1:
                out.append((path, block))
                block = []
            block.append(line)
        if block:
            out.append((path, block))
    return out


def take(ordered: Iterable[Run], budget: int) -> set[Line]:
    """Lines from runs in this order until `budget` lines are marked."""
    marked: set[Line] = set()
    for path, lines in ordered:
        if len(marked) >= budget:
            break
        marked.update((path, line) for line in lines[: budget - len(marked)])
    return marked


def lane_marks(findings: list[dict], added: dict[str, set[int]]) -> set[Line]:
    """Added lines within NEAR_LINES of any lane finding."""
    return {
        (f["file"], line)
        for f in findings
        for line in range(f["line_start"] - NEAR_LINES, f["line_end"] + NEAR_LINES + 1)
        if line in added.get(f["file"], set())
    }


def hit(marked: set[Line], comment: dict) -> bool:
    line = int(comment["line"])
    return any((comment["file"], line + d) in marked for d in range(-NEAR_LINES, NEAR_LINES + 1))


def score(marked: set[Line], comments: list[dict], changed: set[Line]) -> list[float]:
    """[reviewer comments hit, real problems hit, marked lines changed, marked lines]."""
    return [
        sum(hit(marked, c) for c in comments),
        sum(hit(marked, c) for c in comments if c["problem"] == "yes"),
        len(marked & changed),
        len(marked),
    ]


METHODS = ("the lanes' findings", "biggest changes first", "source files first, then biggest")


def pr_scores(result: dict, comments: list[dict], rng: random.Random) -> dict[str, list[float]]:
    upstream = result["upstream"]
    work = WORK_DIR / upstream["repo"].split("/")[1]
    final = fetch_upstream_pull(work, f"{GITHUB_URL}/{upstream['repo']}.git", upstream["number"])
    added = diff_lines(work, upstream["merge_base_sha"], upstream["replay_sha"], "new")
    changed = {
        (path, line)
        for path, lines in diff_lines(work, upstream["replay_sha"], final, "old").items()
        for line in lines
    }
    lanes = lane_marks(result["findings"], added)
    budget = len(lanes)
    blocks = runs(added)
    marks = {
        METHODS[0]: lanes,
        METHODS[1]: take(sorted(blocks, key=lambda r: -len(r[1])), budget),
        METHODS[2]: take(sorted(blocks, key=lambda r: (priority(r[0]), -len(r[1]))), budget),
    }
    scores = {name: score(m, comments, changed) for name, m in marks.items()}
    draws = [0.0, 0.0, 0.0, 0.0]
    for _ in range(RANDOM_DRAWS):
        shuffled = blocks[:]
        rng.shuffle(shuffled)
        draws = [
            a + b
            for a, b in zip(draws, score(take(shuffled, budget), comments, changed), strict=True)
        ]
    scores["random blocks (average)"] = [x / RANDOM_DRAWS for x in draws]
    scores["_added"] = [sum(len(lines) for lines in added.values()), 0, 0, 0]
    return scores


def report(totals: dict[str, list[float]], prs: int, comments: int, problems: int) -> str:
    added = totals.pop("_added")[0]
    marked = totals[METHODS[0]][3]
    lines = [
        "# Does the bot know where to look?",
        "",
        f"Generated {datetime.now(UTC):%Y-%m-%d %H:%M} UTC by `realworld/baselines.py`.",
        "",
        f"Over {prs} replayed PRs, every method marks the same {marked:.0f} of {added} added "
        f"lines ({marked / added:.0%}), PR by PR: as many as the lanes' findings did (±"
        f"{NEAR_LINES} lines). The reviewers left {comments} line comments on the replayed "
        f"versions, {problems} of them real problems (marked by hand).",
        "",
        "| Method | Reviewer comments within 3 lines | Real problems | Marked lines changed "
        "before merge |",
        "|---|---|---|---|",
    ]
    for name, (hits, real, changed, count) in totals.items():
        lines.append(
            f"| {name} | {hits:.1f}/{comments} ({hits / comments:.0%}) | {real:.1f}/{problems} | "
            f"{changed / count:.0%} |"
        )
    lines += [
        "",
        "**Reading it:** a simple rule with no AI (source files first, then the biggest blocks of "
        "change) marks at least as many reviewer comments as the lanes' findings, and the lanes "
        "are only a little ahead of random blocks. So the lanes' findings don't show that the "
        "bot knows where reviewers will look. The sample is small: one or two comments move a "
        "row by several points.",
        "",
    ]
    return "\n".join(lines)


def main() -> None:
    results = sorted(
        (json.loads(p.read_text(encoding="utf-8")) for p in RESULTS_DIR.glob("*.json")),
        key=lambda r: r["k"],
    )
    reviewer_rows = read_rows(REVIEWER_FILE)
    rng = random.Random(SEED)
    totals: dict[str, list[float]] = {}
    for result in results:
        comments = [c for c in reviewer_rows if int(c["k"]) == result["k"]]
        for name, values in pr_scores(result, comments, rng).items():
            totals[name] = [
                a + b for a, b in zip(totals.get(name, [0, 0, 0, 0]), values, strict=True)
            ]
    problems = sum(c["problem"] == "yes" for c in reviewer_rows)
    OUT_FILE.write_text(
        report(totals, len(results), len(reviewer_rows), problems), encoding="utf-8"
    )
    print(f"Wrote {OUT_FILE}")


if __name__ == "__main__":
    main()

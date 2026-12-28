"""Choose the pull requests to check: a fixed rule, then a seeded random draw, before the check
has run on any of them (docs/plans/testproof.md, "The sets").

    uv run python -m testproof.bench.select dev
    uv run python -m testproof.bench.select test

Adds the set to testproof/bench/prs.json, from the repos whose envs/<name>.json names that set.
A set is drawn once. It reads public GitHub data only, as the owner (`gh auth login`).
"""

import argparse
import json
import random
import sys
from collections import Counter
from datetime import UTC, datetime

import httpx

from realworld.common import get, gh_token, github_client, iter_items
from realworld.select import (
    MAX_FILES,
    MAX_LINES,
    WINDOW,
    first_human_review,
    pull_reject_reason,
)
from realworld.select import PRS_FILE as REALWORLD_PRS_FILE
from testproof.bench.sandbox import BENCH, load_repos
from testproof.check import Kind, kind_of

PRS_FILE = BENCH / "prs.json"
SEED = 20261228
PER_REPO = 30


def used_before(name: str, realworld: dict, drawn: list[dict]) -> set[tuple[str, int]]:
    """The PRs that set `name` can't draw. The replayed 30 are tuning data, so only dev may have
    them. The held-back 24 are never dev's, and test gets them without a draw."""
    used = realworld["reserve"] + drawn
    if name == "test":
        used = used + realworld["sample"]
    return {(entry["repo"], entry["number"]) for entry in used}


def shuffled(pulls: list[dict], seed: int, repo: str) -> list[dict]:
    """In an order that depends only on the seed, the repo and which PRs there are."""
    ordered = sorted(pulls, key=lambda pull: pull["number"])
    random.Random(f"{seed}:{repo}").shuffle(ordered)
    return ordered


def version_to_check(pull: dict, review: dict | None, commit_shas: list[str]) -> tuple[str, bool]:
    """The commit to check, and whether it's the one the first reviewer saw. `commit_shas` are
    the commits the PR ended up with: a force-push drops the reviewed one from them."""
    if review and review["commit_id"] in commit_shas:
        return review["commit_id"], True
    return pull["head"]["sha"], False


def is_source_python(path: str) -> bool:
    return path.endswith(".py") and kind_of(path) == Kind.SOURCE


def count_lines(files: list[dict]) -> int:
    return sum(file["additions"] + file["deletions"] for file in files)


def diff_reject_reason(files: list[dict]) -> str | None:
    """`files` are those of the version to check, as GitHub's compare API lists them."""
    if len(files) > MAX_FILES:
        return f"more than {MAX_FILES} files"
    if count_lines(files) > MAX_LINES:
        return f"more than {MAX_LINES} changed lines"
    if not any(is_source_python(file["filename"]) for file in files):
        return "no source .py file"
    if not any(kind_of(file["filename"]) == Kind.TEST for file in files):
        return "no test file"
    return None


def find_candidates(
    http: httpx.Client, repo: str, since: datetime, used: set[tuple[str, int]]
) -> tuple[list[dict], Counter]:
    """The PRs of `repo` opened since `since` that pass the rules needing only the list of PRs,
    and how many each of those rules turned away."""
    candidates: list[dict] = []
    rejected: Counter = Counter()
    newest_first = {"state": "closed", "sort": "created", "direction": "desc"}
    for pull in iter_items(http, f"/repos/{repo}/pulls", newest_first):
        if datetime.fromisoformat(pull["created_at"]) < since:
            break  # the rest are older still
        reason = pull_reject_reason(pull)
        if not reason and (repo, pull["number"]) in used:
            reason = "used before or held back"
        if reason:
            rejected[reason] += 1
        else:
            candidates.append(pull)
    return candidates, rejected


def look_at(http: httpx.Client, name: str, repo: str, pull: dict) -> tuple[dict, str | None]:
    """The PR as a prs.json entry, and why it doesn't qualify, if so. Two or three requests."""
    url = f"/repos/{repo}/pulls/{pull['number']}"
    review = first_human_review(pull, list(iter_items(http, f"{url}/reviews")))
    commit_shas = [c["sha"] for c in iter_items(http, f"{url}/commits")] if review else []
    head_sha, at_first_review = version_to_check(pull, review, commit_shas)
    # Three dots: the diff from the merge base, which is what a PR shows.
    compare = get(http, f"/repos/{repo}/compare/{pull['base']['sha']}...{head_sha}").json()
    files = compare.get("files", [])
    entry = {
        "set": name,
        "repo": repo,
        "number": pull["number"],
        "title": pull["title"],
        "url": pull["html_url"],
        "base_sha": compare["merge_base_commit"]["sha"],
        "head_sha": head_sha,
        "at_first_review": at_first_review,
        "merge_sha": pull["merge_commit_sha"],
        "files": len(files),
        "lines": count_lines(files),
    }
    return entry, diff_reject_reason(files)


def draw_repo(
    http: httpx.Client, name: str, repo: str, since: datetime, used: set[tuple[str, int]]
) -> tuple[list[dict], dict]:
    """The first PER_REPO qualifying PRs of the shuffled candidates, and the counts. Shuffling
    before looking is what makes it a random draw although the walk stops early."""
    candidates, rejected = find_candidates(http, repo, since, used)
    entries: list[dict] = []
    examined = 0
    for pull in shuffled(candidates, SEED, repo):
        if len(entries) == PER_REPO:
            break
        examined += 1
        entry, reason = look_at(http, name, repo, pull)
        if reason:
            rejected[reason] += 1
        else:
            entries.append(entry)
    counts = {
        "candidates": len(candidates),  # passed the rules that need only the list of PRs
        "examined": examined,  # of those, in shuffled order, until PER_REPO qualified
        "qualifying": len(entries),
        "rejected": dict(rejected),
    }
    return entries, counts


def from_reserve(entry: dict, pull: dict) -> dict:
    """One of the 24 PRs held back in realworld/prs.json, as a prs.json entry here."""
    return {
        "set": "test",
        "repo": entry["repo"],
        "number": entry["number"],
        "title": pull["title"],
        "url": pull["html_url"],
        "base_sha": entry["merge_base_sha"],
        "head_sha": entry["replay_sha"],
        "at_first_review": True,
        "merge_sha": pull["merge_commit_sha"],
        "files": entry["files"],
        "lines": entry["lines"],
        "reserve": True,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("set", choices=("dev", "test"))
    name = parser.parse_args().set

    data = {"draws": {}, "prs": []}
    if PRS_FILE.exists():
        data = json.loads(PRS_FILE.read_text(encoding="utf-8"))
    if name in data["draws"]:
        sys.exit(f"{PRS_FILE} already has the {name} set. A set is drawn once.")
    repos = sorted(repo for repo, entry in load_repos().items() if entry["set"] == name)
    if not repos:
        sys.exit(f"No envs/<name>.json has the set {name}.")

    realworld = json.loads(REALWORLD_PRS_FILE.read_text(encoding="utf-8"))
    used = used_before(name, realworld, data["prs"])
    now = datetime.now(UTC)
    prs, counts = [], {}
    with github_client(gh_token()) as http:
        for repo in repos:
            entries, counts[repo] = draw_repo(http, name, repo, now - WINDOW, used)
            prs += entries
            at_review = sum(entry["at_first_review"] for entry in entries)
            print(
                f"{repo}: {len(entries)} drawn ({at_review} at the first review), "
                f"{counts[repo]['examined']} of {counts[repo]['candidates']} candidates examined",
                flush=True,
            )
            for reason, count in Counter(counts[repo]["rejected"]).most_common():
                print(f"  turned away, {reason}: {count}")
        if name == "test":
            for entry in realworld["reserve"]:
                pull = get(http, f"/repos/{entry['repo']}/pulls/{entry['number']}").json()
                prs.append(from_reserve(entry, pull))
            print(f"{len(realworld['reserve'])} held back in realworld/prs.json")

    data["draws"][name] = {
        "drawn_at": now.isoformat(timespec="seconds"),
        "seed": SEED,
        "rule": {
            "window_days": WINDOW.days,
            "max_lines": MAX_LINES,
            "max_files": MAX_FILES,
            "per_repo": PER_REPO,
        },
        "repos": counts,
    }
    data["prs"] += prs
    PRS_FILE.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
    print(f"Wrote {len(prs)} {name} PRs to {PRS_FILE}")


if __name__ == "__main__":
    main()

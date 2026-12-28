"""Run the check on the chosen pull requests, or try out a repo's environment.

    uv run python -m testproof.bench.run dev              the tuning set
    uv run python -m testproof.bench.run test             the real test (once the rules are fixed)
    uv run python -m testproof.bench.run --smoke REPO     the repo's whole suite on old and new
                                                          default-branch commits; no PRs

Results go to testproof/bench/results/<set>.json. Resumable: a finished PR isn't run again.
"""

import argparse
import json
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path

from testproof.bench.sandbox import (
    BENCH,
    build,
    checkout,
    clone,
    fetch_pulls,
    load_repos,
    run_tests,
)
from testproof.check import SYMLINK, Kind, check, git, kind_of, read_change, take_out_change

PRS_FILE = BENCH / "prs.json"
RESULTS = BENCH / "results"
WORKERS = 4


def run_pr(pr: dict, settings: dict) -> dict:
    repo = clone(pr["repo"])
    change = read_change(repo, pr["base_sha"], pr["head_sha"])
    if not change.skip and (links := code_links(repo, change.head)):
        # Windows can't always make links, so a link to swapped code would keep the PR's version.
        change.doubt = f"the repo has symlinks in its code ({links[0]})"
    logs = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        new, old = Path(folder) / "new", Path(folder) / "old"
        if not change.skip:
            checkout(repo, change.head, new)
            checkout(repo, change.head, old)
            take_out_change(repo, old, change)

        def run(tree: Path):
            result = run_tests(pr["repo"], settings, tree, change.test_files)
            logs.append(result.log[-1500:])
            return result

        result = check(change, lambda: run(new), lambda: run(old))
    return {
        **pr,
        **asdict(result),
        "source": list(change.source),
        "test_files": change.test_files,
        "logs": logs,
    }


def code_links(repo: Path, commit: str) -> list[str]:
    entries = git(repo, "ls-tree", "-r", "-z", commit).decode().split("\0")[:-1]
    links = [entry.split("\t")[1] for entry in entries if entry.startswith(SYMLINK)]
    return [path for path in links if kind_of(path) == Kind.SOURCE]


def run_set(name: str) -> None:
    repos = load_repos()
    prs = [p for p in json.loads(PRS_FILE.read_text(encoding="utf-8"))["prs"] if p["set"] == name]
    RESULTS.mkdir(exist_ok=True)
    out = RESULTS / f"{name}.json"
    done = json.loads(out.read_text(encoding="utf-8")) if out.exists() else []
    finished = {(row["repo"], row["number"]) for row in done}
    todo = [p for p in prs if (p["repo"], p["number"]) not in finished]
    for repo in sorted({p["repo"] for p in todo}):
        fetch_pulls(repo, [p["number"] for p in todo if p["repo"] == repo])
        build(repo)
    with ThreadPoolExecutor(WORKERS) as pool:
        for row in pool.map(lambda p: run_pr(p, repos[p["repo"]]), todo):
            done.append(row)
            out.write_text(json.dumps(done, indent=1) + "\n", encoding="utf-8")
            print(f"{row['repo']}#{row['number']}: {row['verdict']} ({row['reason']})", flush=True)


def smoke(repo: str) -> None:
    settings, path = load_repos()[repo], clone(repo)
    build(repo)

    def suite(age: str) -> tuple:
        commit = git(path, "rev-list", "-1", f"--before={age}", "origin/HEAD").decode().strip()
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            tree = Path(folder) / "tree"
            checkout(path, commit, tree)
            tracked = git(path, "ls-tree", "-r", "--name-only", commit).decode().splitlines()
            run = run_tests(repo, settings, tree, [f for f in tracked if kind_of(f) == Kind.TEST])
        return age, commit, run

    ages = ("now", "8 months ago", "16 months ago", "2 years ago")
    with ThreadPoolExecutor(WORKERS) as pool:
        results = list(pool.map(suite, ages))
    for age, commit, run in results:
        counts = {o: list(run.outcomes.values()).count(o) for o in ("passed", "failed", "skipped")}
        print(f"{age:>14} {commit[:8]} finished={run.ok} {counts}", flush=True)
        if not run.ok or counts["failed"]:
            print("   ", run.log[-1200:].replace("\n", "\n    "))


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # logs hold any character
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("set", nargs="?", choices=("dev", "test"))
    parser.add_argument("--smoke", metavar="REPO")
    args = parser.parse_args()
    if args.smoke:
        smoke(args.smoke)
    elif args.set:
        run_set(args.set)
    else:
        parser.error("name a set, or --smoke REPO")


if __name__ == "__main__":
    main()

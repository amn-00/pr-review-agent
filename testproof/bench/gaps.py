"""Find each PR's unprotected pieces: undo one changed piece at a time and run every test.

    uv run python -m testproof.bench.gaps dev|test

Results go to testproof/bench/results/<set>-gaps.json. Resumable: a finished PR isn't run again.
"""

import argparse
import json
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from testproof.bench.run import PRS_FILE, RESULTS, code_links
from testproof.bench.sandbox import build, checkout, clone, fetch_pulls, load_repos, run_tests
from testproof.check import Kind, Run, git, kind_of, read_change
from testproof.pieces import Piece, find_pieces

WORKERS = 5
# More pieces than this is a big change, and running every test for each takes too long.
MAX_PIECES = 14
# Whole-suite runs without a piece before calling it unprotected, so luck isn't enough.
SUITE_RUNS = 2


def passed(run: Run) -> set:
    return {case for case, outcome in run.outcomes.items() if outcome == "passed"}


def put_back(tree: Path, piece: Piece) -> None:
    (tree / piece.path).write_text(piece.without, encoding="utf-8", newline="")


def check_pr(pr: dict, settings: dict) -> dict:
    repo = clone(pr["repo"])
    change = read_change(repo, pr["base_sha"], pr["head_sha"])
    row = {**pr, "skip": "", "pieces": 0, "gaps": []}
    if links := code_links(repo, change.head):
        return {**row, "skip": f"the repo has symlinks in its code ({links[0]})"}
    # change.skip isn't used: some of its reasons are about the PR's tests, not its code.
    pieces = find_pieces(repo, change)
    row["pieces"] = len(pieces)
    if not pieces:
        return {**row, "skip": "no piece to check"}
    if len(pieces) > MAX_PIECES:
        return {**row, "skip": f"more than {MAX_PIECES} pieces"}
    tracked = git(repo, "ls-tree", "-r", "--name-only", change.head).decode().splitlines()
    suite = [file for file in tracked if kind_of(file) == Kind.TEST]

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        tree = Path(folder) / "tree"
        checkout(repo, change.head, tree)

        def run(files: list[str]) -> Run:
            return run_tests(pr["repo"], settings, tree, files)

        whole = run(suite)
        if not whole.ok:
            return {**row, "skip": "the project's tests didn't run", "log": whole.log[-1500:]}
        nearby = run(change.test_files) if change.test_files else None

        def protected(files: list[str], before: Run) -> bool:
            """A test that passes on the PR's code doesn't without the piece."""
            after = run(files)
            return not after.ok or bool(passed(before) - passed(after))

        for piece in pieces:
            file = tree / piece.path
            original = file.read_bytes()
            put_back(tree, piece)
            # The PR's own tests first: they're quick, and they usually notice.
            if not (nearby and nearby.ok and protected(change.test_files, nearby)) and not any(
                protected(suite, whole) for _ in range(SUITE_RUNS)
            ):
                row["gaps"].append({"path": piece.path, "line": piece.start, "end": piece.end})
            file.write_bytes(original)
    return row


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("set", choices=("dev", "test"))
    name = parser.parse_args().set

    repos = load_repos()
    prs = [p for p in json.loads(PRS_FILE.read_text(encoding="utf-8"))["prs"] if p["set"] == name]
    out = RESULTS / f"{name}-gaps.json"
    done = json.loads(out.read_text(encoding="utf-8")) if out.exists() else []
    finished = {(row["repo"], row["number"]) for row in done}
    todo = [p for p in prs if (p["repo"], p["number"]) not in finished]
    for repo in sorted({p["repo"] for p in todo}):
        fetch_pulls(repo, [p["number"] for p in todo if p["repo"] == repo])
        build(repo)
    with ThreadPoolExecutor(WORKERS) as pool:
        jobs = [pool.submit(check_pr, p, repos[p["repo"]]) for p in todo]
        for job in as_completed(jobs):  # a slow PR doesn't hold up saving the others
            row = job.result()
            done.append(row)
            out.write_text(json.dumps(done, indent=1) + "\n", encoding="utf-8")
            print(
                f"{row['repo']}#{row['number']}: {len(row['gaps'])} of {row['pieces']} pieces "
                f"unprotected {row['skip']}",
                flush=True,
            )


if __name__ == "__main__":
    main()

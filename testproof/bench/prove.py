"""Ask the AI to prove each unprotected piece that testproof.bench.gaps found.

    uv run python -m testproof.bench.prove dev|test

Results go to testproof/bench/results/<set>-proofs.json. Resumable: it stops when Groq's free
daily limit is used up, and carries on from there the next time. Needs GROQ_API_KEY.
"""

import argparse
import json
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path, PurePosixPath

import httpx

from app.config import Settings
from app.llm.groq import GROQ_URL
from realworld.common import get, gh_token, github_client
from testproof.bench.gaps import put_back
from testproof.bench.run import RESULTS
from testproof.bench.sandbox import build, checkout, clone, fetch_pulls, load_repos, run_tests
from testproof.check import git, read_change
from testproof.pieces import find_pieces
from testproof.prove import SCHEMA, prove, question

MODEL = "openai/gpt-oss-20b"
# Groq counts these and the prompt against its 8,000 tokens a minute.
MAX_OUTPUT_TOKENS = 3000
LONGEST_WAIT = 120  # seconds. A longer one means that the daily limit is reached
ONLINE_TRIES = 6
WORKERS = 2


class DailyLimit(Exception):
    pass


class Groq:
    def __init__(self, key: str):
        self.http = httpx.Client(timeout=120, headers={"Authorization": f"Bearer {key}"})
        self.tokens = 0

    def ask(self, messages: list[dict]) -> dict | None:
        body = {
            "model": MODEL,
            "messages": messages,
            "reasoning_effort": "medium",
            "max_completion_tokens": MAX_OUTPUT_TOKENS,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "answer", "strict": True, "schema": SCHEMA},
            },
        }
        failures = 0
        while failures < ONLINE_TRIES:
            try:
                response = self.http.post(GROQ_URL, json=body)
            except httpx.TransportError:
                response = None
            if response is None or response.status_code >= 500:
                failures += 1
                time.sleep(5 * failures)
            elif response.status_code == 429:
                wait = float(response.headers.get("retry-after", 5))
                if wait > LONGEST_WAIT:
                    raise DailyLimit(response.text[:300])
                time.sleep(wait + 1)
            elif response.status_code == 400 and "json_validate_failed" in response.text:
                return None
            elif response.is_error:
                raise RuntimeError(f"Groq {response.status_code}: {response.text[:300]}")
            else:
                data = response.json()
                self.tokens += data["usage"]["total_tokens"]
                try:
                    return json.loads(data["choices"][0]["message"]["content"])
                except ValueError:  # cut off at the output limit
                    return None
        raise RuntimeError("no connection to Groq")


def prove_gap(row: dict, gap: dict, body: str, settings: dict, groq: Groq) -> dict:
    repo = clone(row["repo"])
    change = read_change(repo, row["base_sha"], row["head_sha"])
    piece = next(
        p for p in find_pieces(repo, change) if (p.path, p.start) == (gap["path"], gap["line"])
    )

    def diff(paths: list[str]) -> str:
        if not paths:
            return ""
        output = git(repo, "diff", "--no-renames", "-U2", change.base, change.head, "--", *paths)
        return output.decode("utf-8", errors="replace")

    def show(path: str) -> str:
        return git(repo, "show", f"{change.head}:{path}").decode("utf-8", errors="replace")

    # Next to the PR's own tests, so that it can use the same fixtures.
    nearby = change.test_files[0] if change.test_files else "tests/test_x.py"
    name = str(PurePosixPath(nearby).parent / "test_testproof_ai.py")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        new, old = Path(folder) / "new", Path(folder) / "old"
        checkout(repo, change.head, new)
        checkout(repo, change.head, old)
        put_back(old, piece)

        def run_in(tree: Path):
            def run(test: str):
                file = tree / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(test, encoding="utf-8", newline="")
                return run_tests(row["repo"], settings, tree, [name])

            return run

        messages = question(
            row["title"],
            body,
            piece,
            show(piece.path),
            diff(list(change.source)),
            show(nearby) if change.test_files else "",
            diff(change.test_files),
        )
        proof = prove(messages, groq.ask, run_in(new), run_in(old))
    keys = ("set", "repo", "number", "title", "url", "at_first_review")
    return {
        **{key: row[key] for key in keys},
        **gap,
        "old": piece.old,
        "new": piece.new,
        **asdict(proof),
        "model": MODEL,
    }


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("set", choices=("dev", "test"))
    name = parser.parse_args().set

    rows = json.loads((RESULTS / f"{name}-gaps.json").read_text(encoding="utf-8"))
    out = RESULTS / f"{name}-proofs.json"
    done = json.loads(out.read_text(encoding="utf-8")) if out.exists() else []
    finished = {(p["repo"], p["number"], p["path"], p["line"]) for p in done}
    todo = [
        (row, gap)
        for row in rows
        for gap in row["gaps"]
        if (row["repo"], row["number"], gap["path"], gap["line"]) not in finished
    ]
    pulls = {(row["repo"], row["number"]) for row, _ in todo}
    for repo in sorted({repo for repo, _ in pulls}):
        fetch_pulls(repo, sorted(number for name_, number in pulls if name_ == repo))
        build(repo)
    with github_client(gh_token()) as http:
        bodies = {
            (repo, number): get(http, f"/repos/{repo}/pulls/{number}").json()["body"] or ""
            for repo, number in sorted(pulls)
        }

    repos, groq = load_repos(), Groq(Settings().groq_api_key.get_secret_value())
    with ThreadPoolExecutor(WORKERS) as pool:
        jobs = [
            pool.submit(
                prove_gap, row, gap, bodies[row["repo"], row["number"]], repos[row["repo"]], groq
            )
            for row, gap in todo
        ]
        for job in jobs:
            try:
                proof = job.result()
            except DailyLimit as limit:
                pool.shutdown(wait=False, cancel_futures=True)
                print(f"Groq's daily limit is reached, run this again later: {limit}")
                break
            done.append(proof)
            out.write_text(json.dumps(done, indent=1) + "\n", encoding="utf-8")
            verdict = f"PROVED ({proof['kind']})" if proof["proved"] else "silent"
            print(
                f"{proof['repo']}#{proof['number']} {proof['path']}:{proof['line']}: {verdict}, "
                f"{len(proof['tries'])} tries",
                flush=True,
            )
    print(f"{len(done)} of {len(finished) + len(todo)} pieces done, {groq.tokens} tokens used")


if __name__ == "__main__":
    main()

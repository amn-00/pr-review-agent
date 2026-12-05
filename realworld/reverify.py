"""Stage A of docs/plans/agent-v4.md: re-run only the agent, with the current code and prompt,
on the behaviour findings v3 judged in the 30 real-world replays.

    uv run python -m realworld.reverify [--budget 150000]

For each finding it rebuilds the PR's chunks from the fork exactly as the worker does
(`load_chunks`), downloads the repo at the replayed commit, and runs `verify_finding`. It reads
GitHub with the GitHub CLI's login and calls Groq with GROQ_API_KEY from the local .env.
Nothing is posted and no database is used.

Findings go in this order: the 15 v3 posted, then the ones v3 left uncertain, then the ones it
dropped. Results are written to realworld/reverify/v4.json after every finding, so a run that
stops (budget, daily quota, dropped connection) carries on where it left off.

These 30 PRs shaped v4, so the numbers are a dev check, not a result (plan, Stage A).
"""

import argparse
import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

import httpx

from app.agent.loop import AGENT_PROMPT_VERSION, verify_finding
from app.agent.snapshot import Snapshot, extract
from app.agent.tools import AgentTools
from app.agent.verify import _chunk_for
from app.config import get_settings
from app.llm.groq import GroqClient
from app.pipeline.chunking import is_test_path
from app.pipeline.lanes import Candidate
from app.worker import load_chunks
from realworld.collect import RESULTS_DIR
from realworld.common import get, gh_token, github_client, iter_items

OUT_FILE = Path(__file__).parent / "reverify" / f"{AGENT_PROMPT_VERSION}.json"
BEHAVIOUR = ("bug", "performance", "security")
# v3's groups, in the order they're re-checked: what it posted matters most.
GROUPS = ("posted", "uncertain", "dropped")
# Generous: the agent's own limits (6 steps, 12K tokens, 120 s of work) still apply, and this
# leaves room to wait out Groq's per-minute limit.
FINDING_DEADLINE_SECONDS = 600


def run_failed(reason: str) -> bool:
    """The run failed, not the agent: out of time (e.g. the daily quota) or Groq unreachable.
    Not recorded, and the run stops. A Groq 400 is the model's own bad output, which prod also
    ends as "uncertain", so it's recorded like any verdict."""
    if reason.startswith("time limit"):
        return True
    return reason.startswith("agent error") and "Groq 400" not in reason


def posts_inline(finding: dict) -> bool:
    """What prod would post as an inline comment: confirmed, and not in a test file."""
    return finding["v4"]["verdict"] == "confirmed" and not is_test_path(finding["file"])


def group(finding: dict) -> str | None:
    """v3's outcome for a behaviour finding it judged; None for anything else."""
    if finding["category"] not in BEHAVIOUR or finding["verdict"] is None:
        return None
    if finding["posted"]:
        return "posted"
    return finding["verdict"] if finding["verdict"] in ("uncertain", "dropped") else None


def select(results: list[dict]) -> list[tuple[dict, dict]]:
    """(result, finding) pairs to re-check, v3's posted findings first."""
    picked = [(r, f) for r in results for f in r["findings"] if group(f)]
    return sorted(picked, key=lambda rf: (GROUPS.index(group(rf[1])), rf[0]["k"], rf[1]["id"]))


def candidate(finding: dict) -> Candidate:
    return Candidate(
        lane=finding["lane"],
        prompt_version=finding["prompt_version"],
        file=finding["file"],
        line_start=finding["line_start"],
        line_end=finding["line_end"],
        category=finding["category"],
        severity=finding["severity"],
        title=finding["title"],
        explanation=finding["explanation"],
        suggested_fix=finding["suggested_fix"],
    )


class ForkGitHub:
    """The three GitHub calls the agent and `load_chunks` make, read with the owner's login.
    The forks are public; the installation ID is ignored."""

    def __init__(self, http: httpx.Client):
        self._http = http

    async def list_pull_files(self, installation_id: int, repo: str, number: int) -> list[dict]:
        url = f"/repos/{repo}/pulls/{number}/files"
        return await asyncio.to_thread(lambda: list(iter_items(self._http, url)))

    async def get_file_content(self, installation_id: int, repo: str, path: str, ref: str) -> str:
        url = f"/repos/{repo}/contents/{quote(path)}"
        headers = {"Accept": "application/vnd.github.raw+json"}
        response = await asyncio.to_thread(
            get, self._http, url, params={"ref": ref}, headers=headers
        )
        return response.text

    async def list_check_runs(self, installation_id: int, repo: str, sha: str) -> list[dict]:
        url = f"/repos/{repo}/commits/{sha}/check-runs"
        response = await asyncio.to_thread(get, self._http, url)
        return response.json()["check_runs"]

    def snapshot(self, repo: str, sha: str, folder: Path) -> Snapshot:
        """The repo at `sha`, extracted with the agent's own size limits."""
        archive = folder / "repo.tar.gz"
        archive.write_bytes(get(self._http, f"/repos/{repo}/tarball/{sha}").content)
        root = folder / "repo"
        complete = extract(archive, root)
        archive.unlink()
        if not complete:
            return Snapshot(root, complete=False, problem="the repository is too large")
        return Snapshot(root)


def read_done() -> dict:
    if OUT_FILE.exists():
        return json.loads(OUT_FILE.read_text(encoding="utf-8"))
    return {"prompt_version": AGENT_PROMPT_VERSION, "findings": {}}


def write_done(done: dict) -> None:
    OUT_FILE.parent.mkdir(exist_ok=True)
    OUT_FILE.write_text(json.dumps(done, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


def summary(done: dict) -> str:
    """How v4 judged each of v3's groups, and how many v4 would post inline."""
    lines = []
    for name in GROUPS:
        rows = [f for f in done["findings"].values() if f["v3"] == name]
        if not rows:
            continue
        counts = {
            v: sum(f["v4"]["verdict"] == v for f in rows)
            for v in ("confirmed", "dropped", "uncertain")
        }
        lines.append(
            f"v3 {name} ({len(rows)}): v4 confirmed {counts['confirmed']}, dropped "
            f"{counts['dropped']}, uncertain {counts['uncertain']}; would post inline "
            f"{sum(posts_inline(f) for f in rows)}"
        )
    return "\n".join(lines)


async def run(budget: int) -> None:
    settings = get_settings()
    if settings.groq_api_key.get_secret_value() in ("", "gsk_change-me"):
        sys.exit("Set GROQ_API_KEY in .env to your real Groq key (Render -> Environment).")
    results = [json.loads(p.read_text(encoding="utf-8")) for p in RESULTS_DIR.glob("*.json")]
    todo = [(r, f) for r, f in select(results)]
    done = read_done()
    if done["prompt_version"] != AGENT_PROMPT_VERSION:
        sys.exit(f"{OUT_FILE} holds another prompt version's results.")
    todo = [(r, f) for r, f in todo if str(f["id"]) not in done["findings"]]
    print(f"{len(done['findings'])} done, {len(todo)} to go, prompt {AGENT_PROMPT_VERSION}")

    spent = 0
    prepared: dict[int, tuple] = {}  # k -> (chunks, tools)
    with tempfile.TemporaryDirectory() as tmp, github_client(gh_token()) as http:
        fork_github = ForkGitHub(http)
        groq = GroqClient(httpx.AsyncClient(), settings.groq_api_key.get_secret_value())
        try:
            for result, finding in todo:
                if spent >= budget:
                    print(f"Stopping: {spent} tokens used, budget {budget}.")
                    break
                k, fork = result["k"], result["fork"]
                if k not in prepared:
                    folder = Path(tmp) / str(k)
                    folder.mkdir()
                    snapshot = await asyncio.to_thread(
                        fork_github.snapshot, fork["repo"], fork["head_sha"], folder
                    )
                    chunks, _, _ = await load_chunks(
                        fork_github, 0, fork["repo"], fork["pull"], fork["head_sha"]
                    )
                    tools = AgentTools(snapshot, fork_github, 0, fork["repo"], fork["head_sha"])
                    prepared[k] = (chunks, tools)
                chunks, tools = prepared[k]
                cand = candidate(finding)
                steps = []

                async def on_step(step, steps=steps):
                    steps.append(step.tool)

                deadline = time.monotonic() + FINDING_DEADLINE_SECONDS
                verdict = await verify_finding(
                    groq,
                    settings.groq_model,
                    tools,
                    cand,
                    _chunk_for(cand, chunks),
                    deadline,
                    on_step,
                )
                spent += verdict.tokens_in + verdict.tokens_out
                if run_failed(verdict.reason):
                    print(f"Stopping at finding {finding['id']}: {verdict.reason}. Not recorded.")
                    break
                done["findings"][str(finding["id"])] = {
                    "k": k,
                    "file": finding["file"],
                    "line_start": finding["line_start"],
                    "title": finding["title"],
                    "v3": group(finding),
                    "v4": {
                        "verdict": verdict.verdict,
                        "reason": verdict.reason,
                        "evidence": verdict.evidence,
                        "steps": steps,
                        "tokens": verdict.tokens_in + verdict.tokens_out,
                    },
                }
                write_done(done)
                print(f"replay {k} finding {finding['id']} ({group(finding)}): {verdict.verdict}")
        finally:
            await groq.aclose()
    print(summary(done))
    print(f"{spent} tokens this run. Results: {OUT_FILE}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--budget", type=int, default=150_000, help="tokens to spend this run")
    asyncio.run(run(parser.parse_args().budget))


if __name__ == "__main__":
    main()

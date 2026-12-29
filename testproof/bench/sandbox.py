"""Run a repo's test files in Docker, on a checkout of one commit.

This is other people's code, some of it never reviewed, so the container gets no network, no
secrets, no capabilities, a read-only root and limits on memory, processes and time.
"""

import io
import json
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from pathlib import Path

from testproof.check import Run, git, read_cases

BENCH = Path(__file__).parent
REPO_ROOT = BENCH.parent.parent
# Clones of the upstream repos. Not in git.
WORK = BENCH / "work"
ENVS = BENCH / "envs"
TIMEOUT_SECONDS = 240
ONLINE_TRIES = 5
MARK = "@@TESTPROOF@@"


def short(repo: str) -> str:
    return repo.split("/")[1].lower()


def load_repos() -> dict[str, dict]:
    """{"owner/name": its settings}, from envs/<name>.json, each next to its Dockerfile."""
    settings = [json.loads(file.read_text(encoding="utf-8")) for file in ENVS.glob("*.json")]
    return {entry["repo"]: entry for entry in settings}


def run_online(command: list[str], **kwargs) -> None:
    """A command that needs the internet, tried again if it fails."""
    for attempt in range(1, ONLINE_TRIES + 1):
        done = subprocess.run(command, capture_output=True, **kwargs)
        if done.returncode == 0:
            return
        time.sleep(5 * attempt)
    sys.exit(f"{' '.join(command)[:200]} failed:\n{done.stderr.decode(errors='replace')[-2000:]}")


def clone(repo: str) -> Path:
    path = WORK / repo.split("/")[1]
    if not path.exists():
        url = f"https://github.com/{repo}"
        run_online(["git", "clone", "-q", "--no-checkout", url, str(path)])
    return path


def fetch_pulls(repo: str, numbers: list[int]) -> None:
    """A PR's own commits aren't on any branch once it's squashed or rebased."""
    refs = [f"refs/pull/{number}/head" for number in numbers]
    run_online(["git", "-C", str(clone(repo)), "fetch", "-q", "origin", *refs])


def build(repo: str) -> None:
    # Online even when cached: Docker looks the base image up first.
    dockerfile = (ENVS / f"{short(repo)}.Dockerfile").read_bytes()
    run_online(["docker", "build", "-q", "-t", f"testproof-{short(repo)}", "-"], input=dockerfile)


def checkout(clone_path: Path, commit: str, tree: Path) -> None:
    """The files of one commit, without touching the clone."""
    # Without the option, git on Windows would give every file CRLF line ends.
    archive = git(clone_path, "-c", "core.autocrlf=false", "archive", commit)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(tree, filter=_skip_unsafe)


def _skip_unsafe(member: tarfile.TarInfo, folder: str) -> tarfile.TarInfo | None:
    try:
        return tarfile.data_filter(member, folder)
    except tarfile.FilterError:  # a link to somewhere outside the repo, say
        return None


def run_tests(repo: str, settings: dict, tree: Path, files: list[str]) -> Run:
    """`files` run on `tree`, which is mounted read-only and copied inside the container."""
    script = f"""
cp -r /src /tmp/w && cd /tmp/w && ({settings["setup"]}) >/tmp/log 2>&1
timeout -k 10 {TIMEOUT_SECONDS} python -m pytest -p testproof.pytest_report -p no:cacheprovider \
  --continue-on-collection-errors --tb=short -q {settings["pytest_args"]} "$@" >>/tmp/log 2>&1
code=$?
tail -c 3000 /tmp/log; echo; echo {MARK}; cat /tmp/report.json 2>/dev/null
exit $code
"""
    with tempfile.TemporaryDirectory() as plugin:
        package = Path(plugin) / "testproof"
        package.mkdir()
        (package / "__init__.py").touch()
        source = (REPO_ROOT / "testproof" / "pytest_report.py").read_bytes()
        (package / "pytest_report.py").write_bytes(source)
        name = f"testproof-{uuid.uuid4().hex[:12]}"
        command = [
            *("docker", "run", "--rm", "--name", name, "--network", "none", "--cap-drop", "ALL"),
            *("--security-opt", "no-new-privileges", "--read-only", "--tmpfs", "/tmp:exec"),
            *("--memory", "1g", "--cpus", "2", "--pids-limit", "512"),
            *("-v", f"{tree}:/src:ro", "-v", f"{plugin}:/plugin:ro"),
            *("-e", f"PYTHONPATH=/tmp/w/{settings['path']}:/tmp/w:/plugin", "-e", "HOME=/tmp"),
            *("-e", "TESTPROOF_REPORT=/tmp/report.json", "-e", "PYTHONDONTWRITEBYTECODE=1"),
            *(f"testproof-{short(repo)}", "sh", "-c", script, "sh", *files),
        ]
        try:
            done = subprocess.run(command, capture_output=True, timeout=TIMEOUT_SECONDS + 60)
        except subprocess.TimeoutExpired:
            # Only the docker command was stopped. The container would go on without it.
            subprocess.run(["docker", "kill", name], capture_output=True)
            return Run(False, log="timed out")
    log, _, report = done.stdout.decode("utf-8", errors="replace").partition(MARK)
    log = (log + done.stderr.decode("utf-8", errors="replace")).strip()
    if not report.strip():
        return Run(False, log=log)
    data = json.loads(report)
    # 0: all passed. 1: some failed. Anything else: interrupted, a usage error, no tests.
    # A crash after pytest's report would only show in the exit code.
    ok = data["exit"] in (0, 1) and done.returncode == data["exit"]
    return Run(ok, read_cases(data["tests"]), log)

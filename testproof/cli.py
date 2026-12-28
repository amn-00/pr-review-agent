"""Run the check inside a project's own CI, on its checked-out pull request (see action.yml).

It works in the checkout itself, not in a copy: the project is usually installed with
`pip install -e .`, so the checkout is what gets imported. The changed files are always put back.
Only the standard library is used, since this runs in the project's own Python.
"""

import ast
import glob
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import traceback
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from testproof import imports_report, pytest_report
from testproof.check import (
    Change,
    Result,
    Run,
    Test,
    Verdict,
    check,
    git,
    read_cases,
    read_change,
    take_out_change,
)

TIMEOUT_SECONDS = 600  # for one run of the changed test files; there are at most eight
LOG_BYTES = 5000


class Doubt(Exception):
    """A reason the check can't say anything about this PR."""


def find_commits(repo: Path) -> tuple[str, str]:
    """(base, head), so that the diff between them is only the PR's own change."""
    head, *parents = git(repo, "rev-list", "--parents", "-n1", "HEAD").decode().split()
    base = os.environ.get("TESTPROOF_BASE", "")
    if not base:
        # actions/checkout checks out GitHub's test merge of the PR into its base branch. The PR's
        # change is then the diff from the first parent. The event's base sha can be older than
        # that parent, and a diff from it would include other people's merged work.
        if len(parents) == 2 and parents[1] == os.environ.get("PR_HEAD_SHA"):
            return parents[0], head
        base = os.environ.get("PR_BASE_SHA", "")
    if not base:
        raise Doubt("this isn't a pull request, and the `base` input isn't set")
    try:
        return git(repo, "merge-base", base, head).decode().strip(), head
    except subprocess.CalledProcessError as exc:
        raise Doubt(
            f"git can't find the commit this PR started from ({base}). "
            "Set `fetch-depth: 0` on actions/checkout, so that the history is there"
        ) from exc


def refuse_unsafe(repo: Path, change: Change) -> None:
    """Files that can't be swapped and put back safely."""
    edited = git(repo, "diff", "--name-only", "--no-renames", "-z", "HEAD").decode().split("\0")
    if dirty := {*change.source, *change.test_files} & set(edited):
        raise Doubt(f"files it needs have uncommitted changes ({', '.join(sorted(dirty))})")


class Snapshot:
    """The PR's source files as they are in the checkout, to put them back exactly."""

    def __init__(self, repo: Path, change: Change):
        self.files: dict[Path, tuple[bytes, os.stat_result] | None] = {}
        self.missing_folders: set[Path] = set()
        for path in change.source:
            file = repo / path
            exists = file.is_file()
            self.files[file] = (file.read_bytes(), file.stat()) if exists else None
            self.missing_folders |= {folder for folder in file.parents if not folder.exists()}

    def restore(self) -> None:
        for file, saved in self.files.items():
            if saved is None:
                file.unlink(missing_ok=True)
                continue
            content, stat = saved
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(content)
            file.chmod(stat.st_mode)
            os.utime(file, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        # An empty folder can still be imported, as a namespace package.
        for folder in self.missing_folders:
            shutil.rmtree(folder, ignore_errors=True)
        self.clear_bytecode()

    def clear_bytecode(self) -> None:
        """Python trusts a .pyc if the source has the same size and the same second of change."""
        for file in self.files:
            for cached in (file.parent / "__pycache__").glob(f"{glob.escape(file.stem)}.*.pyc"):
                cached.unlink()


def run_tests(repo: Path, change: Change) -> tuple[Run, list[dict]]:
    """Run the changed test files. Also returns what each pytest process imported."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as name:
        folder = Path(name)
        # Only the plugins go on the project's path. The folder above this one holds other
        # packages (app, tests), which could be imported instead of the project's own.
        plugins = folder / "plugins"
        plugins.mkdir()
        shutil.copy(pytest_report.__file__, plugins / "testproof_pytest_report.py")
        shutil.copy(imports_report.__file__, plugins / "testproof_imports_report.py")
        imports = folder / "imports"
        imports.mkdir()
        report = folder / "report.json"

        env = os.environ | {
            "PYTHONPATH": os.pathsep.join(filter(None, [str(plugins), os.getenv("PYTHONPATH")])),
            "PYTHONDONTWRITEBYTECODE": "1",
            pytest_report.ENV_VAR: str(report),
            imports_report.FOLDER_VAR: str(imports),
            imports_report.SOURCES_VAR: json.dumps(
                [path for path in change.source if path.endswith(".py") and (repo / path).exists()]
            ),
        }
        # Bytecode kept elsewhere wouldn't be cleared. And the tests' own summary, if a plugin
        # writes one, would show failures that are only there because the change was taken out.
        env.pop("PYTHONPYCACHEPREFIX", None)
        env.pop("GITHUB_STEP_SUMMARY", None)
        command = [
            *shlex.split(os.environ.get("TESTPROOF_TEST_COMMAND") or "python -m pytest"),
            *("-p", "testproof_pytest_report", "-p", "testproof_imports_report"),
            *("-p", "no:cacheprovider", "--continue-on-collection-errors", "--tb=short", "-q"),
            *change.test_files,
        ]
        log = folder / "log"
        with log.open("wb") as out:
            process = subprocess.Popen(
                command,
                cwd=repo,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                process.wait(TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                out.write(f"\nstopped after {TIMEOUT_SECONDS} seconds".encode())
                report.unlink(missing_ok=True)
            finally:
                kill(process)
        text = log.read_bytes()[-LOG_BYTES:].decode("utf-8", errors="replace")
        if not report.exists():
            return Run(False, log=text), []
        data = json.loads(report.read_text(encoding="utf-8"))
        found = [json.loads(file.read_text(encoding="utf-8")) for file in imports.iterdir()]
        # A crash after pytest's report would only show in the exit code.
        ok = data["exit"] in (0, 1) and process.returncode == data["exit"]
        return Run(ok, read_cases(data["tests"]), text), found


def kill(process: subprocess.Popen) -> None:
    """Stop pytest and all it started (pytest-xdist's workers, or pytest itself if the command is
    `uv run pytest`), so nothing still runs while the files are put back."""
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # they had all finished
    else:
        process.kill()
    process.wait()


def print_log(title: str, log: str) -> None:
    """Folded, and with workflow commands off: some pytest plugins print failures as ::error
    lines, which would show up on the PR."""
    token = uuid.uuid4().hex
    print(f"::group::{title}\n::stop-commands::{token}\n{log}\n::{token}::\n::endgroup::")


def refuse_other_code(imports: list[dict]) -> None:
    """Taking the change out only means something if the tests run the code in the checkout."""
    if copies := sorted({copy for report in imports for copy in report["copies"]}):
        raise Doubt(
            f"the tests may be running another copy of the changed code ({copies[0]}). "
            "Install the project with `pip install -e .`, so that they run this checkout"
        )
    if not any(report["used"] for report in imports):
        raise Doubt("the tests didn't import any changed Python file from this checkout")


def check_pull_request(repo: Path) -> Result:
    change = read_change(repo, *find_commits(repo))
    if change.skip:
        return Result(Verdict.NOT_APPLICABLE, change.skip)
    refuse_unsafe(repo, change)
    snapshot = Snapshot(repo, change)

    def run_with() -> Run:
        snapshot.restore()
        run, imports = run_tests(repo, change)
        print_log("Tests with the code change", run.log)
        if run.ok:
            refuse_other_code(imports)
        return run

    def run_without() -> Run:
        take_out_change(repo, repo, change)
        snapshot.clear_bytecode()
        run, _ = run_tests(repo, change)
        print_log("Tests with the code change taken out", run.log)
        return run

    try:
        return check(change, run_with, run_without)
    finally:
        snapshot.restore()


def describe(result: Result) -> str:
    if result.verdict == Verdict.NOT_APPLICABLE:
        return f"Nothing to check: {result.reason}."
    if result.verdict == Verdict.CANT_TELL:
        return f"Can't tell if the new tests prove this PR's change: {result.reason}."
    if result.verdict == Verdict.PROVED:
        return "Nothing to report: tests stop passing when this PR's code change is taken out."
    if len(result.new_tests) == 1:
        claim = (
            "The new test still passes when this PR's code change is taken out, "
            "so it doesn't show that the change works."
        )
    else:
        claim = (
            f"None of the {len(result.new_tests)} new tests fail when this PR's code change is "
            "taken out, so they don't show that it works."
        )
    return f"{claim} If this is a refactor, that's expected."


def line_of(source: str, name: str) -> int:
    """The line of the test "Class.test_name"."""
    node: ast.AST = ast.parse(source)
    kinds = ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
    for part in name.split("."):
        node = next(n for n in ast.walk(node) if isinstance(n, kinds) and n.name == part)
    return node.lineno


def warning(repo: Path, test: Test, message: str) -> str:
    """A workflow command that shows `message` on the test's line in the PR's diff."""
    path, name = test
    line = line_of((repo / path).read_text(encoding="utf-8", errors="replace"), name)
    for char, code in (("%", "%25"), ("\r", "%0D"), ("\n", "%0A"), (":", "%3A"), (",", "%2C")):
        path = path.replace(char, code)
    return f"::warning file={path},line={line},title=testproof::{message}"


def main() -> int:
    repo = Path.cwd()
    try:
        repo = Path(git(repo, "rev-parse", "--show-toplevel").decode().strip())
        result = check_pull_request(repo)
    except Doubt as doubt:
        result = Result(Verdict.CANT_TELL, str(doubt))
    except Exception as exc:  # a broken check must not break the project's CI
        traceback.print_exc()
        if isinstance(exc, subprocess.CalledProcessError):
            print(exc.stderr.decode(errors="replace"), file=sys.stderr)
        result = Result(Verdict.CANT_TELL, "the check itself failed, see the log")

    message = describe(result)
    print(message)
    summary = f"### testproof\n\n{message}\n"
    if result.verdict == Verdict.FLAG:
        print(warning(repo, result.new_tests[0], message))
        summary += "\n" + "".join(f"- `{path}`: `{name}`\n" for path, name in result.new_tests)
    if file := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(file, "a", encoding="utf-8") as out:
            out.write(summary)
    fail = os.environ.get("TESTPROOF_FAIL_ON_FLAG") == "true"
    return 1 if fail and result.verdict == Verdict.FLAG else 0


if __name__ == "__main__":
    # A cancelled job gets SIGTERM, which by default would stop this without putting files back.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    sys.exit(main())

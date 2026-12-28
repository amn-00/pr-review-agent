"""The check itself: what a pull request changed, the old version of its code, and the verdict.

Every doubt ends in "no comment". A flag needs all of these: the code's behaviour changed; the PR
adds tests; every new or edited test ran and passed on the PR's code; not one test in the test
files it touched stops passing once the code change is taken out, in six runs;
and nothing that was left in place could be part of the change.
"""

import ast
import re
import shutil
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path, PurePosixPath

TEST_FOLDERS = {"test", "tests"}
# Top-level folders whose code isn't what the tests are about.
SIDE_FOLDERS = {"doc", "docs", "docs_src", "examples", "bench", "benchmarks", "performance"}
SIDE_FOLDERS |= {"script", "scripts", "tools", "tasks", "ci", "downstream", "typing_tests"}
SIDE_FOLDERS |= {"changelog", "changes", "news", "newsfragments"}
# Files in the root that set up the project and its tools. Dotfiles and requirements*.txt too.
TOOLING = {"pyproject.toml", "setup.cfg", "tox.ini", "pytest.ini", "noxfile.py", "makefile"}
PAPERWORK = {"authors", "license", "licence", "changes", "changelog", "contributors"}
PAPERWORK_SUFFIXES = {".md", ".rst", ".lock"}
# Code that has to be built. Swapping the source file back wouldn't change what runs.
COMPILED_SUFFIXES = {".c", ".cc", ".cpp", ".h", ".hpp", ".pyx", ".pxd", ".rs", ".go", ".proto"}
SYMLINK, SUBMODULE = "120000", "160000"  # git file modes
RAW_DIFF = ("--raw", "--no-renames", "--ignore-submodules=none", "-z")

# In the lines a PR touches: the change may only matter in another environment than this one, or
# to a type checker, or to a doctest, which isn't run here.
NOT_SEEN_HERE = re.compile(
    rb"version_info|hexversion|sys\.platform|os\.name\b|\bplatform\.|assert_type|reveal_type|>>>"
)
# Runs of the old code before a flag. Python orders sets differently in each process, so a bug
# can stay hidden once or twice.
RUNS_WITHOUT = 6

Test = tuple[str, str]  # (path from the repo root, "Class.test_name")
Case = tuple[str, str, str]  # a Test and its parameters, "" if it has none


class Verdict(StrEnum):
    FLAG = "flag"  # the new tests pass without the change
    PROVED = "proved"  # at least one test needs the change
    NOT_APPLICABLE = "not applicable"  # nothing to check
    CANT_TELL = "can't tell"


class Kind(StrEnum):
    TEST = "test"  # a file pytest collects by default
    HELPER = "helper"  # what tests use: conftest.py, fixtures, data
    SIDE = "side"  # docs, examples, tooling
    COMPILED = "compiled"
    SOURCE = "source"


@dataclass
class Change:
    """What the PR changed, from its merge base to its head."""

    base: str
    head: str
    source: dict[str, bool] = field(default_factory=dict)  # to swap back. True: it existed before
    test_files: list[str] = field(default_factory=list)  # changed test files, to run
    new_tests: list[Test] = field(default_factory=list)
    # The same as before the PR, in a file whose other code is also the same: only these may be
    # skipped or fail without raising a doubt.
    unchanged_tests: set[Test] = field(default_factory=set)
    skip: str = ""  # why there's nothing to check, if so
    doubt: str = ""  # why a flag couldn't be trusted, if so


@dataclass
class Run:
    """One run of the test files. `ok` is False if pytest itself didn't finish normally."""

    ok: bool
    outcomes: dict[Case, str] = field(default_factory=dict)  # passed, failed or skipped
    log: str = ""


@dataclass
class Result:
    verdict: Verdict
    reason: str
    new_tests: list[Test] = field(default_factory=list)
    failing_without_change: list[Test] = field(default_factory=list)


def git(repo: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True).stdout


def in_tests(path: str) -> bool:
    folders = [folder.lower() for folder in path.split("/")[:-1]]
    return bool(TEST_FOLDERS & set(folders)) or folders[:1] == ["testing"]


def kind_of(path: str) -> Kind:
    pure = PurePosixPath(path)
    folders, name = pure.parts[:-1], pure.name
    if name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py")):
        return Kind.TEST
    if in_tests(path) or name in ("conftest.py", "tests.py"):
        return Kind.HELPER
    if pure.suffix in COMPILED_SUFFIXES:
        return Kind.COMPILED
    if folders:
        if folders[0].lower() in SIDE_FOLDERS or folders[0].startswith("."):
            return Kind.SIDE
        # A nested pytest.ini or the like would change how the tests run.
        return Kind.HELPER if name in TOOLING else Kind.SOURCE
    return (
        Kind.SOURCE
        if name.endswith(".py") and name not in ("noxfile.py", "setup.py")
        else Kind.SIDE
    )


def is_harmless(path: str) -> bool:
    """A file that can't be what a test proves, so it may stay as it is in the PR."""
    pure = PurePosixPath(path)
    name = pure.name.lower()
    if pure.suffix in PAPERWORK_SUFFIXES or pure.stem.lower() in PAPERWORK or path.startswith("."):
        return True
    in_root = len(pure.parts) == 1
    return in_root and (name in TOOLING or name.startswith("requirements") and name[-4:] == ".txt")


def tests_in(source: str | bytes) -> dict[str, str]:
    """{"Class.test_name": its code} for every test in a file. Formatting doesn't count."""
    found: dict[str, str] = {}

    def walk(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                walk(node.body, f"{prefix}{node.name}.")
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                if node.name.startswith("test"):
                    parts = [*node.decorator_list, node.args, *node.body]
                    code = "\n".join(ast.dump(part) for part in parts)
                    # The same name can be defined twice, in the branches of an `if`.
                    found[prefix + node.name] = found.get(prefix + node.name, "") + code
            elif isinstance(node, ast.If | ast.Try | ast.With):
                walk(node.body, prefix)
                walk(getattr(node, "orelse", []), prefix)
                for handler in getattr(node, "handlers", []):
                    walk(handler.body, prefix)

    walk(ast.parse(source).body, "")
    return found


def other_code(source: str | bytes) -> str:
    """What a test file has besides its test functions: imports, fixtures, parameters, classes."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        for name, value in ast.iter_fields(node):
            if isinstance(value, list):
                functions = ast.FunctionDef | ast.AsyncFunctionDef
                kept = [v for v in value if not isinstance(v, functions) or v.name[:4] != "test"]
                setattr(node, name, kept)
    return ast.dump(tree)


def behaviour(source: str | bytes) -> str:
    """The code without comments, formatting, docstrings and type annotations: equal means
    there's nothing to test."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            if ast.get_docstring(node, clean=False) is not None:
                node.body = node.body[1:]
        if isinstance(node, ast.arg | ast.AnnAssign):
            node.annotation = ast.Constant(None)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            node.returns = None
    return ast.dump(tree)


def read_change(repo: Path, base: str, head: str) -> Change:
    """`base` is the merge base: the commit the PR's diff is against."""
    try:
        return _read_change(repo, base, head)
    except (SyntaxError, ValueError, RecursionError) as exc:
        return Change(base, head, skip=f"a changed file can't be read ({type(exc).__name__})")


def _read_change(repo: Path, base: str, head: str) -> Change:
    change = Change(base, head)

    def text(commit: str, path: str) -> bytes:
        return git(repo, "show", f"{commit}:{path}")

    old_tests: dict[Test, str] = {}
    tests: dict[Test, str] = {}
    python_changed = False
    # Each file is ":old-mode new-mode old-sha new-sha letter", then its path.
    raw = git(repo, "diff", *RAW_DIFF, base, head).decode("utf-8").split("\0")
    for info, path in zip(raw[:-1:2], raw[1::2], strict=True):
        letter = info[-1]
        if {SYMLINK, SUBMODULE} & set(info[1:].split()[:2]):
            change.skip = f"a symlink or submodule changed ({path})"
            return change
        before = text(base, path) if letter != "A" else b""
        after = text(head, path) if letter != "D" else b""
        kind = kind_of(path)
        touched = git(repo, "diff", "--no-renames", "-U3", base, head, "--", path)
        if found := NOT_SEEN_HERE.search(touched):
            change.doubt = f"it may depend on the environment ({found[0].decode()} in {path})"
        if kind == Kind.COMPILED:
            change.skip = f"compiled code changed ({path})"
            return change
        if kind == Kind.TEST:
            old, new = tests_in(before), tests_in(after)
            if old or new:
                other_changed = other_code(before) != other_code(after)
                if other_changed and letter == "M" and not in_tests(path):
                    change.doubt = f"a test file outside the tests folder has other code ({path})"
                if not other_changed:
                    change.unchanged_tests |= {
                        (path, name) for name, code in new.items() if old.get(name) == code
                    }
                old_tests |= {(path, name): code for name, code in old.items()}
                tests |= {(path, name): code for name, code in new.items()}
                if letter != "D":
                    change.test_files.append(path)
                continue
            kind = Kind.HELPER  # named like a test file, but without test functions
        if kind == Kind.SOURCE:
            change.source[path] = letter != "A"
            if path.endswith(".py") and behaviour(before) != behaviour(after):
                python_changed = True
        elif kind == Kind.HELPER or not is_harmless(path):
            # It stays as it is in the PR, but it could be what a test proves, or a test itself.
            change.doubt = f"a file that isn't swapped back changed too ({path})"

    # A test that was only moved or renamed isn't new.
    gone = {name for _, name in old_tests.keys() - tests.keys()}
    old_code = set(old_tests.values())
    for test, code in tests.items():
        if test not in old_tests and test[1] not in gone and code not in old_code:
            change.new_tests.append(test)
    if not change.source:
        change.skip = "no source code changed"
    elif not python_changed:
        change.skip = "no Python code changed beyond comments, docstrings, types and formatting"
    elif not change.new_tests:
        change.skip = "no new tests"
    return change


def take_out_change(repo: Path, tree: Path, change: Change) -> None:
    """Swap the PR's source files in `tree` (a checkout of its head) back to their old version.
    Tests, their helpers, docs and tooling stay as they are in the PR."""
    # All removed before any is written: a module can become a package of the same name.
    for file in (tree / path for path, existed in change.source.items() if not existed):
        file.unlink(missing_ok=True)
        # An empty folder can still be imported, as a namespace package.
        for folder in file.parents:
            if folder == tree or not folder.is_dir():
                break
            if {item.name for item in folder.iterdir()} - {"__pycache__"}:
                break
            shutil.rmtree(folder)
    for path, existed in change.source.items():
        if existed:
            file = tree / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(git(repo, "show", f"{change.base}:{path}"))


def read_cases(cases: Iterable[list[str]]) -> dict[Case, str]:
    """The plugin's [path, name, parameters, outcome] entries as a Run's outcomes."""
    return {(path, name, params): outcome for path, name, params, outcome in cases}


def judge(change: Change, with_change: Run, without: Run) -> Result:
    """The verdict from one run on the PR's code and one with the change taken out."""
    if change.skip:
        return Result(Verdict.NOT_APPLICABLE, change.skip)
    new = change.new_tests

    def result(verdict: Verdict, reason: str, failing: Iterable[Test] = ()) -> Result:
        return Result(verdict, reason, new, sorted(failing))

    if not with_change.ok:
        return result(Verdict.CANT_TELL, "the tests didn't run on the PR's own code")
    # A case that's gone without the change (its file imports something new, or its parameters
    # come from the code) needs the change too.
    passing = {case for case, outcome in with_change.outcomes.items() if outcome == "passed"}
    needs_change = {case[:2] for case in passing if without.outcomes.get(case) != "passed"}
    if needs_change or not without.ok:
        return result(Verdict.PROVED, "tests need the change to pass", needs_change)

    # From here on, a test that didn't pass could be the one that proves the change. An entry
    # without a name is a whole file that failed to load or was skipped.
    ran = {case[:2] for case in passing}
    not_passed = {case[:2] for case in with_change.outcomes.keys() - passing}
    if unclear := sorted((not_passed - change.unchanged_tests) | (set(new) - ran)):
        path, name = unclear[0]
        reason = f"{path}{'::' if name else ''}{name} was skipped, failed or not run"
        return result(Verdict.CANT_TELL, reason)
    if change.doubt:
        return result(Verdict.CANT_TELL, change.doubt)
    return result(Verdict.FLAG, "every test passes without the change")


def check(change: Change, run_with: Callable[[], Run], run_without: Callable[[], Run]) -> Result:
    """Run and judge. A flag needs the same answer every time, so luck can't cause one."""
    if change.skip:
        return Result(Verdict.NOT_APPLICABLE, change.skip)
    with_change = run_with()
    result = judge(change, with_change, run_without() if with_change.ok else Run(False))
    if result.verdict == Verdict.FLAG:
        again = run_with()
        for _ in range(RUNS_WITHOUT - 1):
            if judge(change, again, run_without()).verdict != Verdict.FLAG:
                reason = "the runs disagreed (a flaky test, or a bug that only shows sometimes)"
                return Result(Verdict.CANT_TELL, reason, result.new_tests)
    return result

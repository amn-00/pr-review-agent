import json
import os
import subprocess
import sys
from functools import partial
from pathlib import Path

import pytest

from testproof import check as tp
from testproof.check import Change, Kind, Run, Verdict

ROOT = Path(__file__).parent.parent
OLD = "def f(x):\n    return x\n"
NEW = "def f(x):\n    return x + 1\n"
BASE = {"pkg/__init__.py": "", "pkg/a.py": OLD}
TRIVIAL = "from pkg.a import f\n\n\ndef test_trivial():\n    assert f\n"


NO_PYTHON = "no Python code changed beyond comments, docstrings, types and formatting"


def write(folder: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        file = folder / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8", newline="")


def files_in(folder: Path) -> dict[str, str]:
    files = [file for file in folder.rglob("*") if file.is_file()]
    return {file.relative_to(folder).as_posix(): file.read_text() for file in files}


def change_of(tmp_path: Path, base: dict[str, str], head: dict[str, str]) -> Change:
    """What read_change says about a repo with two commits. Built by fast-import, which needs far
    fewer git processes. A symlink or submodule is given as (its mode, its target)."""
    repo = tmp_path / "repo"
    tp.git(tmp_path, "init", "-q", "--template=", str(repo))
    stream = b""
    for files in (base, head):
        stream += (
            b"commit refs/heads/main\ncommitter t <t@example.com> 0 +0000\ndata 0\ndeleteall\n"
        )
        for path, text in files.items():
            mode, text = text if isinstance(text, tuple) else ("100644", text)
            if mode == tp.SUBMODULE:
                stream += f"M {mode} {text} {path}\n".encode()
            else:
                data = text.encode()
                stream += f"M {mode} inline {path}\ndata {len(data)}\n".encode() + data + b"\n"
    command = ["git", "-C", str(repo), "fast-import", "--quiet"]
    subprocess.run(command, input=stream, check=True, capture_output=True)
    return tp.read_change(repo, "main~1", "main")


def pull_request(tmp_path: Path, base: dict[str, str], head: dict[str, str]):
    """The change, a folder with the PR's code, and one with the change taken out."""
    change = change_of(tmp_path, base, head)
    new, old = tmp_path / "new", tmp_path / "old"
    write(new, head)
    write(old, head)
    tp.take_out_change(tmp_path / "repo", old, change)
    return change, new, old


def run_pytest(tree: Path, files: list[str], source: str = ".") -> Run:
    report = tree.parent / "report.json"
    report.unlink(missing_ok=True)
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(map(str, (tree / source, tree, ROOT))),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "TESTPROOF_REPORT": str(report),
    }
    options = ("-p", "testproof.pytest_report", "-p", "no:cacheprovider", "-q")
    command = [sys.executable, "-m", "pytest", *options, "--continue-on-collection-errors", *files]
    done = subprocess.run(command, cwd=tree, env=env, capture_output=True)
    if not report.exists():
        return Run(False, log=done.stdout.decode(errors="replace"))
    data = json.loads(report.read_text(encoding="utf-8"))
    return Run(data["exit"] in (0, 1), tp.read_cases(data["tests"]))


def check(tmp_path: Path, base: dict[str, str], head: dict[str, str], source: str = "."):
    change, new, old = pull_request(tmp_path, base, head)
    run = partial(run_pytest, files=change.test_files, source=source)
    return tp.check(change, lambda: run(new), lambda: run(old))


# Real git and real pytest


def test_only_the_tests_that_need_the_change_are_named(tmp_path):
    edited = "import pytest\nfrom pkg.a import f\n\n\n{}def test_edited():\n    assert f(1) == 2\n"
    new = """
import unittest

import pytest

from pkg.a import f


def test_plain():
    assert f(1) == 2


def test_trivial():
    assert f


@pytest.mark.parametrize("x", ["a::b", "a[b", "a[c]"])
def test_one_case(x):
    assert x != "a[c]" or f(1) == 2


@pytest.fixture
def checked():
    yield
    assert f(1) == 2


def test_teardown(checked):
    pass


class TestBase:
    value = 0

    def test_method(self):
        assert self.value == 0 or f(1) == 2


class TestInherits(TestBase):
    value = 1


class TestUnit(unittest.TestCase):
    def test_subtests(self):
        for x in (0, 1):
            with self.subTest(x=x):
                self.assertEqual(f(x), x + 1)
"""
    base = BASE | {"tests/test_old.py": edited.format("@pytest.mark.xfail\n")}
    head = {
        "pkg/__init__.py": "",
        "pkg/a.py": NEW,
        "tests/test_old.py": edited.format(""),
        "tests/test_new.py": new,
    }

    result = check(tmp_path, base, head)

    assert result.verdict == Verdict.PROVED
    assert result.failing_without_change == [
        ("tests/test_new.py", "TestInherits.test_method"),
        ("tests/test_new.py", "TestUnit.test_subtests"),
        ("tests/test_new.py", "test_one_case"),
        ("tests/test_new.py", "test_plain"),
        ("tests/test_new.py", "test_teardown"),
        ("tests/test_old.py", "test_edited"),
    ]


def test_tests_that_all_pass_on_the_old_code_are_flagged(tmp_path):
    new = """
import pytest

from pkg.a import f


@pytest.mark.parametrize("x", ["a::b", "[c]"])
def test_cases(x):
    assert f


class TestF:
    def test_method(self):
        assert f(0) in (0, 1)
"""

    head = BASE | {"pkg/a.py": NEW, "my tests/test_é.py": new}
    change, with_change, without = pull_request(tmp_path, BASE, head)
    result = tp.judge(change, *(run_pytest(t, change.test_files) for t in (with_change, without)))

    assert result.verdict == Verdict.FLAG
    assert result.new_tests == [
        ("my tests/test_é.py", "test_cases"),
        ("my tests/test_é.py", "TestF.test_method"),
    ]


def test_an_import_of_new_code_is_proof(tmp_path):
    # On the old code the test file can't even be collected. Also: src/ layout, and source files
    # added and deleted.
    base = {"src/pkg/__init__.py": "", "src/pkg/gone.py": OLD}
    head = {
        "src/pkg/__init__.py": "",
        "src/pkg/added.py": NEW,
        "tests/test_added.py": "from pkg.added import f\n\n\ndef test_f():\n    assert f\n",
    }

    result = check(tmp_path, base, head, source="src")

    assert result.verdict == Verdict.PROVED
    assert result.failing_without_change == [("tests/test_added.py", "test_f")]
    assert (tmp_path / "old/src/pkg/gone.py").read_text() == OLD
    assert not (tmp_path / "old/src/pkg/added.py").exists()


def test_a_conftest_that_needs_the_change_is_proof(tmp_path):
    # pytest stops with a usage error on the old code, so there's no report at all.
    head = BASE | {
        "pkg/a.py": NEW + "\n\ndef g():\n    pass\n",
        "tests/conftest.py": "from pkg.a import g\n",
        "tests/test_a.py": TRIVIAL,
    }

    change, _, old = pull_request(tmp_path, BASE, head)
    without = run_pytest(old, change.test_files)

    assert not without.ok
    passed = Run(True, {("tests/test_a.py", "test_trivial", ""): "passed"})
    assert tp.judge(change, passed, without).verdict == Verdict.PROVED


def test_tests_that_were_skipped_or_couldnt_load_show_nothing(tmp_path):
    new = """
import pytest


def test_passes():
    pass


def test_skipped():
    pytest.skip("not here")


@pytest.mark.xfail
def test_xfailed():
    assert 0


@pytest.mark.xfail
def test_xpassed():
    pass
"""

    head = BASE | {
        "pkg/a.py": NEW,
        "tests/test_a.py": new,
        "tests/test_b.py": "import missing\n\n\ndef test_b(): ...\n",
        "tests/test_c.py": "import pytest\npytest.skip(allow_module_level=True)\ndef test_c(): 1",
    }
    change, tree, _ = pull_request(tmp_path, BASE, head)
    run = run_pytest(tree, change.test_files)

    assert {case[:2]: outcome for case, outcome in run.outcomes.items()} == {
        ("tests/test_a.py", "test_passes"): "passed",
        ("tests/test_a.py", "test_skipped"): "skipped",
        ("tests/test_a.py", "test_xfailed"): "skipped",
        ("tests/test_a.py", "test_xpassed"): "skipped",
        ("tests/test_b.py", ""): "failed",
        ("tests/test_c.py", ""): "skipped",
    }
    assert tp.judge(change, run, run).verdict == Verdict.CANT_TELL


def test_a_flaky_test_cant_cause_a_flag(tmp_path):
    # Passes three times, then fails: the fourth run is the second one without the change.
    runs = tmp_path / "runs"
    flaky = f"""
from pathlib import Path


def test_flaky():
    runs = Path({str(runs)!r})
    with runs.open("a") as file:
        file.write("x")
    assert len(runs.read_text()) < 4
"""

    result = check(tmp_path, BASE, BASE | {"pkg/a.py": NEW, "tests/test_a.py": flaky})

    assert (result.verdict, runs.read_text()) == (Verdict.CANT_TELL, "xxxx")
    assert "flaky" in result.reason


# Real git: what read_change and take_out_change make of a pull request


def test_a_comment_only_change_is_skipped(tmp_path):
    source = f'"""Now with a docstring."""\n\n# And a comment\n{OLD}'

    change = change_of(tmp_path, BASE, BASE | {"pkg/a.py": source, "tests/test_a.py": TRIVIAL})

    assert change.skip == NO_PYTHON


def test_a_change_without_python_code_is_skipped(tmp_path):
    head = BASE | {"requirements/dev.txt": "a\n", "pkg/empty.py": "", "tests/test_a.py": TRIVIAL}

    assert change_of(tmp_path, BASE, head).skip == NO_PYTHON


def test_tests_docs_and_tooling_are_not_the_change(tmp_path):
    # Splitting tests.py into a tests folder isn't a code change either.
    base = BASE | {"pkg/tests.py": TRIVIAL}
    head = BASE | {
        "pkg/tests/test_a.py": TRIVIAL,
        "tests/data/case.json": "{}",
        "docs/a.py": "x = 1\n",
        "Tests/helper.py": "x = 1\n",
        "testing/helper.py": "x = 1\n",
        "bench/run.py": "x = 1\n",
        "pyproject.toml": "",
        "AUTHORS": "",
        ".gitignore": "",
    }

    assert change_of(tmp_path, base, head).skip == "no source code changed"


def test_moved_renamed_and_edited_tests_are_not_new(tmp_path):
    base = BASE | {
        "tests/test_a.py": TRIVIAL,
        "tests/test_b.py": "def test_before():\n    assert 1 + 1\n",
        "tests/test_c.py": "def test_body():\n    pass\n\n\ndef test_mark():\n    assert 3\n",
    }
    head = BASE | {
        "pkg/a.py": NEW,
        "tests/unit/test_a.py": TRIVIAL,
        "tests/test_b.py": "def test_after():\n    # Same code\n    assert (1 + 1)\n",
        "tests/test_c.py": "def test_body():\n    assert 2\n\n\n@a\ndef test_mark(): assert 3\n",
    }

    change = change_of(tmp_path, base, head)

    assert change.skip == "no new tests"
    assert change.test_files == ["tests/test_b.py", "tests/test_c.py", "tests/unit/test_a.py"]
    assert not change.unchanged_tests


def test_a_test_can_share_its_name_with_one_in_another_file(tmp_path):
    base = BASE | {"tests/test_a.py": "def test_basic():\n    assert 1\n"}
    head = BASE | {
        "pkg/a.py": NEW,
        "tests/test_a.py": "def test_basic():\n    assert 2\n",
        "tests/test_b.py": "def test_basic():\n    assert 3\n",
    }

    change = change_of(tmp_path, base, head)

    assert change.new_tests == [("tests/test_b.py", "test_basic")]
    assert not change.unchanged_tests


def test_a_test_is_unchanged_only_if_the_rest_of_its_file_is(tmp_path):
    # An edit to one of two tests with the same name, new parameters, and a new subclass.
    same = "def test_same():\n    pass\n"
    twice = "if x:\n    def test_twice(): {}\nelse:\n    def test_twice(): ...\n"
    inherited = "class TestA:\n    def test_m(self): ...\n"
    base = BASE | {
        "tests/test_a.py": same + twice.format("..."),
        "tests/test_b.py": "CASES = [1]\n" + same,
        "tests/test_c.py": inherited,
    }
    head = BASE | {
        "pkg/a.py": NEW,
        "tests/test_a.py": same + twice.format("assert 1") + "def test_new():\n    assert 2\n",
        "tests/test_b.py": "CASES = [1, 2]\n" + same,
        "tests/test_c.py": inherited + "class TestB(TestA):\n    n = 1\n",
    }

    change = change_of(tmp_path, base, head)

    assert change.unchanged_tests == {("tests/test_a.py", "test_same")}
    assert change.new_tests == [("tests/test_a.py", "test_new")]


@pytest.mark.parametrize(
    ("name", "before", "after"),
    [
        ("settings.yaml", "1", "2"),
        ("tests/cases.json", "1", "2"),
        ("testing/test_b.py", "", "class TestInherits(Base):\n    n = 1\n"),
        ("pkg/ab_test.py", "def test_z(a): ...\nX = 1\n", "def test_z(a): ...\nX = 2\n"),
        ("pkg/b.py", "", '"""\n>>> 1\n1\n"""\n'),
    ],
    ids=["settings", "test data", "no test functions", "named like a test", "doctest"],
)
def test_a_changed_file_that_isnt_swapped_or_run_sets_a_doubt(tmp_path, name, before, after):
    head = BASE | {"pkg/a.py": NEW, "tests/test_a.py": TRIVIAL, name: after}

    change = change_of(tmp_path, BASE | {name: before}, head)

    assert (change.skip, name in change.doubt) == ("", True)


@pytest.mark.parametrize(
    "line",
    ["x = sys.version_info >= (3, 14)", "x = sys.platform", "assert_type(f(1), int)", "# >>> f(1)"],
)
@pytest.mark.parametrize("path", ["pkg/a.py", "tests/test_a.py"])
def test_what_this_environment_cant_show_sets_a_doubt(tmp_path, path, line):
    head = BASE | {"pkg/a.py": NEW, "tests/test_a.py": TRIVIAL}

    change = change_of(tmp_path, BASE, head | {path: head[path] + f"\n\n{line}\n"})

    assert "environment" in change.doubt


def test_a_deselected_new_test_prevents_a_flag(tmp_path):
    new = TRIVIAL + "\n\n@pytest.mark.slow\ndef test_slow():\n    assert f(1) == 2\n"
    ini = "[pytest]\naddopts = -m 'not slow'\nmarkers = slow\n"
    base = BASE | {"pytest.ini": ini}

    result = check(
        tmp_path, base, base | {"pkg/a.py": NEW, "tests/test_a.py": "import pytest\n" + new}
    )

    assert result.verdict == Verdict.CANT_TELL
    assert "test_slow" in result.reason


def test_paperwork_and_test_files_set_no_doubt(tmp_path):
    names = ("AUTHORS", "docs/a.rst", "requirements-dev.txt", ".github/ci.yml", "tests/test_b.py")
    head = BASE | {"pkg/a.py": NEW, "tests/test_a.py": TRIVIAL}
    texts = ("X = 1\ndef test_b(): ...\n", "X = 2\ndef test_b(): ...\n")

    change = change_of(
        tmp_path, BASE | dict.fromkeys(names, texts[0]), head | dict.fromkeys(names, texts[1])
    )

    assert (change.skip, change.doubt) == ("", "")


@pytest.mark.parametrize(
    ("name", "text", "skip"),
    [
        ("pkg/fast.pyx", "", "compiled code changed (pkg/fast.pyx)"),
        ("pkg/b.py", "def f(:\n", "a changed file can't be read (SyntaxError)"),
        (
            "pkg/b.py",
            "x = " + "+".join("1" * 3000),
            "a changed file can't be read (RecursionError)",
        ),
        ("pkg/b.py", (tp.SYMLINK, "a.py"), "a symlink or submodule changed (pkg/b.py)"),
        ("lib", (tp.SUBMODULE, "1" * 40), "a symlink or submodule changed (lib)"),
    ],
    ids=["compiled", "syntax", "recursion", "symlink", "submodule"],
)
def test_files_that_cant_be_swapped_skip_the_change(tmp_path, name, text, skip):
    head = BASE | {"pkg/a.py": NEW, "tests/test_a.py": TRIVIAL, name: text}

    assert change_of(tmp_path, BASE, head).skip == skip


def test_only_source_is_put_back(tmp_path):
    base = BASE | {
        "pkg/a b.json": "1",
        "pkg/news/a.py": OLD,
        "pkg/template.md": "1",
        "pkg/data.json": "1",
        "pkg/tests/data.json": "1",
        "setup.cfg": "[a]\n",
    }
    changed = {name: "2" for name in base if name.endswith((".json", ".md"))}
    changed |= {"pkg/a.py": NEW, "pkg/news/a.py": NEW}
    kept = {"pkg/tests/data.json": "2", "pkg/tests/test_a.py": TRIVIAL, "setup.cfg": "[b]\n"}

    change, _, old = pull_request(tmp_path, base, BASE | changed | kept)

    assert files_in(old) == base | kept
    assert "pkg/tests/data.json" in change.doubt


def test_modules_and_packages_swap_back_without_leaving_folders(tmp_path):
    # An empty folder can still be imported. The files that become folders would block them.
    base = BASE | {
        "pkg/one.py": "1",
        "pkg/two/__init__.py": "2",
        "pkg/two/x/y.py": "3",
        "pkg/data": "4",
    }
    head = BASE | {
        "pkg/one/__init__.py": "1",
        "pkg/two.py": "2",
        "pkg/data/x": "4",
        "new/a/b.py": "5",
    }

    _, _, old = pull_request(tmp_path, base, head | {"tests/test_a.py": TRIVIAL})

    assert files_in(old) == base | {"tests/test_a.py": TRIVIAL}
    assert not (old / "new").exists()
    assert not (old / "pkg/one").exists()


# Pure functions


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        ("test_a.py", Kind.TEST),
        ("pkg/tests/a_test.py", Kind.TEST),
        ("docs/test_a.py", Kind.TEST),
        ("conftest.py", Kind.HELPER),
        ("pkg/tests.py", Kind.HELPER),
        ("pkg/test/client.py", Kind.HELPER),
        ("tests/regress.py", Kind.HELPER),
        ("tests/cases.json", Kind.HELPER),
        ("tests/fast.c", Kind.HELPER),
        ("pkg/fast.c", Kind.COMPILED),
        ("docs/conf.py", Kind.SIDE),
        ("setup.py", Kind.SIDE),
        (".gitignore", Kind.SIDE),
        ("a.py", Kind.SOURCE),
        ("pkg/testing.py", Kind.SOURCE),
        ("pkg/latest/a.py", Kind.SOURCE),
        ("pkg/news/a.py", Kind.SOURCE),
        ("pkg/template.md", Kind.SOURCE),
        ("Tests/helper.py", Kind.HELPER),
        ("testing/helper.py", Kind.HELPER),
        ("sub/pytest.ini", Kind.HELPER),
        ("bench/run.py", Kind.SIDE),
        ("settings.json", Kind.SIDE),
    ],
)
def test_kinds(path, kind):
    assert tp.kind_of(path) == kind


@pytest.mark.parametrize(
    ("path", "harmless"),
    [
        ("LICENSE", True),
        ("CHANGES.txt", True),
        ("docs/index.md", True),
        ("uv.lock", True),
        ("pyproject.toml", True),
        ("requirements.txt", True),
        (".github/ci.yml", True),
        ("setup.py", False),
        ("words.txt", False),
        ("examples/app.yaml", False),
        ("scripts/run.py", False),
    ],
)
def test_harmless_files(path, harmless):
    assert tp.is_harmless(path) == harmless


def test_tests_are_found_in_classes_and_conditions():
    source = """
import sys

def helper():
    def test_inner(): ...

if sys.platform == "win32":
    def test_if(): ...
else:
    async def test_else(): ...

try:
    import x
    def test_try(): ...
except ImportError:
    def test_except(): ...

class TestA:
    class TestB:
        def test_nested(self): ...
    def helper(self): ...
"""

    names = ["test_if", "test_else", "test_try", "test_except", "TestA.TestB.test_nested"]
    assert list(tp.tests_in(source)) == names


def test_behaviour_ignores_only_docstrings_comments_and_formatting():
    code = "def f():\n    return 1\n"

    documented = '"""Doc."""\ndef f():\n    "Doc."\n    return (1)  # one\n'
    assert tp.behaviour(documented) == tp.behaviour(code)
    assert tp.behaviour("def f():\n    return 2\n") != tp.behaviour(code)
    # A string that isn't a docstring is code.
    assert tp.behaviour("x = 'a'\n") != tp.behaviour("x = 'b'\n")


def test_behaviour_ignores_type_hints():
    typed = "def f(x: int, *y: str) -> int:\n    z: int = 1\n    return x\n"
    other = "def f(x: str, *y) -> 'T':\n    z: 'T' = 1\n    return x\n"

    assert tp.behaviour(typed) == tp.behaviour(other)


def test_behaviour_reads_any_encoding():
    latin = "# -*- coding: latin-1 -*-\nx = '{}'\n"

    assert tp.behaviour(b"\xef\xbb\xbfx = 1\n") == tp.behaviour("x = 1\n")
    assert tp.behaviour(latin.format("é").encode("latin-1")) != (
        tp.behaviour(latin.format("è").encode("latin-1"))
    )


FILE = "tests/test_a.py"
A, OTHER = (FILE, "test_a", ""), (FILE, "test_b", "")
ONE, TWO = (FILE, "test_a", "1]"), (FILE, "test_a", "2]")
PASSED = Run(True, {A: "passed"})


@pytest.mark.parametrize(
    ("with_change", "without", "verdict"),
    [
        (PASSED, PASSED, Verdict.FLAG),
        (PASSED, Run(True, {A: "failed"}), Verdict.PROVED),
        (PASSED, Run(True, {A: "skipped"}), Verdict.PROVED),
        (PASSED, Run(True, {}), Verdict.PROVED),
        (PASSED, Run(False), Verdict.PROVED),
        (PASSED, Run(False, {A: "passed"}), Verdict.PROVED),
        (Run(True, {A: "failed"}), Run(True, {A: "failed"}), Verdict.CANT_TELL),
        (Run(True, {}), PASSED, Verdict.CANT_TELL),
        (Run(False, {A: "passed"}), PASSED, Verdict.CANT_TELL),
        # A test that isn't new can prove the change too.
        (
            Run(True, {A: "passed", OTHER: "passed"}),
            Run(True, {A: "passed", OTHER: "failed"}),
            Verdict.PROVED,
        ),
        # Each parametrized case counts: skipped on the PR's code, or only on the old code, or
        # not there on the old code.
        (
            Run(True, {ONE: "passed", TWO: "skipped"}),
            Run(True, {ONE: "passed", TWO: "skipped"}),
            Verdict.CANT_TELL,
        ),
        (
            Run(True, {ONE: "passed", TWO: "passed"}),
            Run(True, {ONE: "passed", TWO: "skipped"}),
            Verdict.PROVED,
        ),
        (Run(True, {ONE: "passed", TWO: "passed"}), Run(True, {ONE: "passed"}), Verdict.PROVED),
        # A test file that couldn't be imported, or was skipped as a whole.
        (
            Run(True, {A: "passed", ("tests/test_b.py", "", ""): "failed"}),
            PASSED,
            Verdict.CANT_TELL,
        ),
    ],
)
def test_judge(with_change, without, verdict):
    change = Change("b", "h", new_tests=[A[:2]])

    assert tp.judge(change, with_change, without).verdict == verdict


@pytest.mark.parametrize("outcome", ["skipped", "failed"])
def test_only_an_unchanged_test_may_be_skipped_or_fail(outcome):
    run = Run(True, {A: "passed", OTHER: outcome})
    change = Change("b", "h", new_tests=[A[:2]])

    assert tp.judge(change, run, run).verdict == Verdict.CANT_TELL
    change.unchanged_tests = {OTHER[:2]}
    assert tp.judge(change, run, run).verdict == Verdict.FLAG


def test_a_doubt_prevents_a_flag_but_not_a_proof():
    change = Change("b", "h", new_tests=[A[:2]], doubt="a helper changed")

    assert tp.judge(change, PASSED, PASSED).verdict == Verdict.CANT_TELL
    assert tp.judge(change, PASSED, Run(True, {A: "failed"})).verdict == Verdict.PROVED


def test_a_flag_needs_the_same_answer_every_time():
    runs = []
    result = tp.check(
        Change("b", "h", new_tests=[A[:2]]),
        lambda: runs.append("with") or PASSED,
        lambda: runs.append("without") or PASSED,
    )

    assert (result.verdict, runs.count("with"), runs.count("without")) == (Verdict.FLAG, 2, 6)


def test_a_bug_that_only_shows_sometimes_prevents_a_flag():
    runs = iter([PASSED] * 5 + [Run(True, {A: "failed"})])

    result = tp.check(Change("b", "h", new_tests=[A[:2]]), lambda: PASSED, lambda: next(runs))

    assert result.verdict == Verdict.CANT_TELL


def test_nothing_runs_when_there_is_nothing_to_check():
    result = tp.check(Change("b", "h", skip="no new tests"), pytest.fail, pytest.fail)

    assert (result.verdict, result.reason) == (Verdict.NOT_APPLICABLE, "no new tests")


def test_the_old_code_isnt_run_if_the_new_code_couldnt_be():
    result = tp.check(Change("b", "h", new_tests=[A[:2]]), lambda: Run(False), pytest.fail)

    assert result.verdict == Verdict.CANT_TELL

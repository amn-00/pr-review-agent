"""The GitHub Action, run on small real git repos with real pytest runs: what it says, that it
always puts the files back, and that it stays quiet if the tests don't run the checkout's code."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from testproof import cli

OLD = "def add(a, b):\n    return a - b\n"
NEW = "def add(a, b):\n    return a + b\n"  # the same size, so a stale .pyc would go unnoticed
WEAK = "from pkg.calc import add\n\n\ndef test_weak():\n    assert add(1, 0) == 1\n"
WEAK_TOO = "\n\ndef test_weak_too():\n    assert add(2, 0) == 2\n"
STRONG = "from pkg.calc import add\n\n\ndef test_strong():\n    assert add(1, 2) == 3\n"
VARIABLES = ("TESTPROOF_BASE", "TESTPROOF_FAIL_ON_FLAG", "PR_BASE_SHA", "PR_HEAD_SHA")


def git(repo: Path, *args: str) -> str:
    settings = ("user.name=t", "user.email=t@example.com", "commit.gpgsign=false")
    options = [option for setting in settings for option in ("-c", setting)]
    done = subprocess.run(
        ["git", *options, *args], cwd=repo, capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def commit(repo: Path, files: dict[str, str | None]) -> str:
    """Commit these files (None: delete it) and return the commit."""
    for name, text in files.items():
        if text is None:
            (repo / name).unlink()
        else:
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(text, encoding="utf-8", newline="\n")
    git(repo, "add", "--all")
    git(repo, "commit", "--quiet", "-m", "change")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A project with src/pkg/calc.py, "installed" from the checkout as with `pip install -e .`."""
    repo = tmp_path / "project"
    repo.mkdir()
    git(repo, "init", "--quiet", "-b", "main")
    git(repo, "config", "core.autocrlf", "false")
    files = {"src/pkg/__init__.py": "", "src/pkg/calc.py": OLD, ".gitignore": "__pycache__/\n"}
    base = commit(repo, files | {"pytest.ini": "[pytest]\n"})
    for name in VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PR_BASE_SHA", base)
    monkeypatch.setenv("TESTPROOF_TEST_COMMAND", f'"{Path(sys.executable).as_posix()}" -m pytest')
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    monkeypatch.setenv("PYTHONPATH", str(repo / "src"))
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.chdir(repo)
    return repo


def files_in(repo: Path) -> dict[str, tuple[bytes, int]]:
    """Every file but git's own: its content and time of change."""
    return {
        file.relative_to(repo).as_posix(): (file.read_bytes(), file.stat().st_mtime_ns)
        for file in repo.rglob("*")
        if file.is_file() and ".git" not in file.relative_to(repo).parts
    }


def summary(tmp_path: Path) -> str:
    return (tmp_path / "summary.md").read_text(encoding="utf-8")


def test_flags_tests_that_pass_without_the_change(repo, tmp_path, monkeypatch, capsys):
    commit(repo, {"src/pkg/calc.py": NEW, "tests/test_calc.py": WEAK + WEAK_TOO})
    before = files_in(repo)
    monkeypatch.setenv("TESTPROOF_FAIL_ON_FLAG", "true")

    assert cli.main() == 1

    message = (
        "None of the 2 new tests fail when this PR's code change is taken out, so they don't "
        "show that it works. If this is a refactor, that's expected."
    )
    lines = capsys.readouterr().out.splitlines()
    assert f"::warning file=tests/test_calc.py,line=4,title=testproof::{message}" in lines
    assert message in summary(tmp_path)
    assert "- `tests/test_calc.py`: `test_weak_too`" in summary(tmp_path)
    assert files_in(repo) == before


def test_proved_even_with_old_bytecode_around(repo, tmp_path, capsys):
    """Run as the action runs it, with only the standard library. A .pyc made from the new code
    claims to belong to the old code, which has the same size."""
    commit(repo, {"src/pkg/calc.py": NEW, "tests/test_calc.py": STRONG})
    calc = repo / "src/pkg/calc.py"
    script = (
        "import os, py_compile, sys; from testproof import cli; swap = cli.take_out_change\n"
        "def same_time(repo, tree, change):\n"
        "    file = tree / 'src/pkg/calc.py'; time = file.stat().st_mtime_ns\n"
        "    swap(repo, tree, change); os.utime(file, ns=(time, time))\n"
        "cli.take_out_change = same_time; sys.exit(cli.main())"
    )
    subprocess.run([sys.executable, "-m", "py_compile", str(calc)], check=True)
    root = Path(cli.__file__).parents[1]
    prelude = f"import sys; sys.path.insert(0, {str(root)!r})\n"

    done = subprocess.run([sys.executable, "-I", "-S", "-c", prelude + script], capture_output=True)

    assert done.returncode == 0, done.stderr
    assert "tests stop passing when this PR's code change is taken out" in summary(tmp_path)
    assert b"::warning" not in done.stdout
    assert calc.read_text(encoding="utf-8") == NEW


def test_the_script_itself_starts_from_another_folder(repo, tmp_path):
    """No new tests, so this ends before running any."""
    commit(repo, {"src/pkg/calc.py": NEW})
    subprocess.run([sys.executable, "-S", cli.__file__], check=True, capture_output=True)
    assert "Nothing to check: no new tests." in summary(tmp_path)


def test_checks_only_the_prs_own_change_on_githubs_merge_commit(repo, tmp_path, monkeypatch):
    """main moved on after the event's base sha, and the PR doesn't have that commit. A diff from
    the event's base would count main's new test as the PR's, and take main's new code out."""
    git(repo, "checkout", "--quiet", "-b", "pr")
    pr = commit(repo, {"src/pkg/calc.py": NEW, "tests/test_calc.py": STRONG})
    git(repo, "checkout", "--quiet", "main")
    other = "from pkg.other import two\n\n\ndef test_two():\n    assert two() == 2\n"
    main = commit(
        repo,
        {"src/pkg/other.py": "def two():\n    return 2\n", "tests/test_other.py": other},
    )
    git(repo, "merge", "--quiet", "--no-ff", "-m", "Merge pr into main", "pr")
    git(repo, "checkout", "--quiet", "--detach")
    monkeypatch.setenv("PR_HEAD_SHA", pr)

    commits = cli.find_commits(repo)
    assert commits == (main, git(repo, "rev-parse", "HEAD"))
    change = cli.read_change(repo, *commits)
    assert change.source == {"src/pkg/calc.py": True}
    assert change.new_tests == [("tests/test_calc.py", "test_strong")]
    assert cli.main() == 0
    assert "tests stop passing when this PR's code change is taken out" in summary(tmp_path)

    # The PR's branch checked out instead, after its author merged main into it: a merge commit
    # too, but its first parent is only the PR's last commit before that.
    git(repo, "checkout", "--quiet", "pr")
    git(repo, "merge", "--quiet", "--no-ff", "-m", "Merge main into pr", "main")
    head = git(repo, "rev-parse", "HEAD")
    monkeypatch.setenv("PR_HEAD_SHA", head)
    monkeypatch.setenv("PR_BASE_SHA", main)
    assert cli.find_commits(repo) == (main, head)


def test_says_what_to_do_without_the_history(repo, tmp_path, monkeypatch):
    commit(repo, {"src/pkg/calc.py": NEW, "tests/test_calc.py": WEAK})
    shallow = tmp_path / "shallow"
    git(tmp_path, "clone", "--quiet", "--depth", "1", repo.as_uri(), str(shallow))
    monkeypatch.chdir(shallow)

    assert cli.main() == 0
    assert "Set `fetch-depth: 0` on actions/checkout" in summary(tmp_path)


@pytest.mark.parametrize("problem", ["crash", "timeout"])
def test_puts_files_back_when_the_old_code_breaks_the_run(repo, tmp_path, monkeypatch, problem):
    """The PR also adds a package and deletes one, whose folder must not stay behind."""
    broken = {"crash": "import os\n\nos._exit(3)\n", "timeout": "while True:\n    pass\n"}[problem]
    old = commit(repo, {"src/pkg/calc.py": broken, "src/gone/mod.py": "X = 1\n"})
    monkeypatch.setenv("PR_BASE_SHA", old)
    changes = {"src/pkg/calc.py": NEW, "src/fresh/mod.py": "X = 1\n", "src/gone/mod.py": None}
    commit(repo, changes | {"tests/test_calc.py": WEAK})
    shutil.rmtree(repo / "src/gone", ignore_errors=True)
    before = files_in(repo)
    swap = cli.take_out_change

    def swap_and_hurry(*args):
        swap(*args)
        monkeypatch.setattr(cli, "TIMEOUT_SECONDS", 2)

    monkeypatch.setattr(cli, "take_out_change", swap_and_hurry)

    assert cli.main() == 0

    assert "tests stop passing when this PR's code change is taken out" in summary(tmp_path)
    assert files_in(repo) == before
    assert not (repo / "src/gone").exists()


@pytest.mark.parametrize("error", [OSError, KeyboardInterrupt])
def test_puts_files_back_when_the_check_itself_stops(repo, tmp_path, monkeypatch, error):
    commit(repo, {"src/pkg/calc.py": NEW, "tests/test_calc.py": WEAK})
    before = files_in(repo)
    swap = cli.take_out_change

    def swap_and_stop(*args):
        swap(*args)
        assert files_in(repo) != before
        raise error

    passed = cli.Run(True, {("tests/test_calc.py", "test_weak"): "passed"})
    imports = [{"used": ["src/pkg/calc.py"], "copies": []}]
    monkeypatch.setattr(cli, "run_tests", lambda *args: (passed, imports))
    monkeypatch.setattr(cli, "take_out_change", swap_and_stop)
    if error is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt):
            cli.main()
    else:
        assert cli.main() == 0
        assert "the check itself failed, see the log" in summary(tmp_path)
    assert files_in(repo) == before


@pytest.mark.parametrize("edited", ["src/pkg/calc.py", "tests/test_calc.py"])
def test_does_not_start_with_uncommitted_changes(repo, tmp_path, monkeypatch, edited):
    commit(repo, {"src/pkg/calc.py": NEW, "tests/test_calc.py": WEAK})
    (repo / edited).write_text("# not committed\n", encoding="utf-8")
    before = files_in(repo)
    monkeypatch.setattr(cli, "run_tests", None)

    assert cli.main() == 0
    assert f"uncommitted changes ({edited})" in summary(tmp_path)
    assert files_in(repo) == before


@pytest.mark.parametrize("imported", ["the copy", "the checkout"])
def test_says_nothing_if_an_installed_copy_could_be_what_runs(
    repo, tmp_path, monkeypatch, imported
):
    """`pip install .` without -e. This test does need the change, but passes without it, since the
    installed copy still has it: flagging it would be false. The tests can also import the checkout
    and start a command that uses the copy."""
    test = STRONG
    if imported == "the checkout":
        test = (
            "import os\nimport subprocess\nimport sys\n\nimport pkg.calc\n\n\n"
            "def test_command():\n    assert pkg.calc\n"
            '    code = "from pkg.calc import add; assert add(1, 2) == 3"\n'
            '    env = os.environ | {"PYTHONPATH": os.environ["SITE"]}\n'
            '    subprocess.run([sys.executable, "-c", code], env=env, check=True)\n'
        )
    commit(repo, {"src/pkg/calc.py": NEW, "tests/test_calc.py": test})
    site = tmp_path / "site-packages"
    shutil.copytree(repo / "src", site)
    folders = [site] if imported == "the copy" else [repo / "src", site]
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(map(str, folders)))
    monkeypatch.setenv("SITE", str(site))

    assert cli.main() == 0
    assert "the tests may be running another copy" in summary(tmp_path)
    assert "pip install -e ." in summary(tmp_path)

    # The danger is real: without that safeguard, this is a false flag.
    if imported == "the checkout":
        monkeypatch.setattr(cli, "refuse_other_code", lambda imports: None)
        monkeypatch.setenv("TESTPROOF_FAIL_ON_FLAG", "true")
        assert cli.main() == 1


def test_says_nothing_if_the_changed_code_was_never_imported(repo, tmp_path):
    commit(repo, {"src/pkg/calc.py": NEW, "tests/test_calc.py": "def test_x():\n    pass\n"})
    assert cli.main() == 0
    assert "didn't import any changed Python file" in summary(tmp_path)


def test_a_symlink_is_never_written_through(repo, tmp_path, monkeypatch):
    link = git(repo, "rev-parse", "HEAD:.gitignore")  # any text will do as its target
    git(repo, "update-index", "--add", "--cacheinfo", f"120000,{link},src/pkg/link.py")
    git(repo, "commit", "--quiet", "-m", "link")
    git(repo, "checkout", "--quiet", "--", ".")
    commit(repo, {"src/pkg/calc.py": NEW, "tests/test_calc.py": WEAK})
    monkeypatch.setattr(cli, "run_tests", None)
    assert cli.main() == 0
    assert "a symlink or submodule changed (src/pkg/link.py)" in summary(tmp_path)


def test_the_tests_own_output_cannot_add_warnings(capsys):
    cli.print_log("Tests", "::error::from a pytest plugin")
    lines = capsys.readouterr().out.splitlines()
    token = lines[1].removeprefix("::stop-commands::")
    assert lines[2:] == ["::error::from a pytest plugin", f"::{token}::", "::endgroup::"]


def test_find_imports_keeps_packages_whole(tmp_path, monkeypatch):
    """pkg/types.py isn't the standard library's types.py, but src/pkg/types.py can be the
    installed pkg/types.py."""
    repo, site = tmp_path / "repo", tmp_path / "site"
    for folder in (repo / "src/pkg", site / "pkg"):
        folder.mkdir(parents=True)
        (folder / "__init__.py").touch()
        (folder / "types.py").touch()
    source = "src/pkg/types.py"
    assert cli.imports_report.find_imports(repo, [source]) == {"used": [], "copies": []}
    monkeypatch.syspath_prepend(str(site))
    found = cli.imports_report.find_imports(repo, [source])
    assert found["copies"] == [os.path.realpath(site / "pkg/types.py")]
    assert json.dumps(found)

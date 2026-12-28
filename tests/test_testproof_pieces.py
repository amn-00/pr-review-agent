import textwrap

import pytest

from testproof.pieces import essence, find_pieces, undo
from tests.test_testproof_check import change_of

BASE = "import os\n\n\ndef f(x):\n    a = x\n    b = 1\n    c = 2\n    return a + b + c\n"


def pieces_of(tmp_path, before: str, after: str):
    change = change_of(tmp_path, {"pkg/a.py": before}, {"pkg/a.py": after})
    return find_pieces(tmp_path / "repo", change)


def test_each_block_is_put_back_on_its_own(tmp_path):
    after = BASE.replace("a = x", "a = x * 2").replace("    return", "    c += 1\n    return")
    first, second = pieces_of(tmp_path, BASE, after)
    assert (first.path, first.start, first.end) == ("pkg/a.py", 5, 5)
    assert (first.old, first.new) == ("    a = x", "    a = x * 2")
    assert first.without == after.replace("a = x * 2", "a = x")
    assert (second.old, second.new) == ("", "    c += 1")
    assert second.without == after.replace("    c += 1\n", "")


def test_deleted_lines_are_put_back_where_they_were(tmp_path):
    (piece,) = pieces_of(tmp_path, BASE, BASE.replace("    b = 1\n", ""))
    assert piece.without == BASE
    assert (piece.old, piece.new) == ("    b = 1", "")


def test_undoing_at_the_edges_of_a_file():
    assert undo(["x", "a"], ["a"], (0, 0, 1, 1)) == ["a"]
    assert undo(["a"], ["x", "a"], (1, 1, 0, 0)) == ["x", "a"]
    assert undo(["a", "x"], ["a"], (1, 0, 2, 1)) == ["a"]


def test_new_and_deleted_files_have_no_pieces(tmp_path):
    change = change_of(tmp_path, {"pkg/old.py": BASE}, {"pkg/new.py": BASE + "X = 1\n"})
    assert find_pieces(tmp_path / "repo", change) == []


def test_a_piece_that_depends_on_the_environment_is_left_out(tmp_path):
    after = BASE.replace("b = 1", "b = 1 if sys.version_info > (3, 13) else 2")
    assert pieces_of(tmp_path, BASE, after) == []


def test_a_piece_that_only_makes_sense_with_another_is_left_out(tmp_path):
    after = (
        "def f(x):\n    try:\n        a = x\n    except KeyError:\n        a = 0\n    return a\n"
    )
    before = "def f(x):\n    if x:\n        a = x\n    else:\n        a = 0\n    return a\n"
    assert pieces_of(tmp_path, before, after) == []


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("import a\n", "import b\nfrom c import d\n"),
        ("__all__ = ['a']\n", "__all__ = ['a', 'b']\n"),
        ("def f(x): return x\n", "def f(x: int) -> int: return x\n"),
        ("def f(x): return x\n", "def f(x):\n    'Doc.'\n    return x\n"),
        ("x = 1\n", "x: int = 1\n"),
        ("class A(T):\n    a: int\n", "class A(T):\n    a: int\n    b: str\n"),
        ("raise ValueError('a')\n", "raise ValueError('b')\n"),
        ("option('--x', help='a')\n", "option('--x', help='b')\n"),
        ("x = y\n", "x = cast(int, y)\n"),
        ("x = 1\n", "if TYPE_CHECKING:\n    import a\nx = 1\n"),
        ("def f(x): return x\n", "@overload\ndef f(x): ...\ndef f(x): return x\n"),
    ],
)
def test_what_a_test_wouldnt_check_doesnt_count(before, after):
    assert essence(before) == essence(after)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("raise ValueError('a')\n", "raise KeyError('a')\n"),
        ("f(x=1)\n", "f(x=2)\n"),
        ("def f(x=1): return x\n", "def f(x=2): return x\n"),
        ("def f(x): return x\n", "def f(x, y): return x\n"),
        ("x = 'a'\n", "x = 'b'\n"),
        ("@a\ndef f(): return 1\n", "def f(): return 1\n"),
        ("async def f(): return 1\n", "def f(): return 1\n"),
        ("if TYPE_CHECKING:\n    x = 1\nelse:\n    x = 2\n", "x = 3\n"),
    ],
)
def test_what_a_test_could_check_counts(before, after):
    assert essence(textwrap.dedent(before)) != essence(textwrap.dedent(after))

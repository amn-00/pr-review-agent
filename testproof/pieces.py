"""The changed pieces of a pull request's code, and taking one of them out.

A piece is one block of changed lines in a source file that existed before the PR. If a piece can
be put back to its old version and every test still passes, no test protects it. Pieces that no
test could be expected to notice (imports, type hints, help texts...) are left out.
"""

import ast
import re
from dataclasses import dataclass
from pathlib import Path

from testproof.check import NOT_SEEN_HERE, Change, git

HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
# Words for people. A test that repeats them proves little.
TEXT_KEYWORDS = {"help", "description", "epilog", "deprecated"}


@dataclass
class Piece:
    path: str
    start: int  # the first changed line in the PR's version, or the line before a deletion
    end: int
    old: str  # the lines before the PR
    new: str  # the lines in the PR
    without: str  # the PR's whole file, with only this piece put back


def undo(new: list[str], old: list[str], hunk: tuple[int, int, int, int]) -> list[str]:
    """`new` with one block of a zero-context diff put back to its `old` lines."""
    old_start, old_count, new_start, new_count = hunk
    # With a count of 0, git gives the line before the block instead of its first line.
    i = new_start - 1 if new_count else new_start
    j = old_start - 1 if old_count else old_start
    return new[:i] + old[j : j + old_count] + new[i + new_count :]


class _Essence(ast.NodeTransformer):
    """Drops what a test wouldn't check: imports, annotations, docstrings, texts for people."""

    def visit_Import(self, node: ast.AST) -> None:
        return None

    visit_ImportFrom = visit_Import

    def visit_If(self, node: ast.If) -> ast.AST | list[ast.stmt] | None:
        if "TYPE_CHECKING" in ast.dump(node.test):
            return [self.visit(item) for item in node.orelse] or None
        return self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> ast.AST | None:
        names = {target.id for target in node.targets if isinstance(target, ast.Name)}
        return None if "__all__" in names else self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST | None:
        if node.value is None or "TypeAlias" in ast.dump(node.annotation):
            return None
        return self.generic_visit(ast.Assign([node.target], node.value))

    def visit_arg(self, node: ast.arg) -> ast.AST:
        return ast.arg(node.arg)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST | None:
        if any("overload" in ast.dump(decorator) for decorator in node.decorator_list):
            return None
        node.returns = None
        return self.generic_visit(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Expr(self, node: ast.Expr) -> ast.AST | None:
        return None if isinstance(node.value, ast.Constant) else self.generic_visit(node)

    def visit_Raise(self, node: ast.Raise) -> ast.AST:
        # Which exception it is matters. Its message is a text.
        if isinstance(node.exc, ast.Call):
            node.exc = node.exc.func
        return self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> ast.AST:
        name = getattr(node.func, "attr", getattr(node.func, "id", ""))
        if name == "cast" and len(node.args) == 2:
            return self.visit(node.args[1])
        node.keywords = [k for k in node.keywords if k.arg not in TEXT_KEYWORDS]
        return self.generic_visit(node)


def essence(source: str) -> str:
    return ast.dump(_Essence().visit(ast.parse(source)))


def find_pieces(repo: Path, change: Change) -> list[Piece]:
    pieces = []
    for path, existed in change.source.items():
        still_there = git(repo, "ls-tree", "--name-only", change.head, "--", path)
        if not (path.endswith(".py") and existed and still_there):
            continue
        old, new = (
            git(repo, "show", f"{commit}:{path}").decode("utf-8").split("\n")
            for commit in (change.base, change.head)
        )
        diff = git(repo, "diff", "--no-renames", "-U0", change.base, change.head, "--", path)
        for match in HUNK.finditer(diff.decode("utf-8", errors="replace")):
            hunk = tuple(int(number) if number else 1 for number in match.groups())
            old_start, old_count, start, count = hunk
            without = "\n".join(undo(new, old, hunk))
            old_lines = old[old_start - 1 : old_start - 1 + old_count] if old_count else []
            new_lines = new[start - 1 : start - 1 + count] if count else []
            if NOT_SEEN_HERE.search("\n".join(old_lines + new_lines).encode()):
                continue
            try:
                if essence(without) == essence("\n".join(new)):
                    continue
            except SyntaxError:  # only makes sense together with another piece
                continue
            end = start + max(count, 1) - 1
            texts = "\n".join(old_lines), "\n".join(new_lines)
            pieces.append(Piece(path, start, end, *texts, without))
    return pieces

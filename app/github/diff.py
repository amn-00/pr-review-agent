"""Parse the unified-diff `patch` GitHub returns for each changed file."""

import re
from dataclasses import dataclass, field

# "@@ -12,5 +14,7 @@ optional section heading". A missing count means 1.
HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


@dataclass
class Hunk:
    """One hunk, in new-file line numbers.

    Every line from `start` to `end` (inclusive) is part of the hunk on the new side (added or
    unchanged context), and GitHub accepts inline comments on exactly those lines.
    """

    start: int
    end: int
    added: set[int] = field(default_factory=set)
    # Lines the PR removed, by the new-file line they stood before. Only the agent's excerpt
    # shows them; GitHub doesn't accept comments on them.
    removed: dict[int, list[str]] = field(default_factory=dict)

    def contains(self, line: int) -> bool:
        return self.start <= line <= self.end


def split_lines(text: str) -> list[str]:
    """The lines of `text` as git and GitHub count them: split on "\n" only (a "\r" before it
    is dropped). str.splitlines() also splits on form feeds, "\x85", "\u2028" and a lone "\r",
    so one such character in a file would shift every line number after it."""
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return [line.removesuffix("\r") for line in lines]


def parse_patch(patch: str) -> list[Hunk]:
    hunks: list[Hunk] = []
    current: Hunk | None = None
    line_no = 0
    for line in split_lines(patch):
        match = HUNK_HEADER.match(line)
        if match:
            start = int(match.group(1))
            count = int(match.group(2) or 1)
            line_no = start
            # A pure deletion has no new-side lines, so nothing in it can be commented on.
            current = Hunk(start, start + count - 1) if count > 0 else None
            if current:
                hunks.append(current)
            continue
        if current is None:
            continue
        if line.startswith("+"):
            current.added.add(line_no)
            line_no += 1
        elif line.startswith("-"):  # removed: no new-file line of its own
            current.removed.setdefault(line_no, []).append(line[1:])
        elif line.startswith("\\"):  # "\ No newline at end of file"
            continue
        else:  # unchanged context line
            line_no += 1
    return hunks


def hunk_for_line(hunks: list[Hunk], line: int) -> Hunk | None:
    return next((hunk for hunk in hunks if hunk.contains(line)), None)

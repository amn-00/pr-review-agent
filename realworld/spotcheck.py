"""A blind second reading of some of the labels in labels.csv.

    uv run python -m realworld.spotcheck

The first time, it writes realworld/spotcheck.csv: 8 of the labelled bot comments, drawn with a
fixed seed, with their links and titles but not their labels. The owner fills in `your_label`
(real, wrong or nit) and `your_note` for each, by reading the code at that commit, without
looking at labels.csv. After that, running it again prints how often the two readings agree;
realworld/report.py states the same in its limits.
"""

import csv
import random
from pathlib import Path

from realworld.collect import LABELS_FILE
from realworld.common import read_rows

SPOT_FILE = Path(__file__).parent / "spotcheck.csv"
SIZE = 8
SEED = 20261205
COLUMNS = ["k", "comment_id", "url", "file", "line", "title", "your_label", "your_note"]
LABELS = ("real", "wrong", "nit")


def make(labels: list[dict]) -> list[dict]:
    """A seeded sample of labelled comments, without their labels or notes."""
    labelled = [row for row in labels if row["label"] in LABELS]
    picked = random.Random(SEED).sample(labelled, min(SIZE, len(labelled)))
    picked.sort(key=lambda row: (int(row["k"]), row["file"], int(row["line"])))
    return [
        {**{c: row[c] for c in COLUMNS[:6]}, "your_label": "", "your_note": ""} for row in picked
    ]


def agreement(labels: list[dict], spot: list[dict]) -> tuple[int, int, list[dict]]:
    """(re-labelled, agreed, disagreements) over the spot-check rows filled in so far."""
    first = {row["comment_id"]: row["label"] for row in labels}
    done = [row for row in spot if row["your_label"].strip().lower() in LABELS]
    differ = [
        {**row, "first_label": first.get(row["comment_id"], "")}
        for row in done
        if row["your_label"].strip().lower() != first.get(row["comment_id"])
    ]
    return len(done), len(done) - len(differ), differ


def main() -> None:
    labels = read_rows(LABELS_FILE)
    if not SPOT_FILE.exists():
        with SPOT_FILE.open("w", encoding="utf-8-sig", newline="") as file:
            writer = csv.DictWriter(file, COLUMNS)
            writer.writeheader()
            writer.writerows(make(labels))
        print(f"Wrote {SPOT_FILE}: fill in your_label and your_note, without opening labels.csv.")
        return
    done, agreed, differ = agreement(labels, read_rows(SPOT_FILE))
    print(f"Re-labelled {done} of {SIZE}; agreed on {agreed}.")
    for row in differ:
        print(
            f"- replay {row['k']} {row['file']}:{row['line']}: "
            f"first {row['first_label']}, yours {row['your_label']}"
        )


if __name__ == "__main__":
    main()

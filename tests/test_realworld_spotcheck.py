from realworld.report import labelling
from realworld.spotcheck import SIZE, agreement, make


def labels(n: int) -> list[dict]:
    return [
        {
            "k": str(i),
            "comment_id": str(100 + i),
            "url": f"https://x/{i}",
            "file": "a.py",
            "line": str(i),
            "title": f"t{i}",
            "label": ("real", "wrong", "nit")[i % 3],
            "note": "first reading's note",
        }
        for i in range(n)
    ]


def test_the_sheet_is_a_repeatable_sample_without_the_first_labels():
    rows = labels(15)

    sheet = make(rows)

    assert len(sheet) == SIZE and sheet == make(rows)
    assert all(
        row["your_label"] == "" and "label" not in row and "note" not in row for row in sheet
    )
    assert {row["comment_id"] for row in sheet} <= {row["comment_id"] for row in rows}


def test_agreement_counts_only_filled_rows():
    first = labels(3)  # 100: real, 101: wrong, 102: nit
    spot = [
        {"comment_id": "100", "your_label": "real"},
        {"comment_id": "101", "your_label": "Nit "},
        {"comment_id": "102", "your_label": ""},
    ]

    done, agreed, differ = agreement(first, spot)

    assert (done, agreed) == (2, 1)
    assert [(d["comment_id"], d["first_label"]) for d in differ] == [("101", "wrong")]


def test_the_report_says_who_labelled_and_how_the_second_reading_agreed():
    first = labels(3)

    assert "No second reading has been done yet." in labelling(first, [])
    text = labelling(first, [{"comment_id": "100", "your_label": "real"}])
    assert "with an AI coding assistant" in text
    assert "re-labelled 1 of them independently" in text and "agreed on 1 of 1" in text

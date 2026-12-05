from realworld.baselines import hit, lane_marks, runs, score, take


def test_added_lines_split_into_contiguous_runs_per_file():
    added = {"a.py": {1, 2, 3, 7, 8}, "b.py": {5}}

    assert sorted(runs(added)) == [("a.py", [1, 2, 3]), ("a.py", [7, 8]), ("b.py", [5])]


def test_take_marks_runs_in_order_up_to_the_budget():
    ordered = [("a.py", [1, 2, 3]), ("b.py", [5, 6])]

    assert take(ordered, 4) == {("a.py", 1), ("a.py", 2), ("a.py", 3), ("b.py", 5)}
    assert take(ordered, 0) == set()


def test_lane_marks_are_added_lines_within_3_lines_of_a_finding():
    added = {"a.py": set(range(1, 20))}
    finding = {"file": "a.py", "line_start": 10, "line_end": 10}

    assert lane_marks([finding], added) == {("a.py", n) for n in range(7, 14)}
    assert lane_marks([dict(finding, file="other.py")], added) == set()


def test_a_comment_counts_within_3_lines_of_a_marked_line():
    marked = {("a.py", 10)}

    assert hit(marked, {"file": "a.py", "line": "13"})
    assert not hit(marked, {"file": "a.py", "line": "14"})
    assert not hit(marked, {"file": "b.py", "line": "10"})


def test_score_counts_comments_problems_and_changed_lines():
    marked = {("a.py", 10), ("a.py", 11)}
    comments = [
        {"file": "a.py", "line": "10", "problem": "yes"},
        {"file": "a.py", "line": "12", "problem": "no"},
        {"file": "a.py", "line": "40", "problem": "yes"},
    ]

    assert score(marked, comments, changed={("a.py", 11)}) == [2, 1, 1, 2]

from app.github.diff import hunk_for_line, parse_patch, split_lines


def test_added_and_context_lines_get_new_file_numbers():
    patch = (
        "@@ -10,3 +10,4 @@ def f():\n     a = 1\n-    b = 2\n+    b = 3\n+    c = 4\n     return a"
    )

    [hunk] = parse_patch(patch)

    assert (hunk.start, hunk.end) == (10, 13)
    assert hunk.added == {11, 12}


def test_removed_lines_are_kept_by_the_new_line_they_stood_before():
    patch = (
        "@@ -10,4 +10,4 @@ def f():\n     a = 1\n-    b = 2\n-    c = 2\n+    b = 3\n     return a"
        "\n-    dead = 0\n     end"
    )

    [hunk] = parse_patch(patch)

    # "b = 3" (line 11) replaced two lines; "dead = 0" stood before "end" (line 13).
    assert hunk.removed == {11: ["    b = 2", "    c = 2"], 13: ["    dead = 0"]}
    assert hunk.added == {11}


def test_multiple_hunks():
    patch = "@@ -1,2 +1,3 @@\n a\n+b\n c\n@@ -20,2 +21,2 @@\n x\n-y\n+z"

    hunks = parse_patch(patch)

    assert [(h.start, h.end, h.added) for h in hunks] == [(1, 3, {2}), (21, 22, {22})]


def test_new_file():
    patch = "@@ -0,0 +1,3 @@\n+one\n+two\n+three"

    [hunk] = parse_patch(patch)

    assert (hunk.start, hunk.end, hunk.added) == (1, 3, {1, 2, 3})


def test_no_newline_marker_is_not_a_line():
    patch = "@@ -1,1 +1,2 @@\n a\n+b\n\\ No newline at end of file"

    [hunk] = parse_patch(patch)

    assert (hunk.start, hunk.end, hunk.added) == (1, 2, {2})


def test_missing_count_means_one_line():
    [hunk] = parse_patch("@@ -5 +5 @@\n-old\n+new")

    assert (hunk.start, hunk.end, hunk.added) == (5, 5, {5})


def test_pure_deletion_has_nothing_to_comment_on():
    assert parse_patch("@@ -3,2 +2,0 @@\n-gone\n-also gone") == []


def test_hunk_for_line():
    hunks = parse_patch("@@ -1,2 +1,3 @@\n a\n+b\n c\n@@ -20,2 +21,2 @@\n x\n-y\n+z")

    assert hunk_for_line(hunks, 2) is hunks[0]
    assert hunk_for_line(hunks, 22) is hunks[1]
    assert hunk_for_line(hunks, 10) is None


def test_split_lines_breaks_only_on_newlines():
    assert split_lines("a\x0cb\r\nc\x85d\u2028e\rf\n") == ["a\x0cb", "c\x85d\u2028e\rf"]
    assert split_lines("") == []
    assert split_lines("x\n\n") == ["x", ""]


def test_a_form_feed_in_a_line_doesnt_shift_the_line_numbers():
    patch = "@@ -1,2 +1,3 @@\n a = 1  # \x0c\n+b = 2\n c = 3"

    [hunk] = parse_patch(patch)

    assert (hunk.start, hunk.end) == (1, 3)
    assert hunk.added == {2}

"""Choosing testproof's PRs: the rule, the version to check, the seeded draw and the two sets."""

import json
import sys
from datetime import UTC, datetime

import httpx
import pytest

from realworld.common import github_client
from testproof.bench import select
from testproof.bench.select import (
    MAX_FILES,
    MAX_LINES,
    diff_reject_reason,
    draw_repo,
    from_reserve,
    is_source_python,
    shuffled,
    used_before,
    version_to_check,
)

REPO = "pallets/click"
AUTHOR = {"login": "author", "type": "User"}
REVIEWER = {"login": "reviewer", "type": "User"}
BOT = {"login": "dependabot[bot]", "type": "Bot"}
BASE_SHA, REVIEWED_SHA, HEAD_SHA, MERGE_BASE_SHA = "b" * 40, "c" * 40, "d" * 40, "e" * 40
MERGE_SHA = "f" * 40
SINCE = datetime(2024, 12, 28, tzinfo=UTC)


def pull(number=12, user=AUTHOR, title="Fix the prompt", merged=True, created="2026"):
    return {
        "number": number,
        "title": title,
        "html_url": f"https://github.com/{REPO}/pull/{number}",
        "user": user,
        "created_at": f"{created}-06-01T10:00:00Z",
        "merged_at": "2026-06-03T10:00:00Z" if merged else None,
        "merge_commit_sha": MERGE_SHA,
        "base": {"sha": BASE_SHA},
        "head": {"sha": HEAD_SHA},
    }


def review(commit=REVIEWED_SHA):
    return {"user": REVIEWER, "submitted_at": "2026-06-02T09:00:00Z", "commit_id": commit}


def changed(filename="src/click/core.py", additions=10, deletions=2):
    return {"filename": filename, "additions": additions, "deletions": deletions}


SOURCE, TEST = changed(), changed("tests/test_core.py")


def answers(github_api, url, items):
    return github_api.get(url).mock(return_value=httpx.Response(200, json=items))


def compare_answers(github_api, head_sha, files):
    return answers(
        github_api,
        f"/repos/{REPO}/compare/{BASE_SHA}...{head_sha}",
        {"merge_base_commit": {"sha": MERGE_BASE_SHA}, "files": files},
    )


def test_the_version_is_the_first_reviews_commit_if_the_pr_still_has_it():
    assert version_to_check(pull(), review(), [REVIEWED_SHA, HEAD_SHA]) == (REVIEWED_SHA, True)
    # Force-pushed away, or never reviewed: the PR's last commit.
    assert version_to_check(pull(), review(), [HEAD_SHA]) == (HEAD_SHA, False)
    assert version_to_check(pull(), None, []) == (HEAD_SHA, False)
    # Reviewed as it ended up: that's still the version the reviewer saw.
    assert version_to_check(pull(), review(HEAD_SHA), [HEAD_SHA]) == (HEAD_SHA, True)


@pytest.mark.parametrize(
    ("path", "source"),
    [
        ("src/click/core.py", True),
        ("tests/test_core.py", False),
        ("tests/conftest.py", False),
        ("tests/helpers.py", False),
        ("docs/conf.py", False),
        ("setup.py", False),
        ("src/click/py.typed", False),
    ],
)
def test_which_files_are_source(path, source):
    assert is_source_python(path) is source


def test_the_rules_about_the_diff():
    assert diff_reject_reason([SOURCE, TEST]) is None
    # Exactly the limits are allowed. Added and deleted lines both count.
    assert diff_reject_reason([SOURCE, TEST] * (MAX_FILES // 2)) is None
    assert diff_reject_reason([SOURCE, TEST] * (MAX_FILES // 2) + [TEST]) == "more than 10 files"
    rest = MAX_LINES - 12
    assert diff_reject_reason([TEST, changed(additions=rest - 100, deletions=100)]) is None
    assert diff_reject_reason([TEST, changed(additions=rest - 99, deletions=100)]) == (
        "more than 300 changed lines"
    )
    assert diff_reject_reason([TEST, changed("docs/conf.py")]) == "no source .py file"
    # conftest.py and test helpers aren't files with tests in them.
    helpers = [changed("tests/conftest.py"), changed("tests/helpers.py")]
    assert diff_reject_reason([SOURCE, *helpers]) == "no test file"


def test_the_shuffle_depends_only_on_the_seed_and_the_repo():
    pulls = [{"number": n} for n in range(1, 41)]
    order = shuffled(pulls, 1, REPO)

    assert order != pulls
    assert sorted(order, key=lambda p: p["number"]) == pulls
    assert shuffled(pulls[::-1], 1, REPO) == order  # whatever order GitHub listed them in
    assert shuffled(pulls, 2, REPO) != order
    assert shuffled(pulls, 1, "Kludex/uvicorn") != order


def test_the_sets_never_share_a_pr():
    realworld = {
        "sample": [{"repo": REPO, "number": 1}],
        "reserve": [{"repo": REPO, "number": 2}],
    }
    drawn = [{"repo": REPO, "number": 3}]

    assert used_before("dev", realworld, []) == {(REPO, 2)}  # the replayed PRs may be in dev
    assert used_before("test", realworld, drawn) == {(REPO, 1), (REPO, 2), (REPO, 3)}


def test_a_held_back_pr_keeps_the_version_it_was_held_back_with():
    held_back = {
        "repo": REPO,
        "number": 12,
        "replay_sha": REVIEWED_SHA,
        "merge_base_sha": MERGE_BASE_SHA,
        "files": 2,
        "lines": 70,
        "lane_tokens": 14769,
    }

    assert from_reserve(held_back, pull()) == {
        "set": "test",
        "repo": REPO,
        "number": 12,
        "title": "Fix the prompt",
        "url": f"https://github.com/{REPO}/pull/12",
        "base_sha": MERGE_BASE_SHA,
        "head_sha": REVIEWED_SHA,
        "at_first_review": True,
        "merge_sha": MERGE_SHA,
        "files": 2,
        "lines": 70,
        "reserve": True,
    }


def test_a_repo_is_drawn_through_the_api(github_api):
    pulls = f"/repos/{REPO}/pulls"
    # An unmocked request fails the test, so the PRs turned away on the list alone cost nothing
    # more, and the listing stops at #7, which is older than the window.
    turned_away = [
        pull(11, user=BOT),
        pull(10, merged=False),
        pull(9, title="Release 8.2"),
        pull(8),
    ]
    listed = [pull(13), pull(12), *turned_away, pull(7, created="2020"), pull(6)]
    answers(github_api, pulls, listed)
    answers(github_api, f"{pulls}/13/reviews", [])  # no review, so its commits aren't needed
    compare_answers(github_api, HEAD_SHA, [SOURCE])
    answers(github_api, f"{pulls}/12/reviews", [review()])
    answers(github_api, f"{pulls}/12/commits", [{"sha": REVIEWED_SHA}, {"sha": HEAD_SHA}])
    compare_answers(github_api, REVIEWED_SHA, [SOURCE, TEST])

    with github_client("token") as http:
        entries, counts = draw_repo(http, "dev", REPO, SINCE, used={(REPO, 8)})

    assert entries == [
        {
            "set": "dev",
            "repo": REPO,
            "number": 12,
            "title": "Fix the prompt",
            "url": f"https://github.com/{REPO}/pull/12",
            "base_sha": MERGE_BASE_SHA,
            "head_sha": REVIEWED_SHA,
            "at_first_review": True,
            "merge_sha": MERGE_SHA,
            "files": 2,
            "lines": 24,
        }
    ]
    assert counts == {
        "candidates": 2,
        "examined": 2,
        "qualifying": 1,
        "rejected": {
            "opened by a bot": 1,
            "not merged": 1,
            "release or version bump": 1,
            "used before or held back": 1,
            "no test file": 1,
        },
    }


def test_the_walk_stops_once_enough_qualify(github_api, monkeypatch):
    monkeypatch.setattr(select, "PER_REPO", 3)
    listed = [pull(n) for n in range(20, 0, -1)]
    answers(github_api, f"/repos/{REPO}/pulls", listed)
    first = [p["number"] for p in shuffled(listed, select.SEED, REPO)][:3]
    for number in first:  # a request about any other PR would fail the test
        answers(github_api, f"/repos/{REPO}/pulls/{number}/reviews", [])
    compare_answers(github_api, HEAD_SHA, [SOURCE, TEST])

    with github_client("token") as http:
        entries, counts = draw_repo(http, "dev", REPO, SINCE, used=set())

    assert [entry["number"] for entry in entries] == first
    assert (counts["candidates"], counts["examined"], counts["qualifying"]) == (20, 3, 3)


def test_a_set_is_drawn_only_once(tmp_path, monkeypatch):
    prs_file = tmp_path / "prs.json"
    prs_file.write_text(json.dumps({"draws": {"dev": {}}, "prs": []}), encoding="utf-8")
    before = prs_file.read_text(encoding="utf-8")
    monkeypatch.setattr(select, "PRS_FILE", prs_file)
    monkeypatch.setattr(sys, "argv", ["select", "dev"])

    with pytest.raises(SystemExit, match="already has the dev set"):
        select.main()

    assert prs_file.read_text(encoding="utf-8") == before


def test_the_test_set_is_its_own_repos_draw_plus_the_held_back_prs(
    github_api, tmp_path, monkeypatch
):
    held_back = {
        "repo": "Kludex/starlette",
        "number": 5,
        "replay_sha": REVIEWED_SHA,
        "merge_base_sha": MERGE_BASE_SHA,
        "files": 2,
        "lines": 70,
    }
    realworld_file, prs_file = tmp_path / "realworld.json", tmp_path / "prs.json"
    realworld_file.write_text(json.dumps({"sample": [], "reserve": [held_back]}), encoding="utf-8")
    dev = {"draws": {"dev": {"seed": 1}}, "prs": [{"set": "dev", "repo": "a/b", "number": 1}]}
    prs_file.write_text(json.dumps(dev), encoding="utf-8")
    monkeypatch.setattr(select, "REALWORLD_PRS_FILE", realworld_file)
    monkeypatch.setattr(select, "PRS_FILE", prs_file)
    monkeypatch.setattr(select, "gh_token", lambda: "token")
    envs = {REPO: {"set": "test"}, "Kludex/starlette": {"set": "dev"}}
    monkeypatch.setattr(select, "load_repos", lambda: envs)
    monkeypatch.setattr(sys, "argv", ["select", "test"])
    recent = datetime.now(UTC).isoformat()
    answers(github_api, f"/repos/{REPO}/pulls", [{**pull(12), "created_at": recent}])
    answers(github_api, f"/repos/{REPO}/pulls/12/reviews", [])
    compare_answers(github_api, HEAD_SHA, [SOURCE, TEST])
    answers(github_api, "/repos/Kludex/starlette/pulls/5", pull(5))

    select.main()

    data = json.loads(prs_file.read_text(encoding="utf-8"))
    assert [(p["set"], p["repo"], p["number"]) for p in data["prs"]] == [
        ("dev", "a/b", 1),  # what was there stays
        ("test", REPO, 12),
        ("test", "Kludex/starlette", 5),
    ]
    assert [p.get("reserve", False) for p in data["prs"]] == [False, False, True]
    assert data["draws"]["dev"] == {"seed": 1}
    assert list(data["draws"]["test"]["repos"]) == [REPO]

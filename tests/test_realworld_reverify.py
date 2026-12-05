from realworld.reverify import GROUPS, group, posts_inline, run_failed, select, summary


def finding(fid, category="bug", verdict="confirmed", posted=False):
    return {"id": fid, "category": category, "verdict": verdict, "posted": posted}


def test_only_behaviour_findings_v3_judged_are_rechecked_posted_first():
    results = [
        {
            "k": 2,
            "findings": [
                finding(1, verdict="dropped"),
                finding(2, posted=True),
                finding(3, category="readability", posted=True),  # style: never inline
                finding(4, verdict=None),  # v3 never verified it (budget)
                finding(
                    5, verdict="confirmed", posted=False
                ),  # confirmed but not posted: not a group
            ],
        },
        {"k": 1, "findings": [finding(6, category="security", verdict="uncertain")]},
    ]

    picked = [(r["k"], f["id"]) for r, f in select(results)]

    assert picked == [(2, 2), (1, 6), (2, 1)]  # posted, then uncertain, then dropped
    assert [group(f) for f in results[0]["findings"]] == ["dropped", "posted", None, None, None]
    assert GROUPS == ("posted", "uncertain", "dropped")


def test_summary_counts_v4_verdicts_per_v3_group():
    done = {
        "findings": {
            "1": {"v3": "posted", "file": "app/a.py", "v4": {"verdict": "dropped"}},
            "2": {"v3": "posted", "file": "app/a.py", "v4": {"verdict": "confirmed"}},
            "4": {"v3": "posted", "file": "tests/test_a.py", "v4": {"verdict": "confirmed"}},
            "3": {"v3": "dropped", "file": "app/a.py", "v4": {"verdict": "uncertain"}},
        }
    }

    assert summary(done).splitlines() == [
        "v3 posted (3): v4 confirmed 2, dropped 1, uncertain 0; would post inline 1",
        "v3 dropped (1): v4 confirmed 0, dropped 0, uncertain 1; would post inline 0",
    ]


def test_only_quota_and_connection_failures_stop_the_run():
    assert run_failed("time limit")
    assert run_failed("agent error: Groq request failed: ConnectError()")
    assert run_failed("agent error: Groq 503: unavailable")
    # The model's own bad output: prod ends it "uncertain", so it's recorded.
    assert not run_failed("agent error: Groq 400: json_validate_failed")
    assert not run_failed("token limit")


def test_confirmed_findings_in_test_files_are_not_inline():
    assert posts_inline({"file": "app/a.py", "v4": {"verdict": "confirmed"}})
    assert not posts_inline({"file": "tests/test_a.py", "v4": {"verdict": "confirmed"}})
    assert not posts_inline({"file": "app/a.py", "v4": {"verdict": "uncertain"}})

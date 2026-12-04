from realworld.reverify import GROUPS, group, select, summary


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
            "1": {"v3": "posted", "v4": {"verdict": "dropped"}},
            "2": {"v3": "posted", "v4": {"verdict": "confirmed"}},
            "3": {"v3": "dropped", "v4": {"verdict": "uncertain"}},
        }
    }

    assert summary(done).splitlines() == [
        "v3 posted (2): v4 confirmed 1, dropped 1, uncertain 0",
        "v3 dropped (1): v4 confirmed 0, dropped 0, uncertain 1",
    ]

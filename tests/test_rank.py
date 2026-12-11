import pytest

from pipeline.rank import priority_score, rank_themes


def rec(theme_id, severity=2, actionable=True, failure=""):
    return {"theme_id": theme_id, "is_actionable": actionable, "failure": failure, "severity": severity}


def test_priority_is_share_times_severity_on_100_scale():
    assert priority_score(0.20, 3) == pytest.approx(20)   # 20% of complaints, all severity 3
    assert priority_score(0.30, 1) == pytest.approx(10)   # more common but only annoyances


def test_rank_stats_and_order():
    themes = [{"theme_id": "A", "theme_name": "Rare but severe"}, {"theme_id": "B", "theme_name": "Common but mild"}]
    records = [rec("A", severity=3), rec("A", severity=3)] + [rec("B", severity=1) for _ in range(3)]
    ranked = rank_themes(themes, records)
    a, b = ranked
    assert (a["theme_id"], a["count"], a["share"], a["avg_severity"]) == ("A", 2, pytest.approx(0.4), 3)
    assert a["priority"] == pytest.approx(40) and b["priority"] == pytest.approx(20)
    assert [t["rank"] for t in ranked] == [1, 2]


def test_tie_goes_to_bigger_theme():
    themes = [{"theme_id": "S", "theme_name": "small"}, {"theme_id": "L", "theme_name": "large"}]
    # S: 1/3 share x 3/3 ; L: 2/3 share x 1.5/3 -> both 33.3 points
    records = [rec("S", severity=3), rec("L", severity=1), rec("L", severity=2)]
    assert [t["theme_id"] for t in rank_themes(themes, records)] == ["L", "S"]


def test_non_actionable_and_failed_reviews_are_ignored():
    themes = [{"theme_id": "A", "theme_name": "x"}]
    records = [rec("A"), rec("A", actionable=False), rec("A", failure="api")]
    assert rank_themes(themes, records)[0]["count"] == 1


def test_no_actionable_reviews_gives_empty_ranking():
    assert rank_themes([{"theme_id": "A", "theme_name": "x"}], [rec("A", actionable=False)]) == []


# ---- example picking (PRD 6.7, guard 8.3) ----
from datetime import datetime  # noqa: E402

from pipeline.insights import pick_examples  # noqa: E402


def ex(text, thumbs, day):
    return {"text": text, "thumbs_up": thumbs, "date": datetime(2026, 12, day)}


def test_examples_most_thumbs_then_newest_and_one_short_max():
    long_text = "the refund never arrived after I cancelled my order last week"
    reviews = [ex("too slow", 50, 1), ex("bad refund", 40, 2), ex(long_text, 5, 3),
               ex(long_text + " again", 5, 9), ex(long_text + " still", 1, 4)]
    picked = pick_examples(reviews)
    assert [r["text"] for r in picked] == ["too slow", long_text + " again", long_text]

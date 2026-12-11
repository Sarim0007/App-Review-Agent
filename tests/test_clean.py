from datetime import datetime, timedelta

from pipeline.clean import clean_reviews
from pipeline.fetch import FetchError, filter_by_date, parse_app_input
import pytest


def row(text, thumbs=0, days_ago=1):
    return {"reviewId": text[:5], "content": text, "score": 1, "thumbsUpCount": thumbs,
            "at": datetime.now() - timedelta(days=days_ago)}


def test_drops_short_and_empty():
    kept, c = clean_reviews([row("good app"), row(""), row("refund not received at all")])
    assert c == {"fetched": 3, "dropped_short": 2, "dropped_duplicate": 0, "kept": 1}


def test_duplicates_keep_most_thumbs():
    kept, c = clean_reviews([row("app keeps crashing daily", 1), row("app keeps crashing daily", 9)])
    assert c["dropped_duplicate"] == 1 and kept[0]["thumbsUpCount"] == 9


def test_whitespace_trimmed_and_hinglish_kept():
    kept, _ = clean_reviews([row("  paisa   wapas nahi mila 😡  ")])
    assert kept[0]["content"] == "paisa wapas nahi mila 😡"


def test_date_filter():
    rows = [row("a b c d", days_ago=5), row("e f g h", days_ago=200)]
    assert len(filter_by_date(rows, 30)) == 1
    assert len(filter_by_date(rows, None)) == 2


def test_parse_input():
    assert parse_app_input("https://play.google.com/store/apps/details?id=com.olx.southasia&hl=en") == ("package", "com.olx.southasia")
    assert parse_app_input("com.olx.southasia") == ("package", "com.olx.southasia")
    assert parse_app_input("Zepto") == ("name", "Zepto")
    with pytest.raises(FetchError):
        parse_app_input("   ")

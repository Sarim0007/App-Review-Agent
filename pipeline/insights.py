"""Step 4 helpers (PRD 6.7). For now: picking example reviews, done by code (guard 8.3).

The model never chooses which reviews are shown as evidence. Rule from the PRD:
highest thumbs-up first, ties broken by newest, and at most one very short review
(under 8 words) so the examples carry real detail.
"""
from datetime import datetime

SHORT_REVIEW_WORDS = 8


def pick_examples(theme_records: list[dict], n: int = 3) -> list[dict]:
    """Return up to n reviews to show as evidence for a theme."""
    def newest_first_key(r: dict):
        date = r["date"] if isinstance(r["date"], datetime) else datetime.fromisoformat(str(r["date"]))
        return (int(r.get("thumbs_up") or 0), date)

    picked, short_used = [], False
    for r in sorted(theme_records, key=newest_first_key, reverse=True):
        is_short = len(str(r["text"]).split()) < SHORT_REVIEW_WORDS
        if is_short and short_used:
            continue
        picked.append(r)
        short_used = short_used or is_short
        if len(picked) == n:
            break
    return picked

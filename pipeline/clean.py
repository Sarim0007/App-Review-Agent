"""Cleaning step: plain Python, no LLM (PRD 6.3)."""
import config


def clean_reviews(rows: list[dict]) -> tuple[list[dict], dict]:
    """Return (kept_reviews, counts).

    Drops reviews under MIN_WORDS words, then exact duplicate texts
    (keeping the copy with more thumbs-up). Emojis and Hinglish are untouched.
    """
    counts = {"fetched": len(rows), "dropped_short": 0, "dropped_duplicate": 0, "kept": 0}

    by_text: dict[str, dict] = {}
    for row in rows:
        text = " ".join((row.get("content") or "").split())  # trim + collapse whitespace
        if len(text.split()) < config.MIN_WORDS:
            counts["dropped_short"] += 1
            continue
        row = {**row, "content": text}
        existing = by_text.get(text)
        if existing is None:
            by_text[text] = row
        else:
            counts["dropped_duplicate"] += 1
            if (row.get("thumbsUpCount") or 0) > (existing.get("thumbsUpCount") or 0):
                by_text[text] = row

    kept = sorted(by_text.values(), key=lambda r: r["at"], reverse=True)
    counts["kept"] = len(kept)
    return kept, counts

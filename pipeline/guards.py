"""Guardrails enforced in code, not by trusting the model (PRD 8).

Kept small and plain on purpose: Sarim should be able to read and explain this file.
"""
import re
from difflib import SequenceMatcher
from typing import Optional

from pipeline.schemas import ACTIONABLE_FIELDS, ReviewTag

MAX_QUOTE_WORDS = 25


def normalise(text: str) -> str:
    """Collapse all whitespace so line breaks / double spaces don't cause false mismatches."""
    return " ".join((text or "").split())


def quote_is_real(quote: str, review_text: str) -> bool:
    """Guard 1: the quote must be an exact piece of the review (ignoring whitespace only).

    Case, spelling and punctuation must match exactly. An empty quote is not 'real'.
    """
    q = normalise(quote)
    return bool(q) and q in normalise(review_text)


def snap_quote(quote: str, review_text: str, min_similarity: float = 0.8) -> str:
    """Repair a near-miss quote for free, in code.

    The model often copies a quote almost exactly (changed case, a dropped comma,
    a fixed typo). We slide a window over the review's words, find the piece most
    similar to the model's quote, and return THAT piece of the real review. So the
    result is always an exact substring; the model's wording is never shown.
    Returns '' if nothing is at least `min_similarity` similar (e.g. a translation).
    """
    target = normalise(quote).lower()
    words = normalise(review_text).split()
    if not target or not words:
        return ""
    n = len(target.split())
    best, best_score = "", 0.0
    for size in range(max(1, n - 2), n + 3):
        for start in range(0, max(len(words) - size, 0) + 1):
            candidate = " ".join(words[start:start + size])
            score = SequenceMatcher(None, target, candidate.lower()).ratio()
            if score > best_score:
                best, best_score = candidate, score
    return best if best_score >= min_similarity else ""


def fallback_quote(review_text: str, issue_label: str) -> str:
    """Last resort when the model can't produce a real quote.

    Take the longest sentence that shares a word with the issue label. Cut to the
    first 25 words (a cut from the start is still a real substring). Returns ''
    if no sentence matches, and the caller marks quote_fallback = True either way.
    """
    label_words = {w for w in re.findall(r"\w+", issue_label.lower()) if len(w) >= 3}
    sentences = [normalise(s) for s in re.split(r"[.!?\n।]+", review_text) if normalise(s)]
    matching = [s for s in sentences if label_words & set(re.findall(r"\w+", s.lower()))]
    if not matching:
        return ""
    best = max(matching, key=len)
    return " ".join(best.split()[:MAX_QUOTE_WORDS])


def check_batch(input_ids: list[str], tags: list[ReviewTag]) -> Optional[str]:
    """Guard 4: structural checks after a batch. Returns a problem description, or None if fine.

    Enum values and severity range are already enforced by pydantic when parsing.
    """
    returned = [t.id for t in tags]
    missing = set(input_ids) - set(returned)
    extra = set(returned) - set(input_ids)
    duplicated = {i for i in returned if returned.count(i) > 1}
    if missing or extra or duplicated:
        return f"ids wrong (missing={sorted(missing)[:3]}, extra={sorted(extra)[:3]}, duplicated={sorted(duplicated)[:3]})"
    for tag in tags:
        if not tag.is_actionable:
            continue  # slim output: other fields may be left out (PRD v1.1, 17.2)
        missing_fields = [f for f in ACTIONABLE_FIELDS if getattr(tag, f) is None]
        if missing_fields:
            return f"review {tag.id} is actionable but has no {', '.join(missing_fields)}"
        if not normalise(tag.issue_label):
            return f"review {tag.id} is actionable but has no issue label"
    return None


def label_key(label: str) -> str:
    """How labels are compared: case and spacing don't matter, wording does."""
    return normalise(label).lower()


def map_labels_to_themes(labels: list[str], themes: list[dict]) -> tuple[list[dict], dict]:
    """Guard (PRD 6.5): every input label ends up in exactly one theme.

    - A label the model invented (not in the input) is ignored.
    - A label the model put in two themes stays in the FIRST one.
    - A label the model forgot goes to the "Other issues" theme.
    - A theme left with no labels is dropped.
    Returns (clean themes, counts of each fix) so the UI/log can report them.
    """
    import config  # local import keeps this module light for the quote tests

    wanted = {label_key(l): l for l in labels}
    placed: set[str] = set()
    clean: list[dict] = []
    invented = duplicates = 0
    for theme in themes:
        kept = []
        for raw in theme.get("labels", []):
            key = label_key(raw)
            if key not in wanted:
                invented += 1
            elif key in placed:
                duplicates += 1
            else:
                placed.add(key)
                kept.append(wanted[key])
        if kept:
            clean.append({**theme, "labels": kept})

    unmapped = [label for key, label in wanted.items() if key not in placed]
    if unmapped:
        other = next((t for t in clean if t["theme_name"].strip().lower() == config.OTHER_THEME_NAME.lower()), None)
        if other is None:
            other = {"theme_name": config.OTHER_THEME_NAME,
                     "description": "Issues the AI did not place in a theme.",
                     "primary_journey_stage": None, "labels": []}
            clean.append(other)
        other["labels"] = other["labels"] + unmapped
    return clean, {"invented": invented, "duplicates": duplicates, "unmapped": len(unmapped)}

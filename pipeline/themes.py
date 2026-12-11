"""Step 2: merge issue labels into 6-10 product themes with one LLM call (PRD 6.5, v1.1 17.4).

The model only names the themes and says which labels go where. Everything else
is done in code: checking every label is placed exactly once (guards.py), giving
each review its theme, and working out each theme's fix layer and owner from the
issue types of its reviews (majority vote), so the model never decides ownership.
"""
import json
import re
import time
from collections import Counter

from pydantic import ValidationError

import config
from pipeline.guards import label_key, map_labels_to_themes, normalise
from pipeline.llm import LLMError
from pipeline.schemas import ThemeSet
from pipeline.tag import load_prompt


def _usable(record: dict) -> bool:
    return bool(record["is_actionable"]) and not record.get("failure")


def label_table(records: list[dict]) -> tuple[list[dict], dict[str, str]]:
    """Distinct issue labels with their count and most common journey stage.

    Cheap pre-grouping first (PRD 6.5): labels that differ only by case,
    punctuation or spacing are merged. Returns (rows sorted by count, map from
    each review's label to the merged label).
    """
    merged: dict[str, str] = {}      # grouping key -> first label seen
    label_map: dict[str, str] = {}   # original label -> merged label
    for r in filter(_usable, records):
        key = normalise(re.sub(r"[^\w\s]", " ", r["issue_label"].lower()))
        label_map[r["issue_label"]] = merged.setdefault(key, r["issue_label"])

    counts: Counter = Counter()
    stages: dict[str, Counter] = {}
    for r in filter(_usable, records):
        label = label_map[r["issue_label"]]
        counts[label] += 1
        stages.setdefault(label, Counter())[r["journey_stage"]] += 1
    rows = [{"label": l, "count": n, "stage": stages[l].most_common(1)[0][0]} for l, n in counts.most_common()]
    return rows, label_map


def build_prompt(app_name: str, rows: list[dict]) -> str:
    return (
        load_prompt("themes")
        .replace("{app_name}", app_name)
        .replace("{min_themes}", str(config.MIN_THEMES))
        .replace("{max_themes}", str(config.MAX_THEMES))
        .replace("{journey_stages}", ", ".join(config.JOURNEY_STAGES))
        .replace("{labels_json}", json.dumps(rows, ensure_ascii=False))
    )


def _themes_by_stage(rows: list[dict]) -> list[dict]:
    """Fallback when the AI grouping fails: one theme per journey stage. Never crash the run."""
    by_stage: dict[str, list[str]] = {}
    for row in rows:
        by_stage.setdefault(row["stage"], []).append(row["label"])
    return [{"theme_name": stage.replace("_", " ").capitalize(),
             "description": "Grouped by journey stage because AI grouping was unavailable.",
             "primary_journey_stage": stage, "labels": labels} for stage, labels in by_stage.items()]


def _fix_layer(theme_records: list[dict]) -> tuple[str, dict[str, float]]:
    """Majority issue_type of the theme's reviews, plus the full split (17.4).

    Ties go to the order in config.ISSUE_TYPES so the result is reproducible.
    """
    counts = Counter(r.get("issue_type") or "" for r in theme_records)
    counts.pop("", None)  # older tags (v1) have no issue type
    if not counts:
        return "", {}
    total = sum(counts.values())
    layer = max(config.ISSUE_TYPES, key=lambda t: (counts.get(t, 0), -config.ISSUE_TYPES.index(t)))
    split = {t: round(counts[t] / total, 3) for t in config.ISSUE_TYPES if counts.get(t)}
    return layer, split


def build_themes(client, app_name: str, records: list[dict]) -> tuple[list[dict], list[dict], dict]:
    """Group reviews into themes. Returns (themes, records with theme_id/theme, stats).

    Uses one Gemini call (a second only if the first answer is broken). If the
    call fails, falls back to grouping by journey stage and says so in stats.
    """
    started = time.time()
    rows, label_map = label_table(records)
    stats = {"labels": len(rows), "labels_sent": 0, "invented": 0, "duplicates": 0,
             "unmapped": 0, "fallback": "", "seconds": 0.0}
    if not rows:
        return [], [{**r, "theme_id": "", "theme": ""} for r in records], stats

    sent = rows[:config.THEMES_MAX_LABELS]  # the rest are caught by the guard as "Other issues"
    stats["labels_sent"] = len(sent)
    raw_themes = None
    for attempt in (1, 2):
        try:
            answer = client.call_json("themes", 0, build_prompt(app_name, sent), ThemeSet)
            raw_themes = [t.model_dump(mode="json") for t in answer.themes]
            break
        except ValidationError:
            print(f"[themes] attempt {attempt}: bad JSON/schema")
        except LLMError as exc:
            stats["fallback"] = str(exc)
            break
    if raw_themes is None:
        stats["fallback"] = stats["fallback"] or "Gemini's theme answer was broken twice."
        raw_themes = _themes_by_stage(rows)

    themes, fixes = map_labels_to_themes([r["label"] for r in rows], raw_themes)
    stats.update(fixes)

    # Give each review its theme, then work out each theme's fix layer from its reviews.
    theme_of_label = {}
    for i, theme in enumerate(themes, start=1):
        theme["theme_id"] = f"T{i}"
        for label in theme["labels"]:
            theme_of_label[label_key(label)] = theme
    out_records = []
    for r in records:
        theme = theme_of_label.get(label_key(label_map.get(r["issue_label"], ""))) if _usable(r) else None
        out_records.append({**r, "theme_id": theme["theme_id"] if theme else "", "theme": theme["theme_name"] if theme else ""})

    for theme in themes:
        members = [r for r in out_records if r["theme_id"] == theme["theme_id"]]
        if not theme.get("primary_journey_stage"):  # e.g. the "Other issues" theme
            theme["primary_journey_stage"] = Counter(r["journey_stage"] for r in members).most_common(1)[0][0]
        theme["fix_layer"], theme["fix_split"] = _fix_layer(members)
        theme["owner"] = config.FIX_OWNERS.get(theme["fix_layer"], "")

    stats["seconds"] = round(time.time() - started, 1)
    return themes, out_records, stats

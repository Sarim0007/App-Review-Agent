"""Step 3: rank themes. Pure Python, no LLM (PRD 6.6, simplified in v1.1 17.11).

    priority = share of complaints x (average severity / 3) x 100

"How common is it" times "how bad is it", on a 0-100 scale. This is the
frequency x severity idea behind risk matrices (likelihood x impact) and UX
severity ratings: a problem matters more the more people hit it and the worse
it is for them. There are no hand-tuned weights to defend.

Example: a theme with 20% of all complaints, all of them severity 3 (money lost),
scores 20 x 3/3 = 20 points. A theme with 30% of complaints that are all
annoyances (severity 1) scores 30 x 1/3 = 10 points, so it ranks lower.
"""


def priority_score(share: float, avg_severity: float) -> float:
    return share * (avg_severity / 3) * 100


def rank_themes(themes: list[dict], records: list[dict]) -> list[dict]:
    """Return the themes with count, share, severity and priority, highest priority first.

    `records` must already carry theme_id (from themes.build_themes). Only
    actionable, successfully tagged reviews count. Ties go to the bigger theme.
    """
    usable = [r for r in records if r["is_actionable"] and not r.get("failure") and r.get("theme_id")]
    total = len(usable)
    if total == 0:
        return []

    ranked = []
    for theme in themes:
        rows = [r for r in usable if r["theme_id"] == theme["theme_id"]]
        if not rows:
            continue
        count = len(rows)
        share = count / total
        avg_severity = sum(r["severity"] for r in rows) / count
        ranked.append({**theme, "count": count, "share": share, "avg_severity": avg_severity,
                       "priority": priority_score(share, avg_severity)})

    # round() so two equal scores that differ only by float noise still tie, then bigger theme wins
    ranked.sort(key=lambda t: (round(t["priority"], 6), t["count"]), reverse=True)
    for position, theme in enumerate(ranked, start=1):
        theme["rank"] = position
    return ranked

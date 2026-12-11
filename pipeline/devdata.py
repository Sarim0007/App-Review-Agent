"""Load an exported tagged-reviews CSV as pipeline records (PRD v1.1, 17.7).

Lets themes + ranking be built and checked without fetching or tagging again,
so no Gemini quota is spent on Step 1.

Run from the project folder:
    python -m pipeline.devdata data/dev_fixtures/spinny_tagged_v2_export.csv          (offline, 0 calls)
    python -m pipeline.devdata data/dev_fixtures/spinny_tagged_v2_export.csv --live   (1 Gemini call)
Offline mode groups by journey stage (the same fallback the app uses if Gemini fails).
"""
import argparse
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd


def _bool(value) -> bool:
    return value is True or str(value).strip().lower() == "true"


def load_tagged_csv(path: Path) -> list[dict]:
    """Turn an export from the app's table into records.

    Table exports have no review_id or thumbs_up columns, so review_id becomes the
    row number and thumbs_up 0 (ranking still works; the thumbs-up boost is just 0).
    Older (v1) exports have no issue_type; it is left empty.
    """
    df = pd.read_csv(path, keep_default_na=False)
    records = []
    for i, row in df.iterrows():
        records.append({
            "review_id": row.get("review_id") or f"row{i}",
            "date": datetime.fromisoformat(str(row["date"]).replace("Z", "")),
            "stars": int(row["stars"]),
            "text": row["text"],
            "thumbs_up": int(row.get("thumbs_up") or 0),
            "is_actionable": _bool(row["is_actionable"]),
            "sentiment": row.get("sentiment", ""),
            "journey_stage": row.get("journey_stage") or "other",
            "issue_type": row.get("issue_type", "") or "",
            "issue_label": row.get("issue_label", "") or "",
            "severity": int(row.get("severity") or 1),
            "churn_signal": _bool(row.get("churn_signal", False)),
            "evidence_quote": row.get("evidence_quote", "") or "",
            "quote_fallback": _bool(row.get("quote_fallback", False)),
            "failure": "",
        })
    return records


class _NoLLM:
    """Stands in for Gemini offline: makes the themes step use its journey-stage fallback."""

    model = "offline"

    def call_json(self, *args, **kwargs):
        from pipeline.llm import LLMError
        raise LLMError("offline mode (no Gemini call)")


def main() -> None:
    import config
    from pipeline.rank import rank_themes
    from pipeline.themes import build_themes

    parser = argparse.ArgumentParser(description="Themes + ranking from an exported CSV")
    parser.add_argument("csv", type=Path)
    parser.add_argument("--live", action="store_true", help="use Gemini for theme names (1 call)")
    parser.add_argument("--app", default="this app", help="app name for the prompt")
    args = parser.parse_args()

    records = load_tagged_csv(args.csv)
    if args.live:
        from pipeline.llm import GeminiClient
        client = GeminiClient(config.GEMINI_API_KEY)
    else:
        client = _NoLLM()
    themes, tagged, stats = build_themes(client, args.app, records)
    ranked = rank_themes(themes, tagged)

    print(f"{len(records)} reviews, {sum(r['is_actionable'] for r in records)} actionable, "
          f"{stats['labels']} distinct labels -> {len(ranked)} themes"
          + (f"  [fallback: {stats['fallback']}]" if stats["fallback"] else ""))
    for t in ranked:
        print(f"{t['rank']:>2}. {t['theme_name'][:40]:40} {t['fix_layer']:14} n={t['count']:<3} "
              f"share={t['share']:.0%} severity={t['avg_severity']:.1f} priority={t['priority']:.1f}")


if __name__ == "__main__":
    sys.exit(main())

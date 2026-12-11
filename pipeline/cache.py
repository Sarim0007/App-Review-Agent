"""On-disk cache of tagged reviews (PRD v1.1, 17.5): a re-run never pays twice.

One file per prompt version + model, on purpose: a new prompt or model must
re-tag everything, otherwise the eval before/after comparison would be fake.
The key is review id + a hash of the text, so an edited review is re-tagged.
Failed reviews are never cached, so clicking "Tag" again retries only them.
"""
import hashlib
import json
import re
from pathlib import Path
from typing import Optional

import config
from pipeline.guards import normalise

# Only the model's judgement is cached; review facts (stars, date...) come fresh from the fetch.
TAG_FIELDS = ("is_actionable", "sentiment", "journey_stage", "issue_type", "issue_label",
              "severity", "churn_signal", "evidence_quote", "quote_fallback")


class TagCache:
    def __init__(self, path: Path):
        self.path = path
        self._data: dict[str, dict] = {}
        if path.exists():
            try:
                self._data = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError) as exc:
                # A broken cache only costs a re-tag; never block a run over it.
                print(f"[cache] could not read {path.name}, starting empty: {exc!r}")

    @classmethod
    def for_current_settings(cls, model: str) -> "TagCache":
        version = config.PROMPT_VERSIONS["tag"]
        safe_model = re.sub(r"[^A-Za-z0-9._-]", "_", model)
        return cls(config.CACHE_DIR / f"tags_{version}_{safe_model}.json")

    @staticmethod
    def key(review: dict) -> str:
        text_hash = hashlib.sha1(normalise(review["content"]).encode("utf-8")).hexdigest()[:12]
        return f"{review['reviewId']}:{text_hash}"

    def get(self, review: dict) -> Optional[dict]:
        return self._data.get(self.key(review))

    def put(self, review: dict, record: dict) -> None:
        self._data[self.key(review)] = {f: record[f] for f in TAG_FIELDS}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)  # write-then-rename so a crash can't leave half a file

    def __len__(self) -> int:
        return len(self._data)

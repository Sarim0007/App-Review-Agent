"""Runs tagging end to end with a fake LLM: no API key, no internet (PRD 9.5)."""
import json
import re
import threading
from datetime import datetime
from pathlib import Path

import pytest

import config
from pipeline.cache import TagCache
from pipeline.guards import quote_is_real
from pipeline.llm import LLMError
from pipeline.schemas import ReviewTag, TagBatch
from pipeline.tag import tag_reviews

FIXTURE = Path(__file__).parent / "fixtures" / "sample_reviews.json"


def load_reviews() -> list[dict]:
    rows = json.loads(FIXTURE.read_text(encoding="utf-8"))
    for r in rows:
        r["at"] = datetime.fromisoformat(r["at"])
    return rows


class FakeLLM:
    """Behaves like GeminiClient.call_json, but answers by simple rules.

    Knobs let each test make it misbehave in one specific way.
    """

    def __init__(self, drop_id_first_call=False, always_fail_text=None, bad_quote_for=None,
                 retry_fixes_quote=True, error_from_call=None, error_fatal=True, near_miss_for=None):
        self.drop_id_first_call = drop_id_first_call
        self.always_fail_text = always_fail_text  # any batch containing this text returns broken JSON
        self.bad_quote_for = bad_quote_for or set()  # texts that get an invented quote
        self.retry_fixes_quote = retry_fixes_quote
        self.error_from_call = error_from_call  # raise LLMError on this call number and after
        self.error_fatal = error_fatal
        self.near_miss_for = near_miss_for or set()  # texts whose quote comes back in CAPITALS (close but not exact)
        self.calls = []
        self.model = "fake-model"
        self.last_rate_limit_wait = 0.0
        self._lock = threading.Lock()

    def call_json(self, step, batch, prompt, schema):
        block = re.search(r"<reviews>\n(.*)\n</reviews>", prompt, re.S).group(1)
        reviews = json.loads(block)
        with self._lock:
            self.calls.append([r["id"] for r in reviews])
            call_no = len(self.calls)
        if self.error_from_call and call_no >= self.error_from_call:
            raise LLMError("Today's free Gemini limit for this model is used up.", fatal=self.error_fatal)
        if self.always_fail_text and any(self.always_fail_text in r["text"] for r in reviews):
            return TagBatch.model_validate_json("{not json")  # raises ValidationError, like real bad output
        tags = []
        for r in reviews:
            if r["stars"] > 3:
                # Slim output for non-actionable reviews (PRD v1.1, 17.2)
                tags.append(ReviewTag(id=r["id"], is_actionable=False, sentiment="positive"))
                continue
            quote = " ".join(r["text"].split()[:6])
            if r["text"] in self.near_miss_for:
                quote = quote.upper()
            if r["text"] in self.bad_quote_for and not (self.retry_fixes_quote and call_no > 1 and len(reviews) == 1):
                quote = "this sentence is invented by the model"
            tags.append(ReviewTag(
                id=r["id"], is_actionable=True, sentiment="negative", journey_stage="other",
                issue_type="operational", issue_label="refund delay issue", severity=2,
                churn="none", evidence_quote=quote))
        if self.drop_id_first_call and call_no == 1:
            tags = tags[:-1]
        return TagBatch(tags=tags)

    def totals(self):
        return {"calls": len(self.calls)}


def test_all_reviews_tagged_and_quotes_real():
    reviews = load_reviews()
    records, stats = tag_reviews(FakeLLM(), "TestApp", reviews, batch_size=10, concurrency=2)
    assert len(records) == 30 and stats["tag_failed"] == 0 and stats["api_failed"] == 0
    assert [r["review_id"] for r in records] == [r["reviewId"] for r in reviews]  # order kept
    for rec in records:
        if rec["is_actionable"]:
            assert quote_is_real(rec["evidence_quote"], rec["text"])
            assert rec["issue_type"] == "operational"


def test_slim_non_actionable_gets_defaults():
    records, _ = tag_reviews(FakeLLM(), "TestApp", load_reviews(), batch_size=10)
    praise = [r for r in records if r["stars"] > 3]
    assert praise
    for rec in praise:
        assert rec["is_actionable"] is False and rec["sentiment"] == "positive"
        assert rec["journey_stage"] == "other" and rec["issue_type"] == "" and rec["issue_label"] == ""
        assert rec["severity"] == 1 and rec["churn_signal"] is False and rec["evidence_quote"] == ""


def test_missing_id_triggers_retry_not_failure():
    fake = FakeLLM(drop_id_first_call=True)
    records, stats = tag_reviews(fake, "TestApp", load_reviews()[:10], batch_size=10)
    assert stats["batch_retries"] == 1 and stats["tag_failed"] == 0
    assert len(fake.calls) == 2


def test_one_poison_review_only_fails_itself():
    reviews = load_reviews()
    poison = reviews[15]["content"]  # the prompt-injection review
    records, stats = tag_reviews(FakeLLM(always_fail_text=poison), "TestApp", reviews, batch_size=10)
    failed = [r for r in records if r["failure"]]
    assert [r["text"] for r in failed] == [poison]
    assert failed[0]["failure"] == "bad_output"
    assert stats["splits"] >= 1 and stats["tag_failed"] == 1
    assert len(records) == 30  # the other 29 were still tagged


def test_near_miss_quote_repaired_in_code_without_extra_call():
    reviews = load_reviews()
    target = reviews[0]["content"]
    fake = FakeLLM(near_miss_for={target})
    records, stats = tag_reviews(fake, "TestApp", reviews[:5], batch_size=5)
    rec = records[0]
    assert rec["evidence_quote"] == " ".join(target.split()[:6])  # the review's own words, not the capitals
    assert not rec["quote_fallback"] and stats["quote_snapped"] == 1
    assert len(fake.calls) == 1  # repaired for free


def test_invented_quote_falls_back_without_extra_call_by_default():
    reviews = load_reviews()
    target = reviews[0]["content"]
    fake = FakeLLM(bad_quote_for={target})
    records, stats = tag_reviews(fake, "TestApp", reviews[:5], batch_size=5)
    rec = records[0]
    assert rec["quote_fallback"] is True
    assert rec["evidence_quote"] == "" or quote_is_real(rec["evidence_quote"], target)
    assert stats["quote_fallbacks"] == 1 and stats["quote_retries"] == 0
    assert len(fake.calls) == 1  # QUOTE_RETRY_WITH_LLM is off: no second call


def test_llm_quote_retry_when_switched_on(monkeypatch):
    monkeypatch.setattr(config, "QUOTE_RETRY_WITH_LLM", True)
    reviews = load_reviews()
    target = reviews[0]["content"]
    fake = FakeLLM(bad_quote_for={target})
    records, stats = tag_reviews(fake, "TestApp", reviews[:5], batch_size=5)
    assert quote_is_real(records[0]["evidence_quote"], target) and not records[0]["quote_fallback"]
    assert stats["quote_retries"] == 1 and len(fake.calls) == 2


def test_default_batch_size_sends_30_reviews_in_one_call():
    fake = FakeLLM()
    tag_reviews(fake, "TestApp", load_reviews())
    assert len(fake.calls) == 1


def test_fatal_error_on_first_call_raises_clean_message():
    with pytest.raises(LLMError):
        tag_reviews(FakeLLM(error_from_call=1), "TestApp", load_reviews()[:5], batch_size=5)


def test_daily_quota_midway_keeps_earlier_results_and_stops():
    """17.6: quota runs out on call 2 -> batch 1 kept, the rest skipped, no more calls sent."""
    fake = FakeLLM(error_from_call=2)
    records, stats = tag_reviews(fake, "TestApp", load_reviews(), batch_size=10, concurrency=1)
    assert sum(r["failure"] == "" for r in records) == 10      # batch 1 survived
    assert stats["api_failed"] == 20 and stats["tag_failed"] == 0
    assert stats["stopped_early"] and "used up" in stats["failure_reason"]
    assert len(fake.calls) == 2  # batch 3 was never sent


def test_non_fatal_api_error_fails_group_but_run_continues():
    fake = FakeLLM(error_from_call=2, error_fatal=False)
    records, stats = tag_reviews(fake, "TestApp", load_reviews(), batch_size=10, concurrency=1)
    assert not stats["stopped_early"]
    assert len(fake.calls) == 3  # every batch was still attempted
    assert stats["api_failed"] == 20


def test_cache_makes_second_run_free(tmp_path):
    reviews = load_reviews()
    cache_file = tmp_path / "tags.json"
    first = FakeLLM()
    records1, stats1 = tag_reviews(first, "TestApp", reviews, batch_size=10, cache=TagCache(cache_file))
    assert stats1["from_cache"] == 0 and len(first.calls) == 3

    second = FakeLLM()
    records2, stats2 = tag_reviews(second, "TestApp", reviews, batch_size=10, cache=TagCache(cache_file))
    assert len(second.calls) == 0 and stats2["from_cache"] == 30
    strip = lambda rs: [{k: v for k, v in r.items()} for r in rs]  # noqa: E731
    assert strip(records1) == strip(records2)


def test_failed_reviews_not_cached_so_retry_sends_only_them(tmp_path):
    reviews = load_reviews()
    cache_file = tmp_path / "tags.json"
    tag_reviews(FakeLLM(error_from_call=2), "TestApp", reviews, batch_size=10, concurrency=1,
                cache=TagCache(cache_file))
    retry = FakeLLM()
    _, stats = tag_reviews(retry, "TestApp", reviews, batch_size=10, cache=TagCache(cache_file))
    assert stats["from_cache"] == 10 and stats["sent_to_ai"] == 20
    assert sum(len(ids) for ids in retry.calls) == 20


def test_edited_review_text_is_retagged(tmp_path):
    reviews = load_reviews()[:3]
    cache_file = tmp_path / "tags.json"
    tag_reviews(FakeLLM(), "TestApp", reviews, cache=TagCache(cache_file))
    reviews[0] = {**reviews[0], "content": reviews[0]["content"] + " UPDATE: still not fixed"}
    again = FakeLLM()
    _, stats = tag_reviews(again, "TestApp", reviews, cache=TagCache(cache_file))
    assert stats["from_cache"] == 2 and stats["sent_to_ai"] == 1


def test_progress_callback_reports_batches():
    seen = []
    tag_reviews(FakeLLM(), "TestApp", load_reviews(), batch_size=10,
                on_progress=lambda done, total, msg: seen.append((done, total)))
    assert seen[0] == (0, 3) and seen[-1] == (3, 3)


# ---- Step 2 + 3: themes and ranking with a fake LLM ----
from pipeline.rank import rank_themes  # noqa: E402
from pipeline.themes import build_themes, label_table  # noqa: E402


class FakeThemesLLM:
    """Groups labels by their first word; can drop a label or return broken JSON."""

    def __init__(self, broken=False, forget_last=False):
        self.broken, self.forget_last, self.calls, self.model = broken, forget_last, 0, "fake"

    def call_json(self, step, batch, prompt, schema):
        self.calls += 1
        if self.broken:
            return schema.model_validate_json("{broken")
        rows = json.loads(re.search(r"<labels>\n(.*)\n</labels>", prompt, re.S).group(1))
        if self.forget_last:
            rows = rows[:-1]
        groups = {}
        for row in rows:
            groups.setdefault(row["label"].split()[0], []).append(row)
        return schema.model_validate({"themes": [
            {"theme_name": f"{word} problems", "description": "d", "primary_journey_stage": rs[0]["stage"],
             "labels": [r["label"] for r in rs]} for word, rs in groups.items()]})


def varied_records():
    """Tag the fixture, then give reviews different labels / issue types so grouping is visible."""
    records, _ = tag_reviews(FakeLLM(), "TestApp", load_reviews())
    labels = ["refund delay", "refund missing", "app crash", "app slow", "Refund Delay!"]
    types = ["pricing_policy", "pricing_policy", "product", "product", "operational"]
    out, k = [], 0
    for r in records:
        if r["is_actionable"]:
            r = {**r, "issue_label": labels[k % 5], "issue_type": types[k % 5]}
            k += 1
        out.append(r)
    return out


def test_label_table_pregroups_case_and_punctuation():
    rows, label_map = label_table(varied_records())
    assert label_map["Refund Delay!"] == "refund delay"
    assert {r["label"] for r in rows} == {"refund delay", "refund missing", "app crash", "app slow"}


def test_themes_and_ranking_end_to_end():
    records = varied_records()
    llm = FakeThemesLLM()
    themes, tagged, stats = build_themes(llm, "TestApp", records)
    assert llm.calls == 1 and stats["fallback"] == "" and stats["unmapped"] == 0
    assert {t["theme_name"] for t in themes} == {"refund problems", "app problems"}
    # every actionable review has a theme; non-actionable have none
    assert all(r["theme_id"] for r in tagged if r["is_actionable"])
    assert not any(r["theme_id"] for r in tagged if not r["is_actionable"])
    # fix layer = majority issue type of the theme's reviews, owner from config
    refund = next(t for t in themes if t["theme_name"] == "refund problems")
    assert refund["fix_layer"] == "pricing_policy" and refund["owner"] == config.FIX_OWNERS["pricing_policy"]
    assert sum(refund["fix_split"].values()) == pytest.approx(1, abs=0.01)
    ranked = rank_themes(themes, tagged)
    assert [t["rank"] for t in ranked] == [1, 2]
    assert sum(t["count"] for t in ranked) == sum(r["is_actionable"] for r in tagged)


def test_forgotten_label_goes_to_other_issues():
    themes, tagged, stats = build_themes(FakeThemesLLM(forget_last=True), "TestApp", varied_records())
    assert stats["unmapped"] == 1 and themes[-1]["theme_name"] == config.OTHER_THEME_NAME
    assert all(r["theme_id"] for r in tagged if r["is_actionable"])


def test_broken_theme_answer_falls_back_to_journey_stages():
    llm = FakeThemesLLM(broken=True)
    themes, tagged, stats = build_themes(llm, "TestApp", varied_records())
    assert llm.calls == 2 and "broken" in stats["fallback"]
    assert themes and all(r["theme_id"] for r in tagged if r["is_actionable"])

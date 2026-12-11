"""Step 1: tag every review with the LLM, in batches (PRD 6.4, guard 8.1, v1.1 17.2/17.5/17.6).

Two kinds of failure, handled differently on purpose:
  * BAD OUTPUT (broken JSON, missing ids, wrong enum): retry once -> split the batch
    in half -> a single review that still fails is marked failure="bad_output".
  * API ERROR (rate limit, quota, bad key): the Gemini client already waited and
    retried. Splitting can't fix a quota, so the group is marked failure="api"
    with the reason. A FATAL error (daily quota, bad key) stops the whole run:
    no new batches are sent, everything already tagged is kept and cached.
Reviews already in the cache are never sent again; failed ones are never cached,
so pressing "Tag" again retries only what failed.
"""
import json
import threading
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from typing import Callable, Optional

from pydantic import ValidationError

import config
from pipeline.cache import TagCache
from pipeline.guards import check_batch, fallback_quote, normalise, quote_is_real, snap_quote
from pipeline.llm import LLMError
from pipeline.schemas import ReviewTag, TagBatch


def load_prompt(step: str = "tag") -> str:
    version = config.PROMPT_VERSIONS[step]
    return (config.PROMPTS_DIR / f"{step}_{version}.md").read_text(encoding="utf-8")


def build_prompt(app_name: str, group: list[dict]) -> str:
    # Reviews go inside a marked data block (guard 6: prompt-injection safety).
    payload = [{"id": g["id"], "stars": g["stars"], "text": g["text"]} for g in group]
    return (
        load_prompt("tag")
        .replace("{app_name}", app_name)
        .replace("{journey_stages}", ", ".join(config.JOURNEY_STAGES))
        .replace("{reviews_json}", json.dumps(payload, ensure_ascii=False))
    )


class _Stopped(Exception):
    """Raised inside a worker when the run was halted by a fatal API error."""


class _Run:
    """State shared by all batches of one tagging run."""

    def __init__(self, client, app_name: str):
        self.client, self.app_name = client, app_name
        self.stop = threading.Event()
        self.stop_reason = ""
        self.one_at_a_time = threading.Lock()

    def halt(self, reason: str) -> None:
        if not self.stop.is_set():
            self.stop_reason = reason
            self.stop.set()


class _Batch:
    """One top-level batch, run inside a worker thread."""

    def __init__(self, run: _Run, number: int):
        self.run, self.number = run, number
        self.stats: Counter = Counter()
        self.errors: list[str] = []

    def call(self, group: list[dict]) -> list[ReviewTag]:
        if self.run.stop.is_set():
            raise _Stopped()
        prompt = build_prompt(self.run.app_name, group)
        client = self.run.client
        if getattr(client, "last_rate_limit_wait", 0):
            # We've been rate limited once this session: go one call at a time (17.6).
            with self.run.one_at_a_time:
                return client.call_json("tag", self.number, prompt, TagBatch).tags
        return client.call_json("tag", self.number, prompt, TagBatch).tags

    def tag_group(self, group: list[dict]) -> dict[str, dict]:
        """Tag a group; returns {local_id: record}. Never raises for model or API problems."""
        ids = [g["id"] for g in group]
        for attempt in (1, 2):
            try:
                tags = self.call(group)
                problem = check_batch(ids, tags)
                if problem is None:
                    return self.apply_quote_guard(group, tags)
                print(f"[tag batch {self.number}] attempt {attempt}: {problem}")
            except ValidationError as exc:
                print(f"[tag batch {self.number}] attempt {attempt}: bad JSON/schema ({exc.error_count()} errors)")
            except LLMError as exc:
                self.errors.append(str(exc))
                if exc.fatal:
                    self.run.halt(str(exc))
                return {g["id"]: _failed_record(g, "api") for g in group}
            except _Stopped:
                return {g["id"]: _failed_record(g, "api") for g in group}
            if attempt == 1:
                self.stats["batch_retries"] += 1

        if len(group) == 1:
            return {group[0]["id"]: _failed_record(group[0], "bad_output")}

        self.stats["splits"] += 1
        middle = len(group) // 2
        return {**self.tag_group(group[:middle]), **self.tag_group(group[middle:])}

    def apply_quote_guard(self, group: list[dict], tags: list[ReviewTag]) -> dict[str, dict]:
        by_id = {t.id: t for t in tags}
        records: dict[str, dict] = {}
        needs_quote: list[dict] = []
        for g in group:
            record = _record(g, by_id[g["id"]])
            records[g["id"]] = record
            if record["is_actionable"] and not quote_is_real(record["evidence_quote"], g["text"]):
                needs_quote.append(g)
        if needs_quote:
            self.fix_quotes(needs_quote, records)
        return records

    def fix_quotes(self, bad: list[dict], records: dict[str, dict]) -> None:
        """Guard 1, cheapest first: (1) repair a near-miss quote in code, free;
        (2) optionally ask Gemini again (costs a call, off by default);
        (3) fall back to a real sentence from the review that matches the label."""
        still_bad = []
        for g in bad:
            snapped = snap_quote(records[g["id"]]["evidence_quote"], g["text"])
            if snapped:
                records[g["id"]]["evidence_quote"] = snapped
                self.stats["quote_snapped"] += 1
            else:
                still_bad.append(g)

        retry_quotes: dict[str, str] = {}
        if still_bad and config.QUOTE_RETRY_WITH_LLM:
            self.stats["quote_retries"] += len(still_bad)
            try:
                retry_tags = self.call(still_bad)
                if check_batch([g["id"] for g in still_bad], retry_tags) is None:
                    retry_quotes = {t.id: t.evidence_quote or "" for t in retry_tags}
            except (ValidationError, LLMError, _Stopped) as exc:
                print(f"[tag batch {self.number}] quote retry skipped: {exc.__class__.__name__}")

        for g in still_bad:
            record = records[g["id"]]
            quote = retry_quotes.get(g["id"], "")
            if quote_is_real(quote, g["text"]):
                record["evidence_quote"] = normalise(quote)
                continue
            record["evidence_quote"] = fallback_quote(g["text"], record["issue_label"])
            record["quote_fallback"] = True
            self.stats["quote_fallbacks"] += 1
            if not record["evidence_quote"]:
                self.stats["quote_empty"] += 1


def _base(item: dict) -> dict:
    r = item["review"]
    return {
        "review_id": r["reviewId"],
        "date": r["at"],
        "stars": r["score"],
        "text": r["content"],
        "thumbs_up": r.get("thumbsUpCount") or 0,
    }


def _record(item: dict, tag: ReviewTag) -> dict:
    """Turn a model tag into a full record. Non-actionable reviews get fixed defaults (17.2)."""
    if not tag.is_actionable:
        return {
            **_base(item), "is_actionable": False, "sentiment": tag.sentiment,
            "journey_stage": "other", "issue_type": "", "issue_label": "", "severity": 1,
            "churn_signal": False, "evidence_quote": "", "quote_fallback": False, "failure": "",
        }
    return {
        **_base(item),
        "is_actionable": True,
        "sentiment": tag.sentiment,
        "journey_stage": tag.journey_stage.value,
        "issue_type": tag.issue_type.value,
        "issue_label": normalise(tag.issue_label).lower(),
        "severity": tag.severity,
        "churn_signal": tag.churn == "leaving",
        "evidence_quote": normalise(tag.evidence_quote or ""),
        "quote_fallback": False,
        "failure": "",
    }


def _failed_record(item: dict, failure: str) -> dict:
    return {
        **_base(item),
        "is_actionable": False, "sentiment": "", "journey_stage": "", "issue_type": "",
        "issue_label": "", "severity": 1, "churn_signal": False, "evidence_quote": "",
        "quote_fallback": False, "failure": failure,
    }


def tag_reviews(
    client,
    app_name: str,
    reviews: list[dict],
    batch_size: int = config.TAG_BATCH_SIZE,
    concurrency: int = config.LLM_CONCURRENCY,
    on_progress: Optional[Callable[[int, int, str], None]] = None,
    cache: Optional[TagCache] = None,
) -> tuple[list[dict], dict]:
    """Tag all reviews. Returns (records in the original order, run stats).

    We send short local ids (r0, r1, ...) instead of Play Store UUIDs: shorter
    prompts and the model can't mangle them. They are mapped back afterwards.
    """
    started = time.time()
    items = [
        {"id": f"r{i}", "stars": r["score"], "text": r["content"], "review": r}
        for i, r in enumerate(reviews)
    ]

    results: dict[str, dict] = {}
    to_tag: list[dict] = []
    for item in items:
        cached = cache.get(item["review"]) if cache else None
        if cached:
            results[item["id"]] = {**_base(item), **cached, "failure": ""}
        else:
            to_tag.append(item)
    from_cache = len(items) - len(to_tag)

    batches = [to_tag[i:i + batch_size] for i in range(0, len(to_tag), batch_size)]
    total = len(batches)
    run = _Run(client, app_name)
    stats: Counter = Counter()
    errors: list[str] = []

    def progress(done: int) -> None:
        if not on_progress:
            return
        if total == 0:
            on_progress(1, 1, "All reviews loaded from cache — no Gemini calls needed.")
            return
        waiting = time.time() - getattr(client, "last_rate_limit_wait", 0) < 15
        suffix = " — waiting for rate limit…" if waiting else ""
        on_progress(done, total, f"Tagging batch {min(done + 1, total)}/{total}…{suffix}")

    progress(0)
    # Threads do the slow network waiting; all UI progress is reported from this
    # (main) thread because Streamlit widgets can't be updated from workers.
    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        pending = {}
        for number, group in enumerate(batches, start=1):
            batch = _Batch(run, number)
            pending[pool.submit(batch.tag_group, group)] = batch
        done_count = 0
        while pending:
            finished, _ = wait(pending, timeout=1, return_when=FIRST_COMPLETED)
            for future in finished:
                batch = pending.pop(future)
                results.update(future.result())
                stats.update(batch.stats)
                errors.extend(batch.errors)
                done_count += 1
            if pending or done_count:
                progress(done_count)

    records = [results[item["id"]] for item in items]

    if cache is not None:
        sent_ids = {item["id"] for item in to_tag}
        for item, record in zip(items, records):
            if record["failure"] == "" and item["id"] in sent_ids:
                cache.put(item["review"], record)
        cache.save()

    api_failed = sum(r["failure"] == "api" for r in records)
    bad_output = sum(r["failure"] == "bad_output" for r in records)
    if records and api_failed + bad_output == len(records) and errors:
        raise LLMError(errors[0], fatal=True)

    totals = client.totals() if hasattr(client, "totals") else {}
    run_stats = {
        "reviews": len(records),
        "from_cache": from_cache,
        "sent_to_ai": len(to_tag),
        "batches": total,
        "api_failed": api_failed,
        "tag_failed": bad_output,
        "failure_reason": run.stop_reason or (errors[0] if errors else ""),
        "stopped_early": run.stop.is_set(),
        "actionable": sum(r["is_actionable"] for r in records),
        "batch_retries": stats["batch_retries"],
        "splits": stats["splits"],
        "quote_snapped": stats["quote_snapped"],
        "quote_retries": stats["quote_retries"],
        "quote_fallbacks": stats["quote_fallbacks"],
        "quote_empty": stats["quote_empty"],
        "errors": sorted(set(errors)),
        "prompt_version": config.PROMPT_VERSIONS["tag"],
        "model": getattr(client, "model", ""),
        "seconds": round(time.time() - started, 1),
        **totals,
    }
    return records, run_stats

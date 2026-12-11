"""Thin wrapper around the Gemini SDK: JSON output, retries, timing, token logging (PRD 9.2).

Everything else in the project talks to `call_json`, so tests can swap in a fake client.
"""
import threading
import time
from typing import Optional, Type

from google import genai
from google.genai import errors, types
from pydantic import BaseModel
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

import config


class LLMError(Exception):
    """An error whose message is safe to show to the user.

    fatal=True means retrying later in the same run can't help (daily quota used
    up, bad key or model name), so the tagger stops sending new batches.
    """

    def __init__(self, message: str, fatal: bool = False):
        super().__init__(message)
        self.fatal = fatal


def _is_daily_quota(exc: BaseException) -> bool:
    """True when the 429 is the per-day cap, which waiting a few seconds can't fix."""
    text = str(exc).lower()
    return "perday" in text or "per day" in text or "daily" in text


def _is_retryable(exc: BaseException) -> bool:
    # 429 = per-minute rate limit (worth waiting out), 5xx = Google-side hiccup.
    # A daily-quota 429, a bad key or a bad request won't fix itself, so don't retry those.
    if not isinstance(exc, errors.APIError) or _is_daily_quota(exc):
        return False
    return exc.code == 429 or (exc.code or 0) >= 500


class GeminiClient:
    def __init__(self, api_key: str, model: str = config.GEMINI_MODEL):
        if not api_key:
            raise LLMError("No Gemini API key found. Add GEMINI_API_KEY to your .env file.", fatal=True)
        self.model = model
        self._client = genai.Client(api_key=api_key)
        self._lock = threading.Lock()  # batches run in threads; protect the shared log
        self.calls: list[dict] = []
        self.last_rate_limit_wait = 0.0  # time.time() of the latest backoff, for the progress text

    def call_json(self, step: str, batch: int, prompt: str, schema: Type[BaseModel]) -> BaseModel:
        """Send a prompt, return the answer parsed into `schema`.

        Raises pydantic.ValidationError if the model's JSON is broken or off-schema,
        so the caller can retry or split the batch.
        """
        started = time.time()
        response = self._generate(prompt, schema)
        seconds = time.time() - started
        usage = response.usage_metadata
        prompt_tokens = getattr(usage, "prompt_token_count", None) or 0
        thinking_tokens = getattr(usage, "thoughts_token_count", None) or 0
        total_tokens = getattr(usage, "total_token_count", None) or 0
        # The SDK often leaves the answer-token field empty, so fall back to
        # total minus prompt minus thinking.
        output_tokens = getattr(usage, "response_token_count", None) or max(total_tokens - prompt_tokens - thinking_tokens, 0)
        with self._lock:
            self.calls.append({
                "step": step,
                "batch": batch,
                "seconds": round(seconds, 2),
                "input_tokens": prompt_tokens,
                "output_tokens": output_tokens,
                "thinking_tokens": thinking_tokens,
            })
        return schema.model_validate_json(response.text or "")

    def _note_wait(self, _retry_state) -> None:
        self.last_rate_limit_wait = time.time()

    def _generate(self, prompt: str, schema: Type[BaseModel]):
        @retry(
            retry=retry_if_exception(_is_retryable),
            wait=wait_exponential(multiplier=2, min=2, max=30),
            stop=stop_after_attempt(6),
            before_sleep=self._note_wait,
            reraise=True,
        )
        def attempt():
            return self._client.models.generate_content(
                model=self.model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=schema,
                    temperature=config.LLM_TEMPERATURE,
                    thinking_config=_thinking_config(),
                ),
            )

        try:
            return attempt()
        except errors.APIError as exc:
            print(f"[gemini error] {exc.code}: {exc}")
            if exc.code in (400, 401, 403):
                raise LLMError("Gemini rejected the request. Check that GEMINI_API_KEY and GEMINI_MODEL in .env are correct.", fatal=True)
            if exc.code == 429 and _is_daily_quota(exc):
                raise LLMError("Today's free Gemini limit for this model is used up. It resets daily (check AI Studio → Rate Limit), "
                               "or switch GEMINI_MODEL in .env to a model with spare quota.", fatal=True)
            if exc.code == 429:
                raise LLMError("Gemini is rate limiting us (free-tier per-minute limit). Wait a minute and try again.")
            # 5xx after all retries: Google's servers are overloaded. Not the user's quota or key.
            raise LLMError("Google's Gemini servers are busy right now (this is not your quota or key). "
                           "Wait a minute and click the button again.")

    def totals(self) -> dict:
        with self._lock:
            calls = list(self.calls)
        return {
            "calls": len(calls),
            "input_tokens": sum(c["input_tokens"] or 0 for c in calls),
            "output_tokens": sum(c["output_tokens"] or 0 for c in calls),
            "thinking_tokens": sum(c["thinking_tokens"] or 0 for c in calls),
            "llm_seconds": round(sum(c["seconds"] for c in calls), 1),
        }


def _thinking_config() -> Optional[types.ThinkingConfig]:
    """Tagging is simple classification, so low 'thinking' keeps it fast."""
    level = config.LLM_THINKING_LEVEL
    return types.ThinkingConfig(thinking_level=level) if level else None

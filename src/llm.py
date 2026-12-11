"""LLM provider abstraction.

`LLMProvider` is the only interface the rest of the app talks to. Two
implementations exist:

- GeminiProvider: Google Gemini REST API (generateContent /
  streamGenerateContent), with timeouts, exponential-backoff retries on
  429/5xx/network errors, and fallback to a second model on quota errors.
- MockProvider: deterministic, offline provider for tests and local dev.

The active provider is chosen by the LLM_PROVIDER env var (see get_provider).

Security: the Gemini API key is only ever sent in the x-goog-api-key header.
It never appears in URLs, exception messages, or log lines.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
import json
import logging
import random
import time

import requests

import config
import observability

logger = logging.getLogger("rag.llm")

RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


class LLMError(RuntimeError):
    """Base class for provider errors. Messages must never contain secrets."""


class LLMUnavailableError(LLMError):
    """The provider could not produce an answer (outage, quota, misconfig, timeout)."""


class LLMRateLimitedError(LLMError):
    """Our own LLM call budget (per-key or global) is exhausted; no request was sent."""

    def __init__(self, message: str, retry_after: int, scope: str) -> None:
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))
        self.scope = scope  # "key" or "global"


# Called before every outbound LLM request; raises LLMRateLimitedError to refuse it.
RequestHook = Callable[[], None]


class LLMProvider(ABC):
    """Text-generation backend used by generation.py."""

    name: str = "base"

    @abstractmethod
    def generate(self, prompt: str, on_request: RequestHook | None = None) -> str:
        """Return the full answer text.

        `on_request` is invoked before every outbound request (including
        retries); it may raise LLMRateLimitedError. Raises
        LLMUnavailableError if no answer can be produced.
        """

    @abstractmethod
    def stream(self, prompt: str, on_request: RequestHook | None = None) -> Iterator[str]:
        """Yield answer text fragments. Same `on_request` / error contract as generate()."""


class MockProvider(LLMProvider):
    """Offline provider: returns a canned answer, optionally failing on demand."""

    name = "mock"

    def __init__(
        self,
        answer: str | None = None,
        chunks: list[str] | None = None,
        fail: bool = False,
        fail_after: int | None = None,
    ) -> None:
        self.answer = answer if answer is not None else "Mock answer."
        self.chunks = chunks
        self.fail = fail
        self.fail_after = fail_after  # stream: raise after this many fragments
        self.prompts: list[str] = []

    def generate(self, prompt: str, on_request: RequestHook | None = None) -> str:
        self.prompts.append(prompt)
        if on_request is not None:
            on_request()
        if self.fail:
            raise LLMUnavailableError("mock provider configured to fail")
        return self.answer

    def stream(self, prompt: str, on_request: RequestHook | None = None) -> Iterator[str]:
        self.prompts.append(prompt)
        if on_request is not None:
            on_request()
        if self.fail:
            raise LLMUnavailableError("mock provider configured to fail")
        fragments = self.chunks if self.chunks is not None else self.answer.split(" ")
        return self._iter(fragments)

    def _iter(self, fragments: list[str]) -> Iterator[str]:
        for i, fragment in enumerate(fragments):
            if self.fail_after is not None and i >= self.fail_after:
                raise LLMUnavailableError("mock provider failed mid-stream")
            yield fragment if self.chunks is not None or i == 0 else f" {fragment}"


class _HttpFailure(Exception):
    """Internal: one failed HTTP attempt, carrying only non-secret details."""

    def __init__(self, status: int | None, quota: bool = False) -> None:
        super().__init__(f"status={status}")
        self.status = status
        self.quota = quota


class GeminiProvider(LLMProvider):
    """Google Gemini via the Generative Language REST API."""

    name = "gemini"

    def __init__(
        self,
        api_key: str,
        model: str,
        fallback_model: str | None = None,
        base_url: str | None = None,
        timeout: tuple[float, float] | None = None,
        max_retries: int | None = None,
        backoff_base: float | None = None,
        backoff_max: float | None = None,
        http: object = requests,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not api_key:
            raise LLMUnavailableError("GEMINI_API_KEY is not configured")
        if not model:
            raise LLMUnavailableError("GEMINI_MODEL is not configured")
        self._api_key = api_key
        self.model = model
        self.fallback_model = fallback_model or None
        self.base_url = (base_url or config.GEMINI_BASE_URL).rstrip("/")
        self.timeout = timeout or (config.GEMINI_CONNECT_TIMEOUT_SECONDS, config.GEMINI_TIMEOUT_SECONDS)
        self.max_retries = config.GEMINI_MAX_RETRIES if max_retries is None else max_retries
        self.backoff_base = config.GEMINI_BACKOFF_BASE_SECONDS if backoff_base is None else backoff_base
        self.backoff_max = config.GEMINI_BACKOFF_MAX_SECONDS if backoff_max is None else backoff_max
        self._http = http
        self._sleep = sleep

    def __repr__(self) -> str:  # never include the key
        return f"GeminiProvider(model={self.model!r}, fallback_model={self.fallback_model!r})"

    # --- public API -------------------------------------------------------

    def generate(self, prompt: str, on_request: RequestHook | None = None) -> str:
        response, model = self._with_fallback(prompt, stream=False, on_request=on_request)
        try:
            data = response.json()
        except ValueError:
            raise LLMUnavailableError("Gemini returned a non-JSON response") from None
        self._record_usage(model, data)
        text = self._extract_text(data)
        if not text.strip():
            raise LLMUnavailableError(self._empty_reason(data))
        return text.strip()

    def stream(self, prompt: str, on_request: RequestHook | None = None) -> Iterator[str]:
        # Connect (with retries/fallback) eagerly so connection-time failures
        # raise here, before the caller has started an HTTP response.
        response, model = self._with_fallback(prompt, stream=True, on_request=on_request)
        return self._iter_sse(response, model)

    # --- internals ----------------------------------------------------------

    def _with_fallback(self, prompt: str, stream: bool, on_request: RequestHook | None = None):
        models = [self.model]
        if self.fallback_model and self.fallback_model != self.model:
            models.append(self.fallback_model)
        last: _HttpFailure | None = None
        for index, model in enumerate(models):
            try:
                return self._request_with_retries(model, prompt, stream, on_request), model
            except _HttpFailure as failure:
                last = failure
                has_next = index + 1 < len(models)
                if failure.status == 429 and has_next:
                    logger.warning("Gemini quota/rate limit on model %s; falling back to %s", model, models[index + 1])
                    continue
                break
        raise LLMUnavailableError(f"Gemini unavailable (status={last.status if last else None})")

    def _request_with_retries(self, model: str, prompt: str, stream: bool, on_request: RequestHook | None = None):
        action = "streamGenerateContent?alt=sse" if stream else "generateContent"
        url = f"{self.base_url}/models/{model}:{action}"
        body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
        headers = {"x-goog-api-key": self._api_key, "Content-Type": "application/json"}

        attempt = 0
        while True:
            if on_request is not None:
                on_request()  # may raise LLMRateLimitedError: nothing is sent
            try:
                response = self._http.post(url, headers=headers, json=body, timeout=self.timeout, stream=stream)
            except (requests.Timeout, requests.ConnectionError) as exc:
                failure = _HttpFailure(None)
                logger.warning(
                    "Gemini network error (%s) on model %s, attempt %d", type(exc).__name__, model, attempt + 1
                )
            except requests.RequestException as exc:
                logger.warning("Gemini request error (%s) on model %s", type(exc).__name__, model)
                raise _HttpFailure(None) from None
            else:
                if response.status_code < 400:
                    return response
                failure = _HttpFailure(response.status_code, quota=self._is_quota_error(response))
                if response.status_code == 429:
                    observability.GEMINI_429.labels(model=model).inc()
                _close(response)
                logger.warning("Gemini HTTP %d on model %s, attempt %d", response.status_code, model, attempt + 1)
                if response.status_code not in RETRYABLE_STATUS:
                    raise failure
                # Hard quota exhaustion won't clear with a short backoff; go
                # straight to the fallback model instead of burning retries.
                if failure.quota and self.fallback_model and model != self.fallback_model:
                    raise failure

            if attempt >= self.max_retries:
                raise failure
            delay = min(self.backoff_max, self.backoff_base * (2**attempt))
            self._sleep(delay + random.uniform(0, delay * 0.1))
            attempt += 1

    @staticmethod
    def _is_quota_error(response) -> bool:
        if response.status_code != 429:
            return False
        try:
            error = (response.json() or {}).get("error") or {}
        except ValueError:
            return False
        message = str(error.get("message", "")).lower()
        details = json.dumps(error.get("details", [])).lower()
        return "quota" in message or "quotafailure" in details

    @staticmethod
    def _record_usage(model: str, data) -> None:
        usage = data.get("usageMetadata") if isinstance(data, dict) else None
        if not isinstance(usage, dict):
            return
        observability.record_llm_usage(
            model,
            usage.get("promptTokenCount"),
            usage.get("candidatesTokenCount"),
            usage.get("totalTokenCount"),
        )

    @staticmethod
    def _extract_text(data) -> str:
        try:
            parts = data["candidates"][0]["content"]["parts"]
        except (KeyError, IndexError, TypeError):
            return ""
        return "".join(part.get("text", "") for part in parts if isinstance(part, dict))

    @staticmethod
    def _empty_reason(data) -> str:
        reason = None
        if isinstance(data, dict):
            reason = (data.get("promptFeedback") or {}).get("blockReason")
            if reason is None and data.get("candidates"):
                reason = (data["candidates"][0] or {}).get("finishReason")
        return f"Gemini returned no answer (reason={reason})"

    def _iter_sse(self, response, model: str) -> Iterator[str]:
        produced = False
        last_data = None
        try:
            for line in response.iter_lines(decode_unicode=True):
                if not line or not line.startswith("data:"):
                    continue
                payload = line[len("data:") :].strip()
                if not payload:
                    continue
                try:
                    data = json.loads(payload)
                except ValueError:
                    continue
                last_data = data  # the final SSE event carries cumulative usageMetadata
                text = self._extract_text(data)
                if text:
                    produced = True
                    yield text
        except requests.RequestException as exc:
            logger.warning("Gemini stream interrupted (%s)", type(exc).__name__)
            raise LLMUnavailableError("Gemini stream interrupted") from None
        finally:
            _close(response)
        if last_data is not None:
            self._record_usage(model, last_data)
        if not produced:
            raise LLMUnavailableError("Gemini returned no answer")


def _close(response) -> None:
    close = getattr(response, "close", None)
    if callable(close):
        close()


_override: LLMProvider | None = None


def set_provider(provider: LLMProvider | None) -> None:
    """Force a provider instance (tests). Pass None to go back to env-based selection."""
    global _override
    _override = provider


def get_provider() -> LLMProvider:
    """Return the provider selected by LLM_PROVIDER (gemini | mock)."""
    if _override is not None:
        return _override
    name = config.LLM_PROVIDER.strip().lower()
    if name == "gemini":
        return GeminiProvider(
            api_key=config.GEMINI_API_KEY,
            model=config.GEMINI_MODEL,
            fallback_model=config.GEMINI_FALLBACK_MODEL,
        )
    if name == "mock":
        return MockProvider()
    raise LLMUnavailableError(f"Unknown LLM_PROVIDER {name!r} (expected 'gemini' or 'mock')")

"""Structured JSON logging, request IDs, per-stage timing and Prometheus metrics.

Kept deliberately small:
- request_id_var: a contextvar set by the HTTP middleware (main.py), added to
  every log record by RequestIdFilter and echoed in the X-Request-ID header.
- JsonFormatter: one JSON object per log line (ts, level, logger, msg,
  request_id, plus any `extra={...}` fields).
- timed(stage): context manager that observes the stage latency histogram
  and records the duration (ms) into the current request's timings dict,
  which /ask returns as `timings_ms`.
- Metric objects used across the app; exposed at GET /metrics.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
import json
import logging
import sys
import time

from prometheus_client import Counter, Histogram

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")
_timings_var: ContextVar[dict[str, float] | None] = ContextVar("stage_timings", default=None)

# --- metrics -----------------------------------------------------------------

LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60)

HTTP_REQUESTS = Counter(
    "rag_http_requests_total", "HTTP requests handled", ["method", "route", "status"]
)
HTTP_LATENCY = Histogram(
    "rag_http_request_duration_seconds", "HTTP request latency", ["method", "route"], buckets=LATENCY_BUCKETS
)
STAGE_LATENCY = Histogram(
    "rag_stage_duration_seconds",
    "Latency of pipeline stages (dense, bm25, fusion, rerank, llm)",
    ["stage"],
    buckets=LATENCY_BUCKETS,
)
ERRORS = Counter("rag_errors_total", "Errors by type", ["type"])
GEMINI_429 = Counter("rag_gemini_429_total", "HTTP 429 responses received from Gemini", ["model"])
LLM_TOKENS = Counter("rag_llm_tokens_total", "LLM tokens used", ["model", "kind"])
LLM_TOKENS_PER_CALL = Histogram(
    "rag_llm_tokens_per_call",
    "LLM tokens used per call",
    ["kind"],
    buckets=(16, 64, 256, 512, 1024, 2048, 4096, 8192, 16384, 32768),
)

# --- stage timing ------------------------------------------------------------


def start_timings() -> dict[str, float]:
    """Begin collecting stage timings for the current request; returns the dict."""
    timings: dict[str, float] = {}
    _timings_var.set(timings)
    return timings


def observe_stage(stage: str, seconds: float, timings: dict[str, float] | None = None) -> None:
    """Record one stage duration in the histogram and in `timings` (default: current request's)."""
    STAGE_LATENCY.labels(stage=stage).observe(seconds)
    timings = timings if timings is not None else _timings_var.get()
    if timings is not None:
        timings[stage] = round(timings.get(stage, 0.0) + seconds * 1000, 2)


@contextmanager
def timed(stage: str):
    start = time.perf_counter()
    try:
        yield
    finally:
        observe_stage(stage, time.perf_counter() - start)


def record_llm_usage(model: str, prompt_tokens: int | None, completion_tokens: int | None,
                     total_tokens: int | None) -> None:
    usage = {"prompt": prompt_tokens, "completion": completion_tokens, "total": total_tokens}
    for kind, value in usage.items():
        if value is not None:
            LLM_TOKENS.labels(model=model, kind=kind).inc(value)
            LLM_TOKENS_PER_CALL.labels(kind=kind).observe(value)
    logging.getLogger("rag.llm").info(
        "llm usage", extra={"model": model, **{f"{k}_tokens": v for k, v in usage.items()}}
    )


# --- logging -----------------------------------------------------------------

_RESERVED = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "request_id"}


class RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "request_id": getattr(record, "request_id", request_id_var.get()),
        }
        payload.update({k: v for k, v in vars(record).items() if k not in _RESERVED and not k.startswith("_")})
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, ensure_ascii=False)


def setup_logging(level: str = "INFO") -> None:
    """Route app and uvicorn logs through one JSON handler on stdout."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(RequestIdFilter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level.upper())
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers = []
        logger.propagate = True
    # main.py emits its own structured access log line per request.
    logging.getLogger("uvicorn.access").disabled = True
    # qdrant-client logs every HTTP call through httpx at INFO; keep only problems.
    logging.getLogger("httpx").setLevel(logging.WARNING)

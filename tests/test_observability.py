"""Health checks, request IDs, JSON logs, Prometheus metrics and per-stage timings."""

import json
import logging

from prometheus_client import REGISTRY

import config
import db
import llm
import observability
from pdf_factory import make_pdf
from test_llm_provider import FakeHttp, FakeResponse
import vectorstore

SECRET_KEY = "AIza-health-key-MUST-NOT-LEAK"


def metric(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


def _ingest_and_key(client, make_key):
    key, _ = make_key(owner_id="alice")
    pdf = make_pdf(["Git stores snapshots of the project.", "A branch is a movable pointer to a commit."])
    assert client.post("/ingest", headers={"X-API-Key": key},
                       files={"file": ("g.pdf", pdf, "application/pdf")}).status_code == 200
    return key


# --- /health -------------------------------------------------------------------


def test_health_reports_gemini_key_presence_but_never_its_value(client, monkeypatch):
    monkeypatch.setattr(config, "LLM_PROVIDER", "gemini")
    monkeypatch.setattr(config, "GEMINI_API_KEY", SECRET_KEY)
    monkeypatch.setattr(config, "GEMINI_MODEL", "some-model")

    res = client.get("/health")

    assert res.status_code == 200
    assert res.json()["llm"] == {"provider": "gemini", "gemini_key_configured": True, "gemini_model_configured": True}
    assert SECRET_KEY not in res.text


def test_health_returns_503_when_qdrant_is_down(client, monkeypatch):
    class DownQdrant:
        def get_collections(self):
            raise ConnectionError("refused")

    monkeypatch.setattr(vectorstore, "get_client", lambda: DownQdrant())
    res = client.get("/health")
    assert res.status_code == 503
    assert res.json()["status"] == "degraded"
    assert res.json()["checks"] == {"database": "ok", "qdrant": "error"}


def test_health_returns_503_when_database_is_down(client, monkeypatch):
    class DownEngine:
        def connect(self):
            raise OSError("db unreachable")

    monkeypatch.setattr(db, "get_engine", lambda *a, **k: DownEngine())
    res = client.get("/health")
    assert res.status_code == 503
    assert res.json()["checks"]["database"] == "error"
    assert res.json()["llm"]["gemini_key_configured"] is False


# --- request IDs + JSON logs ------------------------------------------------------


def test_request_id_is_generated_or_propagated(client):
    generated = client.get("/health").headers["X-Request-ID"]
    assert len(generated) == 32

    assert client.get("/health", headers={"X-Request-ID": "trace-abc.123"}).headers["X-Request-ID"] == "trace-abc.123"
    # Unsafe values (log injection, oversize) are replaced, not echoed.
    replaced = client.get("/health", headers={"X-Request-ID": "bad id\nwith newline"}).headers["X-Request-ID"]
    assert replaced != "bad id\nwith newline" and len(replaced) == 32


def test_json_formatter_includes_request_id_and_extra_fields():
    record = logging.makeLogRecord({"name": "rag", "levelno": logging.INFO, "levelname": "INFO",
                                    "msg": "hello %s", "args": ("world",), "duration_ms": 1.5})
    token = observability.request_id_var.set("rid-1")
    try:
        observability.RequestIdFilter().filter(record)
        line = json.loads(observability.JsonFormatter().format(record))
    finally:
        observability.request_id_var.reset(token)
    assert line["msg"] == "hello world"
    assert line["request_id"] == "rid-1"
    assert line["duration_ms"] == 1.5
    assert line["level"] == "INFO" and "ts" in line


def test_access_log_line_carries_request_id(client, caplog):
    with caplog.at_level(logging.INFO, logger="rag"):
        client.get("/health", headers={"X-Request-ID": "req-42"})
    (access,) = [r for r in caplog.records if r.getMessage() == "request"]
    assert (access.request_id, access.route, access.status) == ("req-42", "/health", 200)


# --- /ask timings + metrics -------------------------------------------------------


def test_ask_returns_per_stage_timings(client, make_key):
    key = _ingest_and_key(client, make_key)
    llm.set_provider(llm.MockProvider())

    hybrid = client.post("/ask", headers={"X-API-Key": key}, json={"question": "branch pointer", "mode": "hybrid"})
    vector = client.post("/ask", headers={"X-API-Key": key}, json={"question": "branch pointer", "mode": "vector"})

    assert set(hybrid.json()["timings_ms"]) == {"dense", "bm25", "fusion", "rerank", "llm", "total"}
    assert set(vector.json()["timings_ms"]) == {"dense", "llm", "total"}
    t = hybrid.json()["timings_ms"]
    assert all(v >= 0 for v in t.values())
    assert t["total"] >= t["dense"] + t["bm25"] + t["rerank"]


def test_no_llm_stage_when_nothing_retrieved(client, make_key):
    key, _ = make_key(owner_id="nobody")
    res = client.post("/ask", headers={"X-API-Key": key}, json={"question": "anything"})
    assert "llm" not in res.json()["timings_ms"]


def test_stream_done_event_carries_timings(client, make_key):
    key = _ingest_and_key(client, make_key)
    llm.set_provider(llm.MockProvider())
    res = client.post("/ask/stream", headers={"X-API-Key": key}, json={"question": "branch", "mode": "hybrid"})
    last_block = res.text.strip().split("\n\n")[-1]
    assert last_block.startswith("event: done")
    timings = json.loads(last_block.split("data: ", 1)[1])["timings_ms"]
    assert {"dense", "bm25", "rerank", "llm", "total"} <= set(timings)


def test_metrics_endpoint_exposes_request_stage_and_error_metrics(client, make_key):
    key = _ingest_and_key(client, make_key)
    llm.set_provider(llm.MockProvider(fail=True))
    before = {
        "ask": metric("rag_http_requests_total", method="POST", route="/ask", status="503"),
        "rerank": metric("rag_stage_duration_seconds_count", stage="rerank"),
        "err": metric("rag_errors_total", type="llm_unavailable"),
    }

    res = client.post("/ask", headers={"X-API-Key": key}, json={"question": "branch", "mode": "hybrid"})
    assert res.status_code == 503
    res = client.get("/metrics")

    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/plain")
    for name in ("rag_http_requests_total", "rag_stage_duration_seconds", "rag_errors_total",
                 "rag_gemini_429_total", "rag_llm_tokens_total"):
        assert name in res.text
    assert metric("rag_http_requests_total", method="POST", route="/ask", status="503") == before["ask"] + 1
    assert metric("rag_stage_duration_seconds_count", stage="rerank") == before["rerank"] + 1
    assert metric("rag_errors_total", type="llm_unavailable") == before["err"] + 1


def test_unmatched_routes_do_not_create_per_path_labels(client):
    client.get("/no/such/path/123")
    assert metric("rag_http_requests_total", method="GET", route="unmatched", status="404") >= 1
    assert metric("rag_http_requests_total", method="GET", route="/no/such/path/123", status="404") == 0


# --- Gemini 429 + token usage metrics -------------------------------------------------


def _gemini(http, **kw):
    return llm.GeminiProvider(api_key="k", model="m-test", base_url="https://g.test/v1beta", http=http,
                              backoff_base=0, sleep=lambda _s: None, **kw)


def test_gemini_429s_are_counted_per_model(app_env):
    before = metric("rag_gemini_429_total", model="m-test")
    usage_ok = FakeResponse(200, {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})
    http = FakeHttp(FakeResponse(429, {"error": {"message": "slow down"}}), FakeResponse(429, {}), usage_ok)
    assert _gemini(http, max_retries=3).generate("p") == "ok"
    assert metric("rag_gemini_429_total", model="m-test") == before + 2


def test_gemini_token_usage_recorded_per_call(app_env, caplog):
    before_total = metric("rag_llm_tokens_total", model="m-test", kind="total")
    before_calls = metric("rag_llm_tokens_per_call_count", kind="prompt")
    payload = {
        "candidates": [{"content": {"parts": [{"text": "answer"}]}}],
        "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 30, "totalTokenCount": 150},
    }
    with caplog.at_level(logging.INFO, logger="rag.llm"):
        assert _gemini(FakeHttp(FakeResponse(200, payload))).generate("p") == "answer"

    assert metric("rag_llm_tokens_total", model="m-test", kind="total") == before_total + 150
    assert metric("rag_llm_tokens_per_call_count", kind="prompt") == before_calls + 1
    (usage_log,) = [r for r in caplog.records if r.getMessage() == "llm usage"]
    assert (usage_log.prompt_tokens, usage_log.completion_tokens, usage_log.total_tokens) == (120, 30, 150)


def test_gemini_stream_records_usage_from_final_event(app_env):
    before = metric("rag_llm_tokens_total", model="m-test", kind="completion")
    lines = [
        'data: {"candidates":[{"content":{"parts":[{"text":"a"}]}}]}',
        'data: {"candidates":[{"content":{"parts":[{"text":"b"}]}}],'
        '"usageMetadata":{"promptTokenCount":10,"candidatesTokenCount":7,"totalTokenCount":17}}',
    ]
    assert list(_gemini(FakeHttp(FakeResponse(200, lines=lines))).stream("p")) == ["a", "b"]
    assert metric("rag_llm_tokens_total", model="m-test", kind="completion") == before + 7

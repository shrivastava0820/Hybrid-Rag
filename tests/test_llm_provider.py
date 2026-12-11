"""Tests for the LLM provider layer: MockProvider-driven /ask and /ask/stream,
GeminiProvider retry/backoff/fallback (with a fake HTTP transport, no network),
prompt grounding rules, and secret/config validation."""

import json
import logging

import pytest
import requests

import config
import generation
import llm
import main
import retrieval

FAKE_KEY = "AIza-test-key-MUST-NOT-LEAK"
CHUNKS = [
    {"chunk_id": "alice:git.pdf_3_0", "source": "git.pdf", "page_number": 3,
     "text": "Git stores snapshots, not diffs."},
    {"chunk_id": "alice:git.pdf_4_1", "source": "git.pdf", "page_number": 4, "text": "Branches are movable pointers."},
]


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


class FakeResponse:
    def __init__(self, status_code=200, payload=None, lines=None):
        self.status_code = status_code
        self._payload = payload
        self._lines = lines or []
        self.closed = False

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload

    def iter_lines(self, decode_unicode=False):
        for line in self._lines:
            if isinstance(line, Exception):
                raise line
            yield line

    def close(self):
        self.closed = True


class FakeHttp:
    """Stands in for the `requests` module: returns queued responses / raises queued errors."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def post(self, url, headers=None, json=None, timeout=None, stream=False):
        self.calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout, "stream": stream})
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def ok(text):
    return FakeResponse(200, {"candidates": [{"content": {"parts": [{"text": text}]}}]})


def quota_429():
    return FakeResponse(
        429,
        {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "You exceeded your current quota",
                   "details": [{"@type": "type.googleapis.com/google.rpc.QuotaFailure"}]}},
    )


def rate_429():
    return FakeResponse(429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "Too many requests"}})


def make_gemini(http, fallback="fallback-model", max_retries=2, sleeps=None):
    return llm.GeminiProvider(
        api_key=FAKE_KEY,
        model="primary-model",
        fallback_model=fallback,
        base_url="https://gemini.test/v1beta",
        timeout=(1.0, 2.0),
        max_retries=max_retries,
        backoff_base=0.5,
        backoff_max=8.0,
        http=http,
        sleep=(sleeps.append if sleeps is not None else lambda _s: None),
    )


def parse_sse(text):
    events = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        events.append((lines["event"], json.loads(lines["data"])))
    return events


@pytest.fixture()
def stub_retrieval(monkeypatch):
    monkeypatch.setattr(retrieval, "retrieve_vector", lambda *a, **k: [{**c, "score": 0.9} for c in CHUNKS])
    monkeypatch.setattr(retrieval, "retrieve_hybrid", lambda *a, **k: [{**c, "rerank_score": 1.0} for c in CHUNKS])


# --------------------------------------------------------------------------
# prompt
# --------------------------------------------------------------------------


def test_prompt_enforces_grounding_citations_and_not_found():
    prompt = generation.build_prompt("How does git store data?", CHUNKS)
    assert "ONLY" in prompt
    assert '"not found in the documents"' in prompt
    assert "[alice:git.pdf_3_0]" in prompt and "[alice:git.pdf_4_1]" in prompt
    assert "Git stores snapshots, not diffs." in prompt
    assert "How does git store data?" in prompt


def test_no_chunks_returns_not_found_without_calling_provider():
    mock = llm.MockProvider(answer="should not be used")
    assert generation.generate_answer("q", [], provider=mock) == "not found in the documents"
    assert list(generation.stream_answer("q", [], provider=mock)) == ["not found in the documents"]
    assert mock.prompts == []


# --------------------------------------------------------------------------
# provider selection
# --------------------------------------------------------------------------


def test_get_provider_selects_by_env(monkeypatch):
    monkeypatch.setattr(config, "LLM_PROVIDER", "mock")
    assert isinstance(llm.get_provider(), llm.MockProvider)

    monkeypatch.setattr(config, "LLM_PROVIDER", "gemini")
    monkeypatch.setattr(config, "GEMINI_API_KEY", FAKE_KEY)
    monkeypatch.setattr(config, "GEMINI_MODEL", "m1")
    monkeypatch.setattr(config, "GEMINI_FALLBACK_MODEL", "m2")
    provider = llm.get_provider()
    assert isinstance(provider, llm.GeminiProvider)
    assert (provider.model, provider.fallback_model) == ("m1", "m2")
    assert FAKE_KEY not in repr(provider)

    monkeypatch.setattr(config, "LLM_PROVIDER", "ollama")
    with pytest.raises(llm.LLMUnavailableError, match="LLM_PROVIDER"):
        llm.get_provider()


@pytest.mark.parametrize(("key", "model", "missing"), [("", "m", "GEMINI_API_KEY"), (FAKE_KEY, "", "GEMINI_MODEL")])
def test_gemini_provider_requires_key_and_model(key, model, missing):
    with pytest.raises(llm.LLMUnavailableError, match=missing) as excinfo:
        llm.GeminiProvider(api_key=key, model=model)
    assert FAKE_KEY not in str(excinfo.value)


# --------------------------------------------------------------------------
# /ask with MockProvider
# --------------------------------------------------------------------------


def test_ask_returns_mock_answer_and_sources(client, make_key, stub_retrieval):
    key, _ = make_key(owner_id="alice")
    mock = llm.MockProvider(answer="Git stores snapshots [alice:git.pdf_3_0].")
    llm.set_provider(mock)

    res = client.post("/ask", headers={"X-API-Key": key}, json={"question": "How?", "mode": "hybrid"})

    assert res.status_code == 200
    body = res.json()
    assert body["answer"] == "Git stores snapshots [alice:git.pdf_3_0]."
    assert [s["chunk_id"] for s in body["sources"]] == [c["chunk_id"] for c in CHUNKS]
    assert "[alice:git.pdf_3_0]" in mock.prompts[0]


def test_ask_returns_503_with_friendly_message_when_provider_fails(client, make_key, stub_retrieval):
    key, _ = make_key(owner_id="alice")
    llm.set_provider(llm.MockProvider(fail=True))

    res = client.post("/ask", headers={"X-API-Key": key}, json={"question": "How?"})

    assert res.status_code == 503
    assert res.json()["detail"] == main.LLM_UNAVAILABLE_MESSAGE
    assert res.headers["Retry-After"] == "30"
    assert "mock provider" not in res.text


def test_ask_returns_503_when_gemini_is_not_configured(client, make_key, stub_retrieval, monkeypatch):
    key, _ = make_key(owner_id="alice")
    monkeypatch.setattr(config, "LLM_PROVIDER", "gemini")  # no key/model configured

    res = client.post("/ask", headers={"X-API-Key": key}, json={"question": "How?"})

    assert res.status_code == 503
    assert res.json()["detail"] == main.LLM_UNAVAILABLE_MESSAGE


# --------------------------------------------------------------------------
# /ask/stream (SSE) with MockProvider
# --------------------------------------------------------------------------


def test_ask_stream_emits_sources_tokens_done(client, make_key, stub_retrieval):
    key, _ = make_key(owner_id="alice")
    llm.set_provider(llm.MockProvider(chunks=["Git stores ", "snapshots ", "[alice:git.pdf_3_0]."]))

    res = client.post("/ask/stream", headers={"X-API-Key": key}, json={"question": "How?", "mode": "vector"})

    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/event-stream")
    assert res.headers["X-RateLimit-Limit"] == "5"
    events = parse_sse(res.text)
    assert events[0][0] == "sources"
    assert [s["chunk_id"] for s in events[0][1]["sources"]] == [c["chunk_id"] for c in CHUNKS]
    assert events[0][1]["retrieval_mode"] == "vector"
    tokens = [data["text"] for name, data in events if name == "token"]
    assert "".join(tokens) == "Git stores snapshots [alice:git.pdf_3_0]."
    assert events[-1][0] == "done"
    # retrieval is stubbed in this test, so only the LLM stage is timed
    assert set(events[-1][1]["timings_ms"]) == {"llm", "total"}


def test_ask_stream_returns_503_when_provider_fails_before_streaming(client, make_key, stub_retrieval):
    key, _ = make_key(owner_id="alice")
    llm.set_provider(llm.MockProvider(fail=True))

    res = client.post("/ask/stream", headers={"X-API-Key": key}, json={"question": "How?"})

    assert res.status_code == 503
    assert res.json()["detail"] == main.LLM_UNAVAILABLE_MESSAGE


def test_ask_stream_emits_error_event_when_provider_fails_mid_stream(client, make_key, stub_retrieval):
    key, _ = make_key(owner_id="alice")
    llm.set_provider(llm.MockProvider(chunks=["a", "b", "c"], fail_after=2))

    res = client.post("/ask/stream", headers={"X-API-Key": key}, json={"question": "How?"})

    assert res.status_code == 200
    events = parse_sse(res.text)
    assert [name for name, _ in events] == ["sources", "token", "token", "error"]
    assert events[-1][1] == {"message": main.LLM_UNAVAILABLE_MESSAGE}


def test_ask_stream_requires_api_key(client):
    res = client.post("/ask/stream", json={"question": "How?"})
    assert res.status_code == 401


# --------------------------------------------------------------------------
# GeminiProvider: timeouts, retries, backoff, fallback, key hygiene
# --------------------------------------------------------------------------


def test_gemini_generate_success_sends_key_in_header_with_timeouts():
    http = FakeHttp(ok("  Snapshots [c1].  "))
    provider = make_gemini(http)

    assert provider.generate("prompt") == "Snapshots [c1]."
    call = http.calls[0]
    assert call["url"] == "https://gemini.test/v1beta/models/primary-model:generateContent"
    assert FAKE_KEY not in call["url"]
    assert call["headers"]["x-goog-api-key"] == FAKE_KEY
    assert call["timeout"] == (1.0, 2.0)
    assert call["json"]["contents"][0]["parts"][0]["text"] == "prompt"


def test_gemini_retries_5xx_with_exponential_backoff():
    sleeps = []
    http = FakeHttp(FakeResponse(503, {}), FakeResponse(500, {}), ok("done"))
    provider = make_gemini(http, sleeps=sleeps)

    assert provider.generate("p") == "done"
    assert len(http.calls) == 3
    assert {c["url"] for c in http.calls} == {"https://gemini.test/v1beta/models/primary-model:generateContent"}
    # base 0.5 -> 0.5s, then 1.0s (plus up to 10% jitter)
    assert 0.5 <= sleeps[0] <= 0.55
    assert 1.0 <= sleeps[1] <= 1.1


def test_gemini_retries_network_errors():
    http = FakeHttp(requests.ConnectionError("boom"), requests.Timeout("slow"), ok("ok"))
    assert make_gemini(http).generate("p") == "ok"
    assert len(http.calls) == 3


def test_gemini_quota_error_falls_back_to_fallback_model_immediately():
    sleeps = []
    http = FakeHttp(quota_429(), ok("from fallback"))
    provider = make_gemini(http, sleeps=sleeps)

    assert provider.generate("p") == "from fallback"
    assert http.calls[0]["url"].endswith("/models/primary-model:generateContent")
    assert http.calls[1]["url"].endswith("/models/fallback-model:generateContent")
    assert sleeps == []  # no point backing off on hard quota exhaustion


def test_gemini_rate_limit_429_retries_then_falls_back():
    sleeps = []
    http = FakeHttp(rate_429(), rate_429(), rate_429(), ok("from fallback"))
    provider = make_gemini(http, max_retries=2, sleeps=sleeps)

    assert provider.generate("p") == "from fallback"
    urls = [c["url"].rsplit("/", 1)[1] for c in http.calls]
    assert urls == ["primary-model:generateContent"] * 3 + ["fallback-model:generateContent"]
    assert len(sleeps) == 2


def test_gemini_quota_without_fallback_retries_then_raises():
    http = FakeHttp(quota_429(), quota_429(), quota_429())
    provider = make_gemini(http, fallback=None, max_retries=2)

    with pytest.raises(llm.LLMUnavailableError, match="status=429"):
        provider.generate("p")
    assert len(http.calls) == 3


def test_gemini_does_not_retry_or_fall_back_on_4xx():
    http = FakeHttp(FakeResponse(400, {"error": {"message": "bad request"}}))
    with pytest.raises(llm.LLMUnavailableError, match="status=400"):
        make_gemini(http).generate("p")
    assert len(http.calls) == 1


def test_gemini_blocked_or_empty_response_is_unavailable():
    http = FakeHttp(FakeResponse(200, {"promptFeedback": {"blockReason": "SAFETY"}}))
    with pytest.raises(llm.LLMUnavailableError, match="SAFETY"):
        make_gemini(http).generate("p")


def test_gemini_never_leaks_key_in_errors_or_logs(caplog):
    caplog.set_level(logging.DEBUG)
    outcomes = [FakeResponse(500, {}) for _ in range(3)] + [FakeResponse(503, {}) for _ in range(3)]
    http = FakeHttp(*outcomes)

    with pytest.raises(llm.LLMUnavailableError) as excinfo:
        make_gemini(http, max_retries=2).generate("p")

    assert FAKE_KEY not in str(excinfo.value)
    assert FAKE_KEY not in repr(excinfo.value)
    assert FAKE_KEY not in str(excinfo.value.__cause__ or "")
    assert FAKE_KEY not in str(excinfo.value.__context__ or "")
    assert caplog.records, "expected retry warnings to be logged"
    assert all(FAKE_KEY not in r.getMessage() for r in caplog.records)


def test_gemini_stream_parses_sse_and_uses_stream_endpoint():
    lines = [
        'data: {"candidates":[{"content":{"parts":[{"text":"Git "}]}}]}',
        "",
        'data: {"candidates":[{"content":{"parts":[{"text":"stores snapshots."}]}}]}',
        "",
    ]
    http = FakeHttp(FakeResponse(200, lines=lines))

    assert list(make_gemini(http).stream("p")) == ["Git ", "stores snapshots."]
    call = http.calls[0]
    assert call["url"].endswith("/models/primary-model:streamGenerateContent?alt=sse")
    assert call["stream"] is True


def test_gemini_stream_connect_failure_raises_before_iteration():
    http = FakeHttp(FakeResponse(503, {}), FakeResponse(503, {}), FakeResponse(503, {}),
                    FakeResponse(503, {}), FakeResponse(503, {}), FakeResponse(503, {}))
    with pytest.raises(llm.LLMUnavailableError):
        make_gemini(http, max_retries=2).stream("p")  # raises at call time, not on first next()


def test_gemini_stream_interruption_becomes_unavailable():
    lines = ['data: {"candidates":[{"content":{"parts":[{"text":"partial"}]}}]}', requests.ConnectionError("reset")]
    stream = make_gemini(FakeHttp(FakeResponse(200, lines=lines))).stream("p")
    assert next(stream) == "partial"
    with pytest.raises(llm.LLMUnavailableError, match="interrupted"):
        next(stream)


# --------------------------------------------------------------------------
# startup secret / LLM config validation
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("app_env", "secret", "error"),
    [
        ("development", "", "must be set"),
        ("production", "", "must be set"),
        ("production", "change-me-to-a-random-32-byte-secret", "placeholder"),
        ("production", "local-dev-secret-change-in-production", "placeholder"),
        ("production", "too-short-secret", "at least"),
    ],
)
def test_validate_secrets_rejects_missing_placeholder_and_weak(monkeypatch, app_env, secret, error):
    monkeypatch.setattr(config, "APP_ENV", app_env)
    monkeypatch.setattr(config, "API_KEY_HASH_SECRET", secret)
    with pytest.raises(RuntimeError, match=error):
        main.validate_secrets()


def _prod_gemini(monkeypatch, key=FAKE_KEY, model="m1", provider="gemini"):
    monkeypatch.setattr(config, "APP_ENV", "production")
    monkeypatch.setattr(config, "API_KEY_HASH_SECRET", "a" * 64)
    monkeypatch.setattr(config, "LLM_PROVIDER", provider)
    monkeypatch.setattr(config, "GEMINI_API_KEY", key)
    monkeypatch.setattr(config, "GEMINI_MODEL", model)


def test_validate_secrets_accepts_complete_production_config(monkeypatch):
    _prod_gemini(monkeypatch)
    main.validate_secrets()


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"key": ""}, "GEMINI_API_KEY"),
        ({"model": ""}, "GEMINI_MODEL"),
        ({"provider": "mock"}, "mock is not allowed"),
        ({"provider": "ollama"}, "LLM_PROVIDER"),
    ],
)
def test_validate_llm_config_fails_fast_in_production(monkeypatch, overrides, error):
    _prod_gemini(monkeypatch, **overrides)
    with pytest.raises(RuntimeError, match=error) as excinfo:
        main.validate_secrets()
    assert FAKE_KEY not in str(excinfo.value)


def test_validate_llm_config_only_warns_outside_production(monkeypatch, caplog):
    monkeypatch.setattr(config, "APP_ENV", "development")
    monkeypatch.setattr(config, "LLM_PROVIDER", "gemini")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "")
    monkeypatch.setattr(config, "GEMINI_MODEL", "")
    with caplog.at_level(logging.WARNING, logger="rag"):
        main.validate_llm_config()
    assert any("GEMINI_API_KEY is not set" in r.getMessage() for r in caplog.records)


def test_app_refuses_to_start_with_placeholder_secret_in_production(app_env, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(config, "APP_ENV", "production")
    monkeypatch.setattr(config, "API_KEY_HASH_SECRET", "change-me-to-a-random-32-byte-secret")
    with pytest.raises(RuntimeError, match="placeholder"):
        with TestClient(main.app):
            pass

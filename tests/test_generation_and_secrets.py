"""Tests for Gemini generation error handling and startup secret validation."""

from types import SimpleNamespace

import pytest
import requests

import config
import generation
import main
import retrieval

FAKE_GEMINI_KEY = "gemini-test-key-DO-NOT-LEAK"
CHUNKS = [{"chunk_id": "c1", "source": "doc.pdf", "page_number": 1, "text": "Git stores snapshots."}]


class _FakeResponse:
    def __init__(self, status_code=200, payload=None, json_error=False):
        self.status_code = status_code
        self._payload = payload
        self._json_error = json_error

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error", response=self)

    def json(self):
        if self._json_error:
            raise ValueError("not json")
        return self._payload


@pytest.fixture()
def gemini_key(monkeypatch):
    monkeypatch.setattr(config, "GEMINI_API_KEY", FAKE_GEMINI_KEY)
    monkeypatch.setattr(config, "GEMINI_MODEL", "gemini-test-model")


def test_generate_answer_requires_api_key(monkeypatch):
    monkeypatch.setattr(config, "GEMINI_API_KEY", "")
    with pytest.raises(generation.GenerationError, match="GEMINI_API_KEY"):
        generation.generate_answer("q", CHUNKS)


def test_generate_answer_parses_gemini_response_and_keeps_key_out_of_url(gemini_key, monkeypatch):
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(SimpleNamespace(url=url, headers=headers, json=json, timeout=timeout))
        return _FakeResponse(
            payload={"candidates": [{"content": {"parts": [{"text": " Snapshots. "}, {"text": "Done."}]}}]}
        )

    monkeypatch.setattr(generation.requests, "post", fake_post)

    assert generation.generate_answer("How does git store data?", CHUNKS) == "Snapshots. Done."
    call = calls[0]
    assert call.url.endswith("/models/gemini-test-model:generateContent")
    assert FAKE_GEMINI_KEY not in call.url
    assert call.headers["x-goog-api-key"] == FAKE_GEMINI_KEY
    prompt = call.json["contents"][0]["parts"][0]["text"]
    assert "Git stores snapshots." in prompt and "How does git store data?" in prompt


@pytest.mark.parametrize(
    "response_or_exc",
    [
        _FakeResponse(status_code=429, payload={}),
        _FakeResponse(json_error=True),
        _FakeResponse(payload={"promptFeedback": {"blockReason": "SAFETY"}}),
        _FakeResponse(payload={"candidates": [{"content": {"parts": [{"text": "  "}]}}]}),
        requests.ConnectionError("network down"),
    ],
    ids=["http-429", "non-json", "blocked", "empty", "network"],
)
def test_generate_answer_wraps_failures_in_generation_error(gemini_key, monkeypatch, response_or_exc):
    def fake_post(*_args, **_kwargs):
        if isinstance(response_or_exc, Exception):
            raise response_or_exc
        return response_or_exc

    monkeypatch.setattr(generation.requests, "post", fake_post)

    with pytest.raises(generation.GenerationError) as excinfo:
        generation.generate_answer("q", CHUNKS)
    assert FAKE_GEMINI_KEY not in str(excinfo.value)


def test_ask_returns_sources_without_leaking_generation_error(client, make_key, monkeypatch):
    key, _ = make_key(owner_id="alice")
    monkeypatch.setattr(
        retrieval,
        "retrieve_vector",
        lambda *a, **k: [{**CHUNKS[0], "score": 0.9}],
    )

    def boom(*_args, **_kwargs):
        raise generation.GenerationError("Gemini request failed (status=500) internal-detail")

    monkeypatch.setattr(generation, "generate_answer", boom)

    res = client.post("/ask", headers={"X-API-Key": key}, json={"question": "What?"})

    assert res.status_code == 200
    body = res.json()
    assert body["answer"] == "[generation unavailable]"
    assert "internal-detail" not in res.text
    assert [s["chunk_id"] for s in body["sources"]] == ["c1"]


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


def test_validate_secrets_accepts_strong_production_secret(monkeypatch):
    monkeypatch.setattr(config, "APP_ENV", "production")
    monkeypatch.setattr(config, "API_KEY_HASH_SECRET", "a" * 64)
    monkeypatch.setattr(config, "GEMINI_API_KEY", FAKE_GEMINI_KEY)
    main.validate_secrets()


def test_app_refuses_to_start_with_placeholder_secret_in_production(app_env, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(config, "APP_ENV", "production")
    monkeypatch.setattr(config, "API_KEY_HASH_SECRET", "change-me-to-a-random-32-byte-secret")
    with pytest.raises(RuntimeError, match="placeholder"):
        with TestClient(main.app):
            pass

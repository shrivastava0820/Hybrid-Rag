"""Per-key and global caps on outbound LLM calls (429), so one user can't burn the shared Gemini quota."""

import pytest
import requests

import config
import llm
import main
import rate_limit
import retrieval
from test_llm_provider import FakeHttp, FakeResponse, ok

CHUNK = {"chunk_id": "c1", "source": "doc.pdf", "page_number": 1, "text": "Git stores snapshots.", "score": 0.9}


@pytest.fixture()
def with_chunks(monkeypatch):
    monkeypatch.setattr(retrieval, "retrieve_vector", lambda *a, **k: [dict(CHUNK)])


def _ask(client, key, path="/ask"):
    return client.post(path, headers={"X-API-Key": key}, json={"question": "How does git store data?"})


def test_per_key_llm_cap_returns_429_without_blocking_other_keys(client, make_key, monkeypatch, with_chunks):
    monkeypatch.setattr(config, "LLM_PER_KEY_MAX_CALLS_PER_MINUTE", 2)
    monkeypatch.setattr(config, "LLM_GLOBAL_MAX_CALLS_PER_MINUTE", 100)
    mock = llm.MockProvider()
    llm.set_provider(mock)
    key_a, _ = make_key(owner_id="alice")
    key_b, _ = make_key(owner_id="bob")

    assert [_ask(client, key_a).status_code for _ in range(2)] == [200, 200]
    limited = _ask(client, key_a)

    assert limited.status_code == 429
    assert limited.json()["detail"] == main.LLM_KEY_LIMIT_MESSAGE
    assert int(limited.headers["Retry-After"]) >= 1
    assert len(mock.prompts) == 3  # third prompt was built, but the hook refused before "sending"
    assert _ask(client, key_b).status_code == 200


def test_global_llm_cap_shared_across_keys(client, make_key, monkeypatch, with_chunks):
    monkeypatch.setattr(config, "LLM_PER_KEY_MAX_CALLS_PER_MINUTE", 100)
    monkeypatch.setattr(config, "LLM_GLOBAL_MAX_CALLS_PER_MINUTE", 3)
    llm.set_provider(llm.MockProvider())
    key_a, _ = make_key(owner_id="alice")
    key_b, _ = make_key(owner_id="bob")

    assert [_ask(client, key_a).status_code for _ in range(2)] == [200, 200]
    assert _ask(client, key_b).status_code == 200
    refused = _ask(client, key_b)

    assert refused.status_code == 429
    assert refused.json()["detail"] == main.LLM_GLOBAL_LIMIT_MESSAGE
    assert int(refused.headers["Retry-After"]) >= 1


def test_per_key_cap_is_checked_before_global_so_it_does_not_eat_global_capacity(app_env, monkeypatch):
    monkeypatch.setattr(config, "LLM_PER_KEY_MAX_CALLS_PER_MINUTE", 1)
    monkeypatch.setattr(config, "LLM_GLOBAL_MAX_CALLS_PER_MINUTE", 2)
    greedy = rate_limit.llm_call_budget(api_key_id=1)
    other = rate_limit.llm_call_budget(api_key_id=2)

    greedy()
    for _ in range(5):
        with pytest.raises(llm.LLMRateLimitedError) as excinfo:
            greedy()
        assert excinfo.value.scope == "key"
    other()  # the global bucket still had room for key 2


def test_zero_disables_caps(app_env, monkeypatch):
    monkeypatch.setattr(config, "LLM_PER_KEY_MAX_CALLS_PER_MINUTE", 0)
    monkeypatch.setattr(config, "LLM_GLOBAL_MAX_CALLS_PER_MINUTE", 0)
    monkeypatch.setattr(config, "LLM_GLOBAL_MAX_CALLS_PER_DAY", 0)
    budget = rate_limit.llm_call_budget(api_key_id=1)
    for _ in range(50):
        budget()


def test_questions_with_no_retrieved_chunks_do_not_spend_llm_budget(client, make_key, monkeypatch):
    monkeypatch.setattr(config, "LLM_PER_KEY_MAX_CALLS_PER_MINUTE", 1)
    monkeypatch.setattr(retrieval, "retrieve_vector", lambda *a, **k: [])
    llm.set_provider(llm.MockProvider())
    key, _ = make_key(owner_id="alice")
    assert [_ask(client, key).status_code for _ in range(3)] == [200, 200, 200]


def test_stream_endpoint_returns_429_before_streaming_when_budget_exhausted(
    client, make_key, monkeypatch, with_chunks
):
    monkeypatch.setattr(config, "LLM_GLOBAL_MAX_CALLS_PER_MINUTE", 1)
    llm.set_provider(llm.MockProvider())
    key, _ = make_key(owner_id="alice")

    assert _ask(client, key, path="/ask/stream").status_code == 200
    res = _ask(client, key, path="/ask/stream")
    assert res.status_code == 429
    assert res.headers["content-type"].startswith("application/json")


def test_budget_refusal_is_recorded_in_chat_logs(client, make_key, monkeypatch, with_chunks):
    from sqlalchemy import select

    import db

    monkeypatch.setattr(config, "LLM_GLOBAL_MAX_CALLS_PER_MINUTE", 1)
    llm.set_provider(llm.MockProvider())
    key, _ = make_key(owner_id="alice")
    _ask(client, key)
    _ask(client, key)
    with db.get_session_factory()() as session:
        statuses = [row.status for row in session.scalars(select(db.ChatLog).order_by(db.ChatLog.id))]
    assert statuses == ["ok", "llm_rate_limited"]


def test_gemini_retries_and_fallback_each_consume_budget(app_env, monkeypatch):
    monkeypatch.setattr(config, "LLM_PER_KEY_MAX_CALLS_PER_MINUTE", 100)
    monkeypatch.setattr(config, "LLM_GLOBAL_MAX_CALLS_PER_MINUTE", 2)
    http = FakeHttp(FakeResponse(503, {}), FakeResponse(503, {}), ok("never reached"))
    provider = llm.GeminiProvider(
        api_key="k", model="m", http=http, max_retries=3, backoff_base=0, sleep=lambda _s: None,
        base_url="https://gemini.test/v1beta",
    )

    with pytest.raises(llm.LLMRateLimitedError) as excinfo:
        provider.generate("p", on_request=rate_limit.llm_call_budget(api_key_id=7))

    assert excinfo.value.scope == "global"
    assert len(http.calls) == 2  # third attempt refused before any request was sent


def test_gemini_network_retry_also_consumes_budget(app_env, monkeypatch):
    monkeypatch.setattr(config, "LLM_GLOBAL_MAX_CALLS_PER_MINUTE", 1)
    http = FakeHttp(requests.ConnectionError("x"), ok("unreached"))
    provider = llm.GeminiProvider(api_key="k", model="m", http=http, backoff_base=0, sleep=lambda _s: None)
    with pytest.raises(llm.LLMRateLimitedError):
        provider.generate("p", on_request=rate_limit.llm_call_budget(api_key_id=1))
    assert len(http.calls) == 1


def test_daily_cap_returns_429_for_every_key_once_used_up(client, make_key, monkeypatch, with_chunks):
    monkeypatch.setattr(config, "LLM_PER_KEY_MAX_CALLS_PER_MINUTE", 100)
    monkeypatch.setattr(config, "LLM_GLOBAL_MAX_CALLS_PER_MINUTE", 100)
    monkeypatch.setattr(config, "LLM_GLOBAL_MAX_CALLS_PER_DAY", 2)
    mock = llm.MockProvider()
    llm.set_provider(mock)
    key_a, _ = make_key(owner_id="alice")
    key_b, _ = make_key(owner_id="bob")

    assert _ask(client, key_a).status_code == 200
    assert _ask(client, key_b).status_code == 200
    for key in (key_a, key_b):
        refused = _ask(client, key)
        assert refused.status_code == 429
        assert refused.json()["detail"] == main.LLM_DAILY_LIMIT_MESSAGE
        # The rolling day window frees its oldest slot ~24h after it was used.
        assert 23 * 3600 < int(refused.headers["Retry-After"]) <= 24 * 3600


def test_daily_cap_is_independent_of_the_minute_window(app_env, monkeypatch):
    now = [1000.0]
    limiter = rate_limit.SlidingWindowRateLimiter(clock=lambda: now[0])
    monkeypatch.setattr(rate_limit, "get_rate_limiter", lambda: limiter)
    monkeypatch.setattr(config, "LLM_PER_KEY_MAX_CALLS_PER_MINUTE", 0)
    monkeypatch.setattr(config, "LLM_GLOBAL_MAX_CALLS_PER_MINUTE", 1)
    monkeypatch.setattr(config, "LLM_GLOBAL_MAX_CALLS_PER_DAY", 3)
    budget = rate_limit.llm_call_budget(api_key_id=1)

    for _ in range(3):  # one call per minute: the minute cap never trips
        budget()
        now[0] += 61
    with pytest.raises(llm.LLMRateLimitedError) as excinfo:
        budget()
    assert excinfo.value.scope == "daily"

    now[0] = 1000.0 + 24 * 3600 + 1  # the first call has left the 24h window
    budget()

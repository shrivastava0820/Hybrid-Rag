"""Tests for API-key authentication (401/403), hashed key storage, and per-key rate limiting (429)."""

import pytest

import auth
import config
import db
import generation
import ingest_pipeline
import rate_limit
import retrieval


def test_health_is_public(client):
    res = client.get("/health")  # no X-API-Key
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok"
    assert body["checks"] == {"database": "ok", "qdrant": "ok"}


def test_api_keys_are_stored_hashed_in_db(make_key):
    raw_key, record = make_key(owner_id="alice", name="cli-key")
    assert raw_key.startswith("hrag_")
    assert record.key_hash != raw_key
    assert raw_key not in record.key_hash
    assert record.key_hash == auth.hash_api_key(raw_key)

    SessionLocal = db.get_session_factory()
    with SessionLocal() as session:
        stored = session.get(db.ApiKey, record.id)
        assert stored is not None
        assert stored.key_hash == auth.hash_api_key(raw_key)
        assert stored.owner_id == "alice"


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("POST", "/ask", {"json": {"question": "What is git?"}}),
        ("POST", "/ingest", {"files": {"file": ("doc.pdf", b"%PDF-1.4\n...", "application/pdf")}}),
    ],
)
def test_missing_api_key_returns_401(client, method, path, kwargs):
    res = client.request(method, path, **kwargs)
    assert res.status_code == 401
    assert "X-API-Key" in res.json()["detail"]


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("POST", "/ask", {"json": {"question": "What is git?"}}),
        ("POST", "/ingest", {"files": {"file": ("doc.pdf", b"%PDF-1.4\n...", "application/pdf")}}),
    ],
)
def test_invalid_api_key_returns_401(client, method, path, kwargs):
    res = client.request(
        method,
        path,
        headers={"X-API-Key": "hrag_not_a_real_key"},
        **kwargs,
    )
    assert res.status_code == 401
    assert res.json()["detail"] == "Invalid API key"


def test_inactive_api_key_returns_403_on_ask_and_ingest(client, make_key):
    raw_key, _ = make_key(owner_id="bob", is_active=False)

    ask_res = client.post(
        "/ask",
        headers={"X-API-Key": raw_key},
        json={"question": "What is git?"},
    )
    assert ask_res.status_code == 403
    assert "inactive" in ask_res.json()["detail"].lower()

    ingest_res = client.post(
        "/ingest",
        headers={"X-API-Key": raw_key},
        files={"file": ("doc.pdf", b"%PDF-1.4\n...", "application/pdf")},
    )
    assert ingest_res.status_code == 403
    assert "inactive" in ingest_res.json()["detail"].lower()


def test_insufficient_scope_returns_403(client, make_key, monkeypatch):
    read_only_key, _ = make_key(owner_id="reader", scopes="ask")
    monkeypatch.setattr(retrieval, "retrieve_vector", lambda *args, **kwargs: [])
    monkeypatch.setattr(generation, "generate_answer", lambda *args, **kwargs: "ok")

    ask_res = client.post(
        "/ask",
        headers={"X-API-Key": read_only_key},
        json={"question": "What is git?"},
    )
    assert ask_res.status_code == 200

    ingest_res = client.post(
        "/ingest",
        headers={"X-API-Key": read_only_key},
        files={"file": ("doc.pdf", b"%PDF-1.4\n...", "application/pdf")},
    )
    assert ingest_res.status_code == 403
    assert "ingest" in ingest_res.json()["detail"]


def test_rate_limit_per_key_returns_429_without_blocking_other_keys(
    client, make_key, monkeypatch
):
    monkeypatch.setattr(config, "RATE_LIMIT_REQUESTS", 2)
    monkeypatch.setattr(config, "RATE_LIMIT_WINDOW_SECONDS", 60)
    monkeypatch.setattr(retrieval, "retrieve_vector", lambda *args, **kwargs: [])
    monkeypatch.setattr(generation, "generate_answer", lambda *args, **kwargs: "ok")

    key_a, _ = make_key(owner_id="alice")
    key_b, _ = make_key(owner_id="bob")

    r1 = client.post("/ask", headers={"X-API-Key": key_a}, json={"question": "q1"})
    r2 = client.post("/ask", headers={"X-API-Key": key_a}, json={"question": "q2"})
    r3 = client.post("/ask", headers={"X-API-Key": key_a}, json={"question": "q3"})

    assert r1.status_code == 200
    assert r1.headers["X-RateLimit-Limit"] == "2"
    assert r1.headers["X-RateLimit-Remaining"] == "1"

    assert r2.status_code == 200
    assert r2.headers["X-RateLimit-Remaining"] == "0"

    assert r3.status_code == 429
    assert r3.json()["detail"] == "Rate limit exceeded"
    assert int(r3.headers["Retry-After"]) >= 1
    assert r3.headers["X-RateLimit-Remaining"] == "0"

    # Key B retains its own independent quota.
    rb = client.post("/ask", headers={"X-API-Key": key_b}, json={"question": "q1"})
    assert rb.status_code == 200
    assert rb.headers["X-RateLimit-Remaining"] == "1"


def test_rate_limit_applies_to_ingest_and_custom_key_override(client, make_key, monkeypatch):
    monkeypatch.setattr(
        ingest_pipeline,
        "ingest_document",
        lambda pdf_path, owner_id=None, model=None: {
            "source": pdf_path.name,
            "pages": 1,
            "chunks": 1,
        },
    )
    limited_key, _ = make_key(owner_id="charlie", rate_limit_per_minute=1)

    r1 = client.post(
        "/ingest",
        headers={"X-API-Key": limited_key},
        files={"file": ("doc.pdf", b"%PDF-1.4\nbody", "application/pdf")},
    )
    r2 = client.post(
        "/ingest",
        headers={"X-API-Key": limited_key},
        files={"file": ("doc2.pdf", b"%PDF-1.4\nbody", "application/pdf")},
    )

    assert r1.status_code == 200
    assert r2.status_code == 429


def test_sliding_window_resets_after_window_elapses():
    now = [100.0]
    limiter = rate_limit.SlidingWindowRateLimiter(clock=lambda: now[0])

    assert limiter.allow("k1", limit=2, window_seconds=10) == (True, 1, 0)
    assert limiter.allow("k1", limit=2, window_seconds=10) == (True, 0, 0)
    allowed, remaining, retry_after = limiter.allow("k1", limit=2, window_seconds=10)
    assert allowed is False
    assert remaining == 0
    assert retry_after == 10

    now[0] = 110.1
    assert limiter.allow("k1", limit=2, window_seconds=10) == (True, 1, 0)


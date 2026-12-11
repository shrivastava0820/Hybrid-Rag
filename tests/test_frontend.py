"""Frontend (Flask) tests: login with a personal API key, streaming, error codes, cookie/CSP hardening.

Most tests run the frontend against the REAL FastAPI app: the frontend's
outbound `requests.request` is bridged into FastAPI's TestClient, so auth,
rate limits, the LLM budget and SSE all come from the actual backend code
(with MockProvider, never Gemini).
"""

import importlib.util
import io
import json
from pathlib import Path
import sys
import time

import pytest
import requests
from sqlalchemy import select

import config
import db
import generation
import llm
import main
from pdf_factory import make_pdf

FRONTEND_APP = Path(__file__).resolve().parents[1] / "frontend" / "app.py"
BACKEND = "http://backend.test"
SECRET = "frontend-test-secret-0123456789-abcdefghij"
CSRF = {"X-Requested-With": "hybrid-rag"}
PDF = make_pdf(
    [
        "Git stores data as snapshots of the project.\nEach commit points to a tree object.",
        "A branch is a lightweight movable pointer to a commit.",
    ]
)


def load_frontend(monkeypatch, **env):
    values = {
        "FRONTEND_SECRET_KEY": SECRET,
        "APP_ENV": "production",
        "BACKEND_URL": BACKEND,
        "FRONTEND_COOKIE_SECURE": "false",  # the Flask test client speaks plain http
        "FRONTEND_SESSION_HOURS": "12",
    }
    values.update(env)
    for name, value in values.items():
        monkeypatch.setenv(name, value)  # set even when empty: load_dotenv() never overrides
    spec = importlib.util.spec_from_file_location("frontend_app", FRONTEND_APP)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "frontend_app", module)
    spec.loader.exec_module(module)
    return module


class _BridgedResponse:
    """Just enough of requests.Response for the frontend, backed by a TestClient response."""

    def __init__(self, response) -> None:
        self._response = response
        self.status_code = response.status_code
        self.headers = response.headers

    def json(self):
        return self._response.json()

    def iter_content(self, chunk_size=None):
        yield self._response.content

    def close(self) -> None:
        pass


def bridge_to(backend_client):
    def _request(method, url, headers=None, timeout=None, json=None, files=None, stream=False):
        assert url.startswith(BACKEND), url
        assert timeout is not None  # every backend call must have a timeout
        kwargs = {}
        if files:
            kwargs["files"] = {k: (name, f.read(), ctype) for k, (name, f, ctype) in files.items()}
        response = backend_client.request(method, url[len(BACKEND):], headers=headers, json=json, **kwargs)
        return _BridgedResponse(response)

    return _request


@pytest.fixture()
def frontend(monkeypatch):
    return load_frontend(monkeypatch)


@pytest.fixture()
def ui(client, frontend, monkeypatch):
    """Flask test client wired to the real backend."""
    monkeypatch.setattr(frontend.requests, "request", bridge_to(client))
    return frontend.app.test_client()


def login(ui, key):
    return ui.post("/api/login", json={"api_key": key}, headers=CSRF)


def ask_stream(ui, question="How does git store data snapshots?", **extra):
    return ui.post("/api/ask/stream", json={"question": question, "mode": "hybrid", "top_k": 3, **extra}, headers=CSRF)


def ingest(ui, name="git.pdf"):
    return ui.post("/api/ingest", data={"file": (io.BytesIO(PDF), name)}, headers=CSRF)


def parse_sse(text):
    events = []
    for block in text.strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines())
        events.append((fields["event"], json.loads(fields["data"])))
    return events


# --- login, ingest, streamed answer ------------------------------------------------


def test_login_ingest_and_streamed_answer_end_to_end(ui, make_key):
    key, _ = make_key(owner_id="alice", name="alice laptop")

    res = login(ui, key)
    assert res.status_code == 200
    assert res.get_json() == {
        "logged_in": True,
        "owner_id": "alice",
        "name": "alice laptop",
        "scopes": ["ingest", "ask"],
    }
    assert ui.get("/api/session").get_json()["owner_id"] == "alice"

    uploaded = ingest(ui)
    assert uploaded.status_code == 200
    assert uploaded.get_json()["source"] == "git.pdf"

    llm.set_provider(llm.MockProvider(chunks=["Snapshots ", "[alice:git.pdf_1_0]."]))
    res = ask_stream(ui)

    assert res.status_code == 200
    assert res.mimetype == "text/event-stream"
    assert res.headers["X-Accel-Buffering"] == "no"
    events = parse_sse(res.get_data(as_text=True))
    assert events[0][0] == "sources"
    assert events[0][1]["sources"][0]["chunk_id"] == "alice:git.pdf_1_0"
    assert "".join(d["text"] for e, d in events if e == "token") == "Snapshots [alice:git.pdf_1_0]."
    assert events[-1][0] == "done"
    assert "total" in events[-1][1]["timings_ms"]


def test_users_only_see_their_own_documents_through_the_ui(ui, make_key, frontend, client):
    alice, _ = make_key(owner_id="alice")
    bob, _ = make_key(owner_id="bob")
    assert login(ui, alice).status_code == 200
    assert ingest(ui).status_code == 200

    bob_ui = frontend.app.test_client()
    assert login(bob_ui, bob).status_code == 200
    llm.set_provider(llm.MockProvider())
    res = bob_ui.post("/api/ask", json={"question": "How does git store data snapshots?"}, headers=CSRF)

    assert res.status_code == 200
    assert res.get_json()["sources"] == []
    assert res.get_json()["answer"] == generation.NOT_FOUND_MESSAGE


# --- login failures and session lifecycle -----------------------------------------


def test_invalid_key_is_rejected_and_not_stored(ui):
    res = login(ui, "hrag_not-a-real-key")
    assert res.status_code == 401
    assert res.get_json()["error"] == "That API key is not valid."
    assert ui.get("/api/session").get_json() == {"logged_in": False}


def test_inactive_key_gets_403_with_backend_message(ui, make_key):
    key, _ = make_key(owner_id="alice", is_active=False)
    res = login(ui, key)
    assert res.status_code == 403
    assert res.get_json()["error"] == "API key is inactive"


@pytest.mark.parametrize("payload", [{}, {"api_key": ""}, {"api_key": "   "}, {"api_key": 123}, {"api_key": "x" * 201}])
def test_login_validates_input(ui, payload):
    assert ui.post("/api/login", json=payload, headers=CSRF).status_code == 400


@pytest.mark.parametrize("path", ["/api/ask", "/api/ask/stream", "/api/ingest"])
def test_endpoints_require_login(ui, path):
    res = ui.post(path, json={"question": "q"}, headers=CSRF)
    assert res.status_code == 401
    assert "sign in" in res.get_json()["error"]


def test_logout_clears_the_session(ui, make_key):
    key, _ = make_key(owner_id="alice")
    assert login(ui, key).status_code == 200
    assert ui.post("/api/logout", headers=CSRF).status_code == 204
    assert ui.get("/api/session").get_json() == {"logged_in": False}
    assert ask_stream(ui).status_code == 401


def test_deleted_key_signs_the_user_out(ui, make_key):
    key, record = make_key(owner_id="alice")
    assert login(ui, key).status_code == 200
    with db.get_session_factory()() as session:
        session.delete(session.get(db.ApiKey, record.id))
        session.commit()

    res = ask_stream(ui)
    assert res.status_code == 401
    assert "sign in again" in res.get_json()["error"]
    assert ui.get("/api/session").get_json() == {"logged_in": False}


def test_expired_session_token_is_refused(frontend, monkeypatch):
    ui = frontend.app.test_client()
    thirteen_hours_ago = int(time.time()) - 13 * 3600
    with ui.session_transaction() as s:
        s["k"] = frontend._fernet.encrypt_at_time(b"hrag_whatever", thirteen_hours_ago).decode()

    def must_not_call(*a, **k):
        raise AssertionError("backend must not be called with an expired session")

    monkeypatch.setattr(frontend.requests, "request", must_not_call)
    assert ui.post("/api/ask", json={"question": "q"}, headers=CSRF).status_code == 401
    assert ui.get("/api/session").get_json() == {"logged_in": False}


# --- backend errors keep their status code ----------------------------------------


@pytest.fixture()
def logged_in_with_docs(ui, make_key):
    key, _ = make_key(owner_id="alice")
    assert login(ui, key).status_code == 200
    assert ingest(ui).status_code == 200
    return ui


def test_llm_budget_429_is_relayed_with_retry_after(logged_in_with_docs, monkeypatch):
    ui = logged_in_with_docs
    monkeypatch.setattr(config, "LLM_PER_KEY_MAX_CALLS_PER_MINUTE", 1)
    llm.set_provider(llm.MockProvider())

    assert ask_stream(ui).status_code == 200
    res = ask_stream(ui)

    assert res.status_code == 429
    assert res.get_json()["error"] == main.LLM_KEY_LIMIT_MESSAGE
    assert int(res.headers["Retry-After"]) >= 1


def test_request_rate_limit_429_is_relayed(logged_in_with_docs, monkeypatch):
    ui = logged_in_with_docs
    llm.set_provider(llm.MockProvider())
    # RATE_LIMIT_REQUESTS=5/min in tests; the login (/me) and the ingest used 2.
    statuses = [ask_stream(ui).status_code for _ in range(4)]
    assert statuses == [200, 200, 200, 429]
    assert ask_stream(ui).get_json()["error"] == "Rate limit exceeded"


def test_llm_unavailable_503_is_relayed(logged_in_with_docs):
    llm.set_provider(llm.MockProvider(fail=True))
    res = ask_stream(logged_in_with_docs)
    assert res.status_code == 503
    assert res.get_json()["error"] == main.LLM_UNAVAILABLE_MESSAGE
    assert res.headers["Retry-After"] == "30"


def test_validation_422_is_relayed_readably(logged_in_with_docs):
    res = ask_stream(logged_in_with_docs, top_k=999)
    assert res.status_code == 422
    assert "top_k" in res.get_json()["error"]


def test_failure_mid_stream_arrives_as_error_event(logged_in_with_docs):
    llm.set_provider(llm.MockProvider(chunks=["partial ", "answer"], fail_after=1))
    res = ask_stream(logged_in_with_docs)
    assert res.status_code == 200
    events = parse_sse(res.get_data(as_text=True))
    assert ("token", {"text": "partial "}) in events
    assert events[-1] == ("error", {"message": main.LLM_UNAVAILABLE_MESSAGE})


def test_non_pdf_upload_error_is_relayed(ui, make_key):
    key, _ = make_key(owner_id="alice")
    assert login(ui, key).status_code == 200
    res = ui.post("/api/ingest", data={"file": (io.BytesIO(b"hello"), "notes.txt")}, headers=CSRF)
    assert 400 <= res.status_code < 500
    assert res.get_json()["error"]


# --- network failures --------------------------------------------------------------


def _logged_in_offline(frontend):
    ui = frontend.app.test_client()
    with ui.session_transaction() as s:
        s["k"] = frontend._fernet.encrypt(b"hrag_key").decode()
    return ui


@pytest.mark.parametrize(
    ("exc", "status", "message_attr"),
    [(requests.ConnectionError("10.0.0.5 refused"), 502, "UNREACHABLE"), (requests.Timeout("slow"), 504, "TIMED_OUT")],
)
def test_network_failures_become_502_or_504_without_internals(frontend, monkeypatch, exc, status, message_attr):
    def boom(*a, **k):
        raise exc

    monkeypatch.setattr(frontend.requests, "request", boom)
    ui = _logged_in_offline(frontend)
    for res in (ask_stream(ui), login(ui, "hrag_key")):
        assert res.status_code == status
        assert res.get_json()["error"] == getattr(frontend, message_attr)
        assert "10.0.0.5" not in res.get_data(as_text=True)


def test_backend_dropping_mid_stream_ends_with_error_event(frontend, monkeypatch):
    class Broken:
        status_code = 200
        headers = {}

        def iter_content(self, chunk_size=None):
            yield b'event: token\ndata: {"text": "half"}\n\n'
            raise requests.exceptions.ChunkedEncodingError("connection reset")

        def close(self):
            pass

    monkeypatch.setattr(frontend.requests, "request", lambda *a, **k: Broken())
    res = ask_stream(_logged_in_offline(frontend))
    events = parse_sse(res.get_data(as_text=True))
    assert events == [("token", {"text": "half"}), ("error", {"message": frontend.STREAM_LOST})]


# --- hardening -----------------------------------------------------------------------


def test_post_without_csrf_header_is_refused(ui, make_key):
    key, _ = make_key(owner_id="alice")
    res = ui.post("/api/login", json={"api_key": key})
    assert res.status_code == 403
    assert ui.get("/api/session").get_json() == {"logged_in": False}


def test_session_cookie_is_hardened_and_never_contains_the_raw_key(client, monkeypatch, make_key):
    frontend = load_frontend(monkeypatch, FRONTEND_COOKIE_SECURE="true")
    monkeypatch.setattr(frontend.requests, "request", bridge_to(client))
    ui = frontend.app.test_client()
    key, _ = make_key(owner_id="alice")

    res = ui.post("/api/login", json={"api_key": key}, headers=CSRF, base_url="https://localhost")

    cookie = res.headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=Strict" in cookie
    value = cookie.split(";", 1)[0].split("=", 1)[1]
    payload = frontend.app.session_interface.get_signing_serializer(frontend.app).loads(value)
    assert key not in value and key not in json.dumps(payload)
    assert frontend._fernet.decrypt(payload["k"].encode()).decode() == key


def test_page_has_nonce_csp_and_no_inline_style_attributes(frontend):
    res = frontend.app.test_client().get("/")
    csp = res.headers["Content-Security-Policy"]
    nonce = csp.split("'nonce-", 1)[1].split("'", 1)[0]
    html = res.get_data(as_text=True)
    assert f'<script nonce="{nonce}">' in html and f'<style nonce="{nonce}">' in html
    assert "unsafe-inline" not in csp and "frame-ancestors 'none'" in csp
    assert ' style="' not in html  # would be blocked by the CSP
    assert frontend.app.test_client().get("/").headers["Content-Security-Policy"] != csp  # fresh nonce


def test_production_refuses_to_start_without_a_strong_secret(monkeypatch):
    with pytest.raises(RuntimeError, match="FRONTEND_SECRET_KEY"):
        load_frontend(monkeypatch, FRONTEND_SECRET_KEY="")
    with pytest.raises(RuntimeError):
        load_frontend(monkeypatch, FRONTEND_SECRET_KEY="short")
    assert load_frontend(monkeypatch, FRONTEND_SECRET_KEY="", APP_ENV="development").app is not None


def test_backend_me_endpoint(client, make_key):
    key, record = make_key(owner_id="alice", name="cli", scopes="ask")
    res = client.get("/me", headers={"X-API-Key": key})
    assert res.status_code == 200
    assert res.json() == {"owner_id": "alice", "name": "cli", "key_prefix": record.key_prefix, "scopes": ["ask"]}
    assert client.get("/me").status_code == 401
    inactive, _ = make_key(owner_id="bob", is_active=False)
    assert client.get("/me", headers={"X-API-Key": inactive}).status_code == 403


def test_backend_me_counts_toward_the_request_rate_limit(client, make_key):
    key, _ = make_key(owner_id="alice")
    statuses = [client.get("/me", headers={"X-API-Key": key}).status_code for _ in range(6)]
    assert statuses == [200] * 5 + [429]


def test_chat_log_records_ui_requests_under_the_users_key(logged_in_with_docs):
    llm.set_provider(llm.MockProvider())
    assert ask_stream(logged_in_with_docs).status_code == 200
    with db.get_session_factory()() as session:
        (log,) = session.scalars(select(db.ChatLog)).all()
    assert log.streamed is True

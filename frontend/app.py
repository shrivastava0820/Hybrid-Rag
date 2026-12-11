"""Flask frontend for the RAG service.

A thin UI over the FastAPI backend. Each user signs in with their OWN API key
(issued with `python src/auth.py create --owner ...`), so document isolation,
scopes and rate limits apply per person. There is no shared backend key.

- The key is checked against the backend's GET /me, then kept only in the
  session cookie, encrypted (Fernet) and signed; the cookie is HttpOnly,
  Secure and SameSite=Strict, and expires after FRONTEND_SESSION_HOURS.
- Answers stream from the backend's /ask/stream (Server-Sent Events) straight
  through to the browser.
- Backend errors keep their status code and message (401/403/413/422/429/503),
  so the UI can say what actually went wrong; only network failures become
  502/504.
"""

import base64
from datetime import timedelta
import hashlib
import logging
import os
import secrets

from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv
from flask import Flask, Response, g, jsonify, render_template, request, session, stream_with_context
import requests

load_dotenv()

logger = logging.getLogger("frontend")

BACKEND_URL = os.getenv("BACKEND_URL", "http://localhost:8000").rstrip("/")
APP_ENV = os.getenv("APP_ENV", "production").lower()
SECRET_KEY = os.getenv("FRONTEND_SECRET_KEY", "")
SESSION_HOURS = int(os.getenv("FRONTEND_SESSION_HOURS", "12"))
COOKIE_SECURE = os.getenv("FRONTEND_COOKIE_SECURE", "true").lower() == "true"
MIN_SECRET_LENGTH = 32
# Custom header required on every state-changing request: a cross-site page
# cannot set it without a CORS preflight, which this app never grants.
CSRF_HEADER = "X-Requested-With"
CSRF_VALUE = "hybrid-rag"
MAX_API_KEY_LENGTH = 200

# (connect, read) timeouts. Ingest embeds the whole PDF before replying.
ASK_TIMEOUT = (5, 120)
STREAM_TIMEOUT = (5, 300)
INGEST_TIMEOUT = (5, 300)
ME_TIMEOUT = (5, 15)

UNREACHABLE = "The backend is unreachable right now. Please try again shortly."
TIMED_OUT = "The backend took too long to respond. Please try again."
SESSION_EXPIRED = "Your session has expired or your API key is no longer valid. Please sign in again."
STREAM_LOST = "The connection to the backend was lost before the answer finished."


def _validate_secret() -> None:
    if len(SECRET_KEY) < MIN_SECRET_LENGTH:
        if APP_ENV == "production":
            raise RuntimeError(f"FRONTEND_SECRET_KEY must be set to at least {MIN_SECRET_LENGTH} random characters")
        logger.warning("FRONTEND_SECRET_KEY is missing or short; sessions are not secure (APP_ENV=%s)", APP_ENV)


_validate_secret()
_fernet = Fernet(
    base64.urlsafe_b64encode(hashlib.sha256(b"hybrid-rag-frontend-session:" + SECRET_KEY.encode()).digest())
)

app = Flask(__name__)
app.config.update(
    SECRET_KEY=SECRET_KEY or secrets.token_hex(32),
    SESSION_COOKIE_NAME="hrag_session",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=COOKIE_SECURE,
    SESSION_COOKIE_SAMESITE="Strict",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=SESSION_HOURS),
    MAX_CONTENT_LENGTH=25 * 1024 * 1024,  # matches nginx client_max_body_size
)


# --- session helpers ------------------------------------------------------------


def _store_key(raw_key: str, me: dict) -> None:
    session.clear()
    session.permanent = True
    session["k"] = _fernet.encrypt(raw_key.encode()).decode()
    session["owner_id"] = me.get("owner_id")
    session["name"] = me.get("name")
    session["scopes"] = me.get("scopes", [])


def _api_key() -> str | None:
    token = session.get("k")
    if not token:
        return None
    try:
        return _fernet.decrypt(token.encode(), ttl=SESSION_HOURS * 3600).decode()
    except InvalidToken:
        session.clear()
        return None


def _error(message: str, status: int, retry_after: str | None = None) -> Response:
    response = jsonify({"error": message})
    response.status_code = status
    if retry_after:
        response.headers["Retry-After"] = retry_after
    return response


def _backend_headers(api_key: str) -> dict[str, str]:
    headers = {"X-API-Key": api_key}
    request_id = request.headers.get("X-Request-ID")
    if request_id:
        headers["X-Request-ID"] = request_id[:64]
    return headers


def _backend_error(resp: requests.Response) -> Response:
    """Relay a backend error with its own status code and a readable message."""
    try:
        detail = resp.json().get("detail")
    except ValueError:
        detail = None
    if isinstance(detail, list):  # FastAPI validation errors (422)
        detail = "; ".join(
            f"{e.get('loc', ['?'])[-1]}: {e.get('msg', 'invalid')}" for e in detail if isinstance(e, dict)
        )
    if resp.status_code == 401:
        session.clear()
        detail = SESSION_EXPIRED
    if not isinstance(detail, str) or not detail:
        detail = f"The backend returned an error ({resp.status_code})."
    status = resp.status_code if 400 <= resp.status_code <= 599 else 502
    return _error(detail, status, resp.headers.get("Retry-After"))


def _call_backend(method: str, path: str, api_key: str, timeout, **kwargs) -> requests.Response | Response:
    """Return the backend response, or an error Response for network failures."""
    try:
        return requests.request(
            method, f"{BACKEND_URL}{path}", headers=_backend_headers(api_key), timeout=timeout, **kwargs
        )
    except requests.Timeout:
        logger.warning("backend %s %s timed out", method, path)
        return _error(TIMED_OUT, 504)
    except requests.RequestException as exc:
        logger.warning("backend %s %s failed: %s", method, path, type(exc).__name__)
        return _error(UNREACHABLE, 502)


# --- request guards and headers -------------------------------------------------


@app.before_request
def _guards():
    g.csp_nonce = secrets.token_urlsafe(16)
    if request.method == "POST" and request.headers.get(CSRF_HEADER) != CSRF_VALUE:
        return _error("Missing or invalid CSRF header.", 403)
    return None


@app.after_request
def _security_headers(response: Response) -> Response:
    nonce = getattr(g, "csp_nonce", "")
    response.headers["Content-Security-Policy"] = (
        f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
        "connect-src 'self'; img-src 'self' data:; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'"
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


# --- routes -------------------------------------------------------------------


@app.get("/health")
def health():
    """Liveness for the container HEALTHCHECK (the backend has its own /health)."""
    return jsonify({"status": "ok"})


@app.get("/")
def index():
    return render_template("index.html", csp_nonce=g.csp_nonce)


@app.get("/api/session")
def get_session():
    if _api_key() is None:
        return jsonify({"logged_in": False})
    return jsonify(
        {
            "logged_in": True,
            "owner_id": session.get("owner_id"),
            "name": session.get("name"),
            "scopes": session.get("scopes", []),
        }
    )


@app.post("/api/login")
def login():
    payload = request.get_json(silent=True) or {}
    raw_key = payload.get("api_key")
    if not isinstance(raw_key, str) or not raw_key.strip() or len(raw_key) > MAX_API_KEY_LENGTH:
        return _error("Enter your API key.", 400)
    raw_key = raw_key.strip()

    resp = _call_backend("GET", "/me", raw_key, ME_TIMEOUT)
    if isinstance(resp, Response):
        return resp
    if resp.status_code == 401:
        return _error("That API key is not valid.", 401)
    if resp.status_code != 200:
        return _backend_error(resp)

    me = resp.json()
    _store_key(raw_key, me)
    return jsonify({"logged_in": True, **{k: me.get(k) for k in ("owner_id", "name", "scopes")}})


@app.post("/api/logout")
def logout():
    session.clear()
    return "", 204


def _ask_payload() -> dict | Response:
    payload = request.get_json(silent=True) or {}
    question = payload.get("question")
    if not isinstance(question, str) or not question.strip():
        return _error("Question cannot be empty.", 400)
    return {
        "question": question.strip(),
        "mode": payload.get("mode", "hybrid"),
        "top_k": payload.get("top_k", 5),
    }


@app.post("/api/ask")
def ask():
    api_key = _api_key()
    if api_key is None:
        return _error(SESSION_EXPIRED, 401)
    body = _ask_payload()
    if isinstance(body, Response):
        return body

    resp = _call_backend("POST", "/ask", api_key, ASK_TIMEOUT, json=body)
    if isinstance(resp, Response):
        return resp
    if resp.status_code != 200:
        return _backend_error(resp)
    return jsonify(resp.json())


@app.post("/api/ask/stream")
def ask_stream():
    api_key = _api_key()
    if api_key is None:
        return _error(SESSION_EXPIRED, 401)
    body = _ask_payload()
    if isinstance(body, Response):
        return body

    resp = _call_backend("POST", "/ask/stream", api_key, STREAM_TIMEOUT, json=body, stream=True)
    if isinstance(resp, Response):
        return resp
    if resp.status_code != 200:
        # The backend reports auth, validation, rate-limit and LLM-availability
        # failures before streaming starts, so they arrive here as plain JSON.
        try:
            return _backend_error(resp)
        finally:
            resp.close()

    def relay():
        try:
            for chunk in resp.iter_content(chunk_size=None):
                if chunk:
                    yield chunk
        except requests.RequestException as exc:
            logger.warning("backend stream broke: %s", type(exc).__name__)
            yield f'event: error\ndata: {{"message": "{STREAM_LOST}"}}\n\n'.encode()
        finally:
            resp.close()

    headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    for name in ("X-RateLimit-Limit", "X-RateLimit-Remaining", "X-Request-ID"):
        if name in resp.headers:
            headers[name] = resp.headers[name]
    return Response(stream_with_context(relay()), mimetype="text/event-stream", headers=headers)


@app.post("/api/ingest")
def ingest():
    api_key = _api_key()
    if api_key is None:
        return _error(SESSION_EXPIRED, 401)
    if "file" not in request.files or not request.files["file"].filename:
        return _error("No file selected.", 400)

    upload = request.files["file"]
    resp = _call_backend(
        "POST",
        "/ingest",
        api_key,
        INGEST_TIMEOUT,
        files={"file": (upload.filename, upload.stream, upload.mimetype)},
    )
    if isinstance(resp, Response):
        return resp
    if resp.status_code != 200:
        return _backend_error(resp)
    return jsonify(resp.json())


@app.errorhandler(413)
def too_large(_exc):
    return _error("That file is too large (25 MB max).", 413)


if __name__ == "__main__":
    # Off by default: the Werkzeug debugger allows code execution and this binds 0.0.0.0.
    debug = os.getenv("FRONTEND_DEBUG", "false").lower() == "true"
    app.run(host="0.0.0.0", port=int(os.getenv("FRONTEND_PORT", "5000")), debug=debug)

"""API-key authentication, hashing, scope verification, and CLI management."""

import argparse
from collections.abc import Callable
import hashlib
import hmac
import re
import secrets

from fastapi import Depends, Header, HTTPException, Response, status
from sqlalchemy.orm import Session

import config
from db import ApiKey, get_db, get_session_factory, init_db
from rate_limit import enforce_rate_limit


def _get_hash_secret() -> bytes:
    secret = config.API_KEY_HASH_SECRET
    if not secret:
        raise RuntimeError("API_KEY_HASH_SECRET environment variable must be set")
    return secret.encode("utf-8")


def hash_api_key(raw_key: str) -> str:
    """Compute an HMAC-SHA256 digest of a raw API key."""
    return hmac.new(_get_hash_secret(), raw_key.encode("utf-8"), hashlib.sha256).hexdigest()


def generate_api_key() -> str:
    """Generate a high-entropy API key string."""
    return f"hrag_{secrets.token_urlsafe(32)}"


def create_api_key(
    db: Session,
    owner_id: str,
    name: str | None = None,
    scopes: str = "ingest,ask",
    rate_limit_per_minute: int | None = None,
    is_active: bool = True,
) -> tuple[str, ApiKey]:
    """Create, hash, and persist a new API key; returns (raw_key, db_record)."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", owner_id):
        raise ValueError("owner_id must match [A-Za-z0-9_-]{1,128}")
    raw_key = generate_api_key()
    record = ApiKey(
        key_hash=hash_api_key(raw_key),
        key_prefix=raw_key[:12],
        owner_id=owner_id,
        name=name,
        scopes=scopes,
        is_active=is_active,
        rate_limit_per_minute=rate_limit_per_minute,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return raw_key, record


def verify_api_key(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    db: Session = Depends(get_db),
) -> ApiKey:
    """Validate the X-API-Key header against hashed keys in the database."""
    if not x_api_key or not x_api_key.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing X-API-Key header",
            headers={"WWW-Authenticate": "ApiKey"},
        )

    digest = hash_api_key(x_api_key.strip())
    record = db.query(ApiKey).filter(ApiKey.key_hash == digest).first()
    if record is None or not hmac.compare_digest(record.key_hash, digest):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid API key",
            headers={"WWW-Authenticate": "ApiKey"},
        )

    if not record.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="API key is inactive",
        )

    return record


def require_scope(scope: str) -> Callable[..., ApiKey]:
    """Dependency factory enforcing key validity, scope, and per-key rate limits."""

    def _dependency(
        response: Response,
        api_key: ApiKey = Depends(verify_api_key),
    ) -> ApiKey:
        allowed_scopes = {s.strip() for s in api_key.scopes.split(",") if s.strip()}
        if scope not in allowed_scopes:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"API key lacks '{scope}' scope",
            )
        enforce_rate_limit(api_key, response)
        return api_key

    return _dependency


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Manage hashed API keys in the database")
    subparsers = parser.add_subparsers(dest="command", required=True)

    create_parser = subparsers.add_parser("create", help="Create a new API key")
    create_parser.add_argument("--owner", required=True, help="Owner ID for document isolation")
    create_parser.add_argument("--name", default=None, help="Optional human-readable label")
    create_parser.add_argument("--scopes", default="ingest,ask", help="Comma-separated scopes")
    create_parser.add_argument("--rate-limit", type=int, default=None, help="Per-minute request limit")

    revoke_parser = subparsers.add_parser("revoke", help="Revoke an existing API key by ID")
    revoke_parser.add_argument("--id", type=int, required=True, help="Key record ID")

    args = parser.parse_args()
    init_db()
    SessionLocal = get_session_factory()
    with SessionLocal() as session:
        if args.command == "create":
            raw, rec = create_api_key(
                session,
                owner_id=args.owner,
                name=args.name,
                scopes=args.scopes,
                rate_limit_per_minute=args.rate_limit,
            )
            print(f"Created key id={rec.id} owner_id={rec.owner_id} prefix={rec.key_prefix}")
            print(f"X-API-Key: {raw}")
        elif args.command == "revoke":
            rec = session.get(ApiKey, args.id)
            if rec is None:
                raise SystemExit(f"Key id={args.id} not found")
            rec.is_active = False
            session.commit()
            print(f"Revoked key id={rec.id} owner_id={rec.owner_id}")

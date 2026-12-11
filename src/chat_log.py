"""Chat history persistence (chat_logs table).

Logging is best-effort: a database hiccup while recording history must never
turn a successful answer into an error, so failures are logged and swallowed.
"""

import logging

import db
from db import ChatLog

logger = logging.getLogger("rag.chat_log")


def record(
    *,
    api_key_id: int | None,
    owner_id: str,
    question: str,
    answer: str | None,
    mode: str,
    top_k: int,
    source_chunk_ids: list[str],
    status: str,
    streamed: bool,
    latency_ms: float | None,
) -> None:
    try:
        with db.get_session_factory()() as session, session.begin():
            session.add(
                ChatLog(
                    api_key_id=api_key_id,
                    owner_id=owner_id,
                    question=question,
                    answer=answer,
                    mode=mode,
                    top_k=top_k,
                    source_chunk_ids=list(source_chunk_ids),
                    status=status,
                    streamed=streamed,
                    latency_ms=latency_ms,
                )
            )
    except Exception:  # noqa: BLE001 - history must never break answering
        logger.exception("Failed to record chat log")

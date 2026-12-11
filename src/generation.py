"""Answer generation.

Combines a user query with retrieved chunks into a prompt and calls the
Google Gemini API (generateContent REST endpoint) to produce the final
answer. Retrieval (vector or hybrid) is deliberately out of scope here —
this module's only job is context + question -> answer.
"""

import requests

import config

PROMPT_TEMPLATE = """Answer the question using only the context below. \
If the context doesn't contain the answer, say you don't know.

Context:
{context}

Question: {question}

Answer:"""


class GenerationError(RuntimeError):
    """Raised when an answer cannot be generated (missing key, API/network error, bad response)."""


def build_prompt(question: str, chunks: list[dict]) -> str:
    context = "\n\n".join(
        f"[{i + 1}] (source: {chunk['source']}, page {chunk['page_number']})\n{chunk['text']}"
        for i, chunk in enumerate(chunks)
    )
    return PROMPT_TEMPLATE.format(context=context, question=question)


def generate_answer(question: str, chunks: list[dict]) -> str:
    """Call Gemini and return its answer text.

    Raises GenerationError for every failure mode so callers (main.py's
    /ask handler) can keep retrieval results usable when generation fails.
    The API key is sent in the x-goog-api-key header, never in the URL, so
    it cannot leak through exception messages that include the request URL.
    """
    if not config.GEMINI_API_KEY:
        raise GenerationError("GEMINI_API_KEY is not configured")

    prompt = build_prompt(question, chunks)
    url = f"{config.GEMINI_BASE_URL.rstrip('/')}/models/{config.GEMINI_MODEL}:generateContent"

    try:
        response = requests.post(
            url,
            headers={"x-goog-api-key": config.GEMINI_API_KEY, "Content-Type": "application/json"},
            json={"contents": [{"role": "user", "parts": [{"text": prompt}]}]},
            timeout=config.GEMINI_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        data = response.json()
    except requests.RequestException as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        raise GenerationError(f"Gemini request failed (status={status})") from exc
    except ValueError as exc:
        raise GenerationError("Gemini returned a non-JSON response") from exc

    try:
        parts = data["candidates"][0]["content"]["parts"]
        text = "".join(part.get("text", "") for part in parts).strip()
    except (KeyError, IndexError, TypeError) as exc:
        # e.g. the prompt was blocked by safety filters: no candidates returned.
        block_reason = (data.get("promptFeedback") or {}).get("blockReason") if isinstance(data, dict) else None
        raise GenerationError(f"Gemini returned no answer (blockReason={block_reason})") from exc

    if not text:
        raise GenerationError("Gemini returned an empty answer")
    return text

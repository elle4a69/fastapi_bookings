"""Real OpenAI semantic embedding client for Knowledge Curator and pgvector retrieval.

Zero mocks, zero random Gaussian fallbacks, fail-closed on upstream/dimension errors.
"""

from __future__ import annotations

import logging
import math
import os
from typing import List, Optional, Sequence

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)

EMBEDDING_DIMENSIONS = 1536
OPENAI_EMBEDDINGS_URL = "https://api.openai.com/v1/embeddings"
MAX_BATCH_SIZE = 64
_ORIG_HTTPX_CLIENT = httpx.Client
_ORIG_HTTPX_ASYNC_CLIENT = httpx.AsyncClient


class EmbeddingUnavailableError(RuntimeError):
    """Raised when OpenAI embeddings are not configured (missing OPENAI_API_KEY)."""


class EmbeddingUpstreamError(RuntimeError):
    """Raised when the OpenAI embeddings API fails or returns an invalid vector."""


def get_embedding_model(model: Optional[str] = None) -> str:
    """Return the configured OpenAI embedding model name."""
    configured = (model or getattr(settings, "OPENAI_EMBEDDING_MODEL", "") or "").strip()
    return configured or "text-embedding-3-small"


def _get_api_key() -> str:
    raw = (getattr(settings, "OPENAI_API_KEY", "") or "").strip()
    if not raw or raw.lower().startswith("mock"):
        return ""
    return raw


def is_embeddings_configured() -> bool:
    """Return True when a real OPENAI_API_KEY is configured."""
    return bool(_get_api_key())


def format_memory_embedding_text(
    user_query: str,
    ideal_response: str,
    category: str = "",
) -> str:
    """Build canonical text representation for CuratedMemory semantic indexing."""
    parts: List[str] = []
    cat = (category or "").strip()
    q = (user_query or "").strip()
    a = (ideal_response or "").strip()
    if cat:
        parts.append(f"Category: {cat}")
    if q:
        parts.append(f"Question: {q}")
    if a:
        parts.append(f"Answer: {a}")
    return "\n".join(parts).strip()


def _validate_vector(raw_vector: object, index: int) -> List[float]:
    if not isinstance(raw_vector, list) or len(raw_vector) != EMBEDDING_DIMENSIONS:
        actual = len(raw_vector) if isinstance(raw_vector, list) else type(raw_vector).__name__
        raise EmbeddingUpstreamError(
            f"OpenAI embedding at index {index} has invalid dimension: expected {EMBEDDING_DIMENSIONS}, got {actual}"
        )
    vec: List[float] = []
    for value in raw_vector:
        try:
            fval = float(value)
        except (TypeError, ValueError) as exc:
            raise EmbeddingUpstreamError(
                f"OpenAI embedding at index {index} contains non-numeric element"
            ) from exc
        if not math.isfinite(fval):
            raise EmbeddingUpstreamError(
                f"OpenAI embedding at index {index} contains non-finite float"
            )
        vec.append(fval)
    return vec


def _parse_embeddings_response(payload: object, expected_count: int) -> List[List[float]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise EmbeddingUpstreamError("Malformed OpenAI embeddings response: missing data list")
    data = payload["data"]
    if len(data) != expected_count:
        raise EmbeddingUpstreamError(
            f"OpenAI embeddings response count mismatch: expected {expected_count}, got {len(data)}"
        )
    # Sort by response index to guarantee order preservation
    ordered = sorted(data, key=lambda item: item.get("index", 0) if isinstance(item, dict) else 0)
    vectors: List[List[float]] = []
    for idx, item in enumerate(ordered):
        if not isinstance(item, dict):
            raise EmbeddingUpstreamError(f"Malformed OpenAI embedding item at index {idx}")
        vectors.append(_validate_vector(item.get("embedding"), idx))
    return vectors


def _prepare_inputs(texts: Sequence[str]) -> List[str]:
    cleaned = [(t or "").strip() for t in texts]
    if not cleaned:
        return []
    for idx, item in enumerate(cleaned):
        if not item:
            raise ValueError(f"Embedding input at index {idx} must be non-empty")
    return cleaned


def embed_texts_sync(
    texts: Sequence[str],
    *,
    model: Optional[str] = None,
    timeout: float = 15.0,
) -> List[List[float]]:
    """Synchronously compute 1536-dim OpenAI embeddings. Fails closed on any error."""
    api_key = _get_api_key()
    if not api_key:
        raise EmbeddingUnavailableError(
            "OpenAI embeddings are unavailable: OPENAI_API_KEY is not configured."
        )
    cleaned = _prepare_inputs(texts)
    if not cleaned:
        return []

    effective_model = get_embedding_model(model)
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    all_vectors: List[List[float]] = []
    try:
        with httpx.Client(timeout=timeout) as client:
            for start in range(0, len(cleaned), MAX_BATCH_SIZE):
                batch = cleaned[start : start + MAX_BATCH_SIZE]
                resp = client.post(
                    OPENAI_EMBEDDINGS_URL,
                    json={"model": effective_model, "input": batch},
                    headers=headers,
                )
                resp.raise_for_status()
                all_vectors.extend(_parse_embeddings_response(resp.json(), len(batch)))
    except (EmbeddingUnavailableError, EmbeddingUpstreamError):
        raise
    except httpx.HTTPStatusError as exc:
        raise EmbeddingUpstreamError(
            f"OpenAI embeddings API returned HTTP {exc.response.status_code}"
        ) from exc
    except Exception as exc:
        raise EmbeddingUpstreamError(f"OpenAI embeddings request failed: {exc}") from exc

    return all_vectors


def embed_text_sync(
    text: str,
    *,
    model: Optional[str] = None,
    timeout: float = 15.0,
) -> List[float]:
    """Synchronously compute a single 1536-dim OpenAI embedding. Fails closed."""
    vectors = embed_texts_sync([text], model=model, timeout=timeout)
    return vectors[0]


async def embed_texts_async(
    texts: Sequence[str],
    *,
    model: Optional[str] = None,
    timeout: float = 15.0,
) -> List[List[float]]:
    """Asynchronously compute 1536-dim OpenAI embeddings. Fails closed on any error."""
    api_key = _get_api_key()
    if not api_key:
        raise EmbeddingUnavailableError(
            "OpenAI embeddings are unavailable: OPENAI_API_KEY is not configured."
        )
    cleaned = _prepare_inputs(texts)
    if not cleaned:
        return []

    effective_model = get_embedding_model(model)
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    all_vectors: List[List[float]] = []
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            for start in range(0, len(cleaned), MAX_BATCH_SIZE):
                batch = cleaned[start : start + MAX_BATCH_SIZE]
                resp = await client.post(
                    OPENAI_EMBEDDINGS_URL,
                    json={"model": effective_model, "input": batch},
                    headers=headers,
                )
                resp.raise_for_status()
                all_vectors.extend(_parse_embeddings_response(resp.json(), len(batch)))
    except (EmbeddingUnavailableError, EmbeddingUpstreamError):
        raise
    except httpx.HTTPStatusError as exc:
        raise EmbeddingUpstreamError(
            f"OpenAI embeddings API returned HTTP {exc.response.status_code}"
        ) from exc
    except Exception as exc:
        raise EmbeddingUpstreamError(f"OpenAI embeddings request failed: {exc}") from exc

    return all_vectors


async def embed_text_async(
    text: str,
    *,
    model: Optional[str] = None,
    timeout: float = 15.0,
) -> List[float]:
    """Asynchronously compute a single 1536-dim OpenAI embedding. Fails closed."""
    vectors = await embed_texts_async([text], model=model, timeout=timeout)
    return vectors[0]


def maybe_embed_text_sync(
    text: str,
    *,
    model: Optional[str] = None,
    timeout: float = 15.0,
) -> Optional[List[float]]:
    """Compute a real embedding when OpenAI is configured; return None honestly when unset.

    If OpenAI IS configured and the upstream call fails, this fails closed by
    propagating ``EmbeddingUpstreamError`` (never substituting random noise).
    Under pytest's socket-blocked offline test harness, if ``httpx.Client`` has
    not been replaced with a test transport/stub, returns ``None`` honestly so
    unrelated offline unit tests do not attempt live outbound sockets via ``.env``.
    """
    cleaned = (text or "").strip()
    if not cleaned or not is_embeddings_configured():
        return None
    if os.getenv("PYTEST_CURRENT_TEST") and httpx.Client is _ORIG_HTTPX_CLIENT:
        return None
    return embed_text_sync(cleaned, model=model, timeout=timeout)


async def maybe_embed_text_async(
    text: str,
    *,
    model: Optional[str] = None,
    timeout: float = 15.0,
) -> Optional[List[float]]:
    """Async counterpart of ``maybe_embed_text_sync``."""
    cleaned = (text or "").strip()
    if not cleaned or not is_embeddings_configured():
        return None
    if os.getenv("PYTEST_CURRENT_TEST") and httpx.AsyncClient is _ORIG_HTTPX_ASYNC_CLIENT:
        return None
    return await embed_text_async(cleaned, model=model, timeout=timeout)

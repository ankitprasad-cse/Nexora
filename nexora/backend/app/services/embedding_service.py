"""Server-side Google Gemini Embedding 2 client producing L2-normalized 1536-dim vectors.

Uses the unified ``google-genai`` SDK exclusively (never legacy ``google-generativeai``).
Supports both Phase 8 batched document embeddings (``RETRIEVAL_DOCUMENT``) and Phase 9
single-query embeddings (``RETRIEVAL_QUERY``) inside the exact same L2-normalized
1,536-dimension space.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Sequence
from typing import Any

from app.core.config import Settings
from app.services.base import BaseService
from app.services.document_parser import IngestionError
from app.services.gemini_core import (
    GeminiServiceError,
    classify_gemini_error,
    create_gemini_client,
    status_code_for_gemini_error_code,
)

logger = logging.getLogger("nexora.embeddings")


class LeaseLostError(Exception):
    """Raised when a worker detects that its database lease expired or was reassigned."""


def l2_normalize_vector(raw: Sequence[float], *, expected_dim: int) -> list[float]:
    """Validate dimension/finiteness and return an L2 unit-normalized float vector."""
    if len(raw) != expected_dim:
        raise IngestionError(
            f"Embedding dimension mismatch: expected {expected_dim}, got {len(raw)}.",
            code="EMBEDDING_DIMENSION_MISMATCH",
            retryable=False,
        )
    vec = [float(v) for v in raw]
    if not all(math.isfinite(v) for v in vec):
        raise IngestionError(
            "Embedding provider returned non-finite numeric values.",
            code="EMBEDDING_INVALID_VALUES",
            retryable=False,
        )
    norm = math.sqrt(sum(v * v for v in vec))
    if norm == 0.0:
        raise IngestionError(
            "Embedding provider returned a zero-length vector.",
            code="EMBEDDING_INVALID_VALUES",
            retryable=False,
        )
    return [v / norm for v in vec]


def classify_embedding_error(exc: Exception) -> IngestionError:
    """Classify provider exceptions into Phase 8 retryable vs permanent IngestionError."""
    if isinstance(exc, IngestionError):
        return exc

    mapped = classify_gemini_error(exc, operation="Gemini Embedding API")
    return IngestionError(
        mapped.message,
        code=mapped.code,
        retryable=mapped.retryable,
    )


class GeminiEmbeddingService(BaseService):
    """Wrapper around ``gemini-embedding-2`` with 1536-dim truncation + L2 normalization."""

    def __init__(self, settings: Settings | None = None, client: Any | None = None) -> None:
        super().__init__(settings)
        self._client_override = client

    def _get_client(self) -> Any:
        if self._client_override is not None:
            return self._client_override
        try:
            return create_gemini_client(
                self.settings,
                timeout_seconds=self.settings.ingestion_embedding_timeout_seconds,
            )
        except GeminiServiceError as exc:
            raise IngestionError(
                exc.message,
                code=exc.code,
                retryable=exc.retryable,
            ) from exc

    def _embed_batch(
        self,
        client: Any,
        texts: Sequence[str],
        *,
        task_type: str,
    ) -> list[list[float]]:
        if self._client_override is not None:
            response = client.models.embed_content(
                model=self.settings.gemini_embedding_model,
                contents=list(texts),
                config={
                    "output_dimensionality": self.settings.embedding_dimensions,
                    "task_type": task_type,
                },
            )
        else:
            from google.genai import types  # type: ignore[import-not-found]

            response = client.models.embed_content(
                model=self.settings.gemini_embedding_model,
                contents=list(texts),
                config=types.EmbedContentConfig(
                    output_dimensionality=self.settings.embedding_dimensions,
                    task_type=task_type,
                ),
            )

        embeddings = getattr(response, "embeddings", None)
        if not embeddings or len(embeddings) != len(texts):
            raise IngestionError(
                "Gemini Embedding API returned an unexpected number of vectors.",
                code="EMBEDDING_COUNT_MISMATCH",
                retryable=False,
            )
        return [
            l2_normalize_vector(
                emb.values,
                expected_dim=self.settings.embedding_dimensions,
            )
            for emb in embeddings
        ]

    def embed_documents(
        self,
        texts: Sequence[str],
        *,
        should_abort: Callable[[], bool] | None = None,
    ) -> list[list[float]]:
        """Embed document chunks in bounded batches, aborting immediately on lease loss."""
        if not texts:
            return []

        if should_abort and should_abort():
            raise LeaseLostError("Worker lease was lost before embedding began.")

        client = self._get_client()
        batch_size = self.settings.ingestion_embedding_batch_size
        results: list[list[float]] = []

        for start in range(0, len(texts), batch_size):
            if should_abort and should_abort():
                raise LeaseLostError("Worker lease was lost before embedding batch.")
            batch = texts[start : start + batch_size]
            try:
                vectors = self._embed_batch(client, batch, task_type="RETRIEVAL_DOCUMENT")
            except LeaseLostError:
                raise
            except Exception as exc:
                raise classify_embedding_error(exc) from exc

            if should_abort and should_abort():
                raise LeaseLostError("Worker lease was lost during embedding batch.")
            results.extend(vectors)

        return results

    def embed_query(self, query: str) -> list[float]:
        """Embed a single search/chat query for pgvector retrieval (RETRIEVAL_QUERY)."""
        cleaned = query.strip()
        if not cleaned:
            raise GeminiServiceError(
                "Search query text cannot be empty.",
                code="GEMINI_INVALID_INPUT",
                status_code=400,
                retryable=False,
            )
        if len(cleaned) > self.settings.gemini_max_query_chars:
            raise GeminiServiceError(
                f"Search query exceeds maximum length of {self.settings.gemini_max_query_chars} "
                "characters.",
                code="GEMINI_INVALID_INPUT",
                status_code=400,
                retryable=False,
            )

        try:
            client = self._get_client()
            vectors = self._embed_batch(client, [cleaned], task_type="RETRIEVAL_QUERY")
        except GeminiServiceError:
            raise
        except IngestionError as exc:
            if isinstance(exc.__cause__, GeminiServiceError):
                raise exc.__cause__ from exc
            mapped_status = status_code_for_gemini_error_code(exc.code, default=502)
            raise GeminiServiceError(
                exc.message,
                code=exc.code,
                status_code=mapped_status,
                retryable=exc.retryable,
            ) from exc
        except Exception as exc:
            raise classify_gemini_error(
                exc,
                model=self.settings.gemini_embedding_model,
                operation="Gemini Embedding API",
            ) from exc

        return vectors[0]

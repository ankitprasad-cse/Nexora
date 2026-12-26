"""Strict Pydantic v2 schemas for workspace-scoped semantic, keyword, and hybrid search."""

from __future__ import annotations

import math
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.enums import DocumentFormat

MatchType = Literal["semantic", "keyword", "hybrid"]


def _dedupe_uuids(values: list[uuid.UUID] | None) -> list[uuid.UUID] | None:
    if values is None:
        return None
    seen: set[uuid.UUID] = set()
    unique: list[uuid.UUID] = []
    for item in values:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique or None


class SemanticSearchRequest(BaseModel):
    """Filterable semantic search request scoped exclusively by the URL ``workspace_id``.

    Supplying ``workspace_id`` or any unknown field in the body is rejected (``extra="forbid"``).
    """

    model_config = ConfigDict(extra="forbid")

    query: str = Field(..., min_length=1, max_length=4000)
    collection_id: uuid.UUID | None = None
    document_ids: list[uuid.UUID] | None = Field(default=None, max_length=50)
    format: DocumentFormat | None = None
    tag_ids: list[uuid.UUID] | None = Field(default=None, max_length=20)
    min_similarity: float | None = Field(default=None, ge=0.0, le=1.0)
    limit: int | None = Field(default=None, ge=1, le=50)
    offset: int = Field(default=0, ge=0, le=200)

    @field_validator("query")
    @classmethod
    def validate_query(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Search query cannot be blank.")
        return cleaned

    @field_validator("min_similarity")
    @classmethod
    def validate_finite_similarity(cls, value: float | None) -> float | None:
        if value is None:
            return None
        if not math.isfinite(value):
            raise ValueError("min_similarity must be a finite number.")
        return value

    @field_validator("document_ids", "tag_ids")
    @classmethod
    def dedupe_ids(cls, value: list[uuid.UUID] | None) -> list[uuid.UUID] | None:
        return _dedupe_uuids(value)


class HybridSearchRequest(SemanticSearchRequest):
    """Filterable hybrid search request combining pgvector semantic + PostgreSQL FTS via RRF."""


class RetrievalResultItem(BaseModel):
    """Safe chunk hit with honest semantic, keyword, and fusion ranking provenance."""

    chunk_id: uuid.UUID
    document_id: uuid.UUID
    document_title: str
    collection_id: uuid.UUID | None = None
    format: DocumentFormat
    chunk_index: int
    page_or_slide_number: int | None = None
    heading_path: str | None = None
    snippet: str
    score: float = Field(..., ge=0.0, le=1.0)
    semantic_score: float | None = Field(default=None, ge=0.0, le=1.0)
    keyword_score: float | None = Field(default=None, ge=0.0, le=1.0)
    semantic_rank: int | None = Field(default=None, ge=1)
    keyword_rank: int | None = Field(default=None, ge=1)
    match_type: MatchType


class RetrievalSearchResponse(BaseModel):
    """Envelope returned by semantic, keyword, and hybrid workspace search endpoints."""

    mode: MatchType
    workspace_id: uuid.UUID
    query: str
    total_returned: int
    limit: int
    offset: int
    min_similarity_applied: float | None = None
    rrf_k: int | None = None
    results: list[RetrievalResultItem]


class TagResponse(BaseModel):
    """Workspace-scoped document tag returned for search filter selection."""

    id: uuid.UUID
    workspace_id: uuid.UUID
    name: str

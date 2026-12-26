"""Pydantic v2 request and response contracts for Phase 15 Knowledge Graph APIs."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import GraphNodeType

EdgeProvenanceStatus = Literal["verified", "legacy_unverified"]
GraphExcerptType = Literal["verbatim_quote", "server_excerpt"]
DocumentGraphStatus = Literal["none", "indexed", "stale", "failed"]


class GraphNodeResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workspace_id: uuid.UUID
    type: GraphNodeType
    label: str
    normalized_label: str
    description: str | None = None
    document_id: uuid.UUID | None = None
    mention_count: int = 0
    document_count: int = 0


class GraphEdgeResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workspace_id: uuid.UUID
    source_node_id: uuid.UUID
    target_node_id: uuid.UUID
    relation: str
    weight: float
    confidence: float | None = None
    provenance_status: EdgeProvenanceStatus
    evidence_count: int = 0
    document_count: int = 0


class GraphPayloadResponse(BaseModel):
    workspace_id: uuid.UUID
    nodes: list[GraphNodeResponse]
    edges: list[GraphEdgeResponse]
    total_nodes: int
    total_edges: int
    verified_edge_count: int
    legacy_edge_count: int
    truncated: bool
    available_relations: list[str]
    counts_by_type: dict[str, int]


class NodeMentionResponse(BaseModel):
    id: uuid.UUID
    node_id: uuid.UUID
    document_id: uuid.UUID
    document_title: str
    chunk_id: uuid.UUID
    chunk_index: int
    page_or_slide_number: int | None = None
    heading_path: str | None = None
    excerpt: str
    excerpt_type: GraphExcerptType
    confidence: float
    source_sha256: str | None = None


class EdgeEvidenceResponse(BaseModel):
    id: uuid.UUID
    edge_id: uuid.UUID
    document_id: uuid.UUID
    document_title: str
    chunk_id: uuid.UUID
    chunk_index: int
    page_or_slide_number: int | None = None
    heading_path: str | None = None
    excerpt: str
    excerpt_type: GraphExcerptType
    confidence: float
    source_sha256: str | None = None


class GraphNodeDetailResponse(BaseModel):
    node: GraphNodeResponse
    connected_edges: list[GraphEdgeResponse]
    neighbors: list[GraphNodeResponse]
    edges_truncated: bool
    mentions: list[NodeMentionResponse]
    mentions_total: int
    mentions_limit: int
    mentions_offset: int


class GraphEdgeDetailResponse(BaseModel):
    edge: GraphEdgeResponse
    source_node: GraphNodeResponse
    target_node: GraphNodeResponse
    evidence: list[EdgeEvidenceResponse]
    evidence_total: int
    evidence_limit: int
    evidence_offset: int


class DocumentGraphStatusItem(BaseModel):
    document_id: uuid.UUID
    title: str
    processing_status: str
    indexed_sha256: str | None = None
    graph_status: DocumentGraphStatus
    graph_indexed_sha256: str | None = None
    graph_extracted_at: datetime | None = None
    graph_last_error: str | None = None
    is_stale: bool
    mention_count: int
    edge_evidence_count: int


class DocumentGraphStatusListResponse(BaseModel):
    workspace_id: uuid.UUID
    documents: list[DocumentGraphStatusItem]


class GraphExtractRequest(BaseModel):
    force: bool = False


class GraphExtractResponse(BaseModel):
    workspace_id: uuid.UUID
    document_id: uuid.UUID
    status: DocumentGraphStatus
    skipped: bool
    model: str | None = None
    source_sha256: str | None = None
    node_count: int = 0
    edge_count: int = 0
    mention_count: int = 0
    evidence_count: int = 0
    warnings: list[str] = Field(default_factory=list)

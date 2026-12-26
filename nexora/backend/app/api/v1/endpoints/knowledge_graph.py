"""Workspace-scoped Phase 15 Knowledge Graph API endpoints."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Query

from app.api.deps import (
    AiRateLimitDep,
    EditorAccessDep,
    GeneralRateLimitDep,
    KnowledgeGraphServiceDep,
    ViewerAccessDep,
)
from app.models.enums import GraphNodeType
from app.schemas.knowledge_graph import (
    DocumentGraphStatusListResponse,
    GraphEdgeDetailResponse,
    GraphExtractRequest,
    GraphExtractResponse,
    GraphNodeDetailResponse,
    GraphPayloadResponse,
)

router = APIRouter()


@router.get(
    "/workspaces/{workspace_id}/knowledge-graph",
    response_model=GraphPayloadResponse,
)
def get_workspace_knowledge_graph(
    access: ViewerAccessDep,
    _rate_limit: GeneralRateLimitDep,
    service: KnowledgeGraphServiceDep,
    document_id: uuid.UUID | None = Query(default=None),
    node_type: list[GraphNodeType] | None = Query(default=None),
    relation: str | None = Query(default=None, max_length=120),
    q: str | None = Query(default=None, max_length=200),
    include_documents: bool = Query(default=True),
    include_legacy: bool = Query(default=True),
    max_nodes: int = Query(default=100, ge=1, le=250),
    max_edges: int = Query(default=200, ge=1, le=500),
) -> GraphPayloadResponse:
    """Return filtered, capped knowledge graph nodes and edges for the workspace."""
    return service.get_graph(
        workspace_id=access.workspace_id,
        document_id=document_id,
        node_types=node_type or (),
        relation=relation,
        q=q,
        include_documents=include_documents,
        include_legacy=include_legacy,
        max_nodes=max_nodes,
        max_edges=max_edges,
    )


@router.get(
    "/workspaces/{workspace_id}/knowledge-graph/documents",
    response_model=DocumentGraphStatusListResponse,
)
def list_knowledge_graph_documents(
    access: ViewerAccessDep,
    _rate_limit: GeneralRateLimitDep,
    service: KnowledgeGraphServiceDep,
) -> DocumentGraphStatusListResponse:
    """List indexed workspace documents with their graph extraction freshness status."""
    return service.list_document_statuses(workspace_id=access.workspace_id)


@router.get(
    "/workspaces/{workspace_id}/knowledge-graph/nodes/{node_id}",
    response_model=GraphNodeDetailResponse,
)
def get_knowledge_graph_node(
    node_id: uuid.UUID,
    access: ViewerAccessDep,
    _rate_limit: GeneralRateLimitDep,
    service: KnowledgeGraphServiceDep,
    include_legacy: bool = Query(default=True),
    mentions_limit: int = Query(default=20, ge=1, le=100),
    mentions_offset: int = Query(default=0, ge=0),
) -> GraphNodeDetailResponse:
    """Return entity details, capped neighbors, and paginated chunk-level mentions."""
    return service.get_node_detail(
        workspace_id=access.workspace_id,
        node_id=node_id,
        include_legacy=include_legacy,
        mentions_limit=mentions_limit,
        mentions_offset=mentions_offset,
    )


@router.get(
    "/workspaces/{workspace_id}/knowledge-graph/edges/{edge_id}",
    response_model=GraphEdgeDetailResponse,
)
def get_knowledge_graph_edge(
    edge_id: uuid.UUID,
    access: ViewerAccessDep,
    _rate_limit: GeneralRateLimitDep,
    service: KnowledgeGraphServiceDep,
    evidence_limit: int = Query(default=20, ge=1, le=100),
    evidence_offset: int = Query(default=0, ge=0),
) -> GraphEdgeDetailResponse:
    """Return edge details and paginated chunk evidence (empty for legacy_unverified)."""
    return service.get_edge_detail(
        workspace_id=access.workspace_id,
        edge_id=edge_id,
        evidence_limit=evidence_limit,
        evidence_offset=evidence_offset,
    )


@router.post(
    "/workspaces/{workspace_id}/knowledge-graph/documents/{document_id}/extract",
    response_model=GraphExtractResponse,
)
def extract_document_knowledge_graph(
    document_id: uuid.UUID,
    payload: GraphExtractRequest,
    access: EditorAccessDep,
    _rate_limit: AiRateLimitDep,
    service: KnowledgeGraphServiceDep,
) -> GraphExtractResponse:
    """Synchronously extract or reprocess knowledge graph claims for an indexed document."""
    return service.extract_for_document(
        workspace_id=access.workspace_id,
        document_id=document_id,
        actor=access.user,
        force=payload.force,
    )

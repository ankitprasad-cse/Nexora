"""Central router aggregating all /api/v1 endpoints."""

from __future__ import annotations

from fastapi import APIRouter

from app.api.v1.endpoints import (
    ai,
    chat,
    collections,
    documents,
    health,
    invitations,
    knowledge_graph,
    search,
    study_tools,
    tags,
    users,
    webhooks,
    workspaces,
)

api_v1_router = APIRouter()
api_v1_router.include_router(health.router, tags=["health"])
api_v1_router.include_router(ai.router, tags=["ai"])
api_v1_router.include_router(users.router, tags=["users"])
api_v1_router.include_router(workspaces.router, tags=["workspaces"])
api_v1_router.include_router(collections.router, tags=["collections"])
api_v1_router.include_router(documents.router, tags=["documents"])
api_v1_router.include_router(search.router, tags=["search"])
api_v1_router.include_router(tags.router, tags=["tags"])
api_v1_router.include_router(chat.router, tags=["chat"])
api_v1_router.include_router(study_tools.router, tags=["ai"])
api_v1_router.include_router(knowledge_graph.router, tags=["knowledge-graph"])
api_v1_router.include_router(invitations.router, tags=["invitations"])
api_v1_router.include_router(webhooks.router, tags=["webhooks"])

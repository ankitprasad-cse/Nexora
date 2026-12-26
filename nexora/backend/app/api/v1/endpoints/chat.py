"""Workspace-scoped knowledge AI chat endpoints with citations and thread history."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Query, Response, status

from app.api.deps import (
    AiRateLimitDep,
    GeneralChatServiceDep,
    GeneralRateLimitDep,
    KnowledgeChatServiceDep,
    ViewerAccessDep,
)
from app.models.enums import ChatMode
from app.schemas.chat import (
    ChatMessageRequest,
    ChatTurnResponse,
    ConversationDetailResponse,
    ConversationResponse,
)

router = APIRouter(prefix="/workspaces/{workspace_id}/chat")


@router.post("", response_model=ChatTurnResponse)
def send_chat_message(
    access: ViewerAccessDep,
    _rate_limit: AiRateLimitDep,
    payload: ChatMessageRequest,
    chat_service: KnowledgeChatServiceDep,
    general_chat_service: GeneralChatServiceDep,
) -> ChatTurnResponse:
    """Dispatch knowledge chat to grounded RAG and general chat to isolated Gemini mode."""
    if payload.mode == ChatMode.GENERAL:
        return general_chat_service.send_message(
            workspace_id=access.workspace_id,
            actor=access.user,
            mode=payload.mode,
            message=payload.message,
            conversation_id=payload.conversation_id,
            scope_document_id=payload.scope_document_id,
            scope_collection_id=payload.scope_collection_id,
        )
    return chat_service.send_message(
        workspace_id=access.workspace_id,
        actor=access.user,
        mode=payload.mode,
        message=payload.message,
        conversation_id=payload.conversation_id,
        scope_document_id=payload.scope_document_id,
        scope_collection_id=payload.scope_collection_id,
    )


@router.get("/history", response_model=list[ConversationResponse])
def list_chat_history(
    access: ViewerAccessDep,
    _rate_limit: GeneralRateLimitDep,
    chat_service: KnowledgeChatServiceDep,
    mode: ChatMode | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> list[ConversationResponse]:
    """List only the authenticated user's conversations in the authorized workspace."""
    return chat_service.list_conversations(
        workspace_id=access.workspace_id,
        user_id=access.user.id,
        mode=mode,
        limit=limit,
        offset=offset,
    )


@router.get("/{conversation_id}", response_model=ConversationDetailResponse)
def get_chat_conversation(
    access: ViewerAccessDep,
    _rate_limit: GeneralRateLimitDep,
    conversation_id: uuid.UUID,
    chat_service: KnowledgeChatServiceDep,
) -> ConversationDetailResponse:
    """Load an owned conversation and its persisted messages and source snapshots."""
    return chat_service.get_conversation(
        workspace_id=access.workspace_id,
        user_id=access.user.id,
        conversation_id=conversation_id,
    )


@router.delete("/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_chat_conversation(
    access: ViewerAccessDep,
    _rate_limit: GeneralRateLimitDep,
    conversation_id: uuid.UUID,
    chat_service: KnowledgeChatServiceDep,
) -> Response:
    """Delete an owned conversation and its messages/citations transactionally."""
    chat_service.delete_conversation(
        workspace_id=access.workspace_id,
        user_id=access.user.id,
        conversation_id=conversation_id,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)

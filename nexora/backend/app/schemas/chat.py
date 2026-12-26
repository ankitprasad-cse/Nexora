"""Pydantic v2 request and response schemas for Phase 11 knowledge-based AI chat."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.enums import ChatMode, MessageRole
from app.services.rag_grounding import ExcerptType


class ChatMessageRequest(BaseModel):
    """Send a question to a workspace-scoped knowledge or isolated general chat thread.

    ``workspace_id`` and ``user_id`` are strictly forbidden here and derived
    exclusively from the authorized URL path and verified Clerk JWT.
    General chat requests cannot attach ``scope_document_id`` or ``scope_collection_id``.
    """

    model_config = ConfigDict(extra="forbid")

    mode: ChatMode = ChatMode.KNOWLEDGE
    message: str = Field(..., min_length=1, max_length=2000)
    conversation_id: uuid.UUID | None = None
    scope_document_id: uuid.UUID | None = None
    scope_collection_id: uuid.UUID | None = None

    @field_validator("message")
    @classmethod
    def _strip_non_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Message cannot be blank.")
        return cleaned

    @model_validator(mode="after")
    def _validate_scope(self) -> ChatMessageRequest:
        if self.mode == ChatMode.GENERAL and (
            self.scope_document_id is not None or self.scope_collection_id is not None
        ):
            raise ValueError("General AI Chat cannot be scoped to documents or collections.")
        if self.scope_document_id is not None and self.scope_collection_id is not None:
            raise ValueError("Provide at most one of scope_document_id or scope_collection_id.")
        return self


class MessageSourceResponse(BaseModel):
    """Verified citation linked to a workspace-authorized document chunk."""

    id: uuid.UUID
    document_id: uuid.UUID | None
    chunk_id: uuid.UUID | None
    document_title: str
    page_or_slide_number: int | None
    heading_path: str | None
    excerpt: str
    excerpt_type: ExcerptType
    similarity_score: float


class ChatMessageResponse(BaseModel):
    """Single user or assistant message in a conversation."""

    id: uuid.UUID
    conversation_id: uuid.UUID
    role: MessageRole
    content: str
    insufficient_evidence: bool
    sources: list[MessageSourceResponse]
    created_at: datetime


class ConversationResponse(BaseModel):
    """Workspace- and user-owned conversation metadata."""

    id: uuid.UUID
    workspace_id: uuid.UUID
    user_id: uuid.UUID
    mode: ChatMode
    scope_document_id: uuid.UUID | None
    scope_collection_id: uuid.UUID | None
    title: str
    created_at: datetime
    updated_at: datetime


class ChatTurnResponse(BaseModel):
    """Fresh turn response carrying live citation excerpt provenance."""

    conversation: ConversationResponse
    user_message: ChatMessageResponse
    assistant_message: ChatMessageResponse


class ConversationDetailResponse(BaseModel):
    """Historical conversation reload; stored sources are marked ``stored_snapshot``."""

    conversation: ConversationResponse
    messages: list[ChatMessageResponse]

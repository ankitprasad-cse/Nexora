"""Workspace-isolated knowledge chat service with citations and optimistic concurrency."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.exceptions import ConflictError, NexoraError, ResourceNotFoundError
from app.models.chat import Conversation, Message, MessageSource
from app.models.enums import ChatMode, DocumentUploadStatus, MessageRole, ProcessingStatus
from app.models.identity import User
from app.repositories.identity import ActivityLogRepository
from app.repositories.tenant import (
    CollectionRepository,
    ConversationRepository,
    DocumentRepository,
)
from app.schemas.chat import (
    ChatMessageResponse,
    ChatTurnResponse,
    ConversationDetailResponse,
    ConversationResponse,
    MessageSourceResponse,
)
from app.services.base import BaseService
from app.services.gemini_core import GeminiServiceError
from app.services.gemini_generation_service import GeminiGenerationService
from app.services.rag_grounding import (
    GROUNDED_RESPONSE_JSON_SCHEMA,
    INSUFFICIENT_EVIDENCE_MESSAGE,
    KNOWLEDGE_SYSTEM_INSTRUCTION,
    ExcerptType,
    HistoryTurn,
    VerifiedRagAnswer,
    advance_updated_at,
    build_rag_prompt,
    derive_conversation_title,
    sanitize_plain_text,
    select_and_label_sources,
    verify_grounded_response,
)
from app.services.retrieval_service import RetrievalService

logger = logging.getLogger("nexora.chat")


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _to_conversation_response(conv: Conversation) -> ConversationResponse:
    return ConversationResponse(
        id=conv.id,
        workspace_id=conv.workspace_id,
        user_id=conv.user_id,
        mode=conv.mode,
        scope_document_id=conv.scope_document_id,
        scope_collection_id=conv.scope_collection_id,
        title=conv.title,
        created_at=conv.created_at,
        updated_at=conv.updated_at,
    )


def _to_source_response(
    source: MessageSource,
    *,
    excerpt_type: ExcerptType,
) -> MessageSourceResponse:
    return MessageSourceResponse(
        id=source.id,
        document_id=source.document_id,
        chunk_id=source.chunk_id,
        document_title=source.document_title,
        page_or_slide_number=source.page_or_slide_number,
        heading_path=source.heading_path,
        excerpt=source.excerpt,
        excerpt_type=excerpt_type,
        similarity_score=source.similarity_score,
    )


def _to_message_response(
    msg: Message,
    sources: list[MessageSourceResponse],
) -> ChatMessageResponse:
    return ChatMessageResponse(
        id=msg.id,
        conversation_id=msg.conversation_id,
        role=msg.role,
        content=msg.content,
        insufficient_evidence=msg.insufficient_evidence,
        sources=sources,
        created_at=msg.created_at,
    )


class KnowledgeChatService(BaseService):
    """Coordinates grounded knowledge RAG chat, citations, and thread lifecycle.

    Concurrency & isolation invariants:
    - All conversations are strictly scoped to ``(workspace_id, user_id)``. Even workspace
      owners receive ``404`` when accessing another member's private thread.
    - External embedding and Gemini generation calls NEVER execute while holding DB locks.
    - Continuing an existing thread checks ``conversation.updated_at`` under ``FOR UPDATE``
      during the final write transaction; any concurrent turn triggers
      ``409 CONVERSATION_MODIFIED_RETRY`` with zero stale turns persisted.
    - ``mode="general"`` is handled exclusively by ``GeneralChatService``; passing it
      here raises ``409 CONVERSATION_MODE_MISMATCH``.
    - Raw questions, answers, document excerpts, and secrets are never logged.
    """

    def __init__(
        self,
        session: Session,
        retrieval_service: RetrievalService,
        generation_service: GeminiGenerationService,
        settings: Settings | None = None,
    ) -> None:
        super().__init__(settings)
        self.session = session
        self.retrieval = retrieval_service
        self.generation = generation_service
        self.conversations = ConversationRepository(session)
        self.documents = DocumentRepository(session)
        self.collections = CollectionRepository(session)
        self.audit = ActivityLogRepository(session)

    def _validate_message(self, message: str) -> str:
        cleaned = sanitize_plain_text(message)
        if not cleaned:
            raise NexoraError(
                "Chat message cannot be blank.",
                code="INVALID_CHAT_MESSAGE",
                status_code=422,
            )
        if len(cleaned) > self.settings.rag_chat_max_message_chars:
            raise NexoraError(
                f"Chat message exceeds maximum length of "
                f"{self.settings.rag_chat_max_message_chars} characters.",
                code="INVALID_CHAT_MESSAGE",
                status_code=422,
            )
        return cleaned

    def _validate_scope(
        self,
        *,
        workspace_id: uuid.UUID,
        scope_document_id: uuid.UUID | None,
        scope_collection_id: uuid.UUID | None,
    ) -> None:
        if scope_document_id is not None:
            doc = self.documents.get_in_workspace(
                scope_document_id,
                workspace_id=workspace_id,
            )
            if doc is None:
                raise ResourceNotFoundError("Scoped document was not found in this workspace.")
            is_ready = (
                doc.upload_status == DocumentUploadStatus.UPLOADED
                and bool(doc.storage_verified)
                and doc.processing_status == ProcessingStatus.INDEXED
            )
            if not is_ready:
                raise ConflictError(
                    "The selected document is not indexed yet.",
                    code="DOCUMENT_NOT_INDEXED",
                )

        if scope_collection_id is not None and not self.collections.exists_in_workspace(
            collection_id=scope_collection_id,
            workspace_id=workspace_id,
        ):
            raise ResourceNotFoundError("Scoped collection was not found in this workspace.")

    def _release_read_transaction(self) -> None:
        """Close any active read transaction before calling external APIs."""
        self.session.rollback()

    def send_message(
        self,
        *,
        workspace_id: uuid.UUID,
        actor: User,
        mode: ChatMode,
        message: str,
        conversation_id: uuid.UUID | None = None,
        scope_document_id: uuid.UUID | None = None,
        scope_collection_id: uuid.UUID | None = None,
    ) -> ChatTurnResponse:
        if mode == ChatMode.GENERAL:
            raise ConflictError(
                "KnowledgeChatService handles only knowledge-mode conversations.",
                code="CONVERSATION_MODE_MISMATCH",
            )
        if scope_document_id is not None and scope_collection_id is not None:
            raise NexoraError(
                "Provide at most one of scope_document_id or scope_collection_id.",
                code="VALIDATION_ERROR",
                status_code=422,
            )

        cleaned_message = self._validate_message(message)
        actor_id = actor.id

        # Phase A: Short unlocked read snapshot. Copy plain values before rollback.
        expected_updated_at: datetime | None = None
        effective_doc_id = scope_document_id
        effective_col_id = scope_collection_id
        history_turns: list[HistoryTurn] = []

        if conversation_id is not None:
            existing = self.conversations.get_owned_in_workspace(
                conversation_id=conversation_id,
                workspace_id=workspace_id,
                user_id=actor_id,
                for_update=False,
            )
            if existing is None:
                raise ResourceNotFoundError("Conversation was not found in this workspace.")
            if existing.mode != ChatMode.KNOWLEDGE:
                raise ConflictError(
                    "This conversation does not support knowledge-grounded chat.",
                    code="CONVERSATION_MODE_MISMATCH",
                )
            if (
                scope_document_id is not None and scope_document_id != existing.scope_document_id
            ) or (
                scope_collection_id is not None
                and scope_collection_id != existing.scope_collection_id
            ):
                raise ConflictError(
                    "Cannot change the document or collection scope of an existing conversation.",
                    code="CONVERSATION_SCOPE_MISMATCH",
                )

            expected_updated_at = _to_utc(existing.updated_at)
            effective_doc_id = existing.scope_document_id
            effective_col_id = existing.scope_collection_id

            recent_messages = self.conversations.list_recent_messages_for_context(
                conversation_id=existing.id,
                workspace_id=workspace_id,
                max_messages=self.settings.rag_chat_max_history_turns * 2,
            )
            history_turns = [
                HistoryTurn(
                    role=msg.role.value,
                    content=msg.content,
                    insufficient_evidence=bool(msg.insufficient_evidence),
                )
                for msg in recent_messages
            ]

        self._validate_scope(
            workspace_id=workspace_id,
            scope_document_id=effective_doc_id,
            scope_collection_id=effective_col_id,
        )
        # Ensure zero DB transaction or row lock is held during external embedding/Gemini calls.
        self._release_read_transaction()

        # Phase B: Reuse Phase 10 hybrid retrieval (embedding errors propagate honestly).
        retrieved = self.retrieval.retrieve_chunks_for_rag(
            workspace_id=workspace_id,
            query=cleaned_message,
            collection_id=effective_col_id,
            document_ids=[effective_doc_id] if effective_doc_id is not None else None,
            top_k=self.settings.rag_chat_top_k,
        )
        # Release the retrieval read transaction before Gemini generation.
        self._release_read_transaction()

        sources = select_and_label_sources(
            retrieved,
            workspace_id=workspace_id,
            max_context_chars=self.settings.rag_chat_max_context_chars,
        )

        # Layer 1 insufficient-evidence guardrail: skip Gemini call on zero eligible evidence.
        if not sources:
            verified = VerifiedRagAnswer(
                answer=INSUFFICIENT_EVIDENCE_MESSAGE,
                insufficient_evidence=True,
                citations=[],
            )
        else:
            prompt = build_rag_prompt(
                question=cleaned_message,
                sources=sources,
                history=history_turns,
                max_history_turns=self.settings.rag_chat_max_history_turns,
            )
            gen_result = self.generation.generate_json(
                prompt,
                schema=GROUNDED_RESPONSE_JSON_SCHEMA,
                system_instruction=KNOWLEDGE_SYSTEM_INSTRUCTION,
                tier="default",
                store=False,
            )
            try:
                verified = verify_grounded_response(
                    gen_result.data,
                    sources=sources,
                    workspace_id=workspace_id,
                    question=cleaned_message,
                    excerpt_max_chars=self.settings.rag_chat_excerpt_max_chars,
                )
            except ValueError as exc:
                raise GeminiServiceError(
                    "Gemini returned a JSON response that violated the grounded chat schema.",
                    code="GEMINI_INVALID_OUTPUT",
                    status_code=502,
                    retryable=False,
                ) from exc

        # Phase C: Final short atomic write transaction with optimistic concurrency check.
        try:
            if conversation_id is not None:
                conv = self.conversations.get_owned_in_workspace(
                    conversation_id=conversation_id,
                    workspace_id=workspace_id,
                    user_id=actor_id,
                    for_update=True,
                )
                if conv is None:
                    raise ResourceNotFoundError("Conversation was not found in this workspace.")
                if expected_updated_at is None or _to_utc(conv.updated_at) != expected_updated_at:
                    self.session.rollback()
                    raise ConflictError(
                        "This conversation was updated by another request. Refresh and retry.",
                        code="CONVERSATION_MODIFIED_RETRY",
                    )
                conv.updated_at = advance_updated_at(conv.updated_at)
                turn_time = conv.updated_at
            else:
                turn_time = advance_updated_at(None)
                conv = Conversation(
                    workspace_id=workspace_id,
                    user_id=actor_id,
                    mode=ChatMode.KNOWLEDGE,
                    scope_document_id=effective_doc_id,
                    scope_collection_id=effective_col_id,
                    title=derive_conversation_title(cleaned_message),
                    created_at=turn_time,
                    updated_at=turn_time,
                )
                self.conversations.add(conv)

            user_msg = Message(
                conversation_id=conv.id,
                workspace_id=workspace_id,
                role=MessageRole.USER,
                content=cleaned_message,
                insufficient_evidence=False,
                created_at=turn_time,
                updated_at=turn_time,
            )
            assistant_time = advance_updated_at(turn_time)
            assistant_msg = Message(
                conversation_id=conv.id,
                workspace_id=workspace_id,
                role=MessageRole.ASSISTANT,
                content=verified.answer,
                insufficient_evidence=verified.insufficient_evidence,
                created_at=assistant_time,
                updated_at=assistant_time,
            )
            self.conversations.add_message(user_msg)
            self.conversations.add_message(assistant_msg)

            source_rows: list[MessageSource] = []
            live_excerpt_types: list[ExcerptType] = []
            for citation in verified.citations:
                source_rows.append(
                    MessageSource(
                        message_id=assistant_msg.id,
                        workspace_id=workspace_id,
                        document_id=citation.document_id,
                        chunk_id=citation.chunk_id,
                        document_title=citation.document_title,
                        page_or_slide_number=citation.page_or_slide_number,
                        heading_path=citation.heading_path,
                        excerpt=citation.excerpt,
                        similarity_score=citation.similarity_score,
                    )
                )
                live_excerpt_types.append(citation.excerpt_type)

            self.conversations.add_sources(source_rows)
            self.session.commit()

            conv_resp = _to_conversation_response(conv)
            user_resp = _to_message_response(user_msg, [])
            source_resps = [
                _to_source_response(row, excerpt_type=etype)
                for row, etype in zip(source_rows, live_excerpt_types, strict=True)
            ]
            assistant_resp = _to_message_response(assistant_msg, source_resps)
        except ConflictError:
            self.session.rollback()
            raise
        except ResourceNotFoundError:
            self.session.rollback()
            raise
        except Exception:
            self.session.rollback()
            raise

        logger.debug(
            "Knowledge chat turn persisted workspace=%s conversation=%s mode=%s "
            "retrieved=%d cited=%d insufficient_evidence=%s",
            workspace_id,
            conv_resp.id,
            ChatMode.KNOWLEDGE.value,
            len(sources),
            len(source_resps),
            verified.insufficient_evidence,
        )
        return ChatTurnResponse(
            conversation=conv_resp,
            user_message=user_resp,
            assistant_message=assistant_resp,
        )

    def list_conversations(
        self,
        *,
        workspace_id: uuid.UUID,
        user_id: uuid.UUID,
        mode: ChatMode | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ConversationResponse]:
        rows = self.conversations.list_for_user(
            workspace_id=workspace_id,
            user_id=user_id,
            mode=mode,
            limit=limit,
            offset=offset,
        )
        return [_to_conversation_response(conv) for conv in rows]

    def get_conversation(
        self,
        *,
        workspace_id: uuid.UUID,
        user_id: uuid.UUID,
        conversation_id: uuid.UUID,
    ) -> ConversationDetailResponse:
        conv = self.conversations.get_owned_in_workspace(
            conversation_id=conversation_id,
            workspace_id=workspace_id,
            user_id=user_id,
            for_update=False,
        )
        if conv is None:
            raise ResourceNotFoundError("Conversation was not found in this workspace.")

        messages = list(
            self.conversations.list_messages_for_conversation(
                conversation_id=conv.id,
                workspace_id=workspace_id,
            )
        )
        sources_by_msg = self.conversations.list_sources_for_messages(
            message_ids=[msg.id for msg in messages],
            workspace_id=workspace_id,
        )

        # Persisted rows have no excerpt_type column; report them honestly as stored snapshots.
        message_resps = [
            _to_message_response(
                msg,
                [
                    _to_source_response(src, excerpt_type="stored_snapshot")
                    for src in sources_by_msg.get(msg.id, [])
                ],
            )
            for msg in messages
        ]
        return ConversationDetailResponse(
            conversation=_to_conversation_response(conv),
            messages=message_resps,
        )

    def delete_conversation(
        self,
        *,
        workspace_id: uuid.UUID,
        user_id: uuid.UUID,
        conversation_id: uuid.UUID,
    ) -> None:
        """Delete an owned conversation and write its audit event atomically."""
        try:
            conv = self.conversations.get_owned_in_workspace(
                conversation_id=conversation_id,
                workspace_id=workspace_id,
                user_id=user_id,
                for_update=True,
            )
            if conv is None:
                raise ResourceNotFoundError("Conversation was not found in this workspace.")

            deleted_id = conv.id
            conv_mode = conv.mode.value
            self.audit.record(
                workspace_id=workspace_id,
                actor_user_id=user_id,
                action="conversation.deleted",
                resource_type="conversation",
                resource_id=deleted_id,
                metadata={"mode": conv_mode},
            )
            self.conversations.delete(conv)
            self.session.commit()
        except Exception:
            self.session.rollback()
            raise

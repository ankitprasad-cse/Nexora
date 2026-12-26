"""Isolated General AI Chat service with zero document retrieval or embedding access.

Structurally excludes ``RetrievalService``, ``GeminiEmbeddingService``,
``ChunkRepository``, ``DocumentRepository``, ``CollectionRepository``, and
``MessageSource`` so general chat can never read, search, or cite workspace documents.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.exceptions import ConflictError, NexoraError, ResourceNotFoundError
from app.models.chat import Conversation, Message
from app.models.enums import ChatMode, MessageRole
from app.models.identity import User
from app.repositories.tenant import ConversationRepository
from app.schemas.chat import (
    ChatMessageResponse,
    ChatTurnResponse,
    ConversationResponse,
)
from app.services.base import BaseService
from app.services.gemini_core import GeminiServiceError
from app.services.gemini_generation_service import GeminiGenerationService
from app.services.general_chat_prompt import (
    GENERAL_SYSTEM_INSTRUCTION,
    build_general_prompt,
    validate_general_answer,
)
from app.services.rag_grounding import (
    HistoryTurn,
    advance_updated_at,
    derive_conversation_title,
    sanitize_plain_text,
)

logger = logging.getLogger("nexora.general_chat")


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


def _to_message_response(msg: Message) -> ChatMessageResponse:
    return ChatMessageResponse(
        id=msg.id,
        conversation_id=msg.conversation_id,
        role=msg.role,
        content=msg.content,
        insufficient_evidence=False,
        sources=[],
        created_at=msg.created_at,
    )


class GeneralChatService(BaseService):
    """Handles workspace-authorized General AI Chat strictly isolated from documents.

    Isolation & concurrency invariants:
    - Never invokes retrieval, vector/keyword search, or embedding services.
    - Rejects ``scope_document_id`` / ``scope_collection_id`` with HTTP ``422``.
    - Scopes every thread strictly to ``(workspace_id, user_id, mode='general')``.
      Even workspace owners receive ``404`` for another member's private thread, and
      attempting to continue a ``knowledge`` thread returns ``409 CONVERSATION_MODE_MISMATCH``.
    - Releases all DB locks/transactions before calling Gemini Interactions API.
    - Verifies ``conversation.updated_at`` under ``FOR UPDATE`` during commit; any
      concurrent turn triggers ``409 CONVERSATION_MODIFIED_RETRY`` with zero stale writes.
    - Propagates deterministic Gemini errors with zero silent fallback and zero orphan rows.
    - Never logs raw user questions, model replies, prompts, or secrets.
    """

    def __init__(
        self,
        session: Session,
        generation_service: GeminiGenerationService,
        settings: Settings | None = None,
    ) -> None:
        super().__init__(settings)
        self.session = session
        self.generation = generation_service
        self.conversations = ConversationRepository(session)

    def _validate_message(self, message: str) -> str:
        cleaned = sanitize_plain_text(message)
        if not cleaned:
            raise NexoraError(
                "Chat message cannot be blank.",
                code="INVALID_CHAT_MESSAGE",
                status_code=422,
            )
        # Share chat message-length bound with Knowledge Chat for consistent UX/limits.
        if len(cleaned) > self.settings.rag_chat_max_message_chars:
            raise NexoraError(
                f"Chat message exceeds maximum length of "
                f"{self.settings.rag_chat_max_message_chars} characters.",
                code="INVALID_CHAT_MESSAGE",
                status_code=422,
            )
        return cleaned

    def _release_read_transaction(self) -> None:
        """Close any active read transaction before calling external Gemini APIs."""
        self.session.rollback()

    def send_message(
        self,
        *,
        workspace_id: uuid.UUID,
        actor: User,
        mode: ChatMode = ChatMode.GENERAL,
        message: str,
        conversation_id: uuid.UUID | None = None,
        scope_document_id: uuid.UUID | None = None,
        scope_collection_id: uuid.UUID | None = None,
    ) -> ChatTurnResponse:
        if mode != ChatMode.GENERAL:
            raise ConflictError(
                "GeneralChatService handles only general-mode conversations.",
                code="CONVERSATION_MODE_MISMATCH",
            )
        if scope_document_id is not None or scope_collection_id is not None:
            raise NexoraError(
                "General AI Chat cannot be scoped to documents or collections.",
                code="GENERAL_CHAT_SCOPE_NOT_ALLOWED",
                status_code=422,
            )

        cleaned_message = self._validate_message(message)
        actor_id = actor.id

        # Phase A: Short unlocked read snapshot. Copy plain values before rollback.
        expected_updated_at: datetime | None = None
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
            if existing.mode != ChatMode.GENERAL:
                raise ConflictError(
                    "Cannot send a general chat message into a knowledge-grounded conversation.",
                    code="CONVERSATION_MODE_MISMATCH",
                )

            expected_updated_at = _to_utc(existing.updated_at)
            recent_messages = self.conversations.list_recent_messages_for_context(
                conversation_id=existing.id,
                workspace_id=workspace_id,
                max_messages=self.settings.rag_chat_max_history_turns * 2,
            )
            history_turns = [
                HistoryTurn(
                    role=msg.role.value,
                    content=msg.content,
                    insufficient_evidence=False,
                )
                for msg in recent_messages
            ]

        # Ensure zero DB transaction or row lock is held during external Gemini generation.
        self._release_read_transaction()

        # Phase B: Pure general-mode Gemini generation (zero retrieval/embeddings).
        prompt = build_general_prompt(
            question=cleaned_message,
            history=history_turns,
            max_history_turns=self.settings.rag_chat_max_history_turns,
        )
        gen_result = self.generation.generate_text(
            prompt,
            system_instruction=GENERAL_SYSTEM_INSTRUCTION,
            tier="default",
            store=False,
        )
        try:
            answer_text = validate_general_answer(gen_result.text)
        except ValueError as exc:
            raise GeminiServiceError(
                "Gemini returned an empty or malformed response for general chat.",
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
                if conv.mode != ChatMode.GENERAL:
                    raise ConflictError(
                        "Cannot send a general chat message into a "
                        "knowledge-grounded conversation.",
                        code="CONVERSATION_MODE_MISMATCH",
                    )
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
                    mode=ChatMode.GENERAL,
                    scope_document_id=None,
                    scope_collection_id=None,
                    title=derive_conversation_title(cleaned_message, default="General chat"),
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
                content=answer_text,
                insufficient_evidence=False,
                created_at=assistant_time,
                updated_at=assistant_time,
            )
            self.conversations.add_message(user_msg)
            self.conversations.add_message(assistant_msg)
            self.session.commit()

            conv_resp = _to_conversation_response(conv)
            user_resp = _to_message_response(user_msg)
            assistant_resp = _to_message_response(assistant_msg)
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
            "General chat turn persisted workspace=%s conversation=%s mode=%s history=%d",
            workspace_id,
            conv_resp.id,
            ChatMode.GENERAL.value,
            len(history_turns),
        )
        return ChatTurnResponse(
            conversation=conv_resp,
            user_message=user_resp,
            assistant_message=assistant_resp,
        )

"""API, RBAC, ownership, grounding, error, delete, and concurrency tests for Phase 11 chat."""

from __future__ import annotations

import threading
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api.deps import get_current_user, get_db, get_knowledge_chat_service
from app.core.config import Settings, get_settings
from app.core.exceptions import ConflictError
from app.main import create_app
from app.models.chat import Conversation, Message, MessageSource
from app.models.enums import (
    ChatMode,
    DocumentFormat,
    DocumentUploadStatus,
    ProcessingStatus,
    WorkspaceRole,
    WorkspaceType,
)
from app.models.identity import User, Workspace, WorkspaceMember
from app.models.knowledge import Collection, Document
from app.services.chat_service import KnowledgeChatService
from app.services.gemini_core import GeminiServiceError
from app.services.gemini_generation_service import GeminiJsonResult
from app.services.retrieval_service import RetrievedRagChunk


class _FakeMemberSession:
    def __init__(self, members: dict[tuple[uuid.UUID, uuid.UUID], WorkspaceMember]) -> None:
        self.members = members

    def execute(self, stmt: Any) -> Any:
        params = stmt.compile().params
        ws_id = params.get("workspace_id_1")
        user_id = params.get("user_id_1")
        member = self.members.get((ws_id, user_id)) if ws_id and user_id else None

        class _Res:
            def scalar_one_or_none(self) -> Any:
                return member

        return _Res()


class _InMemoryChatDB:
    """Thread-safe in-memory store modeling PostgreSQL conversation FOR UPDATE row locks."""

    def __init__(self) -> None:
        self.conversations: dict[uuid.UUID, Conversation] = {}
        self.messages: dict[uuid.UUID, Message] = {}
        self.sources: dict[uuid.UUID, MessageSource] = {}
        self.documents: dict[uuid.UUID, Document] = {}
        self.collections: dict[uuid.UUID, Collection] = {}
        self.audit_events: list[dict[str, Any]] = []
        self.conv_locks: dict[uuid.UUID, threading.Lock] = {}
        self.meta_lock = threading.Lock()

    def lock_for(self, conv_id: uuid.UUID) -> threading.Lock:
        with self.meta_lock:
            return self.conv_locks.setdefault(conv_id, threading.Lock())

    def any_lock_held(self) -> bool:
        with self.meta_lock:
            return any(lock.locked() for lock in self.conv_locks.values())


class _ChatSession:
    def __init__(
        self,
        db: _InMemoryChatDB,
        *,
        fail_on_commit: bool = False,
    ) -> None:
        self.db = db
        self.fail_on_commit = fail_on_commit
        self.held_locks: list[threading.Lock] = []
        self.staged_convs: dict[uuid.UUID, Conversation] = {}
        self.staged_msgs: dict[uuid.UUID, Message] = {}
        self.staged_sources: dict[uuid.UUID, MessageSource] = {}
        self.staged_deletes: set[uuid.UUID] = set()
        self.staged_audits: list[dict[str, Any]] = []
        self.committed = False
        self.rolled_back = False

    def acquire(self, conv_id: uuid.UUID) -> None:
        lock = self.db.lock_for(conv_id)
        lock.acquire()
        self.held_locks.append(lock)

    def _release(self) -> None:
        while self.held_locks:
            self.held_locks.pop().release()

    def commit(self) -> None:
        try:
            if self.fail_on_commit:
                raise RuntimeError("Simulated commit failure")
            with self.db.meta_lock:
                for cid, conv in self.staged_convs.items():
                    self.db.conversations[cid] = conv
                for mid, msg in self.staged_msgs.items():
                    self.db.messages[mid] = msg
                for sid, src in self.staged_sources.items():
                    self.db.sources[sid] = src
                for cid in self.staged_deletes:
                    self.db.conversations.pop(cid, None)
                    msg_ids = [
                        mid for mid, m in self.db.messages.items() if m.conversation_id == cid
                    ]
                    for mid in msg_ids:
                        self.db.messages.pop(mid, None)
                        src_ids = [sid for sid, s in self.db.sources.items() if s.message_id == mid]
                        for sid in src_ids:
                            self.db.sources.pop(sid, None)
                self.db.audit_events.extend(self.staged_audits)
            self._clear_staged()
            self.committed = True
        finally:
            self._release()

    def rollback(self) -> None:
        self._clear_staged()
        self.rolled_back = True
        self._release()

    def _clear_staged(self) -> None:
        self.staged_convs.clear()
        self.staged_msgs.clear()
        self.staged_sources.clear()
        self.staged_deletes.clear()
        self.staged_audits.clear()


def _clone_conv(c: Conversation) -> Conversation:
    return Conversation(
        id=c.id,
        workspace_id=c.workspace_id,
        user_id=c.user_id,
        mode=c.mode,
        scope_document_id=c.scope_document_id,
        scope_collection_id=c.scope_collection_id,
        title=c.title,
        created_at=c.created_at,
        updated_at=c.updated_at,
    )


def _wire_service(
    db: _InMemoryChatDB,
    session: _ChatSession,
    settings: Settings,
    retrieval: Any,
    generation: Any,
    *,
    fail_on_audit: bool = False,
) -> KnowledgeChatService:
    class _ConvRepo:
        def get_owned_in_workspace(
            self,
            *,
            conversation_id: uuid.UUID,
            workspace_id: uuid.UUID,
            user_id: uuid.UUID,
            for_update: bool = False,
        ) -> Conversation | None:
            if for_update:
                session.acquire(conversation_id)
            with db.meta_lock:
                conv = db.conversations.get(conversation_id)
                if conv is None or conv.workspace_id != workspace_id or conv.user_id != user_id:
                    return None
                cloned = _clone_conv(conv)
            if for_update:
                session.staged_convs[cloned.id] = cloned
            return cloned

        def list_for_user(
            self,
            *,
            workspace_id: uuid.UUID,
            user_id: uuid.UUID,
            mode: ChatMode | None = None,
            limit: int = 50,
            offset: int = 0,
        ) -> list[Conversation]:
            with db.meta_lock:
                rows = [
                    _clone_conv(c)
                    for c in db.conversations.values()
                    if c.workspace_id == workspace_id
                    and c.user_id == user_id
                    and (mode is None or c.mode == mode)
                ]
            rows.sort(key=lambda c: (c.updated_at, str(c.id)), reverse=True)
            return rows[offset : offset + limit]

        def list_messages_for_conversation(
            self,
            *,
            conversation_id: uuid.UUID,
            workspace_id: uuid.UUID,
        ) -> list[Message]:
            with db.meta_lock:
                rows = [
                    m
                    for m in db.messages.values()
                    if m.conversation_id == conversation_id and m.workspace_id == workspace_id
                ]
            rows.sort(key=lambda m: (m.created_at, str(m.id)))
            return rows

        def list_recent_messages_for_context(
            self,
            *,
            conversation_id: uuid.UUID,
            workspace_id: uuid.UUID,
            max_messages: int,
        ) -> list[Message]:
            rows = self.list_messages_for_conversation(
                conversation_id=conversation_id,
                workspace_id=workspace_id,
            )
            return rows[-max_messages:] if max_messages > 0 else []

        def list_sources_for_messages(
            self,
            *,
            message_ids: list[uuid.UUID],
            workspace_id: uuid.UUID,
        ) -> dict[uuid.UUID, list[MessageSource]]:
            id_set = set(message_ids)
            grouped: dict[uuid.UUID, list[MessageSource]] = {}
            with db.meta_lock:
                for src in db.sources.values():
                    if src.message_id in id_set and src.workspace_id == workspace_id:
                        grouped.setdefault(src.message_id, []).append(src)
            return grouped

        def add(self, conv: Conversation) -> Conversation:
            if getattr(conv, "id", None) is None:
                conv.id = uuid.uuid4()
            session.staged_convs[conv.id] = conv
            return conv

        def add_message(self, msg: Message) -> Message:
            if getattr(msg, "id", None) is None:
                msg.id = uuid.uuid4()
            session.staged_msgs[msg.id] = msg
            return msg

        def add_sources(self, sources: list[MessageSource]) -> None:
            now = datetime.now(UTC)
            for src in sources:
                if getattr(src, "id", None) is None:
                    src.id = uuid.uuid4()
                if getattr(src, "created_at", None) is None:
                    src.created_at = now
                if getattr(src, "updated_at", None) is None:
                    src.updated_at = now
                session.staged_sources[src.id] = src

        def delete(self, conv: Conversation) -> None:
            session.staged_deletes.add(conv.id)

    class _DocRepo:
        def get_in_workspace(
            self,
            doc_id: uuid.UUID,
            *,
            workspace_id: uuid.UUID,
        ) -> Document | None:
            doc = db.documents.get(doc_id)
            if doc is None or doc.workspace_id != workspace_id:
                return None
            return doc

    class _ColRepo:
        def exists_in_workspace(
            self,
            *,
            collection_id: uuid.UUID,
            workspace_id: uuid.UUID,
        ) -> bool:
            col = db.collections.get(collection_id)
            return col is not None and col.workspace_id == workspace_id

    class _AuditRepo:
        def record(
            self,
            *,
            workspace_id: uuid.UUID,
            actor_user_id: uuid.UUID | None,
            action: str,
            resource_type: str,
            resource_id: uuid.UUID | None = None,
            metadata: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            if fail_on_audit:
                raise RuntimeError("Simulated audit failure")
            ev = {
                "workspace_id": workspace_id,
                "actor_user_id": actor_user_id,
                "action": action,
                "resource_type": resource_type,
                "resource_id": resource_id,
                "metadata": metadata or {},
            }
            session.staged_audits.append(ev)
            return ev

    svc = KnowledgeChatService(
        session=session,  # type: ignore[arg-type]
        retrieval_service=retrieval,
        generation_service=generation,
        settings=settings,
    )
    svc.conversations = _ConvRepo()  # type: ignore[assignment]
    svc.documents = _DocRepo()  # type: ignore[assignment]
    svc.collections = _ColRepo()  # type: ignore[assignment]
    svc.audit = _AuditRepo()  # type: ignore[assignment]
    return svc


def _make_user(label: str) -> User:
    now = datetime.now(UTC)
    return User(
        id=uuid.uuid4(),
        clerk_user_id=f"user_{label}",
        email=f"{label}@example.com",
        full_name=label.title(),
        is_active=True,
        created_at=now,
        updated_at=now,
    )


def _make_doc(
    ws_id: uuid.UUID,
    *,
    title: str,
    indexed: bool = True,
) -> Document:
    now = datetime.now(UTC)
    return Document(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        title=title,
        original_filename=f"{title.lower().replace(' ', '_')}.pdf",
        format=DocumentFormat.PDF,
        mime_type="application/pdf",
        size_bytes=1024,
        r2_object_key=f"ws/{ws_id}/{uuid.uuid4()}.pdf",
        upload_status=DocumentUploadStatus.UPLOADED,
        storage_verified=True,
        processing_status=ProcessingStatus.INDEXED if indexed else ProcessingStatus.PENDING,
        chunk_count=2 if indexed else 0,
        created_at=now,
        updated_at=now,
    )


def _chunk_for(ws_id: uuid.UUID, doc_id: uuid.UUID, title: str, content: str) -> RetrievedRagChunk:
    return RetrievedRagChunk(
        chunk_id=uuid.uuid4(),
        chunk_workspace_id=ws_id,
        document_id=doc_id,
        document_workspace_id=ws_id,
        document_title=title,
        collection_id=None,
        doc_format="pdf",
        chunk_index=0,
        page_or_slide_number=3,
        heading_path="Overview",
        content=content,
        score=0.91,
        semantic_score=0.87,
        keyword_score=0.45,
        semantic_rank=1,
        keyword_rank=1,
        match_type="hybrid",
    )


class _StubRetrieval:
    def __init__(self, chunks: list[RetrievedRagChunk]) -> None:
        self.chunks = chunks
        self.calls = 0

    def retrieve_chunks_for_rag(self, **_kwargs: Any) -> list[RetrievedRagChunk]:
        self.calls += 1
        return list(self.chunks)


class _StubGeneration:
    def __init__(self, data: Any = None, error: Exception | None = None) -> None:
        self.data = data
        self.error = error
        self.calls = 0

    def generate_json(self, _prompt: str, **_kwargs: Any) -> GeminiJsonResult:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return GeminiJsonResult(
            data=self.data,
            raw_text="{}",
            model="gemini-helium",
            interaction_id="int_test",
            latency_ms=12,
        )


def _build_api_env():
    settings = Settings(_env_file=None, app_env="test")
    now = datetime.now(UTC)
    owner = _make_user("owner")
    viewer = _make_user("viewer")
    outsider = _make_user("outsider")
    ws_a = Workspace(
        id=uuid.uuid4(),
        name="Workspace A",
        type=WorkspaceType.SHARED,
        owner_id=owner.id,
        created_at=now,
        updated_at=now,
    )
    ws_b = Workspace(
        id=uuid.uuid4(),
        name="Workspace B",
        type=WorkspaceType.PRIVATE,
        owner_id=outsider.id,
        created_at=now,
        updated_at=now,
    )
    members = {
        (ws_a.id, owner.id): WorkspaceMember(
            workspace_id=ws_a.id, user_id=owner.id, role=WorkspaceRole.OWNER, joined_at=now
        ),
        (ws_a.id, viewer.id): WorkspaceMember(
            workspace_id=ws_a.id, user_id=viewer.id, role=WorkspaceRole.VIEWER, joined_at=now
        ),
        (ws_b.id, outsider.id): WorkspaceMember(
            workspace_id=ws_b.id, user_id=outsider.id, role=WorkspaceRole.OWNER, joined_at=now
        ),
    }

    db = _InMemoryChatDB()
    indexed_doc = _make_doc(ws_a.id, title="Indexed Guide", indexed=True)
    pending_doc = _make_doc(ws_a.id, title="Pending Guide", indexed=False)
    foreign_doc = _make_doc(ws_b.id, title="Foreign Secret", indexed=True)
    db.documents[indexed_doc.id] = indexed_doc
    db.documents[pending_doc.id] = pending_doc
    db.documents[foreign_doc.id] = foreign_doc

    chunk = _chunk_for(
        ws_a.id,
        indexed_doc.id,
        indexed_doc.title,
        "Nexora enforces strict workspace isolation before every vector query.",
    )
    retrieval = _StubRetrieval([chunk])
    generation = _StubGeneration(
        data={
            "answer": "Nexora enforces strict workspace isolation [S1].",
            "insufficient_evidence": False,
            "citations": [{"source_ref": "S1", "quote": "strict workspace isolation before every"}],
        }
    )
    session = _ChatSession(db)
    service = _wire_service(db, session, settings, retrieval, generation)

    state = {"user": viewer}
    app = create_app(settings_override=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_db] = lambda: _FakeMemberSession(members)
    app.dependency_overrides[get_current_user] = lambda: state["user"]
    app.dependency_overrides[get_knowledge_chat_service] = lambda: service

    return (
        TestClient(app),
        state,
        ws_a.id,
        ws_b.id,
        db,
        retrieval,
        generation,
        indexed_doc.id,
        pending_doc.id,
        foreign_doc.id,
        {"owner": owner, "viewer": viewer, "outsider": outsider},
    )


def test_chat_rbac_general_boundary_validation_and_ownership() -> None:
    (
        client,
        state,
        ws_a,
        _ws_b,
        db,
        _retrieval,
        _gen,
        indexed_doc_id,
        pending_doc_id,
        foreign_doc_id,
        users,
    ) = _build_api_env()
    base = f"/api/v1/workspaces/{ws_a}/chat"

    # Outsider denied (403).
    state["user"] = users["outsider"]
    assert client.post(base, json={"message": "Hello"}).status_code == 403
    assert client.get(f"{base}/history").status_code == 403

    # Viewer allowed; invalid mode is 422; KnowledgeChatService refuses general mode directly.
    state["user"] = users["viewer"]
    knowledge_service = client.app.dependency_overrides[get_knowledge_chat_service]()
    with pytest.raises(ConflictError) as mode_exc:
        knowledge_service.send_message(
            workspace_id=ws_a,
            actor=users["viewer"],
            mode=ChatMode.GENERAL,
            message="Hello",
        )
    assert mode_exc.value.code == "CONVERSATION_MODE_MISMATCH"

    assert client.post(base, json={"mode": "invalid", "message": "Hello"}).status_code == 422
    assert (
        client.post(
            base,
            json={"message": "Hello", "workspace_id": str(ws_a)},
        ).status_code
        == 422
    )
    assert (
        client.post(
            base,
            json={
                "message": "Hello",
                "scope_document_id": str(indexed_doc_id),
                "scope_collection_id": str(uuid.uuid4()),
            },
        ).status_code
        == 422
    )

    # Foreign document scope -> 404; unindexed doc scope -> 409.
    assert (
        client.post(
            base, json={"message": "Hi", "scope_document_id": str(foreign_doc_id)}
        ).status_code
        == 404
    )
    unindexed = client.post(
        base,
        json={"message": "Hi", "scope_document_id": str(pending_doc_id)},
    )
    assert unindexed.status_code == 409
    assert unindexed.json()["code"] == "DOCUMENT_NOT_INDEXED"

    # Happy path: fresh POST returns live verbatim_quote excerpt_type.
    created = client.post(
        base,
        json={
            "message": "How does Nexora isolate tenants?",
            "scope_document_id": str(indexed_doc_id),
        },
    )
    assert created.status_code == 200
    body = created.json()
    conv_id = body["conversation"]["id"]
    src = body["assistant_message"]["sources"][0]
    assert src["excerpt_type"] == "verbatim_quote"
    assert src["document_id"] == str(indexed_doc_id)

    # Historical GET reload returns honest stored_snapshot excerpt_type.
    detail = client.get(f"{base}/{conv_id}")
    assert detail.status_code == 200
    reloaded_src = detail.json()["messages"][1]["sources"][0]
    assert reloaded_src["excerpt_type"] == "stored_snapshot"

    # Strict per-user ownership: even workspace OWNER gets 404 on viewer's thread.
    state["user"] = users["owner"]
    assert client.get(f"{base}/{conv_id}").status_code == 404
    assert (
        client.post(
            base,
            json={"conversation_id": conv_id, "message": "Hijack"},
        ).status_code
        == 404
    )
    assert client.delete(f"{base}/{conv_id}").status_code == 404
    assert client.get(f"{base}/history").json() == []

    # Viewer deletes own thread transactionally with conversation.deleted audit event.
    state["user"] = users["viewer"]
    deleted = client.delete(f"{base}/{conv_id}")
    assert deleted.status_code == 204
    assert uuid.UUID(conv_id) not in db.conversations
    assert any(ev["action"] == "conversation.deleted" for ev in db.audit_events)


def test_chat_pre_gen_short_circuit_and_gemini_error_writes_zero_rows() -> None:
    (
        client,
        _state,
        ws_a,
        _ws_b,
        db,
        retrieval,
        generation,
        _indexed_doc_id,
        _pending_doc_id,
        _foreign_doc_id,
        _users,
    ) = _build_api_env()
    base = f"/api/v1/workspaces/{ws_a}/chat"

    # Layer 1 pre-gen short-circuit: 0 retrieved chunks skips Gemini generation completely.
    retrieval.chunks = []
    res_empty = client.post(base, json={"message": "What does my library say about Mars?"})
    assert res_empty.status_code == 200
    assert res_empty.json()["assistant_message"]["insufficient_evidence"] is True
    assert res_empty.json()["assistant_message"]["sources"] == []
    assert generation.calls == 0

    # Deterministic Gemini error (503/429/502) persists zero new conversation/message rows.
    doc = next(iter(d for d in db.documents.values() if d.workspace_id == ws_a))
    retrieval.chunks = [_chunk_for(ws_a, doc.id, doc.title, "Relevant fact for test.")]
    before_convs = len(db.conversations)
    before_msgs = len(db.messages)
    generation.error = GeminiServiceError(
        "Rate limited",
        code="GEMINI_RATE_LIMITED",
        status_code=429,
        retryable=True,
    )
    err_res = client.post(base, json={"message": "Trigger rate limit"})
    assert err_res.status_code == 429
    assert err_res.json()["code"] == "GEMINI_RATE_LIMITED"
    assert len(db.conversations) == before_convs
    assert len(db.messages) == before_msgs


def test_concurrent_turns_return_409_and_release_locks_during_gemini() -> None:
    settings = Settings(_env_file=None, app_env="test")
    actor = _make_user("user")
    ws_id = uuid.uuid4()
    db = _InMemoryChatDB()
    doc = _make_doc(ws_id, title="Concurrency Doc", indexed=True)
    db.documents[doc.id] = doc
    chunk = _chunk_for(ws_id, doc.id, doc.title, "Concurrent threads must not overwrite history.")

    # Create initial conversation row.
    init_sess = _ChatSession(db)
    init_svc = _wire_service(
        db,
        init_sess,
        settings,
        _StubRetrieval([chunk]),
        _StubGeneration(
            data={
                "answer": "Initial answer [S1].",
                "insufficient_evidence": False,
                "citations": [{"source_ref": "S1", "quote": "must not overwrite history"}],
            }
        ),
    )
    first_turn = init_svc.send_message(
        workspace_id=ws_id,
        actor=actor,
        mode=ChatMode.KNOWLEDGE,
        message="Opening question",
    )
    conv_id = first_turn.conversation.id

    barrier = threading.Barrier(2)
    lock_held_during_gen: list[bool] = []
    outcomes: list[str] = []
    mu = threading.Lock()

    class _BarrierGeneration:
        def generate_json(self, _prompt: str, **_kwargs: Any) -> GeminiJsonResult:
            with mu:
                lock_held_during_gen.append(db.any_lock_held())
            # Both concurrent requests are inside Gemini generation simultaneously.
            barrier.wait(timeout=5)
            return GeminiJsonResult(
                data={
                    "answer": "Follow-up answer [S1].",
                    "insufficient_evidence": False,
                    "citations": [{"source_ref": "S1", "quote": "must not overwrite history"}],
                },
                raw_text="{}",
                model="gemini-helium",
                interaction_id="int_conc",
                latency_ms=5,
            )

    def _worker(msg: str) -> None:
        sess = _ChatSession(db)
        svc = _wire_service(
            db,
            sess,
            settings,
            _StubRetrieval([chunk]),
            _BarrierGeneration(),
        )
        try:
            svc.send_message(
                workspace_id=ws_id,
                actor=actor,
                mode=ChatMode.KNOWLEDGE,
                message=msg,
                conversation_id=conv_id,
            )
            with mu:
                outcomes.append("ok")
        except ConflictError as exc:
            assert exc.code == "CONVERSATION_MODIFIED_RETRY"
            with mu:
                outcomes.append("conflict")

    t1 = threading.Thread(target=_worker, args=("Follow-up A",))
    t2 = threading.Thread(target=_worker, args=("Follow-up B",))
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert sorted(outcomes) == ["conflict", "ok"]
    assert lock_held_during_gen == [False, False]
    # Exactly 1 opening turn (2 messages) + 1 winning concurrent turn (2 messages) = 4 messages.
    assert len(db.messages) == 4

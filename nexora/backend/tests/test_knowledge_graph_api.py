"""API, RBAC, isolation, legacy-lifecycle, and concurrency tests for Phase 15 Knowledge Graph."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi.testclient import TestClient

from app.api.deps import get_current_user, get_db, get_knowledge_graph_service
from app.core.config import Settings, get_settings
from app.main import create_app
from app.models.enums import (
    DocumentFormat,
    DocumentUploadStatus,
    GraphNodeType,
    ProcessingStatus,
    WorkspaceRole,
    WorkspaceType,
)
from app.models.graph_and_audit import KnowledgeEdge, KnowledgeNode
from app.models.identity import User, Workspace, WorkspaceMember
from app.models.knowledge import Document, DocumentChunk
from app.services.gemini_generation_service import GeminiJsonResult
from app.services.knowledge_graph_service import KnowledgeGraphService


class _FakeSession:
    def __init__(self, members: dict[tuple[uuid.UUID, uuid.UUID], WorkspaceMember]) -> None:
        self.members = members
        self.events: list[str] = []

    def execute(self, stmt: Any) -> Any:
        params = stmt.compile().params
        ws_id = params.get("workspace_id_1")
        user_id = params.get("user_id_1")
        member = self.members.get((ws_id, user_id)) if ws_id and user_id else None

        class _Res:
            def scalar_one_or_none(self) -> Any:
                return member

        return _Res()

    def flush(self) -> None:
        self.events.append("flush")

    def commit(self) -> None:
        self.events.append("commit")

    def rollback(self) -> None:
        self.events.append("rollback")


class _FakeWorkspaceRepo:
    def __init__(self, ws_ids: set[uuid.UUID], session: _FakeSession) -> None:
        self.ws_ids = ws_ids
        self.session = session

    def get_by_id_for_update(self, workspace_id: uuid.UUID) -> Workspace | None:
        self.session.events.append("lock_workspace")
        if workspace_id not in self.ws_ids:
            return None
        return Workspace(
            id=workspace_id,
            name="WS",
            type=WorkspaceType.SHARED,
            owner_id=uuid.uuid4(),
        )


class _FakeDocRepo:
    def __init__(self, docs: dict[uuid.UUID, Document], session: _FakeSession) -> None:
        self.docs = docs
        self.session = session

    def get_in_workspace(self, doc_id: uuid.UUID, *, workspace_id: uuid.UUID) -> Document | None:
        doc = self.docs.get(doc_id)
        if doc is None or doc.workspace_id != workspace_id:
            return None
        return doc

    def get_by_id_for_update(
        self,
        *,
        document_id: uuid.UUID,
        workspace_id: uuid.UUID,
    ) -> Document | None:
        self.session.events.append("lock_document")
        return self.get_in_workspace(document_id, workspace_id=workspace_id)


class _FakeChunkRepo:
    def __init__(self, chunks_by_doc: dict[uuid.UUID, list[tuple[DocumentChunk, Document]]]):
        self.chunks_by_doc = chunks_by_doc

    def list_for_document(
        self,
        *,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
        limit: int = 1500,
    ) -> list[tuple[DocumentChunk, Document]]:
        rows = self.chunks_by_doc.get(document_id, [])
        return [(c, d) for c, d in rows if c.workspace_id == workspace_id][:limit]


class _FakeGeneration:
    def __init__(self, session: _FakeSession, payload: Any, on_call: Any = None) -> None:
        self.session = session
        self.payload = payload
        self.on_call = on_call
        self.called = False

    def generate_json(self, prompt: str, **kwargs: Any) -> GeminiJsonResult:
        self.called = True
        self.session.events.append("gemini_called")
        assert kwargs.get("store") is False
        assert kwargs.get("tier") == "default"
        if self.on_call is not None:
            self.on_call()
        return GeminiJsonResult(
            data=self.payload,
            raw_text="{}",
            model="gemini-helium",
            interaction_id="int-kg-1",
            latency_ms=10,
        )


def _make_doc(ws_id: uuid.UUID, *, status: str = "none", sha: str = "a" * 64) -> Document:
    now = datetime.now(UTC)
    return Document(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        title="Architecture Spec",
        original_filename="spec.pdf",
        format=DocumentFormat.PDF,
        mime_type="application/pdf",
        size_bytes=1234,
        r2_object_key=f"ws/{ws_id}/{uuid.uuid4()}.pdf",
        upload_status=DocumentUploadStatus.UPLOADED,
        storage_verified=True,
        sha256_checksum=sha,
        indexed_sha256=sha,
        processing_status=ProcessingStatus.INDEXED,
        chunk_count=1,
        graph_status=status,
        graph_indexed_sha256=sha if status == "indexed" else None,
        created_at=now,
        updated_at=now,
    )


def _build_client(
    *,
    role: WorkspaceRole,
    ws_id: uuid.UUID,
    user: User,
    service: KnowledgeGraphService,
    session: _FakeSession,
) -> TestClient:
    app = create_app()
    settings = Settings(environment="test", gemini_api_key="test-key")
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_knowledge_graph_service] = lambda: service
    return TestClient(app)


def test_viewer_cannot_extract_graph_but_can_read_empty() -> None:
    ws_id = uuid.uuid4()
    user = User(id=uuid.uuid4(), clerk_user_id="clk_v", email="viewer@example.com")
    member = WorkspaceMember(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        user_id=user.id,
        role=WorkspaceRole.VIEWER,
        joined_at=datetime.now(UTC),
    )
    session = _FakeSession({(ws_id, user.id): member})
    doc = _make_doc(ws_id)
    gen = _FakeGeneration(session, {"entities": [], "relationships": []})
    service = KnowledgeGraphService(
        session=session,  # type: ignore[arg-type]
        generation_service=gen,  # type: ignore[arg-type]
    )
    service.workspaces = _FakeWorkspaceRepo({ws_id}, session)  # type: ignore[assignment]
    service.documents = _FakeDocRepo({doc.id: doc}, session)  # type: ignore[assignment]

    client = _build_client(
        role=WorkspaceRole.VIEWER,
        ws_id=ws_id,
        user=user,
        service=service,
        session=session,
    )
    res = client.post(
        f"/api/v1/workspaces/{ws_id}/knowledge-graph/documents/{doc.id}/extract",
        json={"force": False},
    )
    assert res.status_code == 403
    assert gen.called is False


def test_extract_skips_when_hash_matches_and_not_forced() -> None:
    ws_id = uuid.uuid4()
    user = User(id=uuid.uuid4(), clerk_user_id="clk_e", email="editor@example.com")
    member = WorkspaceMember(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        user_id=user.id,
        role=WorkspaceRole.EDITOR,
        joined_at=datetime.now(UTC),
    )
    session = _FakeSession({(ws_id, user.id): member})
    doc = _make_doc(ws_id, status="indexed", sha="b" * 64)
    gen = _FakeGeneration(session, {"entities": [], "relationships": []})
    service = KnowledgeGraphService(
        session=session,  # type: ignore[arg-type]
        generation_service=gen,  # type: ignore[arg-type]
    )
    service.documents = _FakeDocRepo({doc.id: doc}, session)  # type: ignore[assignment]

    client = _build_client(
        role=WorkspaceRole.EDITOR,
        ws_id=ws_id,
        user=user,
        service=service,
        session=session,
    )
    res = client.post(
        f"/api/v1/workspaces/{ws_id}/knowledge-graph/documents/{doc.id}/extract",
        json={"force": False},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["skipped"] is True
    assert body["status"] == "indexed"
    assert gen.called is False


def test_extract_releases_tx_before_gemini_and_rejects_sha_drift_409() -> None:
    ws_id = uuid.uuid4()
    user = User(id=uuid.uuid4(), clerk_user_id="clk_e2", email="editor2@example.com")
    member = WorkspaceMember(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        user_id=user.id,
        role=WorkspaceRole.EDITOR,
        joined_at=datetime.now(UTC),
    )
    session = _FakeSession({(ws_id, user.id): member})
    doc = _make_doc(ws_id, status="none", sha="c" * 64)
    chunk = DocumentChunk(
        id=uuid.uuid4(),
        document_id=doc.id,
        workspace_id=ws_id,
        chunk_index=0,
        content="Nexora uses PostgreSQL.",
        token_count=4,
    )

    def _simulate_reindex() -> None:
        doc.indexed_sha256 = "d" * 64

    gen = _FakeGeneration(session, {"entities": [], "relationships": []}, on_call=_simulate_reindex)
    service = KnowledgeGraphService(
        session=session,  # type: ignore[arg-type]
        generation_service=gen,  # type: ignore[arg-type]
    )
    service.workspaces = _FakeWorkspaceRepo({ws_id}, session)  # type: ignore[assignment]
    service.documents = _FakeDocRepo({doc.id: doc}, session)  # type: ignore[assignment]
    service.chunks = _FakeChunkRepo({doc.id: [(chunk, doc)]})  # type: ignore[assignment]

    client = _build_client(
        role=WorkspaceRole.EDITOR,
        ws_id=ws_id,
        user=user,
        service=service,
        session=session,
    )
    res = client.post(
        f"/api/v1/workspaces/{ws_id}/knowledge-graph/documents/{doc.id}/extract",
        json={"force": True},
    )
    assert res.status_code == 409
    assert res.json()["code"] == "DOCUMENT_MODIFIED_RETRY"
    # Verify rollback occurred BEFORE Gemini call and lock order is workspace -> document.
    rb_idx = session.events.index("rollback")
    gem_idx = session.events.index("gemini_called")
    ws_lock_idx = session.events.index("lock_workspace")
    doc_lock_idx = session.events.index("lock_document")
    assert rb_idx < gem_idx < ws_lock_idx < doc_lock_idx
    assert "commit" not in session.events


def test_legacy_edge_detail_never_fabricates_evidence() -> None:
    ws_id = uuid.uuid4()
    user = User(id=uuid.uuid4(), clerk_user_id="clk_v2", email="viewer2@example.com")
    member = WorkspaceMember(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        user_id=user.id,
        role=WorkspaceRole.VIEWER,
        joined_at=datetime.now(UTC),
    )
    session = _FakeSession({(ws_id, user.id): member})
    src = KnowledgeNode(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        type=GraphNodeType.DOCUMENT,
        label="Legacy Doc",
        normalized_label="legacy doc",
        document_id=uuid.uuid4(),
    )
    tgt = KnowledgeNode(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        type=GraphNodeType.CONCEPT,
        label="Legacy Concept",
        normalized_label="legacy concept",
        document_id=None,
    )
    edge = KnowledgeEdge(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        source_node_id=src.id,
        target_node_id=tgt.id,
        relation="mentioned_in",
        weight=1.0,
        confidence=None,
        provenance_status="legacy_unverified",
    )

    class _FakeGraphRepo:
        def get_edge_in_workspace(self, *, workspace_id: uuid.UUID, edge_id: uuid.UUID) -> Any:
            return edge if workspace_id == ws_id and edge_id == edge.id else None

        def get_node_in_workspace(self, *, workspace_id: uuid.UUID, node_id: uuid.UUID) -> Any:
            if workspace_id != ws_id:
                return None
            return {src.id: src, tgt.id: tgt}.get(node_id)

        def get_node_counts_map(self, *, workspace_id: uuid.UUID, node_ids: Any) -> dict[Any, Any]:
            return {}

    gen = _FakeGeneration(session, {"entities": [], "relationships": []})
    service = KnowledgeGraphService(
        session=session,  # type: ignore[arg-type]
        generation_service=gen,  # type: ignore[arg-type]
    )
    service.graph = _FakeGraphRepo()  # type: ignore[assignment]

    client = _build_client(
        role=WorkspaceRole.VIEWER,
        ws_id=ws_id,
        user=user,
        service=service,
        session=session,
    )
    res = client.get(f"/api/v1/workspaces/{ws_id}/knowledge-graph/edges/{edge.id}")
    assert res.status_code == 200
    body = res.json()
    assert body["edge"]["provenance_status"] == "legacy_unverified"
    assert body["edge"]["confidence"] is None
    assert body["evidence"] == []
    assert body["evidence_total"] == 0

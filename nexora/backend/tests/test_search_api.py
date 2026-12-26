"""API, RBAC, threshold, error-honesty, and validation tests for Phase 10 search routes."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi.testclient import TestClient

from app.api.deps import get_current_user, get_db, get_retrieval_service
from app.core.config import Settings, get_settings
from app.main import create_app
from app.models.enums import DocumentFormat, WorkspaceRole, WorkspaceType
from app.models.identity import User, Workspace, WorkspaceMember
from app.models.knowledge import Document, DocumentChunk
from app.services.gemini_core import GeminiServiceError
from app.services.retrieval_service import RetrievalService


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


class _FakeEmbeddingSvc:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls = 0

    def embed_query(self, _query: str) -> list[float]:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return [1.0] + [0.0] * 1535


class _FakeCollectionLookup:
    def __init__(self, valid: dict[uuid.UUID, uuid.UUID]) -> None:
        self.valid = valid  # collection_id -> workspace_id

    def exists_in_workspace(
        self,
        *,
        collection_id: uuid.UUID,
        workspace_id: uuid.UUID,
    ) -> bool:
        return self.valid.get(collection_id) == workspace_id


class _FakeChunkRepo:
    def __init__(
        self,
        sem_rows: list[tuple[DocumentChunk, Document, float]],
        kw_rows: list[tuple[DocumentChunk, Document, float]],
    ) -> None:
        self.sem_rows = sem_rows
        self.kw_rows = kw_rows
        self.last_sem_min_similarity: float | None = None
        self.last_sem_limit: int | None = None
        self.last_kw_limit: int | None = None
        self.last_sem_kwargs: dict[str, Any] = {}
        self.last_kw_kwargs: dict[str, Any] = {}

    def search_semantic(self, **kwargs: Any) -> list[tuple[DocumentChunk, Document, float]]:
        self.last_sem_kwargs = dict(kwargs)
        self.last_sem_min_similarity = kwargs.get("min_similarity")
        self.last_sem_limit = kwargs.get("limit")
        offset = int(kwargs.get("offset", 0))
        limit = int(kwargs.get("limit", 6))
        return self.sem_rows[offset : offset + limit]

    def search_keyword(self, **kwargs: Any) -> list[tuple[DocumentChunk, Document, float]]:
        self.last_kw_kwargs = dict(kwargs)
        self.last_kw_limit = kwargs.get("limit")
        offset = int(kwargs.get("offset", 0))
        limit = int(kwargs.get("limit", 6))
        return self.kw_rows[offset : offset + limit]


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


def _make_chunk_doc(
    workspace_id: uuid.UUID,
    title: str,
    content: str,
) -> tuple[DocumentChunk, Document]:
    now = datetime.now(UTC)
    doc = Document(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        title=title,
        original_filename=f"{title}.pdf",
        format=DocumentFormat.PDF,
        mime_type="application/pdf",
        size_bytes=1024,
        r2_object_key=f"ws/{workspace_id}/{uuid.uuid4()}.pdf",
        created_at=now,
        updated_at=now,
    )
    chunk = DocumentChunk(
        id=uuid.uuid4(),
        document_id=doc.id,
        workspace_id=workspace_id,
        chunk_index=0,
        content=content,
        page_or_slide_number=2,
        heading_path="Section 1",
        token_count=16,
        created_at=now,
        updated_at=now,
    )
    return chunk, doc


def _build_env(
    *,
    gemini_error: Exception | None = None,
    valid_collections: dict[uuid.UUID, uuid.UUID] | None = None,
    sem_rows: list[tuple[DocumentChunk, Document, float]] | None = None,
    kw_rows: list[tuple[DocumentChunk, Document, float]] | None = None,
):
    settings = Settings(
        _env_file=None,
        app_env="test",
        rag_min_similarity_score=0.35,
        rag_rrf_k=60,
        rag_candidate_pool_size=40,
        rag_top_k=6,
    )
    viewer = _make_user("viewer")
    outsider = _make_user("outsider")
    now = datetime.now(UTC)

    ws_a = Workspace(
        id=uuid.uuid4(),
        name="Alpha",
        type=WorkspaceType.SHARED,
        owner_id=viewer.id,
        created_at=now,
        updated_at=now,
    )
    ws_b = Workspace(
        id=uuid.uuid4(),
        name="Beta",
        type=WorkspaceType.PRIVATE,
        owner_id=outsider.id,
        created_at=now,
        updated_at=now,
    )
    members = {
        (ws_a.id, viewer.id): WorkspaceMember(
            workspace_id=ws_a.id, user_id=viewer.id, role=WorkspaceRole.VIEWER, joined_at=now
        ),
        (ws_b.id, outsider.id): WorkspaceMember(
            workspace_id=ws_b.id, user_id=outsider.id, role=WorkspaceRole.OWNER, joined_at=now
        ),
    }

    foreign_col_id = uuid.uuid4()
    sem_chunk, sem_doc = _make_chunk_doc(ws_a.id, "Vector Notes", "Cosine similarity with HNSW.")
    kw_chunk, kw_doc = _make_chunk_doc(ws_a.id, "Exact Notes", "Error code E-4092 exact match.")
    chunk_repo = _FakeChunkRepo(
        sem_rows=[(sem_chunk, sem_doc, 0.2)] if sem_rows is None else sem_rows,
        kw_rows=(
            [(kw_chunk, kw_doc, 0.72), (sem_chunk, sem_doc, 0.45)] if kw_rows is None else kw_rows
        ),
    )
    emb_svc = _FakeEmbeddingSvc(error=gemini_error)
    service = RetrievalService(
        session=None,  # type: ignore[arg-type]
        embedding_service=emb_svc,  # type: ignore[arg-type]
        settings=settings,
    )
    service.chunks = chunk_repo  # type: ignore[assignment]
    col_map = {foreign_col_id: ws_b.id}
    if valid_collections:
        col_map.update(valid_collections)
    lookup = _FakeCollectionLookup(col_map)
    service.collections = lookup  # type: ignore[assignment]

    state = {"user": viewer}
    app = create_app(settings_override=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_db] = lambda: _FakeMemberSession(members)
    app.dependency_overrides[get_current_user] = lambda: state["user"]
    app.dependency_overrides[get_retrieval_service] = lambda: service

    return (
        TestClient(app),
        state,
        ws_a.id,
        foreign_col_id,
        chunk_repo,
        emb_svc,
        {
            "viewer": viewer,
            "outsider": outsider,
        },
    )


def test_search_rbac_mass_assignment_foreign_collection_and_caps() -> None:
    client, state, ws_a, foreign_col_id, _repo, emb, users = _build_env()
    base = f"/api/v1/workspaces/{ws_a}/search"

    # Outsider denied on all three search routes.
    state["user"] = users["outsider"]
    assert client.post(f"{base}/semantic", json={"query": "pgvector"}).status_code == 403
    assert client.post(f"{base}/hybrid", json={"query": "pgvector"}).status_code == 403
    assert client.get(f"{base}/keyword", params={"q": "pgvector"}).status_code == 403

    # Viewer forbidden from passing workspace_id in body or exceeding caps.
    state["user"] = users["viewer"]
    assert (
        client.post(
            f"{base}/semantic",
            json={"query": "pgvector", "workspace_id": str(ws_a)},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"{base}/hybrid",
            json={"query": "pgvector", "document_ids": [str(uuid.uuid4()) for _ in range(51)]},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"{base}/hybrid",
            json={"query": "pgvector", "tag_ids": [str(uuid.uuid4()) for _ in range(21)]},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"{base}/semantic",
            json={"query": "pgvector", "min_similarity": 1.2},
        ).status_code
        == 422
    )

    # Foreign collection_id rejected with 404 before calling Gemini embeddings.
    assert (
        client.post(
            f"{base}/semantic",
            json={"query": "pgvector", "collection_id": str(foreign_col_id)},
        ).status_code
        == 404
    )
    assert emb.calls == 0


def test_hybrid_preserves_keyword_only_and_uses_full_pool_before_pagination() -> None:
    client, _state, ws_a, _fid, repo, _emb, _users = _build_env()
    res = client.post(
        f"/api/v1/workspaces/{ws_a}/search/hybrid",
        json={"query": "E-4092 HNSW", "limit": 2, "offset": 0},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["mode"] == "hybrid"
    assert body["rrf_k"] == 60
    assert body["min_similarity_applied"] == 0.35
    assert repo.last_sem_min_similarity == 0.35
    assert repo.last_sem_limit == 40
    assert repo.last_kw_limit == 40
    assert body["total_returned"] == 2
    by_title = {item["document_title"]: item for item in body["results"]}
    assert by_title["Vector Notes"]["match_type"] == "hybrid"
    assert by_title["Exact Notes"]["match_type"] == "keyword"
    assert by_title["Exact Notes"]["semantic_score"] is None
    assert by_title["Exact Notes"]["keyword_score"] == 0.72


def test_gemini_unconfigured_fails_honestly_while_keyword_still_works() -> None:
    err = GeminiServiceError(
        "Google Gemini API is not configured.",
        code="GEMINI_UNCONFIGURED",
        status_code=503,
        retryable=False,
    )
    client, _state, ws_a, _fid, _repo, _emb, _users = _build_env(gemini_error=err)
    base = f"/api/v1/workspaces/{ws_a}/search"

    sem_res = client.post(f"{base}/semantic", json={"query": "architecture"})
    assert sem_res.status_code == 503
    assert sem_res.json()["code"] == "GEMINI_UNCONFIGURED"

    hyb_res = client.post(f"{base}/hybrid", json={"query": "architecture"})
    assert hyb_res.status_code == 503
    assert hyb_res.json()["code"] == "GEMINI_UNCONFIGURED"

    # Keyword search has zero Gemini dependency and returns normally.
    kw_res = client.get(f"{base}/keyword", params={"q": "E-4092"})
    assert kw_res.status_code == 200
    assert kw_res.json()["mode"] == "keyword"
    assert kw_res.json()["total_returned"] == 2


def test_keyword_repeated_filters_and_hybrid_pagination() -> None:
    col_id = uuid.uuid4()
    doc_a, doc_b = uuid.uuid4(), uuid.uuid4()
    tag_a, tag_b = uuid.uuid4(), uuid.uuid4()
    client, _state, ws_a, _fid, repo, _emb, _users = _build_env()
    app_obj: Any = client.app
    app_obj.dependency_overrides[get_retrieval_service]().collections.valid[col_id] = ws_a
    base = f"/api/v1/workspaces/{ws_a}/search"

    kw_res = client.get(
        f"{base}/keyword",
        params=[
            ("q", "E-4092"),
            ("collection_id", str(col_id)),
            ("document_id", str(doc_a)),
            ("document_id", str(doc_b)),
            ("format", "pdf"),
            ("tag_id", str(tag_a)),
            ("tag_id", str(tag_b)),
            ("limit", "1"),
            ("offset", "1"),
        ],
    )
    assert kw_res.status_code == 200
    kw_body = kw_res.json()
    assert kw_body["limit"] == 1
    assert kw_body["offset"] == 1
    assert kw_body["total_returned"] == 1
    assert repo.last_kw_kwargs["workspace_id"] == ws_a
    assert repo.last_kw_kwargs["collection_id"] == col_id
    assert repo.last_kw_kwargs["document_ids"] == [doc_a, doc_b]
    assert repo.last_kw_kwargs["doc_format"] == DocumentFormat.PDF
    assert repo.last_kw_kwargs["tag_ids"] == [tag_a, tag_b]
    assert repo.last_kw_kwargs["limit"] == 1
    assert repo.last_kw_kwargs["offset"] == 1

    hyb_res = client.post(
        f"{base}/hybrid",
        json={
            "query": "E-4092 HNSW",
            "collection_id": str(col_id),
            "document_ids": [str(doc_a), str(doc_b)],
            "format": "pdf",
            "tag_ids": [str(tag_a), str(tag_b)],
            "min_similarity": 0.4,
            "limit": 1,
            "offset": 1,
        },
    )
    assert hyb_res.status_code == 200
    hyb_body = hyb_res.json()
    assert hyb_body["limit"] == 1
    assert hyb_body["offset"] == 1
    assert hyb_body["total_returned"] == 1
    assert hyb_body["min_similarity_applied"] == 0.4
    assert repo.last_sem_kwargs["collection_id"] == col_id
    assert repo.last_sem_kwargs["document_ids"] == [doc_a, doc_b]
    assert repo.last_sem_kwargs["doc_format"] == DocumentFormat.PDF
    assert repo.last_sem_kwargs["tag_ids"] == [tag_a, tag_b]
    assert repo.last_sem_kwargs["min_similarity"] == 0.4
    assert repo.last_kw_kwargs["collection_id"] == col_id
    assert repo.last_kw_kwargs["tag_ids"] == [tag_a, tag_b]


def test_empty_search_results_return_honest_zero_envelope() -> None:
    client, _state, ws_a, _fid, _repo, _emb, _users = _build_env(sem_rows=[], kw_rows=[])
    base = f"/api/v1/workspaces/{ws_a}/search"

    hyb_res = client.post(f"{base}/hybrid", json={"query": "nothing matches"})
    assert hyb_res.status_code == 200
    assert hyb_res.json()["total_returned"] == 0
    assert hyb_res.json()["results"] == []

    kw_res = client.get(f"{base}/keyword", params={"q": "nothing matches"})
    assert kw_res.status_code == 200
    assert kw_res.json()["total_returned"] == 0
    assert kw_res.json()["results"] == []

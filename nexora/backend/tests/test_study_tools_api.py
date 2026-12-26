"""API, RBAC, isolation, error-honesty, and lock-release tests for Phase 14 study tools."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi.testclient import TestClient

from app.api.deps import (
    get_current_user,
    get_db,
    get_document_comparison_service,
    get_quiz_generator_service,
    get_summarization_service,
)
from app.core.config import Settings, get_settings
from app.main import create_app
from app.models.enums import (
    DocumentFormat,
    DocumentUploadStatus,
    ProcessingStatus,
    WorkspaceRole,
    WorkspaceType,
)
from app.models.identity import User, Workspace, WorkspaceMember
from app.models.knowledge import Document, DocumentChunk
from app.services.gemini_core import GeminiServiceError
from app.services.gemini_generation_service import GeminiJsonResult
from app.services.study_tools_service import (
    DocumentComparisonService,
    QuizGeneratorService,
    SummarizationService,
)


class _FakeSession:
    def __init__(self, members: dict[tuple[uuid.UUID, uuid.UUID], WorkspaceMember]) -> None:
        self.members = members
        self.events: list[str] = []
        self.added: list[Any] = []

    def execute(self, stmt: Any) -> Any:
        params = stmt.compile().params
        ws_id = params.get("workspace_id_1")
        user_id = params.get("user_id_1")
        member = self.members.get((ws_id, user_id)) if ws_id and user_id else None

        class _Res:
            def scalar_one_or_none(self) -> Any:
                return member

        return _Res()

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    def flush(self) -> None:
        self.events.append("flush")

    def commit(self) -> None:
        self.events.append("commit")

    def rollback(self) -> None:
        self.events.append("rollback")


class _FakeDocRepo:
    def __init__(self, docs: dict[uuid.UUID, Document]) -> None:
        self.docs = docs

    def get_in_workspace(self, doc_id: uuid.UUID, *, workspace_id: uuid.UUID) -> Document | None:
        doc = self.docs.get(doc_id)
        if doc is None or doc.workspace_id != workspace_id:
            return None
        return doc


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
        return [
            (c, d)
            for c, d in rows
            if c.workspace_id == workspace_id and d.workspace_id == workspace_id
        ][:limit]


class _FakeAuditRepo:
    def __init__(self, session: _FakeSession) -> None:
        self.session = session
        self.records: list[dict[str, Any]] = []

    def record(self, **kwargs: Any) -> None:
        self.records.append(kwargs)
        self.session.events.append("audit_record")


class _FakeGenService:
    def __init__(self, session: _FakeSession) -> None:
        self.session = session
        self.calls: list[dict[str, Any]] = []
        self.next_result: GeminiJsonResult | Exception | None = None

    def generate_json(self, prompt: str, **kwargs: Any) -> GeminiJsonResult:
        self.session.events.append("gemini_call")
        self.calls.append({"prompt": prompt, **kwargs})
        if isinstance(self.next_result, Exception):
            raise self.next_result
        assert self.next_result is not None
        return self.next_result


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
    title: str,
    *,
    fmt: Any = DocumentFormat.PDF,
    upload_status: DocumentUploadStatus = DocumentUploadStatus.UPLOADED,
    storage_verified: bool = True,
    processing_status: ProcessingStatus = ProcessingStatus.INDEXED,
) -> Document:
    now = datetime.now(UTC)
    return Document(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        title=title,
        original_filename=f"{title}.pdf",
        format=fmt,
        mime_type="application/pdf",
        size_bytes=512,
        r2_object_key=f"ws/{ws_id}/{uuid.uuid4()}.pdf",
        upload_status=upload_status,
        storage_verified=storage_verified,
        processing_status=processing_status,
        chunk_count=1,
        created_at=now,
        updated_at=now,
    )


def _make_chunk(doc: Document, idx: int, content: str) -> tuple[DocumentChunk, Document]:
    now = datetime.now(UTC)
    chunk = DocumentChunk(
        id=uuid.uuid4(),
        document_id=doc.id,
        workspace_id=doc.workspace_id,
        chunk_index=idx,
        content=content,
        page_or_slide_number=idx + 1,
        heading_path=f"Section {idx + 1}",
        token_count=12,
        created_at=now,
        updated_at=now,
    )
    return chunk, doc


def _build_env():
    settings = Settings(_env_file=None, app_env="test")
    now = datetime.now(UTC)
    viewer = _make_user("viewer")
    outsider = _make_user("outsider")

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

    doc_a = _make_doc(ws_a.id, "Alpha Doc")
    doc_b = _make_doc(ws_a.id, "Beta Doc")
    doc_unindexed = _make_doc(
        ws_a.id,
        "Pending Doc",
        processing_status=ProcessingStatus.PENDING,
    )
    doc_empty = _make_doc(ws_a.id, "Empty Doc")
    doc_unsupported = _make_doc(ws_a.id, "Legacy", fmt="doc")
    doc_foreign = _make_doc(ws_b.id, "Foreign Secret")

    docs = {d.id: d for d in (doc_a, doc_b, doc_unindexed, doc_empty, doc_unsupported, doc_foreign)}
    chunks_by_doc = {
        doc_a.id: [_make_chunk(doc_a, 0, "Retention policy specifies 30 days storage.")],
        doc_b.id: [_make_chunk(doc_b, 0, "Retention policy specifies 90 days storage.")],
        doc_empty.id: [],
        doc_foreign.id: [_make_chunk(doc_foreign, 0, "Top secret foreign workspace content.")],
    }

    session = _FakeSession(members)
    gen = _FakeGenService(session)
    doc_repo = _FakeDocRepo(docs)
    chunk_repo = _FakeChunkRepo(chunks_by_doc)
    audit_repo = _FakeAuditRepo(session)

    sum_svc = SummarizationService(session=session, generation_service=gen, settings=settings)  # type: ignore[arg-type]
    quiz_svc = QuizGeneratorService(session=session, generation_service=gen, settings=settings)  # type: ignore[arg-type]
    cmp_svc = DocumentComparisonService(session=session, generation_service=gen, settings=settings)  # type: ignore[arg-type]

    for svc in (sum_svc, quiz_svc, cmp_svc):
        svc.documents = doc_repo  # type: ignore[assignment]
        svc.chunks = chunk_repo  # type: ignore[assignment]
        svc.audit = audit_repo  # type: ignore[assignment]

    state = {"user": viewer}
    app = create_app(settings_override=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: state["user"]
    app.dependency_overrides[get_summarization_service] = lambda: sum_svc
    app.dependency_overrides[get_quiz_generator_service] = lambda: quiz_svc
    app.dependency_overrides[get_document_comparison_service] = lambda: cmp_svc

    return {
        "client": TestClient(app),
        "state": state,
        "ws_a": ws_a.id,
        "doc_a": doc_a.id,
        "doc_b": doc_b.id,
        "doc_unindexed": doc_unindexed.id,
        "doc_empty": doc_empty.id,
        "doc_unsupported": doc_unsupported.id,
        "doc_foreign": doc_foreign.id,
        "session": session,
        "gen": gen,
        "audit": audit_repo,
        "viewer": viewer,
        "outsider": outsider,
    }


def test_study_tools_rbac_and_document_guards() -> None:
    env = _build_env()
    client = env["client"]
    base = f"/api/v1/workspaces/{env['ws_a']}/ai"

    # Outsider rejected on all 3 endpoints.
    env["state"]["user"] = env["outsider"]
    assert client.post(f"{base}/summarize/{env['doc_a']}").status_code == 403
    assert client.post(f"{base}/generate-quiz/{env['doc_a']}", json={}).status_code == 403
    cmp_body = {"document_ids": [str(env["doc_a"]), str(env["doc_b"])], "prompt": "Compare"}
    assert client.post(f"{base}/compare", json=cmp_body).status_code == 403

    env["state"]["user"] = env["viewer"]
    # Foreign workspace document -> 404 (zero Gemini call).
    assert client.post(f"{base}/summarize/{env['doc_foreign']}").status_code == 404
    assert client.post(f"{base}/generate-quiz/{env['doc_foreign']}", json={}).status_code == 404
    bad_cmp = {"document_ids": [str(env["doc_a"]), str(env["doc_foreign"])], "prompt": "Compare"}
    assert client.post(f"{base}/compare", json=bad_cmp).status_code == 404

    # Unindexed -> 409; unsupported format -> 422.
    assert client.post(f"{base}/summarize/{env['doc_unindexed']}").status_code == 409
    assert client.post(f"{base}/summarize/{env['doc_unsupported']}").status_code == 422

    # Validation bounds.
    bad_count = client.post(
        f"{base}/generate-quiz/{env['doc_a']}",
        json={"question_count": 16},
    )
    assert bad_count.status_code == 422
    assert (
        client.post(
            f"{base}/compare",
            json={"document_ids": [str(env["doc_a"]), str(env["doc_a"])], "prompt": "Dupes"},
        ).status_code
        == 422
    )
    assert len(env["gen"].calls) == 0


def test_summarize_releases_tx_before_gemini_and_handles_empty_doc() -> None:
    env = _build_env()
    client = env["client"]
    base = f"/api/v1/workspaces/{env['ws_a']}/ai"

    # Empty chunk document skips Gemini honestly.
    empty_res = client.post(f"{base}/summarize/{env['doc_empty']}")
    assert empty_res.status_code == 200
    assert empty_res.json()["insufficient_evidence"] is True
    assert len(env["gen"].calls) == 0

    env["session"].events.clear()
    env["gen"].next_result = GeminiJsonResult(
        data={
            "summary": "Specifies a 30-day retention window.",
            "key_points": ["30 days storage"],
            "takeaways": ["Confirm deletion schedule"],
            "insufficient_evidence": False,
            "citations": [{"source_ref": "S1", "quote": "specifies 30 days storage"}],
        },
        raw_text="{}",
        model="gemini-helium",
        interaction_id="ix_1",
        latency_ms=42,
    )
    res = client.post(f"{base}/summarize/{env['doc_a']}")
    assert res.status_code == 200
    body = res.json()
    assert body["insufficient_evidence"] is False
    assert body["citations"][0]["excerpt_type"] == "verbatim_quote"
    # Verify rollback occurred BEFORE Gemini call.
    rb_idx = env["session"].events.index("rollback")
    gem_idx = env["session"].events.index("gemini_call")
    assert rb_idx < gem_idx
    assert env["audit"].records[-1]["action"] == "ai.summarized"


def test_compare_explicit_complex_tier_no_silent_fallback_and_malformed_json() -> None:
    env = _build_env()
    client = env["client"]
    base = f"/api/v1/workspaces/{env['ws_a']}/ai"

    # Complex model failure must propagate deterministically without fallback.
    env["gen"].next_result = GeminiServiceError(
        "Model unavailable.",
        code="GEMINI_MODEL_FORBIDDEN",
        status_code=403,
        retryable=False,
    )
    err_res = client.post(
        f"{base}/compare",
        json={
            "document_ids": [str(env["doc_a"]), str(env["doc_b"])],
            "prompt": "Compare retention",
            "use_complex_model": True,
        },
    )
    assert err_res.status_code == 403
    assert err_res.json()["code"] == "GEMINI_MODEL_FORBIDDEN"
    assert env["gen"].calls[-1]["tier"] == "complex"

    # Malformed schema JSON maps cleanly to 502 GEMINI_INVALID_OUTPUT.
    env["gen"].next_result = GeminiJsonResult(
        data={"unexpected": True},
        raw_text="{}",
        model="gemini-helium",
        interaction_id="ix_2",
        latency_ms=10,
    )
    bad_res = client.post(f"{base}/generate-quiz/{env['doc_a']}", json={"question_count": 3})
    assert bad_res.status_code == 502
    assert bad_res.json()["code"] == "GEMINI_INVALID_OUTPUT"

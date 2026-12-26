"""Integration-style API tests for Phase 7 document upload, verification, RBAC, and isolation."""

from __future__ import annotations

import hashlib
import io
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.dialects import postgresql

from app.api.deps import get_current_user, get_db, get_document_service
from app.core.config import Settings, get_settings
from app.main import create_app
from app.models.enums import (
    DocumentFormat,
    DocumentUploadStatus,
    ProcessingStatus,
    WorkspaceRole,
    WorkspaceType,
)
from app.models.graph_and_audit import ActivityLog
from app.models.identity import User, Workspace, WorkspaceMember
from app.models.knowledge import Document, DocumentProcessingJob
from app.services.document_service import DocumentService
from app.services.r2_storage import R2StorageService


class _FakeS3Client:
    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.get_object_calls: list[str] = []
        self.deleted_keys: list[str] = []

    def generate_presigned_url(
        self,
        *,
        ClientMethod: str,
        Params: dict[str, Any],
        ExpiresIn: int,
    ) -> str:
        del ExpiresIn
        return f"https://example.r2.cloudflarestorage.com/{Params['Key']}?m={ClientMethod}"

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        del Bucket
        if Key not in self.objects:
            err = RuntimeError("NotFound")
            err.response = {  # type: ignore[attr-defined]
                "Error": {"Code": "404"},
                "ResponseMetadata": {"HTTPStatusCode": 404},
            }
            raise err
        body, ctype = self.objects[Key]
        return {"ContentLength": len(body), "ContentType": ctype}

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        del Bucket
        self.get_object_calls.append(Key)
        body, _ = self.objects[Key]
        return {"Body": io.BytesIO(body)}

    def delete_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        del Bucket
        self.deleted_keys.append(Key)
        self.objects.pop(Key, None)
        return {}


class _DocStore:
    def __init__(self) -> None:
        self.workspaces: dict[uuid.UUID, Workspace] = {}
        self.members: dict[tuple[uuid.UUID, uuid.UUID], WorkspaceMember] = {}
        self.documents: dict[uuid.UUID, Document] = {}
        self.jobs: list[DocumentProcessingJob] = []
        self.collections: dict[uuid.UUID, uuid.UUID] = {}  # collection_id -> workspace_id
        self.audit: list[dict[str, Any]] = []
        self.outbox_rows: dict[uuid.UUID, Any] = {}
        self.dispatched_job_ids: list[uuid.UUID] = []
        self.commits = 0
        self.rollbacks = 0


class _DocSessionStub:
    """Minimal session stub for RBAC lookups and Phase 8 enqueue_ingestion_job calls."""

    def __init__(self, store: _DocStore) -> None:
        self.store = store

    def execute(self, stmt: Any) -> Any:
        compiled = (
            stmt.compile(dialect=postgresql.dialect())
            if getattr(stmt, "__module__", "").startswith("sqlalchemy.dialects.postgresql")
            else stmt.compile()
        )
        sql = str(compiled)
        sql_lower = sql.lower()
        params = compiled.params
        if "pending_storage_deletions" in sql_lower:
            return self._execute_outbox(sql_lower, params)
        if "knowledge_edge" in sql_lower or "knowledge_node" in sql_lower:

            class _EmptyScalars:
                def all(self) -> list[Any]:
                    return []

            class _EmptyRes:
                rowcount = 0

                def scalars(self) -> _EmptyScalars:
                    return _EmptyScalars()

                def all(self) -> list[Any]:
                    return []

                def scalar_one_or_none(self) -> Any:
                    return None

            return _EmptyRes()

        if "from workspaces" in sql_lower and "workspace_members" not in sql_lower:
            ws_id = params.get("id_1")
            ws = self.store.workspaces.get(ws_id) if ws_id is not None else None

            class _WsRes:
                def scalar_one_or_none(self) -> Any:
                    return ws

            return _WsRes()

        if "document_processing_jobs" in sql:
            ws_id = params.get("workspace_id_1")
            doc_id = params.get("document_id_1")
            active_statuses = {
                ProcessingStatus.PENDING,
                ProcessingStatus.EXTRACTING,
                ProcessingStatus.EMBEDDING,
            }
            matches = [
                j
                for j in self.store.jobs
                if j.workspace_id == ws_id
                and j.document_id == doc_id
                and j.status in active_statuses
            ]
            matches.sort(key=lambda j: j.created_at, reverse=True)
            row = matches[0] if matches else None

            class _JobRes:
                def scalar_one_or_none(self) -> Any:
                    return row

            return _JobRes()

        ws_id = params.get("workspace_id_1")
        user_id = params.get("user_id_1")
        member = self.store.members.get((ws_id, user_id)) if ws_id and user_id else None

        class _Res:
            def scalar_one_or_none(self) -> Any:
                return member

        return _Res()

    def add(self, obj: Any) -> None:
        now = datetime.now(UTC)
        if isinstance(obj, DocumentProcessingJob):
            if obj.created_at is None:
                obj.created_at = now
            if obj.updated_at is None:
                obj.updated_at = now
            self.store.jobs.append(obj)
        elif isinstance(obj, ActivityLog):
            self.store.audit.append(
                {
                    "workspace_id": obj.workspace_id,
                    "actor_user_id": obj.actor_user_id,
                    "action": obj.action,
                    "resource_type": obj.resource_type,
                    "resource_id": obj.resource_id,
                    "metadata": obj.metadata_json,
                }
            )

    def flush(self) -> None:
        return None

    def commit(self) -> None:
        self.store.commits += 1

    def rollback(self) -> None:
        self.store.rollbacks += 1

    def _execute_outbox(self, sql_lower: str, params: dict[str, Any]) -> Any:
        if sql_lower.startswith("insert into pending_storage_deletions"):
            key_sha256 = params["object_key_sha256"]
            duplicate = any(
                r.object_key_sha256 == key_sha256 and r.status in ("pending", "leasing")
                for r in self.store.outbox_rows.values()
            )
            inserted_id = None if duplicate else params["id"]
            if inserted_id is not None:
                self.store.outbox_rows[inserted_id] = SimpleNamespace(
                    id=inserted_id,
                    workspace_id=params.get("workspace_id"),
                    document_id=params.get("document_id"),
                    object_key=params["object_key"],
                    object_key_sha256=key_sha256,
                    reason=params["reason"],
                    status=params["status"],
                    attempts=params["attempts"],
                    max_attempts=params["max_attempts"],
                    next_attempt_at=params["next_attempt_at"],
                    lease_token=params.get("lease_token"),
                    lease_generation=params["lease_generation"],
                    lease_expires_at=params.get("lease_expires_at"),
                    last_error_code=params.get("last_error_code"),
                    created_at=params["created_at"],
                    updated_at=params["updated_at"],
                    completed_at=params.get("completed_at"),
                )

            class _InsertRes:
                def scalar_one_or_none(self) -> Any:
                    return inserted_id

            return _InsertRes()

        if sql_lower.startswith("select"):
            target_id = params.get("id_1")
            row = self.store.outbox_rows.get(target_id) if target_id is not None else None
            if row is not None and row.status not in ("pending", "leasing"):
                row = None

            class _SelectRes:
                def scalar_one_or_none(self) -> Any:
                    return row

            return _SelectRes()

        if sql_lower.startswith("update pending_storage_deletions"):
            target_id = params.get("id_1")
            row = self.store.outbox_rows.get(target_id) if target_id is not None else None
            matched = (
                row is not None
                and row.status == params.get("status_1")
                and row.lease_token == params.get("lease_token_1")
                and row.lease_generation == params.get("lease_generation_1")
            )
            if matched and row is not None:
                for field in (
                    "status",
                    "attempts",
                    "next_attempt_at",
                    "lease_token",
                    "lease_expires_at",
                    "last_error_code",
                    "updated_at",
                    "completed_at",
                ):
                    if field in params:
                        setattr(row, field, params[field])

            class _UpdateRes:
                rowcount = 1 if matched else 0

            return _UpdateRes()

        class _NoopRes:
            rowcount = 0

            def scalar_one_or_none(self) -> Any:
                return None

        return _NoopRes()

    def refresh(self, obj: Any) -> None:
        del obj


class _FakeDocRepo:
    def __init__(self, store: _DocStore) -> None:
        self.store = store

    def add(self, doc: Document) -> Document:
        now = datetime.now(UTC)
        if doc.created_at is None:
            doc.created_at = now
        if doc.updated_at is None:
            doc.updated_at = now
        self.store.documents[doc.id] = doc
        return doc

    def delete(self, doc: Document) -> None:
        self.store.documents.pop(doc.id, None)

    def get_in_workspace(
        self,
        *,
        entity_id: uuid.UUID,
        workspace_id: uuid.UUID,
    ) -> Document | None:
        doc = self.store.documents.get(entity_id)
        if doc is None or doc.workspace_id != workspace_id:
            return None
        return doc

    def get_by_id_for_update(
        self,
        *,
        document_id: uuid.UUID,
        workspace_id: uuid.UUID,
    ) -> Document | None:
        return self.get_in_workspace(entity_id=document_id, workspace_id=workspace_id)

    def list_filtered(
        self,
        *,
        workspace_id: uuid.UUID,
        doc_format: DocumentFormat | None = None,
        q: str | None = None,
        sort: str = "recent",
        **_: Any,
    ) -> list[Document]:
        rows = [d for d in self.store.documents.values() if d.workspace_id == workspace_id]
        if doc_format is not None:
            rows = [d for d in rows if d.format == doc_format]
        if q:
            needle = q.lower()
            rows = [d for d in rows if needle in d.title.lower()]
        if sort == "title":
            rows.sort(key=lambda d: d.title.lower())
        elif sort == "size":
            rows.sort(key=lambda d: d.size_bytes, reverse=True)
        return rows

    def list_stale_awaiting_uploads(
        self,
        *,
        workspace_id: uuid.UUID,
        cutoff: datetime,
        limit: int = 200,
    ) -> list[Document]:
        del limit
        return [
            d
            for d in self.store.documents.values()
            if d.workspace_id == workspace_id
            and d.upload_status == DocumentUploadStatus.AWAITING_UPLOAD
            and d.created_at < cutoff
        ]


class _FakeCollectionRepo:
    def __init__(self, store: _DocStore) -> None:
        self.store = store

    def exists_in_workspace(
        self,
        *,
        collection_id: uuid.UUID,
        workspace_id: uuid.UUID,
    ) -> bool:
        return self.store.collections.get(collection_id) == workspace_id


class _FakeAuditRepo:
    def __init__(self, store: _DocStore) -> None:
        self.store = store

    def record(self, **kwargs: Any) -> None:
        self.store.audit.append(kwargs)


class _FakeJobRepo:
    def __init__(self, store: _DocStore) -> None:
        self.store = store

    def latest_for_document(
        self,
        *,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
    ) -> DocumentProcessingJob | None:
        matches = [
            j
            for j in self.store.jobs
            if j.workspace_id == workspace_id and j.document_id == document_id
        ]
        matches.sort(key=lambda j: j.created_at, reverse=True)
        return matches[0] if matches else None

    def latest_for_documents(
        self,
        *,
        workspace_id: uuid.UUID,
        document_ids: list[uuid.UUID],
    ) -> dict[uuid.UUID, DocumentProcessingJob]:
        wanted = set(document_ids)
        latest: dict[uuid.UUID, DocumentProcessingJob] = {}
        for job in sorted(self.store.jobs, key=lambda j: j.created_at, reverse=True):
            if (
                job.workspace_id == workspace_id
                and job.document_id in wanted
                and job.document_id not in latest
            ):
                latest[job.document_id] = job
        return latest

    def get_active_for_document(
        self,
        *,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
        for_update: bool = False,
    ) -> DocumentProcessingJob | None:
        del for_update
        active_statuses = {
            ProcessingStatus.PENDING,
            ProcessingStatus.EXTRACTING,
            ProcessingStatus.EMBEDDING,
        }
        matches = [
            j
            for j in self.store.jobs
            if j.workspace_id == workspace_id
            and j.document_id == document_id
            and j.status in active_statuses
        ]
        matches.sort(key=lambda j: j.created_at, reverse=True)
        return matches[0] if matches else None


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


def _build_env():
    settings = Settings(
        app_env="development",
        max_upload_size_mb=1,
        r2_account_id="acct",
        r2_access_key_id=SecretStr("key"),
        r2_secret_access_key=SecretStr("secret"),
        r2_bucket_name="nexora-test",
        r2_stale_upload_ttl_hours=24,
    )
    store = _DocStore()
    s3 = _FakeS3Client()
    session = _DocSessionStub(store)
    r2 = R2StorageService(settings=settings, client=s3)

    owner = _make_user("owner")
    editor1 = _make_user("editor1")
    editor2 = _make_user("editor2")
    viewer = _make_user("viewer")
    outsider = _make_user("outsider")

    now = datetime.now(UTC)
    ws = Workspace(
        id=uuid.uuid4(),
        name="Alpha",
        type=WorkspaceType.SHARED,
        owner_id=owner.id,
        created_at=now,
        updated_at=now,
    )
    store.workspaces[ws.id] = ws
    other_ws_id = uuid.uuid4()
    other_collection_id = uuid.uuid4()
    store.collections[other_collection_id] = other_ws_id

    for user, role in [
        (owner, WorkspaceRole.OWNER),
        (editor1, WorkspaceRole.EDITOR),
        (editor2, WorkspaceRole.EDITOR),
        (viewer, WorkspaceRole.VIEWER),
    ]:
        store.members[(ws.id, user.id)] = WorkspaceMember(
            workspace_id=ws.id,
            user_id=user.id,
            role=role,
            joined_at=now,
        )

    service = DocumentService(
        session=session,  # type: ignore[arg-type]
        r2_storage=r2,
        settings=settings,
    )
    service.documents = _FakeDocRepo(store)  # type: ignore[assignment]
    service.collections = _FakeCollectionRepo(store)  # type: ignore[assignment]
    service.jobs = _FakeJobRepo(store)  # type: ignore[assignment]
    service.audit = _FakeAuditRepo(store)  # type: ignore[assignment]

    state = {"user": editor1}
    import app.api.v1.endpoints.documents as docs_endpoint

    def _capture_dispatch(*, job_id: uuid.UUID, **_: Any) -> None:
        store.dispatched_job_ids.append(job_id)

    docs_endpoint.dispatch_ingestion_job = _capture_dispatch  # type: ignore[assignment]

    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: state["user"]
    app.dependency_overrides[get_document_service] = lambda: service

    return (
        TestClient(app),
        state,
        store,
        s3,
        ws.id,
        other_collection_id,
        {
            "owner": owner,
            "editor1": editor1,
            "editor2": editor2,
            "viewer": viewer,
            "outsider": outsider,
        },
    )


def test_full_three_step_upload_confirm_download_and_mass_assignment_guard() -> None:
    client, state, store, s3, ws_id, other_col_id, users = _build_env()
    base = f"/api/v1/workspaces/{ws_id}/documents"

    # Mass assignment of server-owned fields is rejected with 422.
    bad = client.post(
        f"{base}/upload-url",
        json={
            "filename": "notes.pdf",
            "content_type": "application/pdf",
            "size_bytes": 200,
            "storage_verified": True,
        },
    )
    assert bad.status_code == 422

    # Cross-workspace collection_id is rejected.
    cross = client.post(
        f"{base}/upload-url",
        json={
            "filename": "notes.pdf",
            "content_type": "application/pdf",
            "size_bytes": 200,
            "collection_id": str(other_col_id),
        },
    )
    assert cross.status_code == 404

    # Step 1: editor1 initiates upload.
    init = client.post(
        f"{base}/upload-url",
        json={"filename": "notes.pdf", "content_type": "application/pdf", "size_bytes": 18},
    )
    assert init.status_code == 201
    doc_id = uuid.UUID(init.json()["document"]["id"])
    assert init.json()["document"]["upload_status"] == "awaiting_upload"
    assert "r2_object_key" not in init.json()["document"]

    # Download is blocked before verification.
    assert client.get(f"{base}/{doc_id}/download-url").status_code == 409

    # Step 2: simulate direct browser PUT into private R2.
    payload = b"%PDF-1.7\nNexora OK"
    obj_key = store.documents[doc_id].r2_object_key
    s3.objects[obj_key] = (payload, "application/pdf")

    # Step 3: confirm verifies HEAD size, streams content, computes full SHA-256.
    confirm = client.post(f"{base}/{doc_id}/confirm")
    assert confirm.status_code == 200
    body = confirm.json()
    assert body["upload_status"] == "uploaded"
    assert body["storage_verified"] is True
    assert body["sha256_checksum"] == hashlib.sha256(payload).hexdigest()

    # Viewer can list & download, but cannot upload or delete.
    state["user"] = users["viewer"]
    assert len(client.get(base).json()) == 1
    assert client.get(f"{base}/{doc_id}/download-url").status_code == 200
    assert client.delete(f"{base}/{doc_id}").status_code == 403
    assert (
        client.post(
            f"{base}/upload-url",
            json={"filename": "v.txt", "content_type": "text/plain", "size_bytes": 10},
        ).status_code
        == 403
    )

    # Outsider is completely blocked.
    state["user"] = users["outsider"]
    assert client.get(base).status_code == 403


def test_confirm_checks_head_size_before_streaming_and_cleans_up_invalid_objects() -> None:
    client, _state, store, s3, ws_id, _other_col_id, _users = _build_env()
    base = f"/api/v1/workspaces/{ws_id}/documents"

    # Case A: Oversized object rejected via HEAD without calling get_object().
    init = client.post(
        f"{base}/upload-url",
        json={"filename": "big.pdf", "content_type": "application/pdf", "size_bytes": 100},
    )
    doc_id = uuid.UUID(init.json()["document"]["id"])
    obj_key = store.documents[doc_id].r2_object_key
    s3.objects[obj_key] = (b"%PDF-1.7\n" + b"X" * (2 * 1024 * 1024), "application/pdf")

    res = client.post(f"{base}/{doc_id}/confirm")
    assert res.status_code == 422
    assert res.json()["code"] == "FILE_TOO_LARGE"
    assert obj_key not in s3.get_object_calls
    assert obj_key not in s3.objects
    assert store.documents[doc_id].upload_status == DocumentUploadStatus.FAILED

    # Case B: Disguised executable fails signature check, deletes R2 blob, and supports retry.
    init2 = client.post(
        f"{base}/upload-url",
        json={"filename": "bad.pdf", "content_type": "application/pdf", "size_bytes": 20},
    )
    doc_id2 = uuid.UUID(init2.json()["document"]["id"])
    old_key = store.documents[doc_id2].r2_object_key
    s3.objects[old_key] = (b"MZ\x90\x00not a pdf!", "application/pdf")

    bad_confirm = client.post(f"{base}/{doc_id2}/confirm")
    assert bad_confirm.status_code == 422
    assert bad_confirm.json()["code"] == "INVALID_FILE_SIGNATURE"
    assert old_key not in s3.objects
    assert store.documents[doc_id2].upload_status == DocumentUploadStatus.FAILED

    retried = client.post(f"{base}/{doc_id2}/retry-upload")
    assert retried.status_code == 200
    assert retried.json()["document"]["upload_status"] == "awaiting_upload"
    new_key = store.documents[doc_id2].r2_object_key
    assert new_key != old_key
    assert len(store.outbox_rows) == 1
    outbox_row = next(iter(store.outbox_rows.values()))
    assert outbox_row.object_key == old_key
    assert outbox_row.object_key != new_key
    assert outbox_row.reason == "upload_retry_superseded"
    assert outbox_row.status == "completed"


def test_editor_delete_checks_actual_uploader_and_owner_can_cleanup_stale() -> None:
    client, state, store, s3, ws_id, _other_col_id, users = _build_env()
    base = f"/api/v1/workspaces/{ws_id}/documents"

    # editor1 uploads a document.
    state["user"] = users["editor1"]
    init = client.post(
        f"{base}/upload-url",
        json={"filename": "mine.txt", "content_type": "text/plain", "size_bytes": 12},
    )
    doc_id = uuid.UUID(init.json()["document"]["id"])

    # editor2 cannot delete editor1's document.
    state["user"] = users["editor2"]
    assert client.delete(f"{base}/{doc_id}").status_code == 403

    # editor2 cannot run stale cleanup (OWNER only).
    assert client.post(f"{base}/cleanup-stale").status_code == 403

    # Age the record and let owner clean up stale uploads.
    store.documents[doc_id].created_at = datetime.now(UTC) - timedelta(hours=30)
    s3.objects[store.documents[doc_id].r2_object_key] = (b"stale", "text/plain")
    state["user"] = users["owner"]
    cleaned = client.post(f"{base}/cleanup-stale")
    assert cleaned.status_code == 200
    assert cleaned.json()["deleted_count"] == 1
    assert cleaned.json()["r2_objects_deleted"] == 1
    assert doc_id not in store.documents

    # Owner can delete a document uploaded by editor1.
    state["user"] = users["editor1"]
    init2 = client.post(
        f"{base}/upload-url",
        json={"filename": "owner_del.txt", "content_type": "text/plain", "size_bytes": 12},
    )
    doc_id2 = uuid.UUID(init2.json()["document"]["id"])
    state["user"] = users["owner"]
    assert client.delete(f"{base}/{doc_id2}").status_code == 204
    assert doc_id2 not in store.documents
    assert len(store.outbox_rows) == 2
    assert all(row.status == "completed" for row in store.outbox_rows.values())


def test_phase8_confirm_enqueues_job_status_and_retry_rbac() -> None:
    client, state, store, s3, ws_id, _other_col_id, users = _build_env()
    base = f"/api/v1/workspaces/{ws_id}/documents"

    # Unverified upload cannot be manually retried for ingestion.
    state["user"] = users["editor1"]
    init = client.post(
        f"{base}/upload-url",
        json={"filename": "guide.md", "content_type": "text/markdown", "size_bytes": 16},
    )
    doc_id = uuid.UUID(init.json()["document"]["id"])
    assert client.post(f"{base}/{doc_id}/retry").status_code == 409

    # Upload and confirm: enqueues a pending ingestion job and dispatches it post-commit.
    payload = b"# Nexora\nHello!!"
    s3.objects[store.documents[doc_id].r2_object_key] = (payload, "text/markdown")
    confirm = client.post(f"{base}/{doc_id}/confirm")
    assert confirm.status_code == 200
    body = confirm.json()
    assert body["latest_job"]["status"] == "pending"
    assert "lease_token" not in body["latest_job"]
    assert len(store.dispatched_job_ids) == 1
    first_job_id = uuid.UUID(body["latest_job"]["id"])
    assert store.dispatched_job_ids[0] == first_job_id
    assert store.jobs[0].source_sha256 == hashlib.sha256(payload).hexdigest()

    # Active pending job rejects duplicate manual retry with 409.
    assert client.post(f"{base}/{doc_id}/retry").status_code == 409

    # Mark first job failed so EDITOR+ can enqueue a fresh retry job preserving history.
    store.jobs[0].status = ProcessingStatus.FAILED
    store.jobs[0].last_error = "Temporary error"
    store.jobs[0].attempt_count = store.jobs[0].max_attempts
    store.jobs[0].completed_at = datetime.now(UTC)
    store.jobs[0].created_at = datetime.now(UTC) - timedelta(seconds=10)

    # VIEWER can read status (no lease_token leaked) but cannot trigger retry.
    state["user"] = users["viewer"]
    status_res = client.get(f"{base}/{doc_id}/status")
    assert status_res.status_code == 200
    assert status_res.json()["latest_job"]["status"] == "failed"
    assert "lease_token" not in status_res.json()["latest_job"]
    assert client.post(f"{base}/{doc_id}/retry").status_code == 403

    # Outsider cannot read status or retry.
    state["user"] = users["outsider"]
    assert client.get(f"{base}/{doc_id}/status").status_code == 403
    assert client.post(f"{base}/{doc_id}/retry").status_code == 403

    # EDITOR retries: inserts a brand-new pending job with fresh budget and dispatches it.
    state["user"] = users["editor2"]
    retried = client.post(f"{base}/{doc_id}/retry")
    assert retried.status_code == 202
    new_job = retried.json()["latest_job"]
    assert uuid.UUID(new_job["id"]) != first_job_id
    assert new_job["status"] == "pending"
    assert new_job["attempt_count"] == 0
    assert "lease_token" not in new_job
    assert len(store.jobs) == 2
    assert len(store.dispatched_job_ids) == 2
    assert store.dispatched_job_ids[1] == uuid.UUID(new_job["id"])

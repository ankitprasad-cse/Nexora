"""Tests for all 23 Nexora SQLAlchemy ORM models, relationships, constraints, and indexes."""

from __future__ import annotations

import pytest
from pgvector.sqlalchemy import Vector
from sqlalchemy import CheckConstraint, ForeignKeyConstraint, UniqueConstraint
from sqlalchemy.dialects.postgresql import TSVECTOR

import app.models  # noqa: F401
from app.db.base import Base
from app.models import EMBEDDING_DIMENSIONS, User
from app.models.enums import GraphNodeType
from app.repositories.base import WorkspaceScopedRepository

EXPECTED_TABLES = {
    "users",
    "workspaces",
    "workspace_members",
    "invitations",
    "collections",
    "documents",
    "document_chunks",
    "tags",
    "document_tags",
    "document_processing_jobs",
    "conversations",
    "messages",
    "message_sources",
    "knowledge_nodes",
    "knowledge_edges",
    "knowledge_node_mentions",
    "knowledge_edge_evidence",
    "activity_logs",
    "webhook_events",
    "pending_storage_deletions",
    "rate_limit_admissions",
    "rate_limit_key_hits",
    "rate_limit_tier_state",
}

TENANT_SCOPED_TABLES = EXPECTED_TABLES - {
    "users",
    "workspaces",
    "document_tags",
    "webhook_events",
    "pending_storage_deletions",
    "rate_limit_admissions",
    "rate_limit_key_hits",
    "rate_limit_tier_state",
}

# Tables enforced via composite workspace-scoped FK rather than a bare workspaces.id FK.
COMPOSITE_WS_FK_TABLES = {
    "document_chunks": "documents",
    "knowledge_edges": "knowledge_nodes",
    "knowledge_node_mentions": "knowledge_nodes",
    "knowledge_edge_evidence": "knowledge_edges",
}


def test_metadata_registers_all_23_tables() -> None:
    assert set(Base.metadata.tables.keys()) == EXPECTED_TABLES


def test_graph_node_type_enum_has_expected_unique_members() -> None:
    expected = {
        "concept",
        "topic",
        "document",
        "person",
        "organization",
        "technology",
        "location",
        "other",
    }
    assert {member.value for member in GraphNodeType} == expected


def test_all_tenant_scoped_tables_have_indexed_workspace_fk() -> None:
    for table_name in TENANT_SCOPED_TABLES:
        table = Base.metadata.tables[table_name]
        assert "workspace_id" in table.c, f"{table_name} is missing workspace_id"
        col = table.c.workspace_id
        assert col.nullable is False, f"{table_name}.workspace_id must be NOT NULL"
        if table_name in COMPOSITE_WS_FK_TABLES:
            parent_table = COMPOSITE_WS_FK_TABLES[table_name]
            comp_fks = [
                c
                for c in table.constraints
                if isinstance(c, ForeignKeyConstraint)
                and "workspace_id" in [el.parent.name for el in c.elements]
                and any(el.column.table.name == parent_table for el in c.elements)
            ]
            assert comp_fks, f"{table_name} must enforce composite workspace FK to {parent_table}"
        else:
            fk_targets = {fk.target_fullname for fk in col.foreign_keys}
            assert "workspaces.id" in fk_targets, (
                f"{table_name}.workspace_id must reference workspaces"
            )
        indexed_cols = {idx_col.name for idx in table.indexes for idx_col in idx.columns}
        assert "workspace_id" in indexed_cols, f"{table_name}.workspace_id must be indexed"


def test_document_chunks_embedding_is_1536_dims_with_hnsw_cosine_index() -> None:
    table = Base.metadata.tables["document_chunks"]
    assert EMBEDDING_DIMENSIONS == 1536
    embedding_col = table.c.embedding
    assert isinstance(embedding_col.type, Vector)
    assert embedding_col.type.dim == 1536

    hnsw_indexes = [
        idx for idx in table.indexes if idx.dialect_options["postgresql"].get("using") == "hnsw"
    ]
    assert len(hnsw_indexes) == 1
    hnsw = hnsw_indexes[0]
    assert hnsw.dialect_options["postgresql"].get("ops") == {"embedding": "vector_cosine_ops"}


def test_document_chunks_has_persisted_tsvector_and_gin_index() -> None:
    table = Base.metadata.tables["document_chunks"]
    search_col = table.c.search_vector
    assert isinstance(search_col.type, TSVECTOR)
    assert search_col.computed is not None
    assert search_col.computed.persisted is True

    gin_indexes = [
        idx for idx in table.indexes if idx.dialect_options["postgresql"].get("using") == "gin"
    ]
    assert len(gin_indexes) == 1


def test_critical_check_and_unique_constraints_exist() -> None:
    invitations = Base.metadata.tables["invitations"]
    inv_checks = [str(c.sqltext) for c in invitations.constraints if isinstance(c, CheckConstraint)]
    assert any("role <> 'owner'" in sql for sql in inv_checks)

    conversations = Base.metadata.tables["conversations"]
    conv_checks = [
        str(c.sqltext) for c in conversations.constraints if isinstance(c, CheckConstraint)
    ]
    assert any("general" in sql and "scope_document_id IS NULL" in sql for sql in conv_checks)

    documents = Base.metadata.tables["documents"]
    doc_checks = [str(c.sqltext) for c in documents.constraints if isinstance(c, CheckConstraint)]
    assert any("size_bytes > 0" in sql for sql in doc_checks)

    edges = Base.metadata.tables["knowledge_edges"]
    edge_checks = [str(c.sqltext) for c in edges.constraints if isinstance(c, CheckConstraint)]
    assert any("source_node_id <> target_node_id" in sql for sql in edge_checks)

    members = Base.metadata.tables["workspace_members"]
    member_uqs = [
        {c.name for c in u.columns} for u in members.constraints if isinstance(u, UniqueConstraint)
    ]
    assert {"workspace_id", "user_id"} in member_uqs

    webhook_events = Base.metadata.tables["webhook_events"]
    webhook_uqs = [
        {c.name for c in u.columns}
        for u in webhook_events.constraints
        if isinstance(u, UniqueConstraint)
    ]
    assert {"provider", "event_id"} in webhook_uqs
    assert "event_occurred_at" in webhook_events.c
    assert webhook_events.c.event_occurred_at.nullable is True
    assert webhook_events.c.received_at.nullable is False

    users = Base.metadata.tables["users"]
    assert "clerk_updated_at" in users.c
    assert users.c.clerk_updated_at.nullable is True

    assert "upload_status" in documents.c
    assert documents.c.upload_status.nullable is False
    assert "storage_verified" in documents.c
    assert documents.c.storage_verified.nullable is False
    assert "sha256_checksum" in documents.c
    assert documents.c.sha256_checksum.nullable is True
    assert "uploaded_at" in documents.c
    assert documents.c.uploaded_at.nullable is True
    assert "indexed_sha256" in documents.c
    assert documents.c.indexed_sha256.nullable is True
    doc_index_names = {idx.name for idx in documents.indexes}
    assert "ix_documents_ws_upload_status_created" in doc_index_names

    chunks = Base.metadata.tables["document_chunks"]
    assert "content_sha256" in chunks.c

    jobs = Base.metadata.tables["document_processing_jobs"]
    for col_name in (
        "max_attempts",
        "source_sha256",
        "lease_owner",
        "lease_token",
        "lease_generation",
        "lease_expires_at",
        "next_retry_at",
        "warnings_json",
    ):
        assert col_name in jobs.c, f"document_processing_jobs missing {col_name}"
    job_index_names = {idx.name for idx in jobs.indexes}
    assert "ix_processing_jobs_recovery" in job_index_names
    assert "uq_processing_jobs_one_active_per_doc" in job_index_names


def test_phase15_provenance_constraints_and_cascades() -> None:
    documents = Base.metadata.tables["documents"]
    assert "graph_status" in documents.c
    assert "graph_indexed_sha256" in documents.c
    doc_uqs = {c.name for c in documents.constraints if isinstance(c, UniqueConstraint)}
    assert "uq_documents_ws_id" in doc_uqs

    chunks = Base.metadata.tables["document_chunks"]
    chunk_uqs = {c.name for c in chunks.constraints if isinstance(c, UniqueConstraint)}
    assert "uq_chunks_ws_doc_id" in chunk_uqs
    doc_comp_fk = next(
        c
        for c in chunks.constraints
        if isinstance(c, ForeignKeyConstraint) and c.name == "fk_document_chunks_ws_doc"
    )
    assert doc_comp_fk.ondelete == "CASCADE"

    edges = Base.metadata.tables["knowledge_edges"]
    edge_checks = [str(c.sqltext) for c in edges.constraints if isinstance(c, CheckConstraint)]
    assert any("legacy_unverified" in sql for sql in edge_checks)
    assert edges.c.confidence.nullable is True

    for table_name, fk_name in (
        ("knowledge_node_mentions", "fk_knode_mentions_ws_doc_chunk"),
        ("knowledge_edge_evidence", "fk_kedge_evidence_ws_doc_chunk"),
    ):
        table = Base.metadata.tables[table_name]
        chunk_fk = next(
            c
            for c in table.constraints
            if isinstance(c, ForeignKeyConstraint) and c.name == fk_name
        )
        assert [el.parent.name for el in chunk_fk.elements] == [
            "workspace_id",
            "document_id",
            "chunk_id",
        ]
        assert [el.column.name for el in chunk_fk.elements] == [
            "workspace_id",
            "document_id",
            "id",
        ]
        assert chunk_fk.ondelete == "CASCADE"


def test_foreign_key_cascade_behaviors() -> None:
    workspaces = Base.metadata.tables["workspaces"]
    owner_fk = next(iter(workspaces.c.owner_id.foreign_keys))
    assert owner_fk.ondelete == "RESTRICT"

    documents = Base.metadata.tables["documents"]
    ws_fk = next(iter(documents.c.workspace_id.foreign_keys))
    col_fk = next(iter(documents.c.collection_id.foreign_keys))
    assert ws_fk.ondelete == "CASCADE"
    assert col_fk.ondelete == "SET NULL"

    chunks = Base.metadata.tables["document_chunks"]
    comp_fk = next(
        c
        for c in chunks.constraints
        if isinstance(c, ForeignKeyConstraint) and c.name == "fk_document_chunks_ws_doc"
    )
    assert comp_fk.ondelete == "CASCADE"


def test_workspace_scoped_repository_rejects_unscoped_models() -> None:
    with pytest.raises(TypeError, match="workspace_id"):
        WorkspaceScopedRepository(session=None, model=User)  # type: ignore[arg-type]


def test_phase17_outbox_and_rate_limit_schema() -> None:
    outbox = Base.metadata.tables["pending_storage_deletions"]
    assert outbox.c.workspace_id.nullable is True
    ws_fk = next(iter(outbox.c.workspace_id.foreign_keys))
    assert ws_fk.target_fullname == "workspaces.id"
    assert ws_fk.ondelete == "SET NULL"
    outbox_idx_names = {idx.name for idx in outbox.indexes}
    assert {
        "uq_pending_storage_deletions_active_key",
        "ix_pending_storage_deletions_claim",
        "ix_pending_storage_deletions_completed",
        "ix_pending_storage_deletions_terminal",
    }.issubset(outbox_idx_names)

    admissions = Base.metadata.tables["rate_limit_admissions"]
    adm_uqs = {c.name for c in admissions.constraints if isinstance(c, UniqueConstraint)}
    assert "uq_rl_admissions_request_uid" in adm_uqs
    assert "uq_rl_admissions_id_tier" in adm_uqs

    hits = Base.metadata.tables["rate_limit_key_hits"]
    hit_uqs = {c.name for c in hits.constraints if isinstance(c, UniqueConstraint)}
    assert "uq_rl_key_hits_admission_scope" in hit_uqs
    comp_fk = next(
        c
        for c in hits.constraints
        if isinstance(c, ForeignKeyConstraint) and c.name == "fk_rl_key_hits_admission_tier"
    )
    assert [el.parent.name for el in comp_fk.elements] == ["admission_id", "tier"]
    assert [el.column.name for el in comp_fk.elements] == ["id", "tier"]
    assert comp_fk.ondelete == "CASCADE"
    assert hits.c.key_version.nullable is False

    tier_state = Base.metadata.tables["rate_limit_tier_state"]
    assert tier_state.c.tier.primary_key is True
    assert "last_pruned_at" in tier_state.c
    assert "total_rejected" in tier_state.c

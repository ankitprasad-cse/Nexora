"""Tests verifying Alembic configuration and migration chain integrity."""

from __future__ import annotations

import pathlib

from alembic.config import Config
from alembic.script import ScriptDirectory

BACKEND_ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_alembic_ini_has_no_hardcoded_credentials() -> None:
    ini_text = (BACKEND_ROOT / "alembic.ini").read_text(encoding="utf-8")
    assert "postgresql://" not in ini_text
    assert "postgresql+psycopg://" not in ini_text
    assert "sqlalchemy.url" not in ini_text


def test_alembic_has_single_head_revision_chain() -> None:
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    script = ScriptDirectory.from_config(cfg)

    heads = script.get_heads()
    assert heads == ["20261222_0006"]

    initial = script.get_revision("20261218_0001")
    assert initial is not None
    assert initial.down_revision is None

    second = script.get_revision("20261218_0002")
    assert second is not None
    assert second.down_revision == "20261218_0001"

    third = script.get_revision("20261218_0003")
    assert third is not None
    assert third.down_revision == "20261218_0002"

    fourth = script.get_revision("20261218_0004")
    assert fourth is not None
    assert fourth.down_revision == "20261218_0003"

    fifth = script.get_revision("20261218_0005")
    assert fifth is not None
    assert fifth.down_revision == "20261218_0004"

    sixth = script.get_revision("20261222_0006")
    assert sixth is not None
    assert sixth.down_revision == "20261218_0005"


def test_initial_migration_enables_pgvector_and_creates_all_tables() -> None:
    mig_path = BACKEND_ROOT / "alembic" / "versions" / "20261218_0001_initial_schema.py"
    source = mig_path.read_text(encoding="utf-8")

    assert "CREATE EXTENSION IF NOT EXISTS vector" in source
    assert "Vector(EMBEDDING_DIMENSIONS)" in source
    assert "EMBEDDING_DIMENSIONS = 1536" in source
    assert 'postgresql_using="hnsw"' in source
    assert '"vector_cosine_ops"' in source
    assert 'postgresql_using="gin"' in source
    assert "def upgrade() -> None:" in source
    assert "def downgrade() -> None:" in source


def test_webhook_idempotency_migration_is_additive() -> None:
    mig_path = BACKEND_ROOT / "alembic" / "versions" / "20261218_0002_webhook_idempotency.py"
    source = mig_path.read_text(encoding="utf-8")

    assert 'down_revision: str | None = "20261218_0001"' in source
    assert '"webhook_events"' in source
    assert '"clerk_updated_at"' in source
    assert "uq_webhook_events_provider_event_id" in source
    assert 'op.drop_table("webhook_events")' in source
    assert 'op.drop_column("users", "clerk_updated_at")' in source


def test_document_upload_lifecycle_migration_is_additive() -> None:
    mig_path = BACKEND_ROOT / "alembic" / "versions" / "20261218_0003_document_upload_lifecycle.py"
    source = mig_path.read_text(encoding="utf-8")

    assert 'down_revision: str | None = "20261218_0002"' in source
    assert "document_upload_status" in source
    assert '"upload_status"' in source
    assert '"storage_verified"' in source
    assert '"sha256_checksum"' in source
    assert '"uploaded_at"' in source
    assert "ix_documents_ws_upload_status_created" in source
    assert "def downgrade() -> None:" in source


def test_ingestion_leases_migration_is_additive() -> None:
    mig_path = (
        BACKEND_ROOT / "alembic" / "versions" / "20261218_0004_ingestion_leases_and_recovery.py"
    )
    source = mig_path.read_text(encoding="utf-8")

    assert 'down_revision: str | None = "20261218_0003"' in source
    assert '"indexed_sha256"' in source
    assert '"content_sha256"' in source
    assert '"lease_token"' in source
    assert '"lease_generation"' in source
    assert '"next_retry_at"' in source
    assert "uq_processing_jobs_one_active_per_doc" in source
    assert "ix_processing_jobs_recovery" in source
    assert "def downgrade() -> None:" in source


def test_knowledge_graph_provenance_migration_is_additive() -> None:
    mig_path = BACKEND_ROOT / "alembic" / "versions" / "20261218_0005_knowledge_graph_provenance.py"
    source = mig_path.read_text(encoding="utf-8")

    assert 'down_revision: str | None = "20261218_0004"' in source
    assert "uq_chunks_ws_doc_id" in source
    assert "uq_documents_ws_id" in source
    assert "fk_document_chunks_ws_doc" in source
    assert "knowledge_node_mentions" in source
    assert "knowledge_edge_evidence" in source
    assert "fk_knode_mentions_ws_doc_chunk" in source
    assert "fk_kedge_evidence_ws_doc_chunk" in source
    assert "legacy_unverified" in source
    assert "graph_status" in source
    assert "graph_indexed_sha256" in source
    assert "def downgrade() -> None:" in source


def test_phase17_outbox_and_rate_limit_migration() -> None:
    mig_path = (
        BACKEND_ROOT
        / "alembic"
        / "versions"
        / "20261222_0006_outbox_and_distributed_rate_limits.py"
    )
    source = mig_path.read_text(encoding="utf-8")

    assert 'down_revision: str | None = "20261218_0005"' in source
    assert "pending_storage_deletions" in source
    assert "rate_limit_admissions" in source
    assert "rate_limit_key_hits" in source
    assert "rate_limit_tier_state" in source
    assert "uq_pending_storage_deletions_active_key" in source
    assert "fk_rl_key_hits_admission_tier" in source
    assert "uq_rl_key_hits_admission_scope" in source
    assert "NEXORA_ALLOW_UNSAFE_OUTBOX_DOWNGRADE" in source
    assert "def downgrade() -> None:" in source


def test_orm_native_enums_serialize_lowercase_values() -> None:
    from sqlalchemy import Enum as SAEnum

    import app.models  # noqa: F401
    from app.db.base import Base

    enum_columns = []
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, SAEnum) and col.type.enum_class is not None:
                expected = [member.value for member in col.type.enum_class]
                assert list(col.type.enums) == expected, (
                    f"{table.name}.{col.name} serializes {col.type.enums!r} != {expected!r}"
                )
                enum_columns.append(f"{table.name}.{col.name}")

    assert len(enum_columns) == 10


def test_live_postgres_enum_values_and_claim_eligible_jobs() -> None:
    import os
    from datetime import UTC, datetime

    import pytest
    from sqlalchemy import Enum as SAEnum
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker

    db_url = os.getenv("TEST_DATABASE_URL")
    if not db_url:
        pytest.skip("Requires live PostgreSQL TEST_DATABASE_URL.")

    import app.models  # noqa: F401
    from app.db.base import Base
    from app.repositories.tenant import ProcessingJobRepository

    engine = create_engine(db_url)
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT t.typname, e.enumlabel "
                    "FROM pg_type t JOIN pg_enum e ON t.oid = e.enumtypid "
                    "ORDER BY t.typname, e.enumsortorder"
                )
            ).all()
        pg_enums: dict[str, list[str]] = {}
        for typname, label in rows:
            pg_enums.setdefault(typname, []).append(label)

        for table in Base.metadata.tables.values():
            for col in table.columns:
                if isinstance(col.type, SAEnum) and col.type.name in pg_enums:
                    assert list(col.type.enums) == pg_enums[col.type.name], (
                        f"PG enum mismatch on {table.name}.{col.name}: "
                        f"{col.type.enums!r} vs {pg_enums[col.type.name]!r}"
                    )

        factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
        with factory() as session:
            claimed, exhausted = ProcessingJobRepository(session).claim_eligible_jobs(
                now=datetime.now(UTC),
                batch_size=5,
                lease_owner="enum-regression-test",
                lease_seconds=30,
            )
            session.rollback()
            assert isinstance(claimed, list)
            assert isinstance(exhausted, list)
    finally:
        engine.dispose()

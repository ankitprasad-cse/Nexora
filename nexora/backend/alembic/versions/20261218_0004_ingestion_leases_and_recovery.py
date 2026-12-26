"""Additive ingestion idempotency, fenced worker leases, and durable job recovery schema.

Revision ID: 20261218_0004
Revises: 20261218_0003
Create Date: 2026-12-18 23:56:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "20261218_0004"
down_revision: str | None = "20261218_0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "documents",
        sa.Column("indexed_sha256", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "document_chunks",
        sa.Column("content_sha256", sa.String(length=64), nullable=True),
    )

    op.add_column(
        "document_processing_jobs",
        sa.Column(
            "max_attempts",
            sa.Integer(),
            server_default=sa.text("4"),
            nullable=False,
        ),
    )
    op.add_column(
        "document_processing_jobs",
        sa.Column("source_sha256", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "document_processing_jobs",
        sa.Column("lease_owner", sa.String(length=120), nullable=True),
    )
    op.add_column(
        "document_processing_jobs",
        sa.Column("lease_token", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "document_processing_jobs",
        sa.Column(
            "lease_generation",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.add_column(
        "document_processing_jobs",
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "document_processing_jobs",
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "document_processing_jobs",
        sa.Column(
            "warnings_json",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )

    op.create_check_constraint(
        "ck_document_processing_jobs_max_attempts_positive",
        "document_processing_jobs",
        "max_attempts >= 1",
    )
    op.create_check_constraint(
        "ck_document_processing_jobs_lease_generation_non_negative",
        "document_processing_jobs",
        "lease_generation >= 0",
    )
    op.create_index(
        "ix_processing_jobs_recovery",
        "document_processing_jobs",
        ["status", "next_retry_at", "lease_expires_at"],
    )
    op.create_index(
        "uq_processing_jobs_one_active_per_doc",
        "document_processing_jobs",
        ["document_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('pending', 'extracting', 'embedding')"),
    )


def downgrade() -> None:
    op.drop_index("uq_processing_jobs_one_active_per_doc", table_name="document_processing_jobs")
    op.drop_index("ix_processing_jobs_recovery", table_name="document_processing_jobs")
    op.drop_constraint(
        "ck_document_processing_jobs_lease_generation_non_negative",
        "document_processing_jobs",
        type_="check",
    )
    op.drop_constraint(
        "ck_document_processing_jobs_max_attempts_positive",
        "document_processing_jobs",
        type_="check",
    )
    op.drop_column("document_processing_jobs", "warnings_json")
    op.drop_column("document_processing_jobs", "next_retry_at")
    op.drop_column("document_processing_jobs", "lease_expires_at")
    op.drop_column("document_processing_jobs", "lease_generation")
    op.drop_column("document_processing_jobs", "lease_token")
    op.drop_column("document_processing_jobs", "lease_owner")
    op.drop_column("document_processing_jobs", "source_sha256")
    op.drop_column("document_processing_jobs", "max_attempts")
    op.drop_column("document_chunks", "content_sha256")
    op.drop_column("documents", "indexed_sha256")

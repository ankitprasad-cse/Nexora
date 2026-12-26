"""Additive document upload lifecycle columns for Cloudflare R2 presigned uploads.

Revision ID: 20261218_0003
Revises: 20261218_0002
Create Date: 2026-12-18 23:24:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "20261218_0003"
down_revision: str | None = "20261218_0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

document_upload_status = postgresql.ENUM(
    "awaiting_upload",
    "uploaded",
    "failed",
    name="document_upload_status",
    create_type=False,
)


def upgrade() -> None:
    bind = op.get_bind()
    document_upload_status.create(bind, checkfirst=True)

    op.add_column(
        "documents",
        sa.Column(
            "upload_status",
            document_upload_status,
            server_default=sa.text("'uploaded'"),
            nullable=False,
        ),
    )
    op.add_column(
        "documents",
        sa.Column(
            "storage_verified",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.add_column(
        "documents",
        sa.Column("sha256_checksum", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "documents",
        sa.Column("uploaded_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_documents_upload_status", "documents", ["upload_status"])
    op.create_index(
        "ix_documents_ws_upload_status_created",
        "documents",
        ["workspace_id", "upload_status", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_documents_ws_upload_status_created", table_name="documents")
    op.drop_index("ix_documents_upload_status", table_name="documents")
    op.drop_column("documents", "uploaded_at")
    op.drop_column("documents", "sha256_checksum")
    op.drop_column("documents", "storage_verified")
    op.drop_column("documents", "upload_status")

    bind = op.get_bind()
    document_upload_status.drop(bind, checkfirst=True)

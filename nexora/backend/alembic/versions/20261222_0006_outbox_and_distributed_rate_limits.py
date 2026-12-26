"""Durable R2 orphan-deletion outbox and distributed PostgreSQL rate-limit tables.

Revision ID: 20261222_0006
Revises: 20261218_0005
Create Date: 2026-12-22 08:00:00

Purely additive migration creating:
- ``pending_storage_deletions``: durable transactional outbox with fenced leases and
  ``ON DELETE SET NULL`` workspace attribution.
- ``rate_limit_admissions``: exactly one row per accepted HTTP request (eliminates
  dual-key Tier B1 double-counting in global aggregate limits).
- ``rate_limit_key_hits``: per-scope HMAC-SHA-256 hit rows linked via composite
  ``(admission_id, tier)`` FK with ``ON DELETE CASCADE``.
- ``rate_limit_tier_state``: per-tier sweep watermarks seeded for A, B1, B2, C, D.

SAFE DOWNGRADE:
``downgrade()`` refuses to drop ``pending_storage_deletions`` while any row remains
in ``pending``, ``leasing``, or ``failed_terminal`` status. Operators may pass
``NEXORA_ALLOW_UNSAFE_OUTBOX_DOWNGRADE=1`` ONLY after exporting and verifying all
unresolved rows so no cleanup work is silently lost.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "20261222_0006"
down_revision: str | None = "20261218_0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.migration.20261222_0006")
_RATE_LIMIT_TIERS = ("A", "B1", "B2", "C", "D")
_DOWNGRADE_OVERRIDE_ENV = "NEXORA_ALLOW_UNSAFE_OUTBOX_DOWNGRADE"


def _check_outbox_downgrade_safe(conn: sa.Connection, *, allow_override: bool) -> dict[str, int]:
    """Refuse downgrade if unresolved outbox rows exist unless explicitly overridden."""
    rows = conn.execute(
        sa.text(
            """
            SELECT status, COUNT(*) AS cnt
            FROM pending_storage_deletions
            WHERE status IN ('pending', 'leasing', 'failed_terminal')
            GROUP BY status
            ORDER BY status ASC
            """
        )
    ).all()
    counts = {str(status): int(cnt) for status, cnt in rows if int(cnt) > 0}
    total_unresolved = sum(counts.values())
    if total_unresolved > 0:
        summary = ", ".join(f"{status}={counts[status]}" for status in sorted(counts))
        if not allow_override:
            raise RuntimeError(
                "Cannot downgrade migration 20261222_0006: unresolved rows remain in "
                f"pending_storage_deletions (total={total_unresolved}; {summary}). "
                "Drain or export and verify all unresolved outbox rows before downgrading. "
                f"Only after verified export, set {_DOWNGRADE_OVERRIDE_ENV}=1 to proceed."
            )
        logger.warning(
            "Overriding unresolved outbox downgrade guard in migration 20261222_0006 "
            "(total=%d; %s) via %s=1. Verify exported unresolved rows exist before proceeding.",
            total_unresolved,
            summary,
            _DOWNGRADE_OVERRIDE_ENV,
        )
    return counts


def upgrade() -> None:
    # 1. Durable Cloudflare R2 orphan-deletion outbox.
    op.create_table(
        "pending_storage_deletions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "workspaces.id",
                ondelete="SET NULL",
                name="fk_pending_storage_deletions_workspace_id_workspaces",
            ),
            nullable=True,
        ),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("object_key", sa.Text(), nullable=False),
        sa.Column("object_key_sha256", sa.CHAR(length=64), nullable=False),
        sa.Column("reason", sa.String(length=48), nullable=False),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'pending'"),
        ),
        sa.Column(
            "attempts",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "max_attempts",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("10"),
        ),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("lease_token", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "lease_generation",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "length(btrim(object_key)) > 0",
            name="ck_pending_storage_deletions_object_key_not_blank",
        ),
        sa.CheckConstraint(
            "object_key_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_pending_storage_deletions_object_key_sha256_hex",
        ),
        sa.CheckConstraint(
            "length(btrim(reason)) > 0",
            name="ck_pending_storage_deletions_reason_not_blank",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'leasing', 'completed', 'failed_terminal')",
            name="ck_pending_storage_deletions_status_valid",
        ),
        sa.CheckConstraint(
            "attempts >= 0",
            name="ck_pending_storage_deletions_attempts_non_negative",
        ),
        sa.CheckConstraint(
            "max_attempts >= 1",
            name="ck_pending_storage_deletions_max_attempts_positive",
        ),
        sa.CheckConstraint(
            "lease_generation >= 0",
            name="ck_pending_storage_deletions_lease_generation_non_negative",
        ),
        sa.CheckConstraint(
            "status <> 'leasing' OR (lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)",
            name="ck_pending_storage_deletions_leasing_has_lease",
        ),
        sa.CheckConstraint(
            "status <> 'completed' OR completed_at IS NOT NULL",
            name="ck_pending_storage_deletions_completed_has_timestamp",
        ),
    )
    op.create_index(
        "ix_pending_storage_deletions_workspace_id",
        "pending_storage_deletions",
        ["workspace_id"],
    )
    op.create_index(
        "uq_pending_storage_deletions_active_key",
        "pending_storage_deletions",
        ["object_key_sha256"],
        unique=True,
        postgresql_where=sa.text("status IN ('pending', 'leasing')"),
    )
    op.create_index(
        "ix_pending_storage_deletions_claim",
        "pending_storage_deletions",
        ["next_attempt_at", "created_at"],
        postgresql_where=sa.text("status IN ('pending', 'leasing')"),
    )
    op.create_index(
        "ix_pending_storage_deletions_completed",
        "pending_storage_deletions",
        ["completed_at"],
        postgresql_where=sa.text("status = 'completed'"),
    )
    op.create_index(
        "ix_pending_storage_deletions_terminal",
        "pending_storage_deletions",
        ["status", "updated_at"],
        postgresql_where=sa.text("status = 'failed_terminal'"),
    )

    # 2. Rate-limit admissions (exactly 1 row per accepted request across all tiers).
    op.create_table(
        "rate_limit_admissions",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column("tier", sa.String(length=16), nullable=False),
        sa.Column("request_uid", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("admitted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("request_uid", name="uq_rl_admissions_request_uid"),
        sa.UniqueConstraint("id", "tier", name="uq_rl_admissions_id_tier"),
        sa.CheckConstraint(
            "tier IN ('A', 'B1', 'B2', 'C', 'D')",
            name="ck_rate_limit_admissions_tier_valid",
        ),
        sa.CheckConstraint(
            "expires_at > admitted_at",
            name="ck_rate_limit_admissions_expires_after_admitted",
        ),
    )
    op.create_index(
        "ix_rl_admissions_tier_admitted",
        "rate_limit_admissions",
        ["tier", sa.text("admitted_at DESC")],
    )
    op.create_index(
        "ix_rl_admissions_tier_expires",
        "rate_limit_admissions",
        ["tier", "expires_at"],
    )

    # 3. Rate-limit per-scope HMAC-SHA-256 hits (1 row for A/B2/C/D; 2 rows for Tier B1).
    op.create_table(
        "rate_limit_key_hits",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column("admission_id", sa.BigInteger(), nullable=False),
        sa.Column("tier", sa.String(length=16), nullable=False),
        sa.Column("key_scope", sa.String(length=16), nullable=False),
        sa.Column("key_hmac", sa.CHAR(length=64), nullable=False),
        sa.Column(
            "key_version",
            sa.SmallInteger(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column("admitted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["admission_id", "tier"],
            ["rate_limit_admissions.id", "rate_limit_admissions.tier"],
            ondelete="CASCADE",
            name="fk_rl_key_hits_admission_tier",
        ),
        sa.UniqueConstraint(
            "admission_id",
            "key_scope",
            name="uq_rl_key_hits_admission_scope",
        ),
        sa.CheckConstraint(
            "tier IN ('A', 'B1', 'B2', 'C', 'D')",
            name="ck_rate_limit_key_hits_tier_valid",
        ),
        sa.CheckConstraint(
            "key_scope IN ('user', 'ip')",
            name="ck_rate_limit_key_hits_key_scope_valid",
        ),
        sa.CheckConstraint(
            "key_hmac ~ '^[0-9a-f]{64}$'",
            name="ck_rate_limit_key_hits_key_hmac_hex",
        ),
        sa.CheckConstraint(
            "key_version >= 1",
            name="ck_rate_limit_key_hits_key_version_positive",
        ),
        sa.CheckConstraint(
            "expires_at > admitted_at",
            name="ck_rate_limit_key_hits_expires_after_admitted",
        ),
    )
    op.create_index(
        "ix_rl_key_hits_lookup",
        "rate_limit_key_hits",
        ["tier", "key_scope", "key_hmac", sa.text("admitted_at DESC")],
    )
    op.create_index(
        "ix_rl_key_hits_active_keys",
        "rate_limit_key_hits",
        ["tier", "key_scope", sa.text("admitted_at DESC")],
        postgresql_include=["key_hmac"],
    )

    # 4. Per-tier sweep watermarks seeded for all five independent tiers.
    op.create_table(
        "rate_limit_tier_state",
        sa.Column("tier", sa.String(length=16), primary_key=True, nullable=False),
        sa.Column(
            "last_pruned_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("to_timestamp(0)"),
        ),
        sa.Column(
            "total_rejected",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "tier IN ('A', 'B1', 'B2', 'C', 'D')",
            name="ck_rate_limit_tier_state_tier_valid",
        ),
        sa.CheckConstraint(
            "total_rejected >= 0",
            name="ck_rate_limit_tier_state_total_rejected_non_negative",
        ),
    )

    conn = op.get_bind()
    for tier in _RATE_LIMIT_TIERS:
        conn.execute(
            sa.text(
                """
                INSERT INTO rate_limit_tier_state (tier, last_pruned_at, total_rejected, updated_at)
                VALUES (:tier, to_timestamp(0), 0, now())
                ON CONFLICT (tier) DO NOTHING
                """
            ),
            {"tier": tier},
        )


def downgrade() -> None:
    conn = op.get_bind()
    allow_override = os.getenv(_DOWNGRADE_OVERRIDE_ENV) == "1"
    _check_outbox_downgrade_safe(conn, allow_override=allow_override)

    op.drop_table("rate_limit_key_hits")
    op.drop_table("rate_limit_admissions")
    op.drop_table("rate_limit_tier_state")
    op.drop_table("pending_storage_deletions")

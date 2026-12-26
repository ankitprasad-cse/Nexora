"""Phase 17 reliability ORM models: durable R2 deletion outbox and shared rate-limit store."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

OUTBOX_STATUSES = ("pending", "leasing", "completed", "failed_terminal")
RATE_LIMIT_TIERS = ("A", "B1", "B2", "C", "D")
RATE_LIMIT_KEY_SCOPES = ("user", "ip")


class PendingStorageDeletion(Base):
    """Durable transactional outbox row for deferred Cloudflare R2 object deletion."""

    __tablename__ = "pending_storage_deletions"
    __table_args__ = (
        CheckConstraint("length(btrim(object_key)) > 0", name="object_key_not_blank"),
        CheckConstraint(
            "object_key_sha256 ~ '^[0-9a-f]{64}$'",
            name="object_key_sha256_hex",
        ),
        CheckConstraint("length(btrim(reason)) > 0", name="reason_not_blank"),
        CheckConstraint(
            "status IN ('pending', 'leasing', 'completed', 'failed_terminal')",
            name="status_valid",
        ),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        CheckConstraint("max_attempts >= 1", name="max_attempts_positive"),
        CheckConstraint("lease_generation >= 0", name="lease_generation_non_negative"),
        CheckConstraint(
            "status <> 'leasing' OR (lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)",
            name="leasing_has_lease",
        ),
        CheckConstraint(
            "status <> 'completed' OR completed_at IS NOT NULL",
            name="completed_has_timestamp",
        ),
        Index(
            "uq_pending_storage_deletions_active_key",
            "object_key_sha256",
            unique=True,
            postgresql_where=text("status IN ('pending', 'leasing')"),
        ),
        Index(
            "ix_pending_storage_deletions_claim",
            "next_attempt_at",
            "created_at",
            postgresql_where=text("status IN ('pending', 'leasing')"),
        ),
        Index(
            "ix_pending_storage_deletions_completed",
            "completed_at",
            postgresql_where=text("status = 'completed'"),
        ),
        Index(
            "ix_pending_storage_deletions_terminal",
            "status",
            "updated_at",
            postgresql_where=text("status = 'failed_terminal'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="SET NULL"),
        index=True,
        nullable=True,
    )
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
    )
    object_key: Mapped[str] = mapped_column(Text, nullable=False)
    object_key_sha256: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    reason: Mapped[str] = mapped_column(String(48), nullable=False)
    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
    )
    attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=10,
        server_default=text("10"),
    )
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        server_default=text("now()"),
    )
    lease_token: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
    )
    lease_generation: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        server_default=text("now()"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        server_default=text("now()"),
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )


class RateLimitAdmission(Base):
    """Exactly one row per accepted HTTP request for exact global sliding-window counts."""

    __tablename__ = "rate_limit_admissions"
    __table_args__ = (
        UniqueConstraint("request_uid", name="uq_rl_admissions_request_uid"),
        UniqueConstraint("id", "tier", name="uq_rl_admissions_id_tier"),
        CheckConstraint("tier IN ('A', 'B1', 'B2', 'C', 'D')", name="tier_valid"),
        CheckConstraint("expires_at > admitted_at", name="expires_after_admitted"),
        Index(
            "ix_rl_admissions_tier_admitted",
            "tier",
            text("admitted_at DESC"),
        ),
        Index(
            "ix_rl_admissions_tier_expires",
            "tier",
            "expires_at",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    tier: Mapped[str] = mapped_column(String(16), nullable=False)
    request_uid: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
        default=uuid.uuid4,
    )
    admitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class RateLimitKeyHit(Base):
    """Per-scope HMAC-SHA-256 hit row (1 per request for A/B2/C/D; 2 for dual-key Tier B1)."""

    __tablename__ = "rate_limit_key_hits"
    __table_args__ = (
        ForeignKeyConstraint(
            ["admission_id", "tier"],
            ["rate_limit_admissions.id", "rate_limit_admissions.tier"],
            ondelete="CASCADE",
            name="fk_rl_key_hits_admission_tier",
        ),
        UniqueConstraint("admission_id", "key_scope", name="uq_rl_key_hits_admission_scope"),
        CheckConstraint("tier IN ('A', 'B1', 'B2', 'C', 'D')", name="tier_valid"),
        CheckConstraint("key_scope IN ('user', 'ip')", name="key_scope_valid"),
        CheckConstraint("key_hmac ~ '^[0-9a-f]{64}$'", name="key_hmac_hex"),
        CheckConstraint("key_version >= 1", name="key_version_positive"),
        CheckConstraint("expires_at > admitted_at", name="expires_after_admitted"),
        Index(
            "ix_rl_key_hits_lookup",
            "tier",
            "key_scope",
            "key_hmac",
            text("admitted_at DESC"),
        ),
        Index(
            "ix_rl_key_hits_active_keys",
            "tier",
            "key_scope",
            text("admitted_at DESC"),
            postgresql_include=["key_hmac"],
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    admission_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    tier: Mapped[str] = mapped_column(String(16), nullable=False)
    key_scope: Mapped[str] = mapped_column(String(16), nullable=False)
    key_hmac: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    key_version: Mapped[int] = mapped_column(
        SmallInteger,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    admitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class RateLimitTierState(Base):
    """Per-tier sweep watermark and optional rejection counter."""

    __tablename__ = "rate_limit_tier_state"
    __table_args__ = (
        CheckConstraint("tier IN ('A', 'B1', 'B2', 'C', 'D')", name="tier_valid"),
        CheckConstraint("total_rejected >= 0", name="total_rejected_non_negative"),
    )

    tier: Mapped[str] = mapped_column(String(16), primary_key=True)
    last_pruned_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("to_timestamp(0)"),
    )
    total_rejected: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        server_default=text("now()"),
    )

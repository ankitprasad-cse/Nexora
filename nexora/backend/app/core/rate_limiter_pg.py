"""Distributed PostgreSQL-backed sliding-window rate limiter & HMAC derivation (Phase 17 M3).

Guarantees:
- Privacy-preserving identifiers: raw user IDs and client IPs are NEVER persisted in
  PostgreSQL or written to logs. Only domain-separated HMAC-SHA-256 digests are stored.
- Bounded HMAC rotation: ``current`` always signs new hits with ``key_version``; optional
  ``previous`` is accepted strictly during an overlap window bounded by the maximum active
  rate-limit window. Identical current and previous secrets are rejected.
- Exact global accounting: ``rate_limit_admissions`` records exactly ONE row per accepted
  request (eliminating dual-key Tier B1 double-counting).
- Atomic dual-key Tier B1 admission: ``user`` and ``ip`` checks and inserts occur inside a
  single PostgreSQL transaction guarded by a tier advisory transaction lock.
- Rejected requests insert ZERO admission or key-hit rows.
- Independent per-scope anti-churn ``max_keys`` caps (including separate ``user`` and ``ip``
  caps for Tier B1).
- Bounded ``lock_timeout`` and ``statement_timeout`` via transaction-local ``set_config``
  (PgBouncer transaction-pooling safe).
- Fail closed with HTTP 503 (``RATE_LIMIT_UNAVAILABLE``) on any database failure/timeout.
- Tier B2 in-process flood-shedding prefilter shields PostgreSQL from volumetric webhook floods.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import math
import time
import uuid
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.exceptions import ServiceUnavailableError
from app.core.rate_limiter import RateLimitDecision, SlidingWindowRateLimiter

logger = logging.getLogger("nexora.rate_limit.postgres")

TierCode = Literal["A", "B1", "B2", "C", "D"]
KeyScope = Literal["user", "ip"]

# Distinct signed 64-bit PostgreSQL advisory transaction lock IDs per tier ("NXRL" prefix).
TIER_ADVISORY_LOCK_IDS: dict[TierCode, int] = {
    "A": 0x4E58524C00000001,
    "B1": 0x4E58524C00000002,
    "B2": 0x4E58524C00000003,
    "C": 0x4E58524C00000004,
    "D": 0x4E58524C00000005,
}

_MIN_HMAC_SECRET_BYTES = 32


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _derive_domain_separated_hmac(
    secret: bytes,
    *,
    tier: str,
    scope: str,
    identifier: str,
) -> str:
    """Compute a length-prefixed, domain-separated HMAC-SHA-256 hex digest."""
    tier_b = tier.encode("utf-8")
    scope_b = scope.encode("utf-8")
    id_b = identifier.encode("utf-8")
    message = (
        b"nexora:rl:v1|"
        + str(len(tier_b)).encode("ascii")
        + b":"
        + tier_b
        + b"|"
        + str(len(scope_b)).encode("ascii")
        + b":"
        + scope_b
        + b"|"
        + str(len(id_b)).encode("ascii")
        + b":"
        + id_b
    )
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


class RateLimitHmacHasher:
    """Domain-separated HMAC-SHA-256 hasher with bounded previous-secret rotation."""

    def __init__(
        self,
        *,
        current_secret: str,
        key_version: int = 1,
        previous_secret: str | None = None,
        previous_expires_at: datetime | None = None,
        max_window_seconds: int = 300,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        if max_window_seconds < 1:
            raise ValueError("max_window_seconds must be >= 1.")
        if key_version < 1:
            raise ValueError("key_version must be >= 1.")

        raw_cur = current_secret.strip().encode("utf-8")
        if len(raw_cur) < _MIN_HMAC_SECRET_BYTES:
            raise ValueError("current_secret must be at least 32 bytes (256 bits).")

        self._clock = clock
        self._current_secret = raw_cur
        self.key_version = key_version
        self.max_window_seconds = max_window_seconds

        raw_prev: bytes | None = None
        effective_prev_expiry: datetime | None = None
        if previous_secret is not None:
            raw_prev = previous_secret.strip().encode("utf-8")
            if len(raw_prev) < _MIN_HMAC_SECRET_BYTES:
                raise ValueError("previous_secret must be at least 32 bytes (256 bits).")
            if hmac.compare_digest(raw_cur, raw_prev):
                raise ValueError("previous_secret must differ from current_secret.")
            if key_version < 2:
                raise ValueError("key_version must be >= 2 when previous_secret is configured.")
            now_utc = _ensure_utc(clock())
            max_overlap = timedelta(seconds=max_window_seconds)
            if previous_expires_at is not None:
                if previous_expires_at.tzinfo is None or previous_expires_at.utcoffset() is None:
                    raise ValueError("previous_expires_at must be timezone-aware.")
                expires_utc = previous_expires_at.astimezone(UTC)
                if expires_utc - now_utc > max_overlap:
                    raise ValueError(
                        "previous_secret overlap window exceeds maximum active rate-limit window."
                    )
                effective_prev_expiry = expires_utc
            else:
                # Default strictly bounded overlap window starting at initialization.
                effective_prev_expiry = now_utc + max_overlap
        elif previous_expires_at is not None:
            raise ValueError("previous_expires_at cannot be set without previous_secret.")

        self._previous_secret = raw_prev
        self._previous_expires_at = effective_prev_expiry

    def __repr__(self) -> str:
        has_prev = self._previous_secret is not None
        return (
            f"RateLimitHmacHasher(key_version={self.key_version}, "
            f"has_previous={has_prev}, max_window_seconds={self.max_window_seconds})"
        )

    @property
    def previous_expires_at(self) -> datetime | None:
        return self._previous_expires_at

    def is_previous_active(self, *, now: datetime | None = None) -> bool:
        if self._previous_secret is None or self._previous_expires_at is None:
            return False
        ts = _ensure_utc(now if now is not None else self._clock())
        return ts <= self._previous_expires_at

    def hash_current(self, *, tier: str, scope: str, identifier: str) -> str:
        """Compute the primary HMAC digest used for persisting new hit rows."""
        norm_id = identifier.strip() or "unknown"
        return _derive_domain_separated_hmac(
            self._current_secret,
            tier=tier,
            scope=scope,
            identifier=norm_id,
        )

    def lookup_hashes(
        self,
        *,
        tier: str,
        scope: str,
        identifier: str,
        now: datetime | None = None,
    ) -> tuple[str, ...]:
        """Return active lookup HMACs (current, plus previous only inside bounded overlap)."""
        norm_id = identifier.strip() or "unknown"
        cur_digest = _derive_domain_separated_hmac(
            self._current_secret,
            tier=tier,
            scope=scope,
            identifier=norm_id,
        )
        if self._previous_secret is None or not self.is_previous_active(now=now):
            return (cur_digest,)
        prev_digest = _derive_domain_separated_hmac(
            self._previous_secret,
            tier=tier,
            scope=scope,
            identifier=norm_id,
        )
        if prev_digest == cur_digest:
            return (cur_digest,)
        return (cur_digest, prev_digest)


@dataclass(frozen=True)
class _ScopedKeyCheck:
    scope: KeyScope
    identifier: str
    limit: int
    max_keys: int


def _parse_scoped_key(raw_key: str) -> tuple[KeyScope, str]:
    text_key = raw_key.strip() or "unknown"
    if text_key.startswith("ip:"):
        return "ip", text_key[3:].strip() or "unknown"
    if text_key.startswith("user:"):
        return "user", text_key[5:].strip() or "unknown"
    return "user", text_key


def _seconds_until(target_ts: datetime, window_seconds: int, now: datetime) -> int:
    remaining = (target_ts + timedelta(seconds=window_seconds) - now).total_seconds()
    return max(1, math.ceil(remaining))


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class PostgresSlidingWindowRateLimiter:
    """Shared Neon PostgreSQL sliding-window limiter for a single independent tier."""

    def __init__(
        self,
        *,
        name: str,
        tier: TierCode,
        limit: int,
        window_seconds: int,
        global_limit: int,
        max_keys: int,
        session_factory: sessionmaker[Session] | None = None,
        session_factory_provider: Callable[[], sessionmaker[Session] | None] | None = None,
        hasher: RateLimitHmacHasher,
        prune_interval_seconds: int = 30,
        prune_batch_size: int = 500,
        lock_timeout_ms: int = 1000,
        statement_timeout_ms: int = 1500,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if limit < 1:
            raise ValueError("limit must be >= 1")
        if window_seconds < 1:
            raise ValueError("window_seconds must be >= 1")
        if global_limit < limit:
            raise ValueError("global_limit must be >= limit")
        if max_keys < 1:
            raise ValueError("max_keys must be >= 1")

        self.name = name
        self.tier: TierCode = tier
        self.limit = limit
        self.window_seconds = window_seconds
        self.global_limit = global_limit
        self.max_keys = max_keys
        self._lock_id = TIER_ADVISORY_LOCK_IDS[tier]
        self._session_factory = session_factory
        self._session_factory_provider = session_factory_provider
        self._hasher = hasher
        self._prune_interval_seconds = max(1, prune_interval_seconds)
        self._prune_batch_size = max(1, prune_batch_size)
        self._lock_timeout_ms = max(100, lock_timeout_ms)
        self._statement_timeout_ms = max(100, statement_timeout_ms)
        self._clock = clock

    def _resolve_session_factory(self) -> sessionmaker[Session] | None:
        if self._session_factory is not None:
            return self._session_factory
        if self._session_factory_provider is not None:
            return self._session_factory_provider()
        return None

    def check(self, key: str) -> RateLimitDecision:
        scope, identifier = _parse_scoped_key(key)
        check_item = _ScopedKeyCheck(
            scope=scope,
            identifier=identifier,
            limit=self.limit,
            max_keys=self.max_keys,
        )
        return self.check_scoped((check_item,))

    def _increment_rejected(self, session: Session, now: datetime) -> None:
        session.execute(
            text(
                """
                UPDATE rate_limit_tier_state
                SET total_rejected = total_rejected + 1,
                    updated_at = :now
                WHERE tier = :tier
                """
            ),
            {"tier": self.tier, "now": now},
        )

    def _maybe_prune_expired(self, session: Session, now: datetime) -> None:
        last_pruned = session.execute(
            text(
                """
                SELECT last_pruned_at
                FROM rate_limit_tier_state
                WHERE tier = :tier
                """
            ),
            {"tier": self.tier},
        ).scalar_one_or_none()
        if last_pruned is None:
            return
        last_pruned_utc = _ensure_utc(last_pruned)
        if (now - last_pruned_utc).total_seconds() < self._prune_interval_seconds:
            return

        delete_result = session.execute(
            text(
                """
                DELETE FROM rate_limit_admissions
                WHERE id IN (
                    SELECT id
                    FROM rate_limit_admissions
                    WHERE tier = :tier AND expires_at <= :now
                    ORDER BY expires_at ASC
                    LIMIT :batch_size
                )
                """
            ),
            {"tier": self.tier, "now": now, "batch_size": self._prune_batch_size},
        )
        # Keep last_pruned_at unchanged when a full batch is deleted so subsequent requests
        # continue draining the backlog without exceeding prune_batch_size per request.
        deleted_count = int(delete_result.rowcount or 0)
        if deleted_count >= self._prune_batch_size:
            return
        session.execute(
            text(
                """
                UPDATE rate_limit_tier_state
                SET last_pruned_at = :now,
                    updated_at = :now
                WHERE tier = :tier
                """
            ),
            {"tier": self.tier, "now": now},
        )

    def check_scoped(self, checks: Sequence[_ScopedKeyCheck]) -> RateLimitDecision:
        """Atomically evaluate global, per-key, and per-scope max_keys limits in PostgreSQL."""
        if not checks:
            raise ValueError("checks must be non-empty.")

        factory = self._resolve_session_factory()
        if factory is None:
            logger.error("event=rate_limit.postgres_unconfigured tier=%s", self.tier)
            raise ServiceUnavailableError(
                "Rate limiting service is temporarily unavailable.",
                code="RATE_LIMIT_UNAVAILABLE",
            )

        # Deduplicate deterministically by scope keeping strictest limit and max_keys.
        dedup: dict[KeyScope, _ScopedKeyCheck] = {}
        for item in checks:
            if item.limit < 1 or item.max_keys < 1:
                raise ValueError("Per-scope limit and max_keys must be >= 1.")
            existing = dedup.get(item.scope)
            if existing is None:
                dedup[item.scope] = item
            elif existing.identifier == item.identifier:
                dedup[item.scope] = _ScopedKeyCheck(
                    scope=item.scope,
                    identifier=item.identifier,
                    limit=min(existing.limit, item.limit),
                    max_keys=min(existing.max_keys, item.max_keys),
                )
            else:
                raise ValueError(f"Duplicate rate-limit scope '{item.scope}' with differing keys.")

        ordered_checks = [dedup[scope] for scope in sorted(dedup.keys())]
        report_limit = min(item.limit for item in ordered_checks)

        session = factory()
        try:
            # Transaction-local timeouts (safe under PgBouncer transaction pooling).
            session.execute(
                text(
                    """
                    SELECT set_config('lock_timeout', :lock_ms, true),
                           set_config('statement_timeout', :stmt_ms, true)
                    """
                ),
                {
                    "lock_ms": f"{self._lock_timeout_ms}ms",
                    "stmt_ms": f"{self._statement_timeout_ms}ms",
                },
            )
            session.execute(
                text("SELECT pg_advisory_xact_lock(:lock_id)"),
                {"lock_id": self._lock_id},
            )

            if self._clock is not None:
                now = _ensure_utc(self._clock())
            else:
                db_now = session.execute(text("SELECT clock_timestamp()")).scalar_one()
                now = _ensure_utc(db_now)

            cutoff = now - timedelta(seconds=self.window_seconds)
            expires_at = now + timedelta(seconds=self.window_seconds)

            # Bounded opportunistic pruning of expired admissions (cascades to key_hits).
            self._maybe_prune_expired(session, now)

            # 1. Exact global aggregate check (1 row per accepted request).
            global_count, global_oldest = session.execute(
                text(
                    """
                    SELECT COUNT(*), MIN(admitted_at)
                    FROM rate_limit_admissions
                    WHERE tier = :tier AND admitted_at > :cutoff
                    """
                ),
                {"tier": self.tier, "cutoff": cutoff},
            ).one()
            global_count = int(global_count or 0)
            if global_count >= self.global_limit:
                retry_after = (
                    _seconds_until(_ensure_utc(global_oldest), self.window_seconds, now)
                    if global_oldest is not None
                    else self.window_seconds
                )
                self._increment_rejected(session, now)
                session.commit()
                return RateLimitDecision(
                    allowed=False,
                    limit=report_limit,
                    remaining=0,
                    reset_seconds=retry_after,
                    retry_after_seconds=retry_after,
                    reason="global_limit",
                    tier=self.name,
                )

            # 2. Per-scope HMAC lookup, per-key limit, and independent per-scope max_keys cap.
            prepared: list[tuple[_ScopedKeyCheck, str, int, datetime | None]] = []
            for item in ordered_checks:
                lookup_hmacs = list(
                    self._hasher.lookup_hashes(
                        tier=self.tier,
                        scope=item.scope,
                        identifier=item.identifier,
                        now=now,
                    )
                )
                write_hmac = lookup_hmacs[0]

                # Match rate_limit_key_hits.key_hmac CHAR(64) / bpchar column type;
                # actual ix_rl_key_hits_lookup usage must be confirmed via PostgreSQL EXPLAIN.
                key_count, key_oldest = session.execute(
                    text(
                        """
                        SELECT COUNT(*), MIN(admitted_at)
                        FROM rate_limit_key_hits
                        WHERE tier = :tier
                          AND key_scope = :scope
                          AND key_hmac = ANY(CAST(:key_hmacs AS char(64)[]))
                          AND admitted_at > :cutoff
                        """
                    ),
                    {
                        "tier": self.tier,
                        "scope": item.scope,
                        "key_hmacs": lookup_hmacs,
                        "cutoff": cutoff,
                    },
                ).one()
                key_count = int(key_count or 0)

                if key_count >= item.limit:
                    retry_after = (
                        _seconds_until(_ensure_utc(key_oldest), self.window_seconds, now)
                        if key_oldest is not None
                        else self.window_seconds
                    )
                    self._increment_rejected(session, now)
                    session.commit()
                    return RateLimitDecision(
                        allowed=False,
                        limit=item.limit,
                        remaining=0,
                        reset_seconds=retry_after,
                        retry_after_seconds=retry_after,
                        reason="per_key_limit",
                        tier=self.name,
                    )

                if key_count == 0:
                    active_keys = int(
                        session.execute(
                            text(
                                """
                                SELECT COUNT(DISTINCT key_hmac)
                                FROM rate_limit_key_hits
                                WHERE tier = :tier
                                  AND key_scope = :scope
                                  AND admitted_at > :cutoff
                                """
                            ),
                            {"tier": self.tier, "scope": item.scope, "cutoff": cutoff},
                        ).scalar_one()
                        or 0
                    )
                    if active_keys >= item.max_keys:
                        earliest_key_ts = session.execute(
                            text(
                                """
                                SELECT MIN(latest_ts)
                                FROM (
                                    SELECT MAX(admitted_at) AS latest_ts
                                    FROM rate_limit_key_hits
                                    WHERE tier = :tier
                                      AND key_scope = :scope
                                      AND admitted_at > :cutoff
                                    GROUP BY key_hmac
                                ) active_buckets
                                """
                            ),
                            {"tier": self.tier, "scope": item.scope, "cutoff": cutoff},
                        ).scalar_one_or_none()
                        retry_after = (
                            min(
                                self.window_seconds,
                                _seconds_until(
                                    _ensure_utc(earliest_key_ts),
                                    self.window_seconds,
                                    now,
                                ),
                            )
                            if earliest_key_ts is not None
                            else self.window_seconds
                        )
                        self._increment_rejected(session, now)
                        session.commit()
                        return RateLimitDecision(
                            allowed=False,
                            limit=report_limit,
                            remaining=0,
                            reset_seconds=retry_after,
                            retry_after_seconds=retry_after,
                            reason="capacity_exhausted",
                            tier=self.name,
                        )

                prepared.append((item, write_hmac, key_count, key_oldest))

            # 3. Atomic commit: exactly ONE admission row + ONE hit row per scope.
            admission_id = session.execute(
                text(
                    """
                    INSERT INTO rate_limit_admissions (tier, request_uid, admitted_at, expires_at)
                    VALUES (:tier, :request_uid, :admitted_at, :expires_at)
                    RETURNING id
                    """
                ),
                {
                    "tier": self.tier,
                    "request_uid": uuid.uuid4(),
                    "admitted_at": now,
                    "expires_at": expires_at,
                },
            ).scalar_one()

            min_remaining = self.global_limit - (global_count + 1)
            oldest_candidates: list[datetime] = []
            for item, write_hmac, key_count, key_oldest in prepared:
                session.execute(
                    text(
                        """
                        INSERT INTO rate_limit_key_hits (
                            admission_id, tier, key_scope, key_hmac,
                            key_version, admitted_at, expires_at
                        )
                        VALUES (
                            :admission_id, :tier, :key_scope, :key_hmac,
                            :key_version, :admitted_at, :expires_at
                        )
                        """
                    ),
                    {
                        "admission_id": admission_id,
                        "tier": self.tier,
                        "key_scope": item.scope,
                        "key_hmac": write_hmac,
                        "key_version": self._hasher.key_version,
                        "admitted_at": now,
                        "expires_at": expires_at,
                    },
                )
                key_remaining = item.limit - (key_count + 1)
                if key_remaining < min_remaining:
                    min_remaining = key_remaining
                if key_oldest is not None:
                    oldest_candidates.append(_ensure_utc(key_oldest))

            session.commit()

            reset_seconds = (
                min(
                    self.window_seconds,
                    _seconds_until(min(oldest_candidates), self.window_seconds, now),
                )
                if oldest_candidates
                else self.window_seconds
            )
            return RateLimitDecision(
                allowed=True,
                limit=report_limit,
                remaining=max(0, min_remaining),
                reset_seconds=reset_seconds,
                retry_after_seconds=0,
                reason="ok",
                tier=self.name,
            )
        except ServiceUnavailableError:
            with suppress(Exception):
                session.rollback()
            raise
        except Exception as exc:
            with suppress(Exception):
                session.rollback()
            logger.warning(
                "event=rate_limit.postgres_error tier=%s error_type=%s",
                self.tier,
                type(exc).__name__,
            )
            raise ServiceUnavailableError(
                "Rate limiting service is temporarily unavailable.",
                code="RATE_LIMIT_UNAVAILABLE",
            ) from None
        finally:
            session.close()


class PostgresRateLimiterRegistry:
    """Shared PostgreSQL registry mirroring RateLimiterRegistry with Tier B2 local prefilter."""

    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: sessionmaker[Session] | None = None,
        session_factory_provider: Callable[[], sessionmaker[Session] | None] | None = None,
        hasher: RateLimitHmacHasher,
        clock: Callable[[], datetime] | None = None,
        prefilter_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.hasher = hasher
        self.invite_user_limit = settings.rate_limit_invite_user_limit
        self.invite_ip_limit = settings.rate_limit_invite_ip_limit
        self.invite_user_max_keys = settings.effective_invite_user_max_keys
        self.invite_ip_max_keys = settings.effective_invite_ip_max_keys

        common = {
            "session_factory": session_factory,
            "session_factory_provider": session_factory_provider,
            "hasher": hasher,
            "prune_interval_seconds": settings.rate_limit_prune_interval_seconds,
            "prune_batch_size": settings.rate_limit_prune_batch_size,
            "lock_timeout_ms": settings.rate_limit_db_lock_timeout_ms,
            "statement_timeout_ms": settings.rate_limit_db_statement_timeout_ms,
            "clock": clock,
        }

        self.tier_a_ai = PostgresSlidingWindowRateLimiter(
            name="tier_a_ai",
            tier="A",
            limit=settings.rate_limit_ai_per_window,
            window_seconds=settings.rate_limit_ai_window_seconds,
            global_limit=settings.rate_limit_ai_global_limit,
            max_keys=settings.rate_limit_ai_max_keys,
            **common,
        )
        self.tier_b1_invitations = PostgresSlidingWindowRateLimiter(
            name="tier_b1_invitations",
            tier="B1",
            limit=settings.rate_limit_invite_user_limit,
            window_seconds=settings.rate_limit_invite_window_seconds,
            global_limit=settings.rate_limit_invite_global_limit,
            max_keys=settings.effective_invite_user_max_keys,
            **common,
        )
        self.tier_b2_webhooks = PostgresSlidingWindowRateLimiter(
            name="tier_b2_webhooks",
            tier="B2",
            limit=settings.rate_limit_webhook_ip_limit,
            window_seconds=settings.rate_limit_webhook_window_seconds,
            global_limit=settings.rate_limit_webhook_global_limit,
            max_keys=settings.rate_limit_webhook_max_keys,
            **common,
        )
        # In-process Tier B2 flood-shedding prefilter (keyed by HMAC digest, never raw IP).
        self._webhook_prefilter = SlidingWindowRateLimiter(
            name="tier_b2_webhooks_prefilter",
            limit=settings.rate_limit_webhook_ip_limit,
            window_seconds=settings.rate_limit_webhook_window_seconds,
            global_limit=settings.rate_limit_webhook_global_limit,
            max_keys=settings.rate_limit_webhook_max_keys,
            clock=prefilter_clock,
        )
        self.tier_c_compute = PostgresSlidingWindowRateLimiter(
            name="tier_c_compute",
            tier="C",
            limit=settings.rate_limit_compute_per_window,
            window_seconds=settings.rate_limit_compute_window_seconds,
            global_limit=settings.rate_limit_compute_global_limit,
            max_keys=settings.rate_limit_compute_max_keys,
            **common,
        )
        self.tier_d_general = PostgresSlidingWindowRateLimiter(
            name="tier_d_general",
            tier="D",
            limit=settings.rate_limit_general_per_window,
            window_seconds=settings.rate_limit_general_window_seconds,
            global_limit=settings.rate_limit_general_global_limit,
            max_keys=settings.rate_limit_general_max_keys,
            **common,
        )

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        session_factory: sessionmaker[Session] | None = None,
        session_factory_provider: Callable[[], sessionmaker[Session] | None] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> PostgresRateLimiterRegistry:
        if settings.rate_limit_hmac_secret is None:
            raise ValueError(
                "RATE_LIMIT_HMAC_SECRET is required when RATE_LIMIT_BACKEND='postgres'."
            )
        prev_secret = (
            settings.rate_limit_hmac_secret_previous.get_secret_value()
            if settings.rate_limit_hmac_secret_previous is not None
            else None
        )
        hasher = RateLimitHmacHasher(
            current_secret=settings.rate_limit_hmac_secret.get_secret_value(),
            key_version=settings.rate_limit_hmac_key_version,
            previous_secret=prev_secret,
            previous_expires_at=settings.rate_limit_hmac_previous_expires_at,
            max_window_seconds=settings.max_rate_limit_window_seconds,
            clock=clock or _utcnow,
        )
        return cls(
            settings=settings,
            session_factory=session_factory,
            session_factory_provider=session_factory_provider,
            hasher=hasher,
            clock=clock,
        )

    def check_invitation_accept(self, *, user_id: str, client_ip: str) -> RateLimitDecision:
        """Atomically evaluate user and IP scopes on Tier B1 with independent max_keys caps."""
        return self.tier_b1_invitations.check_scoped(
            (
                _ScopedKeyCheck(
                    scope="user",
                    identifier=user_id,
                    limit=self.invite_user_limit,
                    max_keys=self.invite_user_max_keys,
                ),
                _ScopedKeyCheck(
                    scope="ip",
                    identifier=client_ip,
                    limit=self.invite_ip_limit,
                    max_keys=self.invite_ip_max_keys,
                ),
            )
        )

    def check_webhook(self, *, client_ip: str) -> RateLimitDecision:
        """Shed local floods via HMAC-keyed prefilter before checking shared PostgreSQL Tier B2."""
        prefilter_key = self.hasher.hash_current(
            tier="B2",
            scope="ip",
            identifier=client_ip,
        )
        pre_decision = self._webhook_prefilter.check(prefilter_key)
        if not pre_decision.allowed:
            return RateLimitDecision(
                allowed=False,
                limit=pre_decision.limit,
                remaining=0,
                reset_seconds=pre_decision.reset_seconds,
                retry_after_seconds=pre_decision.retry_after_seconds,
                reason=pre_decision.reason,
                tier=self.tier_b2_webhooks.name,
            )
        return self.tier_b2_webhooks.check_scoped(
            (
                _ScopedKeyCheck(
                    scope="ip",
                    identifier=client_ip,
                    limit=self.tier_b2_webhooks.limit,
                    max_keys=self.tier_b2_webhooks.max_keys,
                ),
            )
        )

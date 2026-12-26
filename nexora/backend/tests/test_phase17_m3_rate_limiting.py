"""Phase 17 M3 tests: HMAC rotation, distributed PG rate limiter, fail-closed, and privacy."""

from __future__ import annotations

import logging
import os
import secrets
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from pydantic import ValidationError

from app.api.deps import build_rate_limiter_registry
from app.api.v1.endpoints import health as health_endpoints
from app.core.config import Settings
from app.core.exceptions import ServiceUnavailableError
from app.core.rate_limiter import RateLimiterRegistry
from app.core.rate_limiter_pg import (
    TIER_ADVISORY_LOCK_IDS,
    PostgresRateLimiterRegistry,
    RateLimitHmacHasher,
)


class _FakePgRateLimitStore:
    """Thread-safe in-memory mirror of the migration 0006 rate-limit tables."""

    def __init__(self) -> None:
        self._meta_lock = threading.Lock()
        self.advisory_locks: dict[int, threading.Lock] = {
            lid: threading.Lock() for lid in TIER_ADVISORY_LOCK_IDS.values()
        }
        self.next_admission_id = 1
        self.admissions: dict[int, dict[str, Any]] = {}
        self.key_hits: list[dict[str, Any]] = []
        self.tier_state: dict[str, dict[str, Any]] = {
            t: {
                "last_pruned_at": datetime.fromtimestamp(0, tz=UTC),
                "total_rejected": 0,
                "updated_at": datetime.fromtimestamp(0, tz=UTC),
            }
            for t in ("A", "B1", "B2", "C", "D")
        }
        self.recorded_timeouts: list[tuple[str, str]] = []
        self.executed_sql: list[str] = []
        self.fail_next_query_exc: Exception | None = None
        self.fail_rollback_exc: Exception | None = None
        self.db_calls = 0


class _FakeResult:
    def __init__(
        self,
        *,
        scalar: Any = None,
        row: tuple[Any, ...] | None = None,
        rowcount: int = 0,
    ) -> None:
        self._scalar = scalar
        self._row = row
        self.rowcount = rowcount

    def scalar_one(self) -> Any:
        return self._scalar

    def scalar_one_or_none(self) -> Any:
        return self._scalar

    def one(self) -> tuple[Any, ...]:
        assert self._row is not None
        return self._row


class _FakePgSession:
    """Minimal session implementing M3 SQL statements with real per-tier advisory locking."""

    def __init__(self, store: _FakePgRateLimitStore) -> None:
        self.store = store
        self._held_locks: list[int] = []
        self._tx_admissions: dict[int, dict[str, Any]] | None = None
        self._tx_hits: list[dict[str, Any]] | None = None
        self._tx_state: dict[str, dict[str, Any]] | None = None

    def _snapshot(self) -> None:
        if self._tx_admissions is None:
            with self.store._meta_lock:
                self._tx_admissions = {k: dict(v) for k, v in self.store.admissions.items()}
                self._tx_hits = [dict(h) for h in self.store.key_hits]
                self._tx_state = {k: dict(v) for k, v in self.store.tier_state.items()}

    def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> _FakeResult:
        sql = str(stmt).strip()
        sql_norm = " ".join(sql.lower().split())
        p = params or {}
        self.store.executed_sql.append(sql_norm)
        self.store.db_calls += 1

        if self.store.fail_next_query_exc is not None:
            exc = self.store.fail_next_query_exc
            self.store.fail_next_query_exc = None
            raise exc

        if "set_config('lock_timeout'" in sql_norm:
            self.store.recorded_timeouts.append((str(p["lock_ms"]), str(p["stmt_ms"])))
            return _FakeResult(scalar=None)

        if "pg_advisory_xact_lock" in sql_norm:
            lock_id = int(p["lock_id"])
            self.store.advisory_locks[lock_id].acquire()
            self._held_locks.append(lock_id)
            self._snapshot()
            return _FakeResult(scalar=None)

        if "select clock_timestamp()" in sql_norm:
            return _FakeResult(scalar=datetime.now(UTC))

        if "select last_pruned_at from rate_limit_tier_state" in sql_norm:
            state = self.store.tier_state.get(p["tier"])
            return _FakeResult(scalar=state["last_pruned_at"] if state else None)

        if sql_norm.startswith("delete from rate_limit_admissions"):
            tier = p["tier"]
            now = p["now"]
            batch = int(p["batch_size"])
            expired = sorted(
                (
                    a
                    for a in self.store.admissions.values()
                    if a["tier"] == tier and a["expires_at"] <= now
                ),
                key=lambda x: x["expires_at"],
            )[:batch]
            expired_ids = {a["id"] for a in expired}
            for eid in expired_ids:
                self.store.admissions.pop(eid, None)
            self.store.key_hits = [
                h for h in self.store.key_hits if h["admission_id"] not in expired_ids
            ]
            return _FakeResult(scalar=None, rowcount=len(expired_ids))

        if "update rate_limit_tier_state set last_pruned_at" in sql_norm:
            st = self.store.tier_state[p["tier"]]
            st["last_pruned_at"] = p["now"]
            st["updated_at"] = p["now"]
            return _FakeResult(scalar=None)

        if "update rate_limit_tier_state set total_rejected" in sql_norm:
            st = self.store.tier_state[p["tier"]]
            st["total_rejected"] += 1
            st["updated_at"] = p["now"]
            return _FakeResult(scalar=None)

        if "from rate_limit_admissions where tier =" in sql_norm:
            tier = p["tier"]
            cutoff = p["cutoff"]
            active = [
                a["admitted_at"]
                for a in self.store.admissions.values()
                if a["tier"] == tier and a["admitted_at"] > cutoff
            ]
            return _FakeResult(row=(len(active), min(active) if active else None))

        if "select count(*), min(admitted_at) from rate_limit_key_hits" in sql_norm:
            tier, scope, cutoff = p["tier"], p["scope"], p["cutoff"]
            hmacs = set(p["key_hmacs"])
            hits = [
                h["admitted_at"]
                for h in self.store.key_hits
                if h["tier"] == tier
                and h["key_scope"] == scope
                and h["key_hmac"] in hmacs
                and h["admitted_at"] > cutoff
            ]
            return _FakeResult(row=(len(hits), min(hits) if hits else None))

        if "select count(distinct key_hmac) from rate_limit_key_hits" in sql_norm:
            tier, scope, cutoff = p["tier"], p["scope"], p["cutoff"]
            distinct = {
                h["key_hmac"]
                for h in self.store.key_hits
                if h["tier"] == tier and h["key_scope"] == scope and h["admitted_at"] > cutoff
            }
            return _FakeResult(scalar=len(distinct))

        if "select min(latest_ts)" in sql_norm:
            tier, scope, cutoff = p["tier"], p["scope"], p["cutoff"]
            latest_by_key: dict[str, datetime] = {}
            for h in self.store.key_hits:
                if h["tier"] == tier and h["key_scope"] == scope and h["admitted_at"] > cutoff:
                    prev = latest_by_key.get(h["key_hmac"])
                    if prev is None or h["admitted_at"] > prev:
                        latest_by_key[h["key_hmac"]] = h["admitted_at"]
            earliest = min(latest_by_key.values()) if latest_by_key else None
            return _FakeResult(scalar=earliest)

        if sql_norm.startswith("insert into rate_limit_admissions"):
            with self.store._meta_lock:
                aid = self.store.next_admission_id
                self.store.next_admission_id += 1
            self.store.admissions[aid] = {
                "id": aid,
                "tier": p["tier"],
                "request_uid": p["request_uid"],
                "admitted_at": p["admitted_at"],
                "expires_at": p["expires_at"],
            }
            return _FakeResult(scalar=aid)

        if sql_norm.startswith("insert into rate_limit_key_hits"):
            self.store.key_hits.append(
                {
                    "admission_id": p["admission_id"],
                    "tier": p["tier"],
                    "key_scope": p["key_scope"],
                    "key_hmac": p["key_hmac"],
                    "key_version": p["key_version"],
                    "admitted_at": p["admitted_at"],
                    "expires_at": p["expires_at"],
                }
            )
            return _FakeResult(scalar=None)

        raise AssertionError(f"Unhandled SQL in _FakePgSession: {sql_norm}")

    def commit(self) -> None:
        self._tx_admissions = None
        self._tx_hits = None
        self._tx_state = None
        self._release_locks()

    def rollback(self) -> None:
        if self._tx_admissions is not None:
            self.store.admissions = self._tx_admissions
            self.store.key_hits = self._tx_hits or []
            self.store.tier_state = self._tx_state or self.store.tier_state
            self._tx_admissions = None
            self._tx_hits = None
            self._tx_state = None
        self._release_locks()
        if self.store.fail_rollback_exc is not None:
            exc = self.store.fail_rollback_exc
            self.store.fail_rollback_exc = None
            raise exc

    def close(self) -> None:
        self._release_locks()

    def _release_locks(self) -> None:
        while self._held_locks:
            lock_id = self._held_locks.pop()
            self.store.advisory_locks[lock_id].release()


def _pg_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "_env_file": None,
        "app_env": "staging",
        "rate_limit_backend": "postgres",
        "rate_limit_hmac_secret": secrets.token_urlsafe(32),
        "rate_limit_hmac_key_version": 1,
        "rate_limit_prune_interval_seconds": 30,
        "rate_limit_prune_batch_size": 10,
        "rate_limit_db_lock_timeout_ms": 500,
        "rate_limit_db_statement_timeout_ms": 750,
        "rate_limit_ai_per_window": 3,
        "rate_limit_ai_window_seconds": 60,
        "rate_limit_ai_global_limit": 10,
        "rate_limit_ai_max_keys": 5,
        "rate_limit_invite_user_limit": 2,
        "rate_limit_invite_ip_limit": 3,
        "rate_limit_invite_window_seconds": 300,
        "rate_limit_invite_global_limit": 10,
        "rate_limit_invite_max_keys": 5,
        "rate_limit_invite_user_max_keys": 2,
        "rate_limit_invite_ip_max_keys": 1,
        "rate_limit_webhook_ip_limit": 2,
        "rate_limit_webhook_window_seconds": 60,
        "rate_limit_webhook_global_limit": 5,
        "rate_limit_webhook_max_keys": 5,
    }
    defaults.update(overrides)
    return Settings(**defaults)


# --- 1. HMAC Derivation, Domain Separation, Rotation & Settings Parity ---


def test_hmac_domain_separation_and_secret_redaction() -> None:
    cur = secrets.token_urlsafe(32)
    hasher = RateLimitHmacHasher(current_secret=cur, key_version=1, max_window_seconds=300)

    d_ai_user = hasher.hash_current(tier="A", scope="user", identifier="same-id")
    d_b1_user = hasher.hash_current(tier="B1", scope="user", identifier="same-id")
    d_b1_ip = hasher.hash_current(tier="B1", scope="ip", identifier="same-id")
    # Delimiter-injection attempt must not collide with distinct scope/tier pairs.
    d_inject = hasher.hash_current(tier="A", scope="user", identifier="x|scope=ip|id=y")
    d_plain = hasher.hash_current(tier="A", scope="ip", identifier="y")

    assert len(d_ai_user) == 64
    assert len({d_ai_user, d_b1_user, d_b1_ip, d_inject, d_plain}) == 5
    assert cur not in repr(hasher)


def test_hmac_rotation_overlap_expiry_and_identical_secret_rejection() -> None:
    t0 = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
    cur = secrets.token_urlsafe(32)
    prev = secrets.token_urlsafe(32)

    with pytest.raises(ValueError, match="differ"):
        RateLimitHmacHasher(
            current_secret=cur,
            previous_secret=cur,
            key_version=2,
            max_window_seconds=300,
        )

    with pytest.raises(ValueError, match="key_version"):
        RateLimitHmacHasher(
            current_secret=cur,
            previous_secret=prev,
            key_version=1,
            max_window_seconds=300,
        )

    with pytest.raises(ValueError, match="overlap window"):
        RateLimitHmacHasher(
            current_secret=cur,
            previous_secret=prev,
            key_version=2,
            previous_expires_at=t0 + timedelta(seconds=301),
            max_window_seconds=300,
            clock=lambda: t0,
        )

    hasher = RateLimitHmacHasher(
        current_secret=cur,
        previous_secret=prev,
        key_version=2,
        previous_expires_at=t0 + timedelta(seconds=120),
        max_window_seconds=300,
        clock=lambda: t0,
    )
    active = hasher.lookup_hashes(tier="A", scope="user", identifier="u1", now=t0)
    assert len(active) == 2 and active[0] != active[1]

    expired = hasher.lookup_hashes(
        tier="A", scope="user", identifier="u1", now=t0 + timedelta(seconds=121)
    )
    assert expired == (active[0],)


def test_settings_staging_production_parity_and_rotation_validation() -> None:
    cur = secrets.token_urlsafe(32)
    prev = secrets.token_urlsafe(32)

    with pytest.raises(ValidationError):
        Settings(_env_file=None, app_env="staging")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, app_env="production")
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            rate_limit_hmac_secret=cur,
            rate_limit_hmac_secret_previous=cur,
            rate_limit_hmac_key_version=2,
        )
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            rate_limit_hmac_secret=cur,
            rate_limit_hmac_secret_previous=prev,
            rate_limit_hmac_key_version=1,
        )
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            rate_limit_hmac_secret=cur,
            rate_limit_hmac_secret_previous=prev,
            rate_limit_hmac_key_version=2,
            rate_limit_hmac_previous_expires_at=datetime.now(UTC) + timedelta(seconds=999),
        )


# --- 2. Atomic Admission, Exact Global Accounting, Privacy, Per-Scope max_keys ---


def test_exact_one_row_global_admission_b1_atomicity_and_privacy() -> None:
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
    store = _FakePgRateLimitStore()
    settings = _pg_settings(
        rate_limit_invite_user_limit=2,
        rate_limit_invite_ip_limit=2,
        rate_limit_invite_user_max_keys=5,
        rate_limit_invite_ip_max_keys=5,
    )
    reg = PostgresRateLimiterRegistry.from_settings(
        settings,
        session_factory=lambda: _FakePgSession(store),  # type: ignore[arg-type]
        clock=lambda: now,
    )

    raw_user = "user-uuid-private-123"
    raw_ip = "203.0.113.55"

    d1 = reg.check_invitation_accept(user_id=raw_user, client_ip=raw_ip)
    d2 = reg.check_invitation_accept(user_id=raw_user, client_ip=raw_ip)
    assert d1.allowed and d2.allowed
    # Exactly 1 admission row per accepted request; 2 hit rows per Tier B1 request.
    assert len(store.admissions) == 2
    assert len(store.key_hits) == 4
    # Timeout settings were applied via set_config.
    assert store.recorded_timeouts[0] == ("500ms", "750ms")
    # Zero raw identifiers stored anywhere.
    serialized = repr(store.admissions) + repr(store.key_hits)
    assert raw_user not in serialized and raw_ip not in serialized

    # Third request rejected on user limit -> ZERO new admission or IP hit rows!
    d3 = reg.check_invitation_accept(user_id=raw_user, client_ip="198.51.100.99")
    assert not d3.allowed and d3.reason == "per_key_limit"
    assert len(store.admissions) == 2
    assert len(store.key_hits) == 4
    assert store.tier_state["B1"]["total_rejected"] == 1


def test_b1_independent_per_scope_max_keys_and_rotation_continuity() -> None:
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
    old_secret = secrets.token_urlsafe(32)
    new_secret = secrets.token_urlsafe(32)
    store = _FakePgRateLimitStore()

    # Instance 1 writes with old secret (key_version=1).
    s_old = _pg_settings(
        rate_limit_hmac_secret=old_secret,
        rate_limit_hmac_key_version=1,
        rate_limit_invite_user_limit=2,
        rate_limit_invite_ip_limit=5,
        rate_limit_invite_user_max_keys=2,
        rate_limit_invite_ip_max_keys=1,
    )
    reg_old = PostgresRateLimiterRegistry.from_settings(
        s_old,
        session_factory=lambda: _FakePgSession(store),  # type: ignore[arg-type]
        clock=lambda: now,
    )
    assert reg_old.check_invitation_accept(user_id="u1", client_ip="198.51.100.1").allowed

    # Instance 2 rotates to new secret with previous=old (key_version=2).
    s_rot = _pg_settings(
        rate_limit_hmac_secret=new_secret,
        rate_limit_hmac_secret_previous=old_secret,
        rate_limit_hmac_key_version=2,
        rate_limit_hmac_previous_expires_at=now + timedelta(seconds=120),
        rate_limit_invite_user_limit=2,
        rate_limit_invite_ip_limit=5,
        rate_limit_invite_user_max_keys=2,
        rate_limit_invite_ip_max_keys=1,
    )
    reg_rot = PostgresRateLimiterRegistry.from_settings(
        s_rot,
        session_factory=lambda: _FakePgSession(store),  # type: ignore[arg-type]
        clock=lambda: now,
    )
    # Same user + same IP hits the rotated continuity counter (limit=2) and succeeds once.
    assert reg_rot.check_invitation_accept(user_id="u1", client_ip="198.51.100.1").allowed
    # New hit rows use key_version=2.
    assert any(h["key_version"] == 2 for h in store.key_hits)
    # Third attempt for u1 hits per_key_limit thanks to overlap lookup.
    blocked = reg_rot.check_invitation_accept(user_id="u1", client_ip="198.51.100.1")
    assert not blocked.allowed and blocked.reason == "per_key_limit"

    # Independent ip max_keys=1 rejects unseen IP while user max_keys=2 still has room.
    cap_blocked = reg_rot.check_invitation_accept(user_id="u2", client_ip="198.51.100.2")
    assert not cap_blocked.allowed and cap_blocked.reason == "capacity_exhausted"
    assert len(store.admissions) == 2


def test_bounded_pruning_and_multi_thread_advisory_serialization() -> None:
    clock_box = {"now": datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)}
    store = _FakePgRateLimitStore()
    settings = _pg_settings(
        rate_limit_ai_per_window=12,
        rate_limit_ai_global_limit=12,
        rate_limit_ai_window_seconds=60,
        rate_limit_prune_interval_seconds=30,
        rate_limit_prune_batch_size=10,
    )
    reg = PostgresRateLimiterRegistry.from_settings(
        settings,
        session_factory=lambda: _FakePgSession(store),  # type: ignore[arg-type]
        clock=lambda: clock_box["now"],
    )

    # 15 concurrent requests across threads against global_limit=12 -> exactly 12 admitted.
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda i: reg.tier_a_ai.check(f"user:u-{i % 4}"), range(15)))
    assert sum(1 for r in results if r.allowed) == 12
    assert sum(1 for r in results if not r.allowed and r.reason == "global_limit") == 3
    assert len(store.admissions) == 12

    # Advance past expiry: bounded batch_size=10 deletes at most 10 expired admissions per prune.
    clock_box["now"] = clock_box["now"] + timedelta(seconds=61)
    assert reg.tier_a_ai.check("user:fresh").allowed
    # 12 expired - 10 pruned + 1 fresh = 3 admissions remaining.
    assert len(store.admissions) == 3


def test_postgres_outage_timeout_and_unconfigured_fail_closed_503(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = _FakePgRateLimitStore()
    settings = _pg_settings()
    reg = PostgresRateLimiterRegistry.from_settings(
        settings,
        session_factory=lambda: _FakePgSession(store),  # type: ignore[arg-type]
    )

    # Timeout / DB outage fails closed with HTTP 503 and logs zero raw identifiers.
    store.fail_next_query_exc = TimeoutError("canceling statement due to statement timeout")
    with (
        caplog.at_level(logging.WARNING, logger="nexora.rate_limit.postgres"),
        pytest.raises(ServiceUnavailableError) as exc_info,
    ):
        reg.tier_a_ai.check("user:sensitive-user-999")
    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "RATE_LIMIT_UNAVAILABLE"
    assert "sensitive-user-999" not in caplog.text

    # Unconfigured session factory also fails closed with HTTP 503.
    reg_none = PostgresRateLimiterRegistry.from_settings(settings, session_factory=None)
    with pytest.raises(ServiceUnavailableError) as exc_info2:
        reg_none.tier_a_ai.check("user:anyone")
    assert exc_info2.value.status_code == 503


def test_tier_b2_local_prefilter_sheds_flood_without_hitting_postgres() -> None:
    store = _FakePgRateLimitStore()
    settings = _pg_settings(rate_limit_webhook_ip_limit=2, rate_limit_webhook_global_limit=5)
    reg = PostgresRateLimiterRegistry.from_settings(
        settings,
        session_factory=lambda: _FakePgSession(store),  # type: ignore[arg-type]
    )

    assert reg.check_webhook(client_ip="198.51.100.7").allowed
    assert reg.check_webhook(client_ip="198.51.100.7").allowed
    calls_before_flood = store.db_calls

    flood = reg.check_webhook(client_ip="198.51.100.7")
    assert not flood.allowed and flood.reason == "per_key_limit"
    # Zero extra PostgreSQL calls once the local prefilter trips!
    assert store.db_calls == calls_before_flood


def test_backend_dispatch_and_health_live_exemption() -> None:
    mem_cfg = Settings(_env_file=None, rate_limit_backend="memory")
    assert isinstance(build_rate_limiter_registry(mem_cfg), RateLimiterRegistry)

    pg_cfg = _pg_settings()
    assert isinstance(build_rate_limiter_registry(pg_cfg), PostgresRateLimiterRegistry)

    # Confirm health/live/ready endpoints carry zero rate-limit dependencies.
    for route in health_endpoints.router.routes:
        deps = [d.call.__name__ for d in route.dependant.dependencies]
        assert not any("rate_limit" in name for name in deps), (route.path, deps)


# --- 3. M3 Hardening Regression Tests (Findings #1, #3, #6, #7) ---


def test_defensive_rollback_preserves_503_on_rollback_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = _FakePgRateLimitStore()
    settings = _pg_settings()
    reg = PostgresRateLimiterRegistry.from_settings(
        settings,
        session_factory=lambda: _FakePgSession(store),  # type: ignore[arg-type]
    )

    store.fail_next_query_exc = ConnectionError("lost connection to server")
    store.fail_rollback_exc = RuntimeError("connection already closed during rollback")
    with (
        caplog.at_level(logging.WARNING, logger="nexora.rate_limit.postgres"),
        pytest.raises(ServiceUnavailableError) as exc_info,
    ):
        reg.tier_a_ai.check("user:private-rollback-user")
    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "RATE_LIMIT_UNAVAILABLE"
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True
    assert "private-rollback-user" not in caplog.text
    assert "error_type=ConnectionError" in caplog.text

    # Also ensure rollback failure during an already-raised ServiceUnavailableError is suppressed.
    store.fail_next_query_exc = ServiceUnavailableError(
        "Rate limiting service is temporarily unavailable.",
        code="RATE_LIMIT_UNAVAILABLE",
    )
    store.fail_rollback_exc = RuntimeError("rollback boom")
    with pytest.raises(ServiceUnavailableError) as exc_info2:
        reg.tier_a_ai.check("user:private-rollback-user-2")
    assert exc_info2.value.status_code == 503
    assert exc_info2.value.code == "RATE_LIMIT_UNAVAILABLE"


def test_key_hmac_lookup_query_casts_array_to_char_64() -> None:
    """Confirm lookup SQL casts :key_hmacs to char(64)[] (live PG EXPLAIN still required)."""
    store = _FakePgRateLimitStore()
    settings = _pg_settings()
    reg = PostgresRateLimiterRegistry.from_settings(
        settings,
        session_factory=lambda: _FakePgSession(store),  # type: ignore[arg-type]
    )
    assert reg.tier_a_ai.check("user:cast-check-user").allowed
    lookup_queries = [q for q in store.executed_sql if "from rate_limit_key_hits" in q]
    assert lookup_queries
    assert any("key_hmac = any(cast(:key_hmacs as char(64)[]))" in q for q in lookup_queries)
    assert not any("cast(:key_hmacs as text[])" in q for q in lookup_queries)


def test_hmac_hasher_normalizes_naive_and_aware_clock_datetimes_to_utc() -> None:
    cur = secrets.token_urlsafe(32)
    prev = secrets.token_urlsafe(32)
    naive_t0 = datetime(2026, 12, 22, 12, 0, 0)
    aware_utc_t0 = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
    # Same instant expressed in UTC+05:30.
    aware_offset_t0 = datetime(2026, 12, 22, 17, 30, 0, tzinfo=timezone(timedelta(hours=5.5)))

    hasher_naive = RateLimitHmacHasher(
        current_secret=cur,
        previous_secret=prev,
        key_version=2,
        max_window_seconds=120,
        clock=lambda: naive_t0,
    )
    assert hasher_naive.previous_expires_at == aware_utc_t0 + timedelta(seconds=120)
    assert hasher_naive.is_previous_active(now=naive_t0 + timedelta(seconds=120)) is True
    assert hasher_naive.is_previous_active(now=naive_t0 + timedelta(seconds=121)) is False
    assert hasher_naive.is_previous_active(now=aware_offset_t0 + timedelta(seconds=120)) is True
    assert hasher_naive.is_previous_active(now=aware_offset_t0 + timedelta(seconds=121)) is False

    # Clock-driven check inside is_previous_active() when now is omitted.
    clock_box = {"now": naive_t0}
    hasher_clock = RateLimitHmacHasher(
        current_secret=cur,
        previous_secret=prev,
        key_version=2,
        max_window_seconds=120,
        clock=lambda: clock_box["now"],
    )
    assert hasher_clock.previous_expires_at == aware_utc_t0 + timedelta(seconds=120)
    assert hasher_clock.is_previous_active() is True
    clock_box["now"] = naive_t0 + timedelta(seconds=121)
    assert hasher_clock.is_previous_active() is False
    clock_box["now"] = aware_offset_t0 + timedelta(seconds=120)
    assert hasher_clock.is_previous_active() is True


def test_pruning_backlog_watermark_and_drain_cycles() -> None:
    t0 = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
    epoch = datetime.fromtimestamp(0, tz=UTC)
    clock_box = {"now": t0}
    store = _FakePgRateLimitStore()
    settings = _pg_settings(
        rate_limit_ai_per_window=20,
        rate_limit_ai_global_limit=20,
        rate_limit_ai_max_keys=20,
        rate_limit_ai_window_seconds=120,
        rate_limit_prune_interval_seconds=30,
        rate_limit_prune_batch_size=10,
    )
    reg = PostgresRateLimiterRegistry.from_settings(
        settings,
        session_factory=lambda: _FakePgSession(store),  # type: ignore[arg-type]
        clock=lambda: clock_box["now"],
    )

    def _seed_expired(count: int, expires_at: datetime) -> None:
        for _ in range(count):
            aid = store.next_admission_id
            store.next_admission_id += 1
            store.admissions[aid] = {
                "id": aid,
                "tier": "A",
                "request_uid": uuid.uuid4(),
                "admitted_at": expires_at - timedelta(seconds=120),
                "expires_at": expires_at,
            }

    # Case 1: Fewer rows deleted than batch_size (9 < 10) -> last_pruned_at advances.
    _seed_expired(9, t0 - timedelta(seconds=1))
    assert reg.tier_a_ai.check("user:p1").allowed
    assert store.tier_state["A"]["last_pruned_at"] == t0
    assert len(store.admissions) == 1

    # Case 2: Exactly batch_size deleted (10 == 10, 0 left) -> watermark stays put until next call.
    t1 = t0 + timedelta(seconds=31)
    clock_box["now"] = t1
    _seed_expired(10, t1 - timedelta(seconds=1))
    assert reg.tier_a_ai.check("user:p2").allowed
    assert store.tier_state["A"]["last_pruned_at"] == t0
    assert len(store.admissions) == 2  # p1 + p2 (both active)
    # Next call runs immediately (even 1s later), deletes 0 < 10, advances watermark to t1 + 1s.
    t1_next = t1 + timedelta(seconds=1)
    clock_box["now"] = t1_next
    assert reg.tier_a_ai.check("user:p2b").allowed
    assert store.tier_state["A"]["last_pruned_at"] == t1_next

    # Case 3 & 4: Backlog > batch_size (25 > 10) drains 10 -> 10 -> 5 across consecutive requests.
    t2 = t1_next + timedelta(seconds=31)
    clock_box["now"] = t2
    _seed_expired(25, t2 - timedelta(seconds=1))

    assert reg.tier_a_ai.check("user:d1").allowed
    # Deleted 10 (15 expired remain); watermark must NOT advance yet.
    assert store.tier_state["A"]["last_pruned_at"] == t1_next
    assert sum(1 for a in store.admissions.values() if a["expires_at"] <= t2) == 15

    clock_box["now"] = t2 + timedelta(seconds=1)
    assert reg.tier_a_ai.check("user:d2").allowed
    # Deleted 10 (5 expired remain); watermark must STILL NOT advance.
    assert store.tier_state["A"]["last_pruned_at"] == t1_next
    assert sum(1 for a in store.admissions.values() if a["expires_at"] <= clock_box["now"]) == 5

    t_drain = t2 + timedelta(seconds=2)
    clock_box["now"] = t_drain
    assert reg.tier_a_ai.check("user:d3").allowed
    # Deleted 5 (< 10); backlog drained and watermark advances to t_drain.
    assert store.tier_state["A"]["last_pruned_at"] == t_drain
    assert sum(1 for a in store.admissions.values() if a["expires_at"] <= t_drain) == 0

    # Within prune_interval_seconds after draining, pruning is skipped again.
    _seed_expired(1, t_drain)
    clock_box["now"] = t_drain + timedelta(seconds=5)
    assert reg.tier_a_ai.check("user:skip").allowed
    assert store.tier_state["A"]["last_pruned_at"] == t_drain
    assert sum(1 for a in store.admissions.values() if a["expires_at"] <= t_drain) == 1
    assert epoch < store.tier_state["A"]["last_pruned_at"]


@pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="Requires live PostgreSQL TEST_DATABASE_URL with migration 20261222_0006 applied.",
)
def test_live_postgres_multiconnection_rate_limit_concurrency() -> None:
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker

    engine = create_engine(os.environ["TEST_DATABASE_URL"], pool_size=8, max_overflow=4)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    start_max_id = 0
    try:
        with engine.connect() as conn:
            start_max_id = int(
                conn.execute(
                    text("SELECT COALESCE(MAX(id), 0) FROM rate_limit_admissions WHERE tier = 'B1'")
                ).scalar_one()
            )
        settings = _pg_settings(
            rate_limit_invite_user_limit=5,
            rate_limit_invite_ip_limit=5,
            rate_limit_invite_global_limit=5,
            rate_limit_invite_user_max_keys=50,
            rate_limit_invite_ip_max_keys=50,
        )
        reg = PostgresRateLimiterRegistry.from_settings(settings, session_factory=factory)
        uid = f"m3-live-{uuid.uuid4()}"
        ip = "203.0.113.250"

        with ThreadPoolExecutor(max_workers=6) as pool:
            decisions = list(
                pool.map(
                    lambda _: reg.check_invitation_accept(user_id=uid, client_ip=ip),
                    range(12),
                )
            )
        assert sum(1 for d in decisions if d.allowed) == 5
        assert sum(1 for d in decisions if not d.allowed) == 7
        with engine.connect() as conn:
            adm_count = conn.execute(
                text(
                    "SELECT COUNT(*) FROM rate_limit_admissions "
                    "WHERE tier = 'B1' AND id > :start_max_id"
                ),
                {"start_max_id": start_max_id},
            ).scalar_one()
            assert adm_count == 5
    finally:
        try:
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "DELETE FROM rate_limit_key_hits "
                        "WHERE tier = 'B1' AND admission_id > :start_max_id"
                    ),
                    {"start_max_id": start_max_id},
                )
                conn.execute(
                    text(
                        "DELETE FROM rate_limit_admissions WHERE tier = 'B1' AND id > :start_max_id"
                    ),
                    {"start_max_id": start_max_id},
                )
        finally:
            engine.dispose()

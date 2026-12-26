"""Pure-stdlib unit & concurrency tests for churn-resistant sliding-window rate limiters.

Runnable directly with ``python3 backend/tests/test_rate_limiter.py`` or via ``pytest``.
"""

from __future__ import annotations

import threading

from app.core.rate_limiter import RateLimiterRegistry, SlidingWindowRateLimiter


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self._now = start
        self._lock = threading.Lock()

    def now(self) -> float:
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._now += seconds


def test_sliding_window_boundary_and_headers() -> None:
    clock = FakeClock()
    limiter = SlidingWindowRateLimiter(
        name="test",
        limit=2,
        window_seconds=60,
        global_limit=10,
        max_keys=5,
        clock=clock.now,
    )

    d1 = limiter.check("user:1")
    assert d1.allowed is True
    assert d1.remaining == 1
    assert d1.to_headers()["X-RateLimit-Limit"] == "2"
    assert "Retry-After" not in d1.to_headers()

    clock.advance(10)
    d2 = limiter.check("user:1")
    assert d2.allowed is True
    assert d2.remaining == 0

    d3 = limiter.check("user:1")
    assert d3.allowed is False
    assert d3.reason == "per_key_limit"
    assert d3.retry_after_seconds == 50
    headers = d3.to_headers()
    assert headers["Retry-After"] == "50"
    assert headers["X-RateLimit-Remaining"] == "0"

    # First timestamp expires at t=160; one request allowed, next blocked.
    clock.advance(50)
    d4 = limiter.check("user:1")
    assert d4.allowed is True
    d5 = limiter.check("user:1")
    assert d5.allowed is False
    assert d5.reason == "per_key_limit"


def test_max_capacity_exhaustion_and_anti_churn_non_eviction() -> None:
    clock = FakeClock()
    limiter = SlidingWindowRateLimiter(
        name="anti_churn",
        limit=1,
        window_seconds=60,
        global_limit=100,
        max_keys=3,
        clock=clock.now,
    )

    # Fill to exact max_keys with active throttled keys.
    for key in ("k1", "k2", "k3"):
        assert limiter.check(key).allowed is True
    assert limiter.check("k1").allowed is False

    stats_before = limiter.snapshot_stats()
    assert stats_before["bucket_count"] == 3
    assert stats_before["global_count"] == 3

    # Unseen 4th key fails closed WITHOUT evicting k1/k2/k3 or growing counts.
    overflow = limiter.check("k4_churn")
    assert overflow.allowed is False
    assert overflow.reason == "capacity_exhausted"
    assert 1 <= overflow.retry_after_seconds <= 60

    stats_after = limiter.snapshot_stats()
    assert stats_after == stats_before

    # Crucial anti-churn assertion: k1 must STILL be throttled (never evicted/reset!).
    k1_retry = limiter.check("k1")
    assert k1_retry.allowed is False
    assert k1_retry.reason == "per_key_limit"


def test_expired_only_eviction_and_recovery() -> None:
    clock = FakeClock()
    limiter = SlidingWindowRateLimiter(
        name="eviction",
        limit=1,
        window_seconds=60,
        global_limit=20,
        max_keys=2,
        clock=clock.now,
    )

    assert limiter.check("old").allowed is True
    clock.advance(40)
    assert limiter.check("recent").allowed is True

    # Both active -> unseen rejected.
    assert limiter.check("new_early").reason == "capacity_exhausted"

    # Advance 20s: 'old' expires (t+60), 'recent' stays active (t+20 remaining).
    clock.advance(20)
    admitted = limiter.check("new_after_old_expired")
    assert admitted.allowed is True
    # 'recent' must remain active & throttled.
    assert limiter.check("recent").allowed is False

    # Advance 61s (to t=221): full recovery across all buckets.
    clock.advance(61)
    stats = limiter.snapshot_stats()
    assert stats["active_keys"] == 0
    assert stats["global_count"] == 0
    assert limiter.check("recovered").allowed is True


def test_global_tier_aggregate_cap_blocks_unique_keys() -> None:
    clock = FakeClock()
    limiter = SlidingWindowRateLimiter(
        name="global_cap",
        limit=5,
        window_seconds=60,
        global_limit=5,
        max_keys=100,
        clock=clock.now,
    )
    for i in range(5):
        assert limiter.check(f"unique:{i}").allowed is True
    blocked = limiter.check("unique:overflow")
    assert blocked.allowed is False
    assert blocked.reason == "global_limit"
    stats = limiter.snapshot_stats()
    assert stats["global_count"] == 5
    assert stats["bucket_count"] == 5


def test_bidirectional_tier_b1_b2_isolation() -> None:
    clock = FakeClock()
    registry = RateLimiterRegistry(
        clock=clock.now,
        invite_user_limit=2,
        invite_ip_limit=2,
        invite_window_seconds=60,
        invite_global_limit=2,
        invite_max_keys=4,
        webhook_ip_limit=2,
        webhook_window_seconds=60,
        webhook_global_limit=2,
        webhook_max_keys=2,
        ai_limit=2,
        ai_global_limit=4,
    )

    # 1. Saturate Tier B2 (Clerk webhooks) via per-key, global, and max_keys.
    assert registry.check_webhook(client_ip="10.0.0.1").allowed is True
    assert registry.check_webhook(client_ip="10.0.0.2").allowed is True
    assert registry.check_webhook(client_ip="10.0.0.1").allowed is False
    assert registry.check_webhook(client_ip="10.0.0.3").allowed is False

    # Tier B1 (invitations) and Tier A (AI) remain completely unaffected!
    assert registry.check_invitation_accept(user_id="u1", client_ip="10.0.0.1").allowed is True
    assert registry.tier_a_ai.check("user:u1").allowed is True

    # 2. Now saturate Tier B1 (invitations) completely.
    assert registry.check_invitation_accept(user_id="u2", client_ip="10.0.0.2").allowed is True
    assert registry.check_invitation_accept(user_id="u3", client_ip="10.0.0.3").allowed is False

    # Advance webhook clock only? Both share fake clock; use fresh registry to test B1->B2.
    registry2 = RateLimiterRegistry(
        clock=clock.now,
        invite_user_limit=1,
        invite_ip_limit=1,
        invite_window_seconds=60,
        invite_global_limit=1,
        invite_max_keys=2,
        webhook_ip_limit=2,
        webhook_window_seconds=60,
        webhook_global_limit=2,
        webhook_max_keys=2,
    )
    assert registry2.check_invitation_accept(user_id="u1", client_ip="10.0.0.9").allowed is True
    assert registry2.check_invitation_accept(user_id="u2", client_ip="10.0.0.8").allowed is False
    # Tier B2 (webhooks) remains completely open!
    assert registry2.check_webhook(client_ip="10.0.0.9").allowed is True
    assert registry2.check_webhook(client_ip="10.0.0.9").allowed is True


def test_rejected_dual_key_invitation_leaves_zero_partial_state() -> None:
    clock = FakeClock()
    registry = RateLimiterRegistry(
        clock=clock.now,
        invite_user_limit=2,
        invite_ip_limit=1,
        invite_window_seconds=60,
        invite_global_limit=10,
        invite_max_keys=10,
    )

    # First invite succeeds: user:u1 has 1, ip:1.2.3.4 has 1, global has 1.
    assert registry.check_invitation_accept(user_id="u1", client_ip="1.2.3.4").allowed is True
    before = registry.tier_b1_invitations.snapshot_stats()
    assert before["global_count"] == 1
    assert before["total_key_timestamps"] == 2  # user:u1 + ip:1.2.3.4

    # user:u2 is unseen, but ip:1.2.3.4 is exhausted -> MUST reject atomically
    # with ZERO bucket created for user:u2 and ZERO timestamp appended anywhere!
    rejected = registry.check_invitation_accept(user_id="u2", client_ip="1.2.3.4")
    assert rejected.allowed is False
    assert rejected.reason == "per_key_limit"

    after = registry.tier_b1_invitations.snapshot_stats()
    assert after == before


def test_multithreaded_concurrency_and_accounting_parity() -> None:
    clock = FakeClock()
    limiter = SlidingWindowRateLimiter(
        name="concurrent",
        limit=10,
        window_seconds=60,
        global_limit=25,
        max_keys=20,
        clock=clock.now,
    )
    workers = 40
    barrier = threading.Barrier(workers)
    results: list[bool] = []
    res_lock = threading.Lock()
    errors: list[Exception] = []

    def run_worker(idx: int) -> None:
        try:
            key = "hot_key" if idx < 20 else f"user:{idx}"
            barrier.wait()
            decision = limiter.check(key)
            with res_lock:
                results.append(decision.allowed)
        except Exception as exc:  # pragma: no cover - test failure diagnostic
            with res_lock:
                errors.append(exc)

    threads = [threading.Thread(target=run_worker, args=(i,)) for i in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    allowed_count = sum(1 for ok in results if ok)
    assert allowed_count <= 25
    stats = limiter.snapshot_stats()
    # Exact parity invariant between global aggregate window and per-key deques!
    assert stats["global_count"] == allowed_count
    assert stats["total_key_timestamps"] == allowed_count


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"PASS {name}")
    print("ALL_RATE_LIMITER_TESTS_OK")

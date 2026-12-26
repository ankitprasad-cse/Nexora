"""Churn-resistant, thread-safe in-process sliding-window rate limiters.

Zero database migration design (no migration 0006):
- Five completely independent limiter instances (Tier A AI, Tier B1 invitations,
  Tier B2 Clerk webhooks, Tier C compute/uploads, Tier D general API), each with
  its own per-key ``OrderedDict`` store, global aggregate ``deque``, dedicated
  ``threading.Lock``, and hard ``max_keys`` capacity cap.
- Strict check-then-mutate admission under the single tier-specific lock:
  rejected requests (including dual-key Tier B1 rejections) NEVER append
  timestamps or allocate new buckets.
- Anti-churn exhaustion policy: when ``len(buckets) >= max_keys``, only truly
  expired (idle) buckets are reclaimed. Active buckets are NEVER evicted to
  make room for unseen keys; instead, unseen keys fail closed with HTTP 429.
- Single-process scope: counters reset on restart and are local to each server
  process. Production deployments must use ``RATE_LIMIT_BACKEND=postgres``
  for shared multi-replica enforcement.
- Option A parity note: unlike ``PostgresRateLimiterRegistry``, the in-memory
  Tier B1 invitation limiter stores ``user:`` and ``ip:`` keys in a single
  ``max_keys`` map (``RATE_LIMIT_INVITE_MAX_KEYS``) and ignores
  ``RATE_LIMIT_INVITE_USER_MAX_KEYS`` / ``RATE_LIMIT_INVITE_IP_MAX_KEYS``.
"""

from __future__ import annotations

import math
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class RateLimitDecision:
    """Outcome of a single atomic rate-limit admission check."""

    allowed: bool
    limit: int
    remaining: int
    reset_seconds: int
    retry_after_seconds: int
    reason: str
    tier: str

    def to_headers(self) -> dict[str, str]:
        """Return standard rate-limit response headers (plus Retry-After on 429)."""
        headers = {
            "X-RateLimit-Limit": str(self.limit),
            "X-RateLimit-Remaining": str(max(0, self.remaining)),
            "X-RateLimit-Reset": str(max(1, self.reset_seconds)),
        }
        if not self.allowed:
            headers["Retry-After"] = str(max(1, self.retry_after_seconds))
        return headers


class SlidingWindowRateLimiter:
    """Bounded, churn-resistant per-tier sliding-window rate limiter.

    Uses ``time.monotonic()`` exclusively so wall-clock adjustments cannot reset
    or extend active throttle windows.
    """

    def __init__(
        self,
        *,
        name: str,
        limit: int,
        window_seconds: int,
        global_limit: int,
        max_keys: int,
        clock: Callable[[], float] = time.monotonic,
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
        self.limit = limit
        self.window_seconds = window_seconds
        self.global_limit = global_limit
        self.max_keys = max_keys
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: OrderedDict[str, deque[float]] = OrderedDict()
        self._global: deque[float] = deque()

    def _prune_deque(self, dq: deque[float], cutoff: float) -> None:
        while dq and dq[0] <= cutoff:
            dq.popleft()

    def _sweep_expired_only(self, cutoff: float) -> int:
        """Reclaim ONLY completely idle/expired buckets; NEVER evict active ones."""
        expired_keys = [key for key, dq in self._buckets.items() if not dq or dq[-1] <= cutoff]
        for key in expired_keys:
            del self._buckets[key]
        return len(expired_keys)

    def _seconds_until(self, target_ts: float, now: float) -> int:
        remaining = target_ts + self.window_seconds - now
        return max(1, math.ceil(remaining))

    def _earliest_slot_release_seconds(self, now: float) -> int:
        """Return seconds until the earliest active bucket expires completely."""
        if not self._buckets:
            return 1
        earliest_newest = min(dq[-1] for dq in self._buckets.values() if dq)
        return min(self.window_seconds, self._seconds_until(earliest_newest, now))

    def _compute_reset_seconds(
        self,
        now: float,
        key_deques: Sequence[deque[float] | None],
    ) -> int:
        oldest_candidates = [dq[0] for dq in key_deques if dq]
        if not oldest_candidates:
            return self.window_seconds
        return min(self.window_seconds, self._seconds_until(min(oldest_candidates), now))

    def check(self, key: str) -> RateLimitDecision:
        """Atomically evaluate and (if allowed) admit a single-key request."""
        return self.check_many((key,))

    def check_many(
        self,
        keys: Sequence[str],
        *,
        per_key_limits: Sequence[int] | None = None,
    ) -> RateLimitDecision:
        """Atomically evaluate one or more keys under this tier's single lock.

        On ANY rejection (global cap, per-key limit, or active-key capacity
        exhaustion), zero timestamps are appended to any per-key deque or the
        global aggregate deque, and zero new buckets are allocated.
        """
        if not keys:
            raise ValueError("keys must be non-empty")
        if per_key_limits is not None and len(per_key_limits) != len(keys):
            raise ValueError("per_key_limits must match len(keys)")

        # Deduplicate deterministically while keeping strictest limit per unique key.
        effective: dict[str, int] = {}
        for idx, raw_key in enumerate(keys):
            norm_key = raw_key.strip() or "unknown"
            key_limit = per_key_limits[idx] if per_key_limits is not None else self.limit
            if key_limit < 1:
                raise ValueError("per-key limit must be >= 1")
            if norm_key in effective:
                effective[norm_key] = min(effective[norm_key], key_limit)
            else:
                effective[norm_key] = key_limit
        ordered_items = sorted(effective.items(), key=lambda pair: pair[0])

        with self._lock:
            now = self._clock()
            cutoff = now - self.window_seconds

            # 1. Global aggregate sliding-window check (prune/read only).
            self._prune_deque(self._global, cutoff)
            if len(self._global) >= self.global_limit:
                retry_after = self._seconds_until(self._global[0], now)
                return RateLimitDecision(
                    allowed=False,
                    limit=min(lim for _, lim in ordered_items),
                    remaining=0,
                    reset_seconds=retry_after,
                    retry_after_seconds=retry_after,
                    reason="global_limit",
                    tier=self.name,
                )

            # 2. Existing-key evaluation (prune/read only; remove truly idle entries).
            existing_deques: dict[str, deque[float]] = {}
            new_keys_needed = 0
            for key, key_limit in ordered_items:
                dq = self._buckets.get(key)
                if dq is not None:
                    self._prune_deque(dq, cutoff)
                    if not dq:
                        del self._buckets[key]
                        new_keys_needed += 1
                    else:
                        if len(dq) >= key_limit:
                            retry_after = self._seconds_until(dq[0], now)
                            return RateLimitDecision(
                                allowed=False,
                                limit=key_limit,
                                remaining=0,
                                reset_seconds=retry_after,
                                retry_after_seconds=retry_after,
                                reason="per_key_limit",
                                tier=self.name,
                            )
                        existing_deques[key] = dq
                else:
                    new_keys_needed += 1

            # 3. New-key capacity check: expired-only sweep; NEVER evict active buckets.
            if new_keys_needed > 0 and len(self._buckets) + new_keys_needed > self.max_keys:
                self._sweep_expired_only(cutoff)
                if len(self._buckets) + new_keys_needed > self.max_keys:
                    retry_after = self._earliest_slot_release_seconds(now)
                    return RateLimitDecision(
                        allowed=False,
                        limit=min(lim for _, lim in ordered_items),
                        remaining=0,
                        reset_seconds=retry_after,
                        retry_after_seconds=retry_after,
                        reason="capacity_exhausted",
                        tier=self.name,
                    )

            # 4. Atomic admission commit: mutate per-key & global deques together.
            min_remaining = self.global_limit - (len(self._global) + 1)
            report_limit = min(lim for _, lim in ordered_items)
            touched_deques: list[deque[float]] = []

            for key, key_limit in ordered_items:
                dq = existing_deques.get(key)
                if dq is None:
                    dq = deque()
                    self._buckets[key] = dq
                dq.append(now)
                self._buckets.move_to_end(key, last=True)
                touched_deques.append(dq)
                key_remaining = key_limit - len(dq)
                if key_remaining < min_remaining:
                    min_remaining = key_remaining

            self._global.append(now)
            reset_seconds = self._compute_reset_seconds(now, touched_deques)

            return RateLimitDecision(
                allowed=True,
                limit=report_limit,
                remaining=max(0, min_remaining),
                reset_seconds=reset_seconds,
                retry_after_seconds=0,
                reason="ok",
                tier=self.name,
            )

    def snapshot_stats(self) -> dict[str, int]:
        """Return safe non-secret accounting counts for verification and tests."""
        with self._lock:
            now = self._clock()
            cutoff = now - self.window_seconds
            self._prune_deque(self._global, cutoff)
            total_key_timestamps = 0
            active_keys = 0
            for dq in self._buckets.values():
                self._prune_deque(dq, cutoff)
                if dq:
                    active_keys += 1
                    total_key_timestamps += len(dq)
            return {
                "global_count": len(self._global),
                "bucket_count": len(self._buckets),
                "active_keys": active_keys,
                "total_key_timestamps": total_key_timestamps,
            }


class RateLimiterRegistry:
    """Holds five completely independent per-tier limiter instances.

    Tier B1 (invitation acceptance) and Tier B2 (Clerk webhooks) NEVER share a
    bucket store, global aggregate window, lock, or ``max_keys`` capacity.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        ai_limit: int = 20,
        ai_window_seconds: int = 60,
        ai_global_limit: int = 120,
        ai_max_keys: int = 2000,
        invite_user_limit: int = 10,
        invite_ip_limit: int = 20,
        invite_window_seconds: int = 300,
        invite_global_limit: int = 100,
        invite_max_keys: int = 2000,
        webhook_ip_limit: int = 60,
        webhook_window_seconds: int = 60,
        webhook_global_limit: int = 300,
        webhook_max_keys: int = 1000,
        compute_limit: int = 60,
        compute_window_seconds: int = 60,
        compute_global_limit: int = 300,
        compute_max_keys: int = 2000,
        general_limit: int = 180,
        general_window_seconds: int = 60,
        general_global_limit: int = 1000,
        general_max_keys: int = 4000,
    ) -> None:
        self.invite_user_limit = invite_user_limit
        self.invite_ip_limit = invite_ip_limit

        self.tier_a_ai = SlidingWindowRateLimiter(
            name="tier_a_ai",
            limit=ai_limit,
            window_seconds=ai_window_seconds,
            global_limit=ai_global_limit,
            max_keys=ai_max_keys,
            clock=clock,
        )
        # Tier B1 (Invitations) and Tier B2 (Webhooks) are strictly independent instances.
        self.tier_b1_invitations = SlidingWindowRateLimiter(
            name="tier_b1_invitations",
            limit=invite_user_limit,
            window_seconds=invite_window_seconds,
            global_limit=invite_global_limit,
            max_keys=invite_max_keys,
            clock=clock,
        )
        self.tier_b2_webhooks = SlidingWindowRateLimiter(
            name="tier_b2_webhooks",
            limit=webhook_ip_limit,
            window_seconds=webhook_window_seconds,
            global_limit=webhook_global_limit,
            max_keys=webhook_max_keys,
            clock=clock,
        )
        self.tier_c_compute = SlidingWindowRateLimiter(
            name="tier_c_compute",
            limit=compute_limit,
            window_seconds=compute_window_seconds,
            global_limit=compute_global_limit,
            max_keys=compute_max_keys,
            clock=clock,
        )
        self.tier_d_general = SlidingWindowRateLimiter(
            name="tier_d_general",
            limit=general_limit,
            window_seconds=general_window_seconds,
            global_limit=general_global_limit,
            max_keys=general_max_keys,
            clock=clock,
        )

    def check_invitation_accept(self, *, user_id: str, client_ip: str) -> RateLimitDecision:
        """Atomically check both verified user_id and direct socket IP on Tier B1."""
        return self.tier_b1_invitations.check_many(
            (f"user:{user_id}", f"ip:{client_ip}"),
            per_key_limits=(self.invite_user_limit, self.invite_ip_limit),
        )

    def check_webhook(self, *, client_ip: str) -> RateLimitDecision:
        """Evaluate direct socket peer IP on Tier B2 (isolated from Tier B1)."""
        return self.tier_b2_webhooks.check(f"ip:{client_ip}")


_registry_lock = threading.Lock()
_default_registry: RateLimiterRegistry | None = None


def get_rate_limiter_registry() -> RateLimiterRegistry:
    """Return the process-wide default rate-limiter registry."""
    global _default_registry
    with _registry_lock:
        if _default_registry is None:
            _default_registry = RateLimiterRegistry()
        return _default_registry


def reset_rate_limiter_registry_for_tests(
    registry: RateLimiterRegistry | None = None,
) -> RateLimiterRegistry:
    """Replace the default process registry cleanly during test runs."""
    global _default_registry
    with _registry_lock:
        _default_registry = registry if registry is not None else RateLimiterRegistry()
        return _default_registry

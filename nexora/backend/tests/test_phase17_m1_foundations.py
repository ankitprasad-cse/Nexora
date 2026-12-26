"""Phase 17 M1 unit tests: trusted-proxy resolver, settings guards, and downgrade safety."""

from __future__ import annotations

import importlib.util
import pathlib
import secrets
from typing import Any

import pytest
from pydantic import ValidationError
from starlette.requests import Request

from app.api.deps import _direct_client_ip
from app.core.client_ip import normalize_ip, parse_trusted_proxy_cidrs, resolve_client_ip
from app.core.config import Settings

BACKEND_ROOT = pathlib.Path(__file__).resolve().parent.parent
MIGRATION_0006_PATH = (
    BACKEND_ROOT / "alembic" / "versions" / "20261222_0006_outbox_and_distributed_rate_limits.py"
)


def _load_migration_0006() -> Any:
    spec = importlib.util.spec_from_file_location("mig_0006", MIGRATION_0006_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_request(peer_host: str | None, xff_headers: list[str]) -> Request:
    headers = [(b"x-forwarded-for", val.encode("latin-1")) for val in xff_headers]
    scope: dict[str, Any] = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/webhooks/clerk",
        "headers": headers,
        "query_string": b"",
    }
    if peer_host is not None:
        scope["client"] = (peer_host, 44321)
    return Request(scope)


class _StubResult:
    def __init__(self, rows: list[tuple[str, int]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[str, int]]:
        return self._rows


class _StubConn:
    def __init__(self, rows: list[tuple[str, int]]) -> None:
        self._rows = rows
        self.executed_sql: list[str] = []

    def execute(self, statement: Any) -> _StubResult:
        self.executed_sql.append(str(statement))
        return _StubResult(self._rows)


# --- Trusted-proxy client-IP resolver ---


def test_empty_allowlist_and_untrusted_peer_ignore_xff() -> None:
    assert resolve_client_ip("198.51.100.7", ["203.0.113.1"], ()) == "198.51.100.7"
    trusted = parse_trusted_proxy_cidrs("10.0.0.0/8")
    assert resolve_client_ip("198.51.100.7", ["203.0.113.1"], trusted) == "198.51.100.7"
    assert resolve_client_ip(None, ["203.0.113.1"], trusted) == "unknown"
    assert resolve_client_ip("not-an-ip", ["203.0.113.1"], trusted) == "unknown"


def test_right_to_left_multihop_and_duplicate_headers() -> None:
    trusted = parse_trusted_proxy_cidrs("10.0.0.0/8, 172.16.0.0/12")
    # Duplicate headers flatten in wire order: spoofed -> real client -> proxy hop.
    resolved = resolve_client_ip(
        "10.1.2.3",
        ["1.1.1.1, 203.0.113.42", "172.16.0.9"],
        trusted,
    )
    assert resolved == "203.0.113.42"


def test_spoofed_garbage_left_of_valid_untrusted_ip_is_ignored() -> None:
    trusted = parse_trusted_proxy_cidrs("10.0.0.0/8")
    assert resolve_client_ip("10.0.0.5", ["garbage, , 203.0.113.9"], trusted) == "203.0.113.9"


def test_malformed_or_empty_hop_before_untrusted_ip_fails_safe_to_peer() -> None:
    trusted = parse_trusted_proxy_cidrs("10.0.0.0/8")
    assert resolve_client_ip("10.0.0.5", ["203.0.113.9, garbage"], trusted) == "10.0.0.5"
    assert resolve_client_ip("10.0.0.5", ["203.0.113.9, "], trusted) == "10.0.0.5"
    assert resolve_client_ip("10.0.0.5", [""], trusted) == "10.0.0.5"
    assert resolve_client_ip("10.0.0.5", ["203.0.113.9, 10.0.0.2, "], trusted) == "10.0.0.5"


def test_all_trusted_hops_return_leftmost_valid_ip() -> None:
    trusted = parse_trusted_proxy_cidrs("10.0.0.0/8")
    assert resolve_client_ip("10.0.0.5", ["10.0.0.1, 10.0.0.2"], trusted) == "10.0.0.1"


def test_hop_and_byte_limits_fail_safe_to_peer() -> None:
    trusted = parse_trusted_proxy_cidrs("10.0.0.0/8")
    too_many_hops = ", ".join(["10.0.0.1"] * 17)
    assert resolve_client_ip("10.0.0.5", [too_many_hops], trusted, max_hops=16) == "10.0.0.5"
    oversized = "203.0.113.1" + " " * 2050
    assert resolve_client_ip("10.0.0.5", [oversized], trusted, max_bytes=2048) == "10.0.0.5"


def test_ipv4_mapped_ipv6_normalizes_consistently() -> None:
    assert normalize_ip("::ffff:203.0.113.5") == "203.0.113.5"
    assert normalize_ip("2001:0db8:0000:0000::1") == "2001:db8::1"
    trusted = parse_trusted_proxy_cidrs("10.0.0.0/8")
    assert resolve_client_ip("::ffff:10.0.0.7", ["::ffff:203.0.113.8"], trusted) == "203.0.113.8"


@pytest.mark.parametrize(
    "bad_cidr",
    [
        "0.0.0.0/0",
        "::/0",
        "::ffff:0.0.0.0/96",
        "10.0.0.0/0",
        "not-a-cidr",
        "999.999.999.999/32",
    ],
)
@pytest.mark.parametrize("env", ["development", "staging", "production", "test"])
def test_wildcard_and_invalid_cidrs_rejected_in_all_environments(
    bad_cidr: str,
    env: str,
) -> None:
    kwargs: dict[str, Any] = {
        "_env_file": None,
        "app_env": env,
        "trusted_proxy_cidrs": bad_cidr,
    }
    if env in {"staging", "production"}:
        kwargs["rate_limit_hmac_secret"] = secrets.token_urlsafe(32)
    with pytest.raises(ValidationError):
        Settings(**kwargs)


def test_deps_direct_client_ip_uses_settings_trusted_proxies() -> None:
    settings = Settings(
        _env_file=None,
        trusted_proxy_cidrs="10.0.0.0/8",
        trusted_proxy_max_xff_hops=8,
        trusted_proxy_max_xff_bytes=512,
    )
    req = _make_request("10.2.3.4", ["198.51.100.1", "203.0.113.77, 10.2.3.9"])
    assert _direct_client_ip(req, settings) == "203.0.113.77"
    assert _direct_client_ip(req, None) == "10.2.3.4"


# --- Phase 17 Settings & HMAC validation ---


def test_hmac_secret_required_for_postgres_and_production() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, rate_limit_backend="postgres")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, app_env="production")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, rate_limit_hmac_secret="too-short")
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            rate_limit_hmac_secret="replace_with_32_byte_random_hmac_secret",
        )
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            rate_limit_hmac_secret_previous=secrets.token_urlsafe(32),
        )


def test_hmac_rotation_and_independent_b1_max_keys_settings() -> None:
    cur = secrets.token_urlsafe(32)
    prev = secrets.token_urlsafe(32)
    cfg = Settings(
        _env_file=None,
        app_env="production",
        rate_limit_backend="postgres",
        rate_limit_hmac_secret=cur,
        rate_limit_hmac_secret_previous=prev,
        rate_limit_hmac_key_version=2,
        rate_limit_invite_max_keys=500,
        rate_limit_invite_user_max_keys=300,
        rate_limit_invite_ip_max_keys=700,
    )
    assert cfg.effective_invite_user_max_keys == 300
    assert cfg.effective_invite_ip_max_keys == 700
    assert cfg.max_rate_limit_window_seconds == 300

    fallback_cfg = Settings(_env_file=None, rate_limit_invite_max_keys=450)
    assert fallback_cfg.effective_invite_user_max_keys == 450
    assert fallback_cfg.effective_invite_ip_max_keys == 450


def test_outbox_backoff_ordering_validated() -> None:
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            r2_outbox_backoff_base_seconds=60,
            r2_outbox_backoff_max_seconds=30,
        )


# --- Migration 0006 downgrade protection ---


def test_outbox_downgrade_guard_blocks_unresolved_rows() -> None:
    mig = _load_migration_0006()
    conn = _StubConn([("failed_terminal", 1), ("pending", 2)])
    with pytest.raises(RuntimeError, match="total=3") as exc:
        mig._check_outbox_downgrade_safe(conn, allow_override=False)
    msg = str(exc.value)
    assert "failed_terminal=1" in msg
    assert "pending=2" in msg
    assert "NEXORA_ALLOW_UNSAFE_OUTBOX_DOWNGRADE=1" in msg


def test_outbox_downgrade_guard_allows_empty_or_explicit_override() -> None:
    mig = _load_migration_0006()
    assert mig._check_outbox_downgrade_safe(_StubConn([]), allow_override=False) == {}
    counts = mig._check_outbox_downgrade_safe(
        _StubConn([("leasing", 1)]),
        allow_override=True,
    )
    assert counts == {"leasing": 1}

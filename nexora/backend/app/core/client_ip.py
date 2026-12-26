"""Deterministic trusted-proxy client-IP resolution (stdlib only).

Enforces a strict right-to-left ``X-Forwarded-For`` walk only when the direct TCP
peer IP belongs to an explicitly configured CIDR allowlist:

- Empty ``trusted_proxy_cidrs`` (default) ignores all ``X-Forwarded-For`` headers.
- Wildcard/catch-all CIDRs (``0.0.0.0/0``, ``::/0``, or any ``prefixlen == 0``) are
  unconditionally rejected in all environments.
- Duplicate and multi-value comma-separated ``X-Forwarded-For`` headers are flattened
  in wire order while preserving empty slots, bounded by byte-length and hop caps.
- Any empty or malformed hop encountered before an untrusted valid IP fails safe to
  the normalized direct peer IP.
- IPv4-mapped IPv6 addresses (``::ffff:a.b.c.d``) normalize to canonical IPv4 form.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Sequence

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

DEFAULT_MAX_XFF_HOPS = 16
DEFAULT_MAX_XFF_BYTES = 2048


def _parse_ip(raw: str | None) -> IPAddress | None:
    """Parse an IPv4/IPv6 string strictly and unwrap IPv4-mapped IPv6 addresses."""
    if not raw:
        return None
    candidate = raw.strip(" \t")
    if not candidate or candidate.startswith("[") or "%" in candidate:
        return None
    try:
        parsed = ipaddress.ip_address(candidate)
    except ValueError:
        return None
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
        return parsed.ipv4_mapped
    return parsed


def normalize_ip(raw: str | None) -> str | None:
    """Return canonical IPv4/IPv6 text, unwrapping IPv4-mapped IPv6, or None if invalid."""
    parsed = _parse_ip(raw)
    return str(parsed) if parsed is not None else None


def _normalize_network(raw: str) -> IPNetwork:
    """Parse and validate a single CIDR entry, rejecting any ``/0`` wildcard network."""
    try:
        net = ipaddress.ip_network(raw, strict=False)
    except ValueError as exc:
        raise ValueError(
            f"Invalid trusted proxy CIDR '{raw}'. Use explicit IPv4 or IPv6 CIDR notation."
        ) from exc
    if net.prefixlen == 0:
        raise ValueError(
            f"Wildcard trusted proxy CIDR '{raw}' (prefixlen 0) is prohibited in all environments."
        )
    if (
        isinstance(net, ipaddress.IPv6Network)
        and net.network_address.ipv4_mapped is not None
        and net.prefixlen >= 96
    ):
        v4_net = ipaddress.IPv4Network(
            f"{net.network_address.ipv4_mapped}/{net.prefixlen - 96}",
            strict=False,
        )
        if v4_net.prefixlen == 0:
            raise ValueError(
                f"Wildcard IPv4-mapped trusted proxy CIDR '{raw}' is prohibited "
                "in all environments."
            )
        return v4_net
    return net


def parse_trusted_proxy_cidrs(raw: str) -> tuple[IPNetwork, ...]:
    """Parse, validate, and deduplicate comma-separated trusted proxy CIDRs."""
    if not raw or not raw.strip():
        return ()
    seen: set[str] = set()
    networks: list[IPNetwork] = []
    for part in raw.split(","):
        entry = part.strip()
        if not entry:
            continue
        net = _normalize_network(entry)
        key = str(net)
        if key not in seen:
            seen.add(key)
            networks.append(net)
    return tuple(networks)


def is_ip_trusted(addr: IPAddress, trusted_networks: Sequence[IPNetwork]) -> bool:
    """Return True when ``addr`` matches any explicitly configured trusted CIDR."""
    return any(addr.version == net.version and addr in net for net in trusted_networks)


def resolve_client_ip(
    peer_host: str | None,
    x_forwarded_for_headers: Sequence[str],
    trusted_networks: Sequence[IPNetwork],
    *,
    max_hops: int = DEFAULT_MAX_XFF_HOPS,
    max_bytes: int = DEFAULT_MAX_XFF_BYTES,
) -> str:
    """Resolve client IP deterministically without trusting spoofed forwarded headers."""
    peer_ip = _parse_ip(peer_host)
    if peer_ip is None:
        return "unknown"
    peer_ip_str = str(peer_ip)

    if not trusted_networks or not is_ip_trusted(peer_ip, trusted_networks):
        return peer_ip_str

    if not x_forwarded_for_headers:
        return peer_ip_str

    total_bytes = sum(len(header.encode("utf-8")) for header in x_forwarded_for_headers)
    if total_bytes > max_bytes:
        return peer_ip_str

    # Preserve wire order and empty slots so malformed segments are detected explicitly.
    tokens: list[str] = []
    for header in x_forwarded_for_headers:
        tokens.extend(header.split(","))

    if not tokens or len(tokens) > max_hops:
        return peer_ip_str

    leftmost_valid: str | None = None
    for token in reversed(tokens):
        hop_ip = _parse_ip(token)
        if hop_ip is None:
            # Fail safe to direct trusted peer IP on empty/malformed hop before untrusted IP.
            return peer_ip_str
        hop_str = str(hop_ip)
        leftmost_valid = hop_str
        if not is_ip_trusted(hop_ip, trusted_networks):
            return hop_str

    return leftmost_valid if leftmost_valid is not None else peer_ip_str

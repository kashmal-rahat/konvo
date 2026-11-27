"""Authentic client IP extraction (CLIENT_IP_MODE) and IPv4 /24 / IPv6 /64 truncation."""

from __future__ import annotations

import ipaddress
from collections.abc import Sequence

from conversation_gateway.config import ClientIpMode


def truncate_ip_prefix(raw_ip: str | None) -> str:
    """Truncate IPv4 addresses to /24 and IPv6 addresses to /64 (handling IPv4-mapped IPv6)."""
    if not raw_ip or not raw_ip.strip():
        return "peer:unknown"
    cleaned = raw_ip.strip()
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return f"peer:{cleaned[:128].lower()}"

    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped

    if isinstance(addr, ipaddress.IPv4Address):
        return str(ipaddress.ip_network(f"{addr}/24", strict=False))
    return str(ipaddress.ip_network(f"{addr}/64", strict=False))


def _parse_xff_entries(xff_headers: Sequence[str]) -> list[str]:
    """Flatten one or more X-Forwarded-For headers in order into stripped entries."""
    entries: list[str] = []
    for header in xff_headers:
        for part in header.split(","):
            cleaned = part.strip()
            if cleaned:
                entries.append(cleaned)
    return entries


def extract_client_ip_prefix(
    *,
    mode: ClientIpMode,
    xff_headers: Sequence[str],
    peer_host: str | None,
) -> str:
    """Extract authentic client IP according to CLIENT_IP_MODE and truncate to /24 or /64.

    Never trusts the spoofable leftmost X-Forwarded-For entry:
    - ``direct_cloud_run``: rightmost/last entry appended by Cloud Run front end.
    - ``external_lb``: second-to-last entry appended by GCP External HTTPS LB.
    - ``local_peer``: socket peer address directly.
    """
    if mode == ClientIpMode.LOCAL_PEER:
        return truncate_ip_prefix(peer_host)

    entries = _parse_xff_entries(xff_headers)
    if mode == ClientIpMode.DIRECT_CLOUD_RUN:
        raw_ip = entries[-1] if entries else peer_host
        return truncate_ip_prefix(raw_ip)

    # EXTERNAL_LB: GCP LB appends "<client_ip>, <lb_ip>", so client is second-to-last.
    if len(entries) >= 2:
        raw_ip = entries[-2]
    elif len(entries) == 1:
        raw_ip = entries[0]
    else:
        raw_ip = peer_host
    return truncate_ip_prefix(raw_ip)

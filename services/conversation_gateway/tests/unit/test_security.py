"""Unit tests for gateway security: XFF extraction, HMAC hashing, cookies, CSRF, masking."""

from __future__ import annotations

import pytest

from conversation_gateway.config import ClientIpMode
from conversation_gateway.security.client_ip import extract_client_ip_prefix
from conversation_gateway.security.cookies import SessionCookieSigner
from conversation_gateway.security.csrf import validate_origin
from conversation_gateway.security.hashing import GatewayHasher, HmacPurpose
from conversation_gateway.security.masking import mask_history_text
from conversation_gateway.security.rate_limit import InMemoryRateLimiter


@pytest.mark.unit
def test_xff_direct_cloud_run_uses_rightmost_and_ignores_spoofed_first() -> None:
    prefix = extract_client_ip_prefix(
        mode=ClientIpMode.DIRECT_CLOUD_RUN,
        xff_headers=["198.51.100.1, 203.0.113.42"],
        peer_host="10.0.0.1",
    )
    assert prefix == "203.0.113.0/24"


@pytest.mark.unit
def test_xff_direct_cloud_run_ipv6_truncates_to_slash_64() -> None:
    prefix = extract_client_ip_prefix(
        mode=ClientIpMode.DIRECT_CLOUD_RUN,
        xff_headers=["203.0.113.1", "2001:db8:abcd:ef01:1234:5678::9"],
        peer_host="10.0.0.1",
    )
    assert prefix == "2001:db8:abcd:ef01::/64"


@pytest.mark.unit
def test_xff_external_lb_uses_second_to_last_and_ignores_spoofed_first() -> None:
    prefix = extract_client_ip_prefix(
        mode=ClientIpMode.EXTERNAL_LB,
        xff_headers=["1.2.3.4, 198.51.100.77, 35.191.0.5"],
        peer_host="10.0.0.1",
    )
    assert prefix == "198.51.100.0/24"

    prefix_v6 = extract_client_ip_prefix(
        mode=ClientIpMode.EXTERNAL_LB,
        xff_headers=["1.2.3.4, 2001:db8:1111:2222:aaaa::1, 35.191.0.5"],
        peer_host="10.0.0.1",
    )
    assert prefix_v6 == "2001:db8:1111:2222::/64"


@pytest.mark.unit
def test_local_peer_ignores_xff() -> None:
    prefix = extract_client_ip_prefix(
        mode=ClientIpMode.LOCAL_PEER,
        xff_headers=["203.0.113.99"],
        peer_host="127.0.0.1",
    )
    assert prefix == "127.0.0.0/24"


@pytest.mark.unit
def test_domain_separated_hmac_subkeys_distinct_and_match_spec() -> None:
    hasher = GatewayHasher(b"shared-hmac-secret")
    ip_hash = hasher.hash_client_ip_prefix("203.0.113.0/24")
    sess_hash = hasher.hash_session_ref("203.0.113.0/24")
    assert len(ip_hash) == 64
    assert len(sess_hash) == 64
    assert ip_hash != sess_hash
    assert hasher.derive_subkey(HmacPurpose.CLIENT_IP) != hasher.derive_subkey(
        HmacPurpose.SESSION_REF
    )


@pytest.mark.unit
def test_session_cookie_signing_and_tamper_rejection() -> None:
    signer = SessionCookieSigner(b"cookie-secret-key")
    signed = signer.sign("sess-abc-123")
    assert signer.verify(signed) == "sess-abc-123"
    assert signer.verify(signed + "x") is None
    assert signer.verify("v1.sess-abc-123.deadbeef") is None
    assert signer.verify("") is None


@pytest.mark.unit
def test_origin_csrf_validation() -> None:
    allowed = frozenset({"https://chat.riverbend.example"})
    assert validate_origin(
        origin="https://chat.riverbend.example",
        request_origin="https://chat.riverbend.example",
        allowed_origins=allowed,
    )
    assert not validate_origin(
        origin="https://evil.example",
        request_origin="https://chat.riverbend.example",
        allowed_origins=allowed,
    )
    assert not validate_origin(
        origin=None,
        request_origin="https://chat.riverbend.example",
        allowed_origins=allowed,
    )


@pytest.mark.unit
def test_in_memory_rate_limiter_enforces_window() -> None:
    now = 1000.0
    limiter = InMemoryRateLimiter(max_requests=2, window_seconds=60.0, monotonic_fn=lambda: now)
    assert limiter.check("ip-hash-1").allowed is True
    assert limiter.check("ip-hash-1").allowed is True
    blocked = limiter.check("ip-hash-1")
    assert blocked.allowed is False
    assert blocked.retry_after_seconds >= 1
    now = 1061.0
    assert limiter.check("ip-hash-1").allowed is True


@pytest.mark.unit
def test_history_masking_hides_dob_and_preserves_last4_of_confirmation_code() -> None:
    masked = mask_history_text(
        "My DOB is 1985-04-12 and 04/12/1985, born April 12, 1985. Code 7KQ4-M2XD and 9B2C3D4E."
    )
    assert "1985-04-12" not in masked
    assert "04/12/1985" not in masked
    assert "April 12, 1985" not in masked
    assert "7KQ4-M2XD" not in masked
    assert "****-M2XD" in masked
    assert "9B2C3D4E" not in masked
    assert "****-3D4E" in masked

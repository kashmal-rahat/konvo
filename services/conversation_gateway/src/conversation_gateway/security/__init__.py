"""Security controls for conversation-gateway."""

from conversation_gateway.security.client_ip import extract_client_ip_prefix, truncate_ip_prefix
from conversation_gateway.security.cookies import SESSION_COOKIE_NAME, SessionCookieSigner
from conversation_gateway.security.credentials import (
    CredentialChecker,
    default_gcp_credential_checker,
    validate_startup_guards,
)
from conversation_gateway.security.csrf import validate_origin
from conversation_gateway.security.hashing import GatewayHasher, HmacPurpose
from conversation_gateway.security.masking import mask_history_text
from conversation_gateway.security.rate_limit import InMemoryRateLimiter, RateLimitDecision
from conversation_gateway.security.recaptcha import (
    GoogleRecaptchaEnterpriseVerifier,
    NoopRecaptchaVerifier,
    RecaptchaResult,
    RecaptchaVerifier,
)

__all__ = [
    "SESSION_COOKIE_NAME",
    "CredentialChecker",
    "GatewayHasher",
    "GoogleRecaptchaEnterpriseVerifier",
    "HmacPurpose",
    "InMemoryRateLimiter",
    "NoopRecaptchaVerifier",
    "RateLimitDecision",
    "RecaptchaResult",
    "RecaptchaVerifier",
    "SessionCookieSigner",
    "default_gcp_credential_checker",
    "extract_client_ip_prefix",
    "mask_history_text",
    "truncate_ip_prefix",
    "validate_origin",
    "validate_startup_guards",
]

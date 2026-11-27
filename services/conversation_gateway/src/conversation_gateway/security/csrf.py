"""Origin header CSRF check for state-changing browser chat endpoints."""

from __future__ import annotations

from collections.abc import Collection


def _normalize_origin(origin: str) -> str:
    return origin.strip().rstrip("/").lower()


def validate_origin(
    *,
    origin: str | None,
    request_origin: str | None,
    allowed_origins: Collection[str],
) -> bool:
    """Verify the browser Origin header matches either the request's own origin or allowlist.

    Rejects missing or foreign Origin headers on state-changing POST endpoints.
    """
    if not origin or not origin.strip():
        return False
    normalized = _normalize_origin(origin)
    if normalized == "null":
        return False

    permitted = {_normalize_origin(item) for item in allowed_origins if item.strip()}
    if request_origin and request_origin.strip():
        permitted.add(_normalize_origin(request_origin))
    return normalized in permitted

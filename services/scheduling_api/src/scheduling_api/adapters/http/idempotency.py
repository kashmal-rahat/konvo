"""HTTP idempotency orchestration, ETag/If-Match parsing, and header validation."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from datetime import UTC
from uuid import UUID

from fastapi import Request, Response

from riverbend_contracts import ErrorCode
from scheduling_api.adapters.http.auth import CallerContext
from scheduling_api.adapters.http.errors import (
    BadRequestHttpError,
    IdempotencyKeyRequiredError,
    http_status_and_title,
    problem_response,
)
from scheduling_api.domain.errors import (
    IdempotencyInProgressError,
    IdempotencyLeaseLostError,
    PreconditionFailedError,
    SchedulingDomainError,
    ValidationDomainError,
    VerificationExpiredError,
    VerificationFailedError,
    VerificationLockedError,
)
from scheduling_api.domain.hashing import DomainSeparatedHasher
from scheduling_api.domain.models import (
    IdempotencyCompletion,
    IdempotencyRecord,
    IdempotencyScope,
    IdempotencyStatus,
)
from scheduling_api.ports.clock import Clock
from scheduling_api.ports.idempotency import IdempotencyStore

_IF_MATCH_STRONG_ETAG_RE = re.compile(r'^"([1-9][0-9]*)"$')
_PRINTABLE_ASCII_RE = re.compile(r"^[\x21-\x7e]+$")
_MAX_IDEMPOTENCY_KEY_LEN = 128

_LEASE_CONFLICT_ERRORS = (
    IdempotencyLeaseLostError,
    IdempotencyInProgressError,
)
_TRANSIENT_AUTH_ERRORS = (
    VerificationFailedError,
    VerificationExpiredError,
    VerificationLockedError,
)


def format_etag(version: int) -> str:
    """Format a positive integer appointment version as a strong RFC 9110 ETag."""
    return f'"{version}"'


def parse_if_match(raw_header: str) -> int:
    """Parse a strong integer ETag from If-Match; reject missing, weak, or wildcard values."""
    cleaned = raw_header.strip()
    match = _IF_MATCH_STRONG_ETAG_RE.fullmatch(cleaned)
    if match is None:
        raise PreconditionFailedError(
            'If-Match must be a quoted strong appointment ETag (for example, "1").'
        )
    return int(match.group(1))


def validate_idempotency_key(raw_key: str) -> str:
    """Validate an Idempotency-Key header value (non-empty printable ASCII, <= 128 chars)."""
    cleaned = raw_key.strip()
    if not cleaned:
        raise IdempotencyKeyRequiredError("Idempotency-Key header must not be empty.")
    if len(cleaned) > _MAX_IDEMPOTENCY_KEY_LEN or not _PRINTABLE_ASCII_RE.fullmatch(cleaned):
        raise ValidationDomainError(
            f"Idempotency-Key must be 1..{_MAX_IDEMPOTENCY_KEY_LEN} printable ASCII characters."
        )
    return cleaned


async def execute_idempotent(
    *,
    request: Request,
    caller: CallerContext,
    route: str,
    raw_idempotency_key: str,
    request_payload: object,
    success_status: int,
    event_type: str,
    store: IdempotencyStore,
    hasher: DomainSeparatedHasher,
    clock: Clock,
    execute_action: Callable[[IdempotencyCompletion], Awaitable[Response]],
    replay_completed: Callable[[IdempotencyRecord], Awaitable[Response]],
) -> Response:
    """Run an idempotent mutation with lease-token safety, 4xx storage, and 5xx lease release."""
    if caller.is_trusted_gateway and not caller.has_session_ref_hash:
        raise BadRequestHttpError(
            "X-Session-Ref-Hash header is required for mutating requests from the gateway."
        )

    key = validate_idempotency_key(raw_idempotency_key)
    scope = IdempotencyScope(
        caller=caller.caller,
        session_ref_hash=caller.session_ref_hash,
        route=route,
        key=key,
    )
    request_hash = hasher.hash_request_payload(request_payload)
    now_utc = clock.now().astimezone(UTC)

    acquired = await store.acquire(scope=scope, request_hash=request_hash, now=now_utc)
    if not acquired.acquired:
        record = acquired.record
        if record.status is IdempotencyStatus.FAILED:
            stored_code = record.problem_code or ErrorCode.VALIDATION_ERROR
            stored_detail = record.problem_detail or "Request failed."
            return problem_response(
                code=stored_code,
                detail=stored_detail,
                request=request,
                status_override=record.http_status,
            )
        return await replay_completed(record)

    if acquired.lease_token is None:
        raise RuntimeError("Idempotency store returned acquired=True without a lease_token.")
    lease_token = acquired.lease_token
    completion = IdempotencyCompletion(
        scope=scope,
        lease_token=lease_token,
        http_status=success_status,
        event_type=event_type,
        now=now_utc,
    )

    try:
        return await execute_action(completion)
    except _LEASE_CONFLICT_ERRORS:
        # Never delete an in_progress row on lease conflict or lease loss
        raise
    except _TRANSIENT_AUTH_ERRORS:
        # Release our lease so immediate retry after re-verification/unlock never hits 409
        await _safe_release(store=store, scope=scope, lease_token=lease_token)
        raise
    except SchedulingDomainError as exc:
        http_status, _ = http_status_and_title(exc.code)
        if 400 <= http_status < 500:
            await store.fail(
                scope=scope,
                lease_token=lease_token,
                http_status=http_status,
                problem_code=exc.code,
                problem_detail=exc.detail,
                now=clock.now().astimezone(UTC),
            )
            raise
        await _safe_release(store=store, scope=scope, lease_token=lease_token)
        raise
    except BaseException:
        await _safe_release(store=store, scope=scope, lease_token=lease_token)
        raise


async def _safe_release(
    *,
    store: IdempotencyStore,
    scope: IdempotencyScope,
    lease_token: UUID,
) -> None:
    """Best-effort delete of an in_progress row after transient fault without masking error."""
    try:
        await store.release_on_error(scope=scope, lease_token=lease_token)
    except IdempotencyLeaseLostError:
        return

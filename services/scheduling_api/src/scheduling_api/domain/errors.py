"""Pure domain exceptions mapped to stable machine-readable ErrorCodes.

HTTP status codes and RFC 9457 titles live exclusively in ``adapters/http/errors.py``
so ``domain/`` carries zero HTTP transport metadata.
"""

from __future__ import annotations

from riverbend_contracts import ErrorCode


class SchedulingDomainError(Exception):
    """Base exception for all scheduling domain invariant violations."""

    code: ErrorCode

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class SlotInPastError(SchedulingDomainError):
    """Requested slot start time is in the past (or at the current instant)."""

    code = ErrorCode.SLOT_IN_PAST


class InsufficientLeadTimeError(SchedulingDomainError):
    """Requested slot is in the future but inside the minimum booking lead time."""

    code = ErrorCode.INSUFFICIENT_LEAD_TIME


class OutsideOfficeHoursError(SchedulingDomainError):
    """Requested slot falls outside office hours or off the 15-minute slot grid."""

    code = ErrorCode.OUTSIDE_OFFICE_HOURS


class ClinicClosedError(SchedulingDomainError):
    """Clinic is closed on the requested date (Sunday or holiday)."""

    code = ErrorCode.CLINIC_CLOSED


class TypeChangeNotAllowedError(SchedulingDomainError):
    """Rescheduling cannot change the appointment type; cancel and book a new appointment."""

    code = ErrorCode.TYPE_CHANGE_NOT_ALLOWED


class SlotScopeMismatchError(SchedulingDomainError):
    """Scoped slot_id cannot be used for plain booking or a different appointment."""

    code = ErrorCode.SLOT_SCOPE_MISMATCH


class InvalidSlotIdError(SchedulingDomainError):
    """Opaque slot_id is malformed or failed HMAC signature verification."""

    code = ErrorCode.INVALID_SLOT_ID


class SlotExpiredError(SchedulingDomainError):
    """Signed slot_id has passed its validity window."""

    code = ErrorCode.SLOT_EXPIRED


class SlotUnavailableError(SchedulingDomainError):
    """Requested time slot overlaps an existing booking on the clinic resource."""

    code = ErrorCode.SLOT_UNAVAILABLE


class PatientConflictError(SchedulingDomainError):
    """Patient already has an overlapping non-cancelled appointment."""

    code = ErrorCode.PATIENT_CONFLICT


class InvalidStateError(SchedulingDomainError):
    """Requested state transition is invalid for the appointment's current status or time."""

    code = ErrorCode.INVALID_STATE


class VerificationFailedError(SchedulingDomainError):
    """Appointment verification token is missing, invalid, or scoped to another appointment."""

    code = ErrorCode.VERIFICATION_FAILED


class VerificationExpiredError(SchedulingDomainError):
    """Valid appointment verification token has expired; patient must re-verify."""

    code = ErrorCode.VERIFICATION_EXPIRED


class VerificationLockedError(SchedulingDomainError):
    """Target or client exceeded verification failure rate and is temporarily locked out."""

    code = ErrorCode.VERIFICATION_LOCKED

    def __init__(self, detail: str, *, retry_after_seconds: int = 0) -> None:
        super().__init__(detail)
        self.retry_after_seconds = retry_after_seconds


class VerificationBusyError(SchedulingDomainError):
    """Verification lock wait timed out briefly; caller should retry shortly (not a lockout)."""

    code = ErrorCode.SERVICE_UNAVAILABLE

    def __init__(self, detail: str, *, retry_after_seconds: int = 1) -> None:
        super().__init__(detail)
        self.retry_after_seconds = retry_after_seconds


class IdempotencyInProgressError(SchedulingDomainError):
    """Another request with the same Idempotency-Key is currently executing."""

    code = ErrorCode.IDEMPOTENCY_IN_PROGRESS


class IdempotencyLeaseLostError(IdempotencyInProgressError):
    """Caller no longer owns the active idempotency lease token (taken over or finalized)."""


class IdempotencyKeyReusedError(SchedulingDomainError):
    """Idempotency-Key was reused with a different request payload."""

    code = ErrorCode.IDEMPOTENCY_KEY_REUSED


class PreconditionFailedError(SchedulingDomainError):
    """Optimistic concurrency check (ETag / If-Match version) failed."""

    code = ErrorCode.PRECONDITION_FAILED


class AppointmentNotFoundError(SchedulingDomainError):
    """Requested appointment does not exist."""

    code = ErrorCode.APPOINTMENT_NOT_FOUND


class InvalidDateRangeError(SchedulingDomainError):
    """Queried date range is inverted, too wide, or beyond the booking horizon."""

    code = ErrorCode.INVALID_DATE_RANGE


class ValidationDomainError(SchedulingDomainError):
    """Generic domain input validation failure."""

    code = ErrorCode.VALIDATION_ERROR


class CodeCollisionExhaustedError(SchedulingDomainError):
    """Confirmation-code generation exhausted retry attempts on unique collisions."""

    code = ErrorCode.INTERNAL_ERROR

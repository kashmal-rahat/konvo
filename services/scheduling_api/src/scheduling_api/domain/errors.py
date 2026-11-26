"""Pure domain exceptions mapped to stable RFC 9457 ErrorCodes."""

from __future__ import annotations

from riverbend_contracts import ErrorCode


class SchedulingDomainError(Exception):
    """Base exception for all scheduling domain invariant violations."""

    code: ErrorCode
    status_code: int
    title: str

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class SlotInPastError(SchedulingDomainError):
    """Requested slot start time is in the past (or at the current instant)."""

    code = ErrorCode.SLOT_IN_PAST
    status_code = 422
    title = "Slot in the past"


class InsufficientLeadTimeError(SchedulingDomainError):
    """Requested slot is in the future but inside the minimum booking lead time."""

    code = ErrorCode.INSUFFICIENT_LEAD_TIME
    status_code = 422
    title = "Insufficient lead time"


class OutsideOfficeHoursError(SchedulingDomainError):
    """Requested slot falls outside office hours or off the 15-minute slot grid."""

    code = ErrorCode.OUTSIDE_OFFICE_HOURS
    status_code = 422
    title = "Outside office hours"


class ClinicClosedError(SchedulingDomainError):
    """Clinic is closed on the requested date (Sunday or holiday)."""

    code = ErrorCode.CLINIC_CLOSED
    status_code = 422
    title = "Clinic closed"


class TypeChangeNotAllowedError(SchedulingDomainError):
    """Rescheduling cannot change the appointment type; cancel and book a new appointment."""

    code = ErrorCode.TYPE_CHANGE_NOT_ALLOWED
    status_code = 422
    title = "Appointment type change not allowed"


class SlotScopeMismatchError(SchedulingDomainError):
    """Scoped slot_id cannot be used for plain booking or a different appointment."""

    code = ErrorCode.SLOT_SCOPE_MISMATCH
    status_code = 422
    title = "Slot scope mismatch"


class InvalidSlotIdError(SchedulingDomainError):
    """Opaque slot_id is malformed or failed HMAC signature verification."""

    code = ErrorCode.INVALID_SLOT_ID
    status_code = 422
    title = "Invalid slot identifier"


class SlotExpiredError(SchedulingDomainError):
    """Signed slot_id has passed its validity window."""

    code = ErrorCode.SLOT_EXPIRED
    status_code = 422
    title = "Slot identifier expired"


class SlotUnavailableError(SchedulingDomainError):
    """Requested time slot overlaps an existing booking on the clinic resource."""

    code = ErrorCode.SLOT_UNAVAILABLE
    status_code = 409
    title = "Slot unavailable"


class PatientConflictError(SchedulingDomainError):
    """Patient already has an overlapping non-cancelled appointment."""

    code = ErrorCode.PATIENT_CONFLICT
    status_code = 409
    title = "Patient scheduling conflict"


class InvalidStateError(SchedulingDomainError):
    """Requested state transition is invalid for the appointment's current status or time."""

    code = ErrorCode.INVALID_STATE
    status_code = 409
    title = "Invalid appointment state"


class VerificationFailedError(SchedulingDomainError):
    """Appointment verification token is missing, invalid, or scoped to another appointment."""

    code = ErrorCode.VERIFICATION_FAILED
    status_code = 403
    title = "Verification failed"


class VerificationExpiredError(SchedulingDomainError):
    """Valid appointment verification token has expired; patient must re-verify."""

    code = ErrorCode.VERIFICATION_EXPIRED
    status_code = 403
    title = "Verification expired"


class VerificationLockedError(SchedulingDomainError):
    """Target or client exceeded verification failure rate and is temporarily locked out."""

    code = ErrorCode.VERIFICATION_LOCKED
    status_code = 429
    title = "Verification temporarily locked"

    def __init__(self, detail: str, *, retry_after_seconds: int = 0) -> None:
        super().__init__(detail)
        self.retry_after_seconds = retry_after_seconds


class VerificationBusyError(SchedulingDomainError):
    """Verification lock wait timed out briefly; caller should retry shortly (not a lockout)."""

    code = ErrorCode.SERVICE_UNAVAILABLE
    status_code = 503
    title = "Verification temporarily busy"

    def __init__(self, detail: str, *, retry_after_seconds: int = 1) -> None:
        super().__init__(detail)
        self.retry_after_seconds = retry_after_seconds


class IdempotencyInProgressError(SchedulingDomainError):
    """Another request with the same Idempotency-Key is currently executing."""

    code = ErrorCode.IDEMPOTENCY_IN_PROGRESS
    status_code = 409
    title = "Request already in progress"


class IdempotencyLeaseLostError(IdempotencyInProgressError):
    """Caller no longer owns the active idempotency lease token (taken over or finalized)."""

    title = "Idempotency lease lost"


class IdempotencyKeyReusedError(SchedulingDomainError):
    """Idempotency-Key was reused with a different request payload."""

    code = ErrorCode.IDEMPOTENCY_KEY_REUSED
    status_code = 422
    title = "Idempotency key reused with different payload"


class PreconditionFailedError(SchedulingDomainError):
    """Optimistic concurrency check (ETag / If-Match version) failed."""

    code = ErrorCode.PRECONDITION_FAILED
    status_code = 412
    title = "Precondition failed"


class AppointmentNotFoundError(SchedulingDomainError):
    """Requested appointment does not exist."""

    code = ErrorCode.APPOINTMENT_NOT_FOUND
    status_code = 404
    title = "Appointment not found"


class InvalidDateRangeError(SchedulingDomainError):
    """Queried date range is inverted, too wide, or beyond the booking horizon."""

    code = ErrorCode.INVALID_DATE_RANGE
    status_code = 422
    title = "Invalid date range"


class ValidationDomainError(SchedulingDomainError):
    """Generic domain input validation failure."""

    code = ErrorCode.VALIDATION_ERROR
    status_code = 422
    title = "Validation error"


class CodeCollisionExhaustedError(SchedulingDomainError):
    """Confirmation-code generation exhausted retry attempts on unique collisions."""

    code = ErrorCode.INTERNAL_ERROR
    status_code = 500
    title = "Unable to allocate confirmation code"

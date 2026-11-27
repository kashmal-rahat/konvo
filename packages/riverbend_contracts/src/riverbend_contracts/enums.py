"""Shared enumerations across scheduling-api, riverbend_agent, and conversation-gateway."""

from __future__ import annotations

from enum import StrEnum


class AppointmentTypeId(StrEnum):
    """Canonical appointment type identifiers from the hospital seed catalog."""

    NEW_PATIENT = "new-patient"
    FOLLOW_UP = "follow-up"
    ANNUAL_PHYSICAL = "annual-physical"
    LAB_WORK = "lab-work"


class AppointmentStatus(StrEnum):
    """Lifecycle states for an outpatient appointment."""

    BOOKED = "booked"
    CONFIRMED = "confirmed"
    CANCELLED = "cancelled"


class InsuranceStatus(StrEnum):
    """Deterministic insurance-plan matching outcomes."""

    ACCEPTED = "accepted"
    NOT_ACCEPTED = "not_accepted"
    AMBIGUOUS = "ambiguous"


class HandoffStatus(StrEnum):
    """Lifecycle status of a recorded staff handoff request."""

    RECORDED = "recorded"
    RESOLVED = "resolved"


class Channel(StrEnum):
    """Patient interaction channel."""

    WEB = "web"
    VOICE = "voice"


class ClinicInfoTopic(StrEnum):
    """Supported clinic information lookup topics."""

    HOURS = "hours"
    ADDRESS = "address"
    DIRECTIONS = "directions"
    PARKING = "parking"
    TRANSIT = "transit"
    PHONE = "phone"
    FAQ = "faq"
    ALL = "all"


class ChatActionEventType(StrEnum):
    """Structured web-button actions for two-phase commit."""

    CONFIRM = "confirm"
    DECLINE = "decline"


class PendingActionType(StrEnum):
    """Mutating scheduling actions supported by two-phase commit."""

    BOOK = "book"
    RESCHEDULE = "reschedule"
    CANCEL = "cancel"
    CONFIRM = "confirm"
    REPLACE = "replace"


class ChatSseEventType(StrEnum):
    """Server-Sent Event names streamed by conversation-gateway."""

    TOKEN = "token"  # noqa: S105
    SLOTS = "slots"
    PENDING_ACTION = "pending_action"
    HANDOFF = "handoff"
    DONE = "done"
    ERROR = "error"


class ErrorCode(StrEnum):
    """Stable machine-readable error codes used in RFC 9457 problem responses."""

    SLOT_UNAVAILABLE = "slot_unavailable"
    SLOT_IN_PAST = "slot_in_past"
    INSUFFICIENT_LEAD_TIME = "insufficient_lead_time"
    OUTSIDE_OFFICE_HOURS = "outside_office_hours"
    CLINIC_CLOSED = "clinic_closed"
    TYPE_CHANGE_NOT_ALLOWED = "type_change_not_allowed"
    SLOT_SCOPE_MISMATCH = "slot_scope_mismatch"
    INVALID_SLOT_ID = "invalid_slot_id"
    SLOT_EXPIRED = "slot_expired"
    PATIENT_CONFLICT = "patient_conflict"
    VERIFICATION_FAILED = "verification_failed"
    VERIFICATION_EXPIRED = "verification_expired"
    VERIFICATION_LOCKED = "verification_locked"
    INVALID_STATE = "invalid_state"
    PRECONDITION_FAILED = "precondition_failed"
    IDEMPOTENCY_KEY_REQUIRED = "idempotency_key_required"
    IDEMPOTENCY_IN_PROGRESS = "idempotency_in_progress"
    IDEMPOTENCY_KEY_REUSED = "idempotency_key_reused"
    APPOINTMENT_NOT_FOUND = "appointment_not_found"
    NOT_FOUND = "not_found"
    METHOD_NOT_ALLOWED = "method_not_allowed"
    UNAUTHENTICATED = "unauthenticated"
    INVALID_DATE_RANGE = "invalid_date_range"
    VALIDATION_ERROR = "validation_error"
    TURN_IN_PROGRESS = "turn_in_progress"
    SESSION_EXPIRED = "session_expired"
    ACCESS_CODE_REQUIRED = "access_code_required"
    ACCESS_CODE_INVALID = "access_code_invalid"
    RATE_LIMITED = "rate_limited"
    SERVICE_UNAVAILABLE = "service_unavailable"
    INTERNAL_ERROR = "internal_error"

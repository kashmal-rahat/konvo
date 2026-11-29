"""Shared scheduling API request and response DTOs."""

from __future__ import annotations

import re
from datetime import date
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from riverbend_contracts.enums import AppointmentStatus, AppointmentTypeId, HandoffStatus

CONFIRMATION_CODE_PATTERN = r"^[0-9A-HJKMNP-TV-Z]{8}$"
_CODE_SEPARATOR_RE = re.compile(r"[\s-]+")
_CONFIRMATION_CODE_RE = re.compile(CONFIRMATION_CODE_PATTERN)
# Crockford Base32 decoding of characters patients commonly type instead of 0 and 1.
_CROCKFORD_LOOK_ALIKES = str.maketrans({"O": "0", "I": "1", "L": "1"})


def normalize_confirmation_code(value: str) -> str:
    """Normalize a patient-typed confirmation code: drop spaces/hyphens, uppercase, decode O/I/L.

    Issued codes never contain I, L, O or U, so decoding the look-alikes cannot turn one
    real code into another.
    """
    return _CODE_SEPARATOR_RE.sub("", value).upper().translate(_CROCKFORD_LOOK_ALIKES)


def is_valid_confirmation_code(value: str) -> bool:
    """Return True if an already-normalized value is a well-formed confirmation code."""
    return _CONFIRMATION_CODE_RE.fullmatch(value) is not None


class PatientInput(BaseModel):
    """Patient identity details captured during booking (never placed in URLs)."""

    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        hide_input_in_errors=True,
    )

    name: str = Field(min_length=1, max_length=200, repr=False)
    dob: date = Field(repr=False)


class AppointmentSlot(BaseModel):
    """Open appointment slot with HMAC-signed slot_id."""

    model_config = ConfigDict(extra="forbid")

    slot_id: str = Field(min_length=1)
    type_id: AppointmentTypeId
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    duration_minutes: int = Field(gt=0)
    display_label: str = Field(min_length=1)


class DayAvailabilitySummary(BaseModel):
    """Per-day summary of open slots within a queried date range."""

    model_config = ConfigDict(extra="forbid")

    date: date
    open_slots: int = Field(ge=0)
    first_start: AwareDatetime | None = None
    last_start: AwareDatetime | None = None


class AvailabilityResponse(BaseModel):
    """Response payload for GET /v1/availability."""

    model_config = ConfigDict(extra="forbid")

    type_id: AppointmentTypeId
    time_zone: str = Field(min_length=1)
    days: list[DayAvailabilitySummary]
    slots: list[AppointmentSlot]
    next_cursor: str | None = None


class BookAppointmentRequest(BaseModel):
    """Request payload for POST /v1/appointments."""

    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        hide_input_in_errors=True,
    )

    slot_id: str = Field(min_length=1)
    patient: PatientInput


class RescheduleAppointmentRequest(BaseModel):
    """Request payload for PATCH /v1/appointments/{id}.

    Intentionally omits type_id and forbids extra fields to enforce
    immutable appointment types on reschedule.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    slot_id: str = Field(min_length=1)


class ReplaceAppointmentRequest(BaseModel):
    """Request payload for POST /v1/appointments/{id}:replace."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    slot_id: str = Field(min_length=1)


class SearchAppointmentsRequest(BaseModel):
    """Request payload for POST /v1/appointments:search."""

    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        hide_input_in_errors=True,
    )

    code: str | None = Field(default=None, pattern=CONFIRMATION_CODE_PATTERN, repr=False)
    name: str | None = Field(default=None, min_length=1, max_length=200, repr=False)
    dob: date | None = Field(default=None, repr=False)
    include_recent: bool = False

    @field_validator("code", mode="before")
    @classmethod
    def normalize_confirmation_code(cls, value: object) -> object:
        """Normalize user-entered confirmation codes (spaces/hyphens, case, O/I/L look-alikes)."""
        if isinstance(value, str):
            return normalize_confirmation_code(value)
        return value

    @model_validator(mode="after")
    def validate_lookup_mode(self) -> SearchAppointmentsRequest:
        """Require either confirmation code or (name and dob), never both."""
        has_code = self.code is not None
        has_name = self.name is not None
        has_dob = self.dob is not None
        if has_code and (has_name or has_dob):
            msg = "Provide either 'code' or both 'name' and 'dob', not both."
            raise ValueError(msg)
        if not has_code and not (has_name and has_dob):
            msg = "Provide either 'code' or both 'name' and 'dob'."
            raise ValueError(msg)
        return self


class AppointmentSummary(BaseModel):
    """Canonical representation of an outpatient appointment."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    id: UUID
    confirmation_code: str = Field(pattern=CONFIRMATION_CODE_PATTERN, repr=False)
    type_id: AppointmentTypeId
    type_name: str = Field(min_length=1)
    duration_minutes: int = Field(gt=0)
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    status: AppointmentStatus
    is_past: bool
    version: int = Field(ge=1)


class AppointmentWithToken(BaseModel):
    """Appointment paired with its short-lived, appointment-scoped verification token."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    appointment: AppointmentSummary
    verification_token: str = Field(min_length=1, repr=False)
    verification_token_expires_at: AwareDatetime


class AppointmentResponse(BaseModel):
    """Single-appointment response payload."""

    model_config = ConfigDict(extra="forbid")

    appointment: AppointmentSummary


class SearchAppointmentsResponse(BaseModel):
    """Response payload for POST /v1/appointments:search."""

    model_config = ConfigDict(extra="forbid")

    results: list[AppointmentWithToken]


class ReplaceAppointmentResponse(BaseModel):
    """Response payload for POST /v1/appointments/{id}:replace."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    cancelled_appointment: AppointmentSummary
    new_appointment: AppointmentSummary
    verification_token: str = Field(min_length=1, repr=False)
    verification_token_expires_at: AwareDatetime


class CreateHandoffRequest(BaseModel):
    """Request payload for POST /v1/handoffs."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    reason: str = Field(min_length=1, max_length=500)
    conversation_ref: str | None = Field(default=None, min_length=1, max_length=128)


class HandoffResponse(BaseModel):
    """Response payload for POST /v1/handoffs."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    reason: str = Field(min_length=1)
    status: HandoffStatus
    created_at: AwareDatetime
    clinic_phone: str = Field(min_length=1)
    office_hours_summary: str = Field(min_length=1)


class HealthResponse(BaseModel):
    """Health/readiness probe response payload."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ok", "degraded"]
    service: str = Field(min_length=1)

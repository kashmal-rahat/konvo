"""Clinic catalog, insurance, FAQ, and immutable seed-data contract models."""

from __future__ import annotations

from datetime import date, time
from typing import Annotated, Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    WithJsonSchema,
    field_validator,
    model_validator,
)

from riverbend_contracts.enums import AppointmentTypeId, InsuranceStatus

DEFAULT_BOOKING_HORIZON_DAYS: Final = 60
"""How many days ahead a patient can book (clinic policy; the requirements and seed set no limit).

Shared default for scheduling-api, which enforces it, and riverbend_agent, which shows the
patient the bookable dates. Both read the same ``MAX_BOOKING_HORIZON_DAYS`` setting, so set it
on both services or neither (owner decision, 2026-11-29).
"""

LocalWallClockTime = Annotated[
    time,
    WithJsonSchema(
        {
            "type": "string",
            "pattern": r"^([01]\d|2[0-3]):[0-5]\d(:[0-5]\d)?$",
            "description": "Local wall-clock time in hospital timezone (HH:MM or HH:MM:SS).",
        }
    ),
]


class Address(BaseModel):
    """Hospital street address."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    street: str = Field(min_length=1)
    suite: str = Field(min_length=1)
    city: str = Field(min_length=1)
    state: str = Field(min_length=2, max_length=2)
    postal_code: str = Field(validation_alias="postalCode", min_length=5, max_length=10)


class HospitalInfo(BaseModel):
    """Static hospital contact, location, directions, parking, and transit facts."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    name: str = Field(min_length=1)
    department: str = Field(min_length=1)
    time_zone: str = Field(validation_alias="timeZone", min_length=1)
    phone: str = Field(min_length=1)
    address: Address
    directions: str = Field(min_length=1)
    parking: str = Field(min_length=1)
    public_transit: str = Field(validation_alias="publicTransit", min_length=1)

    @field_validator("time_zone")
    @classmethod
    def validate_iana_time_zone(cls, value: str) -> str:
        """Require a valid IANA time zone identifier."""
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            msg = f"Unknown IANA time zone: {value!r}"
            raise ValueError(msg) from exc
        return value


class DayHours(BaseModel):
    """Opening and closing wall-clock times in hospital local time."""

    model_config = ConfigDict(extra="forbid")

    open: LocalWallClockTime
    close: LocalWallClockTime

    @model_validator(mode="after")
    def validate_open_before_close(self) -> DayHours:
        """Ensure opening time is strictly earlier than closing time."""
        if self.open >= self.close:
            msg = "Opening time must be strictly earlier than closing time."
            raise ValueError(msg)
        return self


class OfficeHours(BaseModel):
    """Weekly outpatient clinic office hours and holiday closure dates."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    monday: DayHours | None = None
    tuesday: DayHours | None = None
    wednesday: DayHours | None = None
    thursday: DayHours | None = None
    friday: DayHours | None = None
    saturday: DayHours | None = None
    sunday: DayHours | None = None
    closed_dates: list[date] = Field(validation_alias="closedDates")
    notes: str = Field(min_length=1)


class AppointmentType(BaseModel):
    """Outpatient appointment type definition."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    id: AppointmentTypeId
    name: str = Field(min_length=1)
    duration_minutes: int = Field(validation_alias="durationMinutes", gt=0)


class InsuranceConfig(BaseModel):
    """Accepted insurance plans and coverage guidance from seed data."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    accepted_plans: list[str] = Field(validation_alias="acceptedPlans", min_length=1)
    notes: str = Field(min_length=1)


class FaqItem(BaseModel):
    """Single clinic FAQ entry."""

    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1)
    answer: str = Field(min_length=1)


class SeedData(BaseModel):
    """Strict schema matching config/seed/riverbend-seed-data.json."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    hospital: HospitalInfo
    office_hours: OfficeHours = Field(validation_alias="officeHours")
    appointment_types: list[AppointmentType] = Field(
        validation_alias="appointmentTypes", min_length=1
    )
    insurance: InsuranceConfig
    faq: list[FaqItem] = Field(min_length=1)


class ClinicInfoResponse(BaseModel):
    """HTTP response model for GET /v1/clinic-info (serializes pure snake_case)."""

    model_config = ConfigDict(extra="forbid")

    hospital: HospitalInfo
    office_hours: OfficeHours
    faq: list[FaqItem]


class InsuranceCheckResponse(BaseModel):
    """HTTP response model for GET /v1/insurance?plan=..."""

    model_config = ConfigDict(extra="forbid")

    status: InsuranceStatus
    query: str = Field(min_length=1)
    matched_plan: str | None = None
    candidates: list[str] = Field(default_factory=list)
    notes: str = Field(min_length=1)

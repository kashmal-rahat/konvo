"""Seed-file backed ClinicCatalog adapter reading config/seed/riverbend-seed-data.json."""

from __future__ import annotations

from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo

from riverbend_contracts import (
    AppointmentTypeId,
    ClinicInfoResponse,
    DayHours,
    InsuranceConfig,
    SeedData,
)
from scheduling_api.domain.errors import ValidationDomainError
from scheduling_api.domain.models import (
    DEFAULT_MIN_LEAD_MINUTES,
    MAX_BOOKING_HORIZON_DAYS,
    AppointmentTypeSpec,
    ClinicSchedule,
    DayHoursSpec,
    OfficeHoursSpec,
)


def _to_day_spec(hours: DayHours | None) -> DayHoursSpec | None:
    if hours is None:
        return None
    return DayHoursSpec(open=hours.open, close=hours.close)


def _format_clock(t: time) -> str:
    return t.strftime("%H:%M")


class SeedFileClinicCatalog:
    """Loads and validates the immutable hospital seed data into domain & contract models."""

    def __init__(
        self,
        seed_data: SeedData,
        *,
        min_lead_minutes: int = DEFAULT_MIN_LEAD_MINUTES,
        max_horizon_days: int = MAX_BOOKING_HORIZON_DAYS,
    ) -> None:
        self._seed = seed_data
        office_hours = OfficeHoursSpec(
            by_weekday=(
                _to_day_spec(seed_data.office_hours.monday),
                _to_day_spec(seed_data.office_hours.tuesday),
                _to_day_spec(seed_data.office_hours.wednesday),
                _to_day_spec(seed_data.office_hours.thursday),
                _to_day_spec(seed_data.office_hours.friday),
                _to_day_spec(seed_data.office_hours.saturday),
                _to_day_spec(seed_data.office_hours.sunday),
            ),
            closed_dates=frozenset(seed_data.office_hours.closed_dates),
            notes=seed_data.office_hours.notes,
        )
        types_tuple = tuple(
            AppointmentTypeSpec(
                id=item.id,
                name=item.name,
                duration_minutes=item.duration_minutes,
            )
            for item in seed_data.appointment_types
        )
        self._types = types_tuple
        self._types_by_id = {item.id: item for item in types_tuple}
        self._schedule = ClinicSchedule(
            time_zone=ZoneInfo(seed_data.hospital.time_zone),
            office_hours=office_hours,
            appointment_types=dict(self._types_by_id),
            min_lead_minutes=min_lead_minutes,
            max_horizon_days=max_horizon_days,
        )
        self._clinic_info = ClinicInfoResponse(
            hospital=seed_data.hospital,
            office_hours=seed_data.office_hours,
            faq=seed_data.faq,
        )
        self._hours_summary = self._build_hours_summary()

    @classmethod
    def from_file(
        cls,
        path: Path,
        *,
        min_lead_minutes: int = DEFAULT_MIN_LEAD_MINUTES,
        max_horizon_days: int = MAX_BOOKING_HORIZON_DAYS,
    ) -> SeedFileClinicCatalog:
        """Load and strictly validate a hospital seed JSON file."""
        seed = SeedData.model_validate_json(path.read_bytes())
        return cls(
            seed,
            min_lead_minutes=min_lead_minutes,
            max_horizon_days=max_horizon_days,
        )

    def _build_hours_summary(self) -> str:
        day_names = (
            "Monday",
            "Tuesday",
            "Wednesday",
            "Thursday",
            "Friday",
            "Saturday",
            "Sunday",
        )
        parts: list[str] = []
        for name, spec in zip(day_names, self._schedule.office_hours.by_weekday, strict=True):
            if spec is None:
                parts.append(f"{name}: Closed")
            else:
                parts.append(f"{name}: {_format_clock(spec.open)}-{_format_clock(spec.close)}")
        return f"{'; '.join(parts)} ({self._seed.hospital.time_zone})"

    def get_schedule(self) -> ClinicSchedule:
        """Return the pure ClinicSchedule domain configuration."""
        return self._schedule

    def get_seed_data(self) -> SeedData:
        """Return the validated SeedData model."""
        return self._seed

    def get_appointment_types(self) -> tuple[AppointmentTypeSpec, ...]:
        """Return all configured appointment types."""
        return self._types

    def get_appointment_type(self, type_id: AppointmentTypeId) -> AppointmentTypeSpec:
        """Return a single appointment type specification."""
        spec = self._types_by_id.get(type_id)
        if spec is None:
            raise ValidationDomainError(f"Unknown appointment type: {type_id.value}")
        return spec

    def get_insurance_config(self) -> InsuranceConfig:
        """Return accepted insurance plans and notes."""
        return self._seed.insurance

    def get_clinic_info(self) -> ClinicInfoResponse:
        """Return hospital info, office hours, and FAQs."""
        return self._clinic_info

    def get_office_hours_summary(self) -> str:
        """Return a concise human-readable summary of office hours."""
        return self._hours_summary

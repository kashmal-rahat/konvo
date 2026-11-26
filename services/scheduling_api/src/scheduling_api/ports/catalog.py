"""Clinic catalog port providing immutable hospital schedule, types, insurance, and FAQ."""

from __future__ import annotations

from typing import Protocol

from riverbend_contracts import AppointmentTypeId, ClinicInfoResponse, InsuranceConfig, SeedData
from scheduling_api.domain.models import AppointmentTypeSpec, ClinicSchedule


class ClinicCatalog(Protocol):
    """Read-only port over the validated hospital seed catalog."""

    def get_schedule(self) -> ClinicSchedule:
        """Return the pure ClinicSchedule domain configuration."""
        ...

    def get_seed_data(self) -> SeedData:
        """Return the validated SeedData contract object."""
        ...

    def get_appointment_types(self) -> tuple[AppointmentTypeSpec, ...]:
        """Return all configured appointment types."""
        ...

    def get_appointment_type(self, type_id: AppointmentTypeId) -> AppointmentTypeSpec:
        """Return a single appointment type specification."""
        ...

    def get_insurance_config(self) -> InsuranceConfig:
        """Return accepted insurance plans and coverage notes."""
        ...

    def get_clinic_info(self) -> ClinicInfoResponse:
        """Return hospital info, office hours, and FAQs."""
        ...

    def get_office_hours_summary(self) -> str:
        """Return a concise human-readable summary of clinic office hours."""
        ...

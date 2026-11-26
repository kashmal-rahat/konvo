"""Persistence adapters for scheduling_api."""

from scheduling_api.adapters.persistence.in_memory import (
    AppointmentEventRecord,
    InMemoryAppointmentRepository,
)

__all__ = ["AppointmentEventRecord", "InMemoryAppointmentRepository"]

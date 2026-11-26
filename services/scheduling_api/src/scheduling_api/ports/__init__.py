"""Hexagonal ports (Protocols) for scheduling_api."""

from scheduling_api.ports.catalog import ClinicCatalog
from scheduling_api.ports.clock import Clock
from scheduling_api.ports.code_generator import CodeGenerator
from scheduling_api.ports.id_generator import IdGenerator
from scheduling_api.ports.idempotency import IdempotencyStore
from scheduling_api.ports.lockout import VerificationLockoutStore
from scheduling_api.ports.repository import AppointmentRepository

__all__ = [
    "AppointmentRepository",
    "ClinicCatalog",
    "Clock",
    "CodeGenerator",
    "IdGenerator",
    "IdempotencyStore",
    "VerificationLockoutStore",
]

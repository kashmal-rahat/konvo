"""SQLAlchemy 2 async ORM models for Riverbend scheduling persistence."""

from __future__ import annotations

from datetime import date, datetime
from enum import StrEnum
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import CHAR, JSONB, ExcludeConstraint
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from riverbend_contracts import AppointmentStatus, HandoffStatus
from scheduling_api.domain.models import IdempotencyStatus


def _enum_values(enum_cls: type[StrEnum]) -> list[str]:
    return [member.value for member in enum_cls]


APPOINTMENT_STATUS_ENUM = sa.Enum(
    AppointmentStatus,
    name="appointment_status",
    native_enum=True,
    create_type=False,
    values_callable=_enum_values,
)
IDEMPOTENCY_STATUS_ENUM = sa.Enum(
    IdempotencyStatus,
    name="idempotency_status",
    native_enum=True,
    create_type=False,
    values_callable=_enum_values,
)
HANDOFF_STATUS_ENUM = sa.Enum(
    HandoffStatus,
    name="handoff_status",
    native_enum=True,
    create_type=False,
    values_callable=_enum_values,
)


class Base(DeclarativeBase):
    """Declarative base for all scheduling_api ORM models."""


class AppointmentTypeRow(Base):
    """Seeded appointment types matching config/seed/riverbend-seed-data.json."""

    __tablename__ = "appointment_types"
    __table_args__ = (
        CheckConstraint("duration_minutes > 0", name="ck_appointment_types_duration_positive"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    duration_minutes: Mapped[int] = mapped_column(Integer, nullable=False)


class ResourceRow(Base):
    """Bookable clinic resources (seeded with N=1 'Outpatient Clinic' in v1; schema supports N)."""

    __tablename__ = "resources"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)


class AppointmentRow(Base):
    """Outpatient appointment table with GiST no-double-booking constraints and immutable type."""

    __tablename__ = "appointments"
    __table_args__ = (
        UniqueConstraint("confirmation_code", name="uq_appointments_confirmation_code"),
        CheckConstraint("ends_at > starts_at", name="ck_appointments_ends_after_starts"),
        CheckConstraint("version >= 1", name="ck_appointments_version_positive"),
        ExcludeConstraint(
            (sa.column("resource_id"), "="),
            (func.tstzrange(sa.column("starts_at"), sa.column("ends_at"), "[)"), "&&"),
            name="excl_appointments_resource_overlap",
            using="gist",
            where=text("status <> 'cancelled'"),
        ),
        ExcludeConstraint(
            (sa.column("patient_name_key"), "="),
            (sa.column("patient_dob"), "="),
            (func.tstzrange(sa.column("starts_at"), sa.column("ends_at"), "[)"), "&&"),
            name="excl_appointments_patient_overlap",
            using="gist",
            where=text("status <> 'cancelled'"),
        ),
        Index(
            "ix_appointments_patient_lookup",
            "patient_name_key",
            "patient_dob",
            "starts_at",
        ),
        Index(
            "ix_appointments_active_resource_window",
            "resource_id",
            "starts_at",
            "ends_at",
            postgresql_where=text("status <> 'cancelled'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    confirmation_code: Mapped[str] = mapped_column(CHAR(8), nullable=False)
    type_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("appointment_types.id", ondelete="RESTRICT"), nullable=False
    )
    resource_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("resources.id", ondelete="RESTRICT"), nullable=False
    )
    patient_name: Mapped[str] = mapped_column(Text, nullable=False)
    patient_name_key: Mapped[str] = mapped_column(Text, nullable=False)
    patient_dob: Mapped[date] = mapped_column(Date, nullable=False)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[AppointmentStatus] = mapped_column(APPOINTMENT_STATUS_ENUM, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AppointmentEventRow(Base):
    """Append-only HIPAA audit trail storing non-PII scheduling state transitions."""

    __tablename__ = "appointment_events"
    __table_args__ = (Index("ix_appointment_events_appt_at", "appointment_id", "at"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    appointment_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("appointments.id", ondelete="RESTRICT"), nullable=False
    )
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    before_state: Mapped[dict[str, object] | None] = mapped_column(JSONB, nullable=True)
    after_state: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False)


class IdempotencyKeyRow(Base):
    """PII-free idempotency lease and replay row per (caller, session_ref_hash, route, key)."""

    __tablename__ = "idempotency_keys"
    __table_args__ = (
        CheckConstraint(
            "(status <> 'in_progress') OR "
            "(in_progress_expires_at IS NOT NULL AND lease_token IS NOT NULL)",
            name="ck_idempotency_in_progress_lease",
        ),
        CheckConstraint(
            "(status <> 'completed') OR (appointment_id IS NOT NULL AND http_status IS NOT NULL)",
            name="ck_idempotency_completed_fields",
        ),
        CheckConstraint(
            "(status <> 'failed') OR (problem_code IS NOT NULL AND http_status IS NOT NULL)",
            name="ck_idempotency_failed_fields",
        ),
        Index("ix_idempotency_keys_expires_at", "expires_at"),
    )

    caller: Mapped[str] = mapped_column(String(128), primary_key=True)
    session_ref_hash: Mapped[str] = mapped_column(String(128), primary_key=True)
    route: Mapped[str] = mapped_column(String(128), primary_key=True)
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    status: Mapped[IdempotencyStatus] = mapped_column(IDEMPOTENCY_STATUS_ENUM, nullable=False)
    lease_token: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    in_progress_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    request_hash: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    appointment_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("appointments.id", ondelete="SET NULL"), nullable=True
    )
    replaced_appointment_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("appointments.id", ondelete="SET NULL"), nullable=True
    )
    http_status: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    problem_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    problem_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    event_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class VerificationAttemptRow(Base):
    """Server-side brute-force tracking using domain-separated HMAC-SHA256 digests."""

    __tablename__ = "verification_attempts"
    __table_args__ = (
        Index(
            "ix_verification_attempts_target_failures",
            "target_key_hash",
            sa.desc("at"),
            postgresql_where=text("success = false"),
        ),
        Index(
            "ix_verification_attempts_client_failures",
            "client_key_hash",
            sa.desc("at"),
            postgresql_where=text("success = false"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    target_key_hash: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    client_key_hash: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    success: Mapped[bool] = mapped_column(Boolean, nullable=False)


class HandoffRequestRow(Base):
    """Recorded staff handoff requests for operational reporting."""

    __tablename__ = "handoff_requests"
    __table_args__ = (Index("ix_handoff_requests_created_at", "created_at"),)

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    conversation_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[HandoffStatus] = mapped_column(HANDOFF_STATUS_ENUM, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

"""Initial scheduling schema: btree_gist, appointments, audit, idempotency, lockouts, handoffs.

Revision ID: 0001_initial_scheduling
Revises:
Create Date: 2026-11-26
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001_initial_scheduling"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DEFAULT_RESOURCE_UUID = "01930000-0000-7000-8000-000000000001"


def upgrade() -> None:
    """Create extensions, enums, tables, GiST constraints, immutable-type trigger, and seed rows."""
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist;")

    appointment_status = postgresql.ENUM(
        "booked", "confirmed", "cancelled", name="appointment_status", create_type=False
    )
    idempotency_status = postgresql.ENUM(
        "in_progress", "completed", "failed", name="idempotency_status", create_type=False
    )
    handoff_status = postgresql.ENUM(
        "recorded", "resolved", name="handoff_status", create_type=False
    )

    appointment_status.create(op.get_bind(), checkfirst=True)
    idempotency_status.create(op.get_bind(), checkfirst=True)
    handoff_status.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "appointment_types",
        sa.Column("id", sa.String(length=32), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("duration_minutes", sa.Integer(), nullable=False),
        sa.CheckConstraint("duration_minutes > 0", name="ck_appointment_types_duration_positive"),
    )

    op.create_table(
        "resources",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False, unique=True),
    )

    op.create_table(
        "appointments",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("confirmation_code", postgresql.CHAR(length=8), nullable=False),
        sa.Column(
            "type_id",
            sa.String(length=32),
            sa.ForeignKey("appointment_types.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "resource_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("resources.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("patient_name", sa.Text(), nullable=False),
        sa.Column("patient_name_key", sa.Text(), nullable=False),
        sa.Column("patient_dob", sa.Date(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", appointment_status, nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("confirmation_code", name="uq_appointments_confirmation_code"),
        sa.CheckConstraint("ends_at > starts_at", name="ck_appointments_ends_after_starts"),
        sa.CheckConstraint("version >= 1", name="ck_appointments_version_positive"),
    )

    op.execute(
        """
        ALTER TABLE appointments
        ADD CONSTRAINT excl_appointments_resource_overlap
        EXCLUDE USING gist (
            resource_id WITH =,
            tstzrange(starts_at, ends_at, '[)') WITH &&
        )
        WHERE (status <> 'cancelled');
        """
    )
    op.execute(
        """
        ALTER TABLE appointments
        ADD CONSTRAINT excl_appointments_patient_overlap
        EXCLUDE USING gist (
            patient_name_key WITH =,
            patient_dob WITH =,
            tstzrange(starts_at, ends_at, '[)') WITH &&
        )
        WHERE (status <> 'cancelled');
        """
    )

    op.create_index(
        "ix_appointments_patient_lookup",
        "appointments",
        ["patient_name_key", "patient_dob", "starts_at"],
    )
    op.create_index(
        "ix_appointments_active_resource_window",
        "appointments",
        ["resource_id", "starts_at", "ends_at"],
        postgresql_where=sa.text("status <> 'cancelled'"),
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION prevent_appointment_type_change()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF NEW.type_id IS DISTINCT FROM OLD.type_id THEN
                RAISE EXCEPTION 'Appointment type_id is immutable after creation'
                    USING ERRCODE = 'P0001',
                          DETAIL = 'immutable_type_id';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_appointments_immutable_type_id
        BEFORE UPDATE ON appointments
        FOR EACH ROW
        EXECUTE FUNCTION prevent_appointment_type_change();
        """
    )

    op.create_table(
        "appointment_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column(
            "appointment_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("appointments.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("actor", sa.String(length=128), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("before_state", postgresql.JSONB(), nullable=True),
        sa.Column("after_state", postgresql.JSONB(), nullable=False),
    )
    op.create_index(
        "ix_appointment_events_appt_at",
        "appointment_events",
        ["appointment_id", "at"],
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION prevent_appointment_event_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION
                'appointment_events is append-only; UPDATE, DELETE, and TRUNCATE are forbidden'
                USING ERRCODE = 'P0001',
                      DETAIL = 'append_only_audit_log';
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_appointment_events_append_only
        BEFORE UPDATE OR DELETE ON appointment_events
        FOR EACH ROW
        EXECUTE FUNCTION prevent_appointment_event_mutation();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_appointment_events_no_truncate
        BEFORE TRUNCATE ON appointment_events
        FOR EACH STATEMENT
        EXECUTE FUNCTION prevent_appointment_event_mutation();
        """
    )

    op.create_table(
        "idempotency_keys",
        sa.Column("caller", sa.String(length=128), primary_key=True),
        sa.Column("session_ref_hash", sa.String(length=128), primary_key=True),
        sa.Column("route", sa.String(length=128), primary_key=True),
        sa.Column("key", sa.String(length=128), primary_key=True),
        sa.Column("status", idempotency_status, nullable=False),
        sa.Column("lease_token", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("in_progress_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("request_hash", postgresql.CHAR(length=64), nullable=False),
        sa.Column(
            "appointment_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("appointments.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "replaced_appointment_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("appointments.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("http_status", sa.SmallInteger(), nullable=True),
        sa.Column("problem_code", sa.String(length=64), nullable=True),
        sa.Column("problem_detail", sa.Text(), nullable=True),
        sa.Column("event_type", sa.String(length=32), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(status <> 'in_progress') OR "
            "(in_progress_expires_at IS NOT NULL AND lease_token IS NOT NULL)",
            name="ck_idempotency_in_progress_lease",
        ),
        sa.CheckConstraint(
            "(status <> 'completed') OR (appointment_id IS NOT NULL AND http_status IS NOT NULL)",
            name="ck_idempotency_completed_fields",
        ),
        sa.CheckConstraint(
            "(status <> 'failed') OR (problem_code IS NOT NULL AND http_status IS NOT NULL)",
            name="ck_idempotency_failed_fields",
        ),
    )
    op.create_index("ix_idempotency_keys_expires_at", "idempotency_keys", ["expires_at"])

    op.create_table(
        "verification_attempts",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("target_key_hash", postgresql.CHAR(length=64), nullable=False),
        sa.Column("client_key_hash", postgresql.CHAR(length=64), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("success", sa.Boolean(), nullable=False),
    )
    op.create_index(
        "ix_verification_attempts_target_failures",
        "verification_attempts",
        ["target_key_hash", sa.text("at DESC")],
        postgresql_where=sa.text("success = false"),
    )
    op.create_index(
        "ix_verification_attempts_client_failures",
        "verification_attempts",
        ["client_key_hash", sa.text("at DESC")],
        postgresql_where=sa.text("success = false"),
    )

    op.create_table(
        "handoff_requests",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("conversation_ref", sa.String(length=128), nullable=True),
        sa.Column("status", handoff_status, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_handoff_requests_created_at", "handoff_requests", ["created_at"])

    # Seed immutable domain truth: 4 appointment types and N=1 clinic resource
    appointment_types_table = sa.table(
        "appointment_types",
        sa.column("id", sa.String),
        sa.column("name", sa.Text),
        sa.column("duration_minutes", sa.Integer),
    )
    op.bulk_insert(
        appointment_types_table,
        [
            {"id": "new-patient", "name": "New Patient Visit", "duration_minutes": 60},
            {"id": "follow-up", "name": "Follow-up Visit", "duration_minutes": 30},
            {"id": "annual-physical", "name": "Annual Physical", "duration_minutes": 45},
            {"id": "lab-work", "name": "Lab Work", "duration_minutes": 15},
        ],
    )

    resources_table = sa.table(
        "resources",
        sa.column("id", postgresql.UUID(as_uuid=True)),
        sa.column("name", sa.Text),
    )
    op.bulk_insert(
        resources_table,
        [{"id": DEFAULT_RESOURCE_UUID, "name": "Outpatient Clinic"}],
    )


def downgrade() -> None:
    """Drop all tables, triggers, functions, and enum types cleanly."""
    op.drop_index("ix_handoff_requests_created_at", table_name="handoff_requests")
    op.drop_table("handoff_requests")

    op.drop_index("ix_verification_attempts_client_failures", table_name="verification_attempts")
    op.drop_index("ix_verification_attempts_target_failures", table_name="verification_attempts")
    op.drop_table("verification_attempts")

    op.drop_index("ix_idempotency_keys_expires_at", table_name="idempotency_keys")
    op.drop_table("idempotency_keys")

    op.execute("DROP TRIGGER IF EXISTS trg_appointment_events_no_truncate ON appointment_events;")
    op.execute("DROP TRIGGER IF EXISTS trg_appointment_events_append_only ON appointment_events;")
    op.execute("DROP FUNCTION IF EXISTS prevent_appointment_event_mutation();")
    op.drop_index("ix_appointment_events_appt_at", table_name="appointment_events")
    op.drop_table("appointment_events")

    op.execute("DROP TRIGGER IF EXISTS trg_appointments_immutable_type_id ON appointments;")
    op.execute("DROP FUNCTION IF EXISTS prevent_appointment_type_change();")
    op.drop_index("ix_appointments_active_resource_window", table_name="appointments")
    op.drop_index("ix_appointments_patient_lookup", table_name="appointments")
    op.drop_table("appointments")

    op.drop_table("resources")
    op.drop_table("appointment_types")

    postgresql.ENUM(name="handoff_status").drop(op.get_bind(), checkfirst=True)
    postgresql.ENUM(name="idempotency_status").drop(op.get_bind(), checkfirst=True)
    postgresql.ENUM(name="appointment_status").drop(op.get_bind(), checkfirst=True)

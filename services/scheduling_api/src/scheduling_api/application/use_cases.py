"""Application use cases orchestrating domain rules and ports."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID

from riverbend_contracts import (
    AppointmentStatus,
    AppointmentTypeId,
    ClinicInfoResponse,
    HandoffStatus,
)
from scheduling_api.domain.availability import (
    available_slots,
    validate_availability_date_range,
)
from scheduling_api.domain.errors import (
    AppointmentNotFoundError,
    ValidationDomainError,
    VerificationFailedError,
)
from scheduling_api.domain.hashing import DomainSeparatedHasher
from scheduling_api.domain.insurance import match_insurance_plan
from scheduling_api.domain.models import (
    DEFAULT_AVAILABILITY_LIMIT,
    DEFAULT_RESOURCE_ID,
    Appointment,
    AvailabilityPage,
    HandoffRecord,
    IdempotencyCompletion,
    InsuranceMatch,
)
from scheduling_api.domain.normalization import (
    is_valid_confirmation_code,
    normalize_confirmation_code,
    normalize_patient_name,
)
from scheduling_api.domain.rules import (
    validate_reschedule_same_type,
    validate_slot_scope,
    validate_slot_timing,
)
from scheduling_api.domain.tokens import AppointmentTokenSigner, SlotTokenSigner
from scheduling_api.ports.catalog import ClinicCatalog
from scheduling_api.ports.clock import Clock
from scheduling_api.ports.code_generator import CodeGenerator
from scheduling_api.ports.id_generator import IdGenerator
from scheduling_api.ports.lockout import VerificationLockoutStore
from scheduling_api.ports.repository import AppointmentRepository


@dataclass(frozen=True, slots=True)
class VerifiedAppointmentResult:
    """Appointment paired with a freshly minted X-Appointment-Token."""

    appointment: Appointment
    verification_token: str
    verification_token_expires_at: datetime


@dataclass(frozen=True, slots=True)
class ReplaceAppointmentResult:
    """Result of atomically cancelling an appointment and booking its replacement."""

    cancelled_appointment: Appointment
    new_appointment: Appointment
    verification_token: str
    verification_token_expires_at: datetime


@dataclass(frozen=True, slots=True)
class HandoffCreationResult:
    """Result of recording a staff handoff request."""

    record: HandoffRecord
    clinic_phone: str
    office_hours_summary: str


class FindAvailability:
    """Compute open slots and per-day summaries for an appointment type and date range."""

    def __init__(
        self,
        *,
        repo: AppointmentRepository,
        catalog: ClinicCatalog,
        clock: Clock,
        slot_signer: SlotTokenSigner,
        appointment_signer: AppointmentTokenSigner,
        resource_id: UUID = DEFAULT_RESOURCE_ID,
    ) -> None:
        self._repo = repo
        self._catalog = catalog
        self._clock = clock
        self._slot_signer = slot_signer
        self._appointment_signer = appointment_signer
        self._resource_id = resource_id

    async def execute(
        self,
        *,
        type_id: AppointmentTypeId,
        date_from: date,
        date_to: date,
        time_from: time | None = None,
        time_to: time | None = None,
        preferred_time: time | None = None,
        limit: int = DEFAULT_AVAILABILITY_LIMIT,
        cursor: str | None = None,
        for_appointment_id: UUID | None = None,
        verification_token: str | None = None,
    ) -> AvailabilityPage:
        """Query open slots; requires valid X-Appointment-Token when for_appointment_id is set."""
        now = self._clock.now()
        if for_appointment_id is not None:
            if not verification_token:
                raise VerificationFailedError(
                    "X-Appointment-Token is required when querying availability for an appointment."
                )
            self._appointment_signer.verify(
                verification_token,
                expected_appointment_id=for_appointment_id,
                now=now,
            )

        schedule = self._catalog.get_schedule()
        # Validate date bounds BEFORE any timedelta arithmetic or repository query
        # so extreme dates (e.g. 0001-01-01 or 9999-12-31) cleanly return 422, never 500.
        validate_availability_date_range(
            date_from=date_from,
            date_to=date_to,
            now=now,
            schedule=schedule,
        )
        tz = schedule.time_zone
        # Query window with generous UTC margin around clinic local dates
        range_start = datetime.combine(
            date_from - timedelta(days=1), time(0, 0), tzinfo=tz
        ).astimezone(UTC)
        range_end = datetime.combine(date_to + timedelta(days=2), time(0, 0), tzinfo=tz).astimezone(
            UTC
        )

        bookings = await self._repo.list_bookings_in_range(
            resource_id=self._resource_id,
            starts_at=range_start,
            ends_at=range_end,
        )
        return available_slots(
            type_id=type_id,
            date_from=date_from,
            date_to=date_to,
            now=now,
            schedule=schedule,
            bookings=bookings,
            slot_signer=self._slot_signer,
            time_from=time_from,
            time_to=time_to,
            preferred_time=preferred_time,
            limit=limit,
            cursor=cursor,
            for_appointment_id=for_appointment_id,
            resource_id=self._resource_id,
        )


class BookAppointment:
    """Book a new appointment from an unscoped, HMAC-signed slot_id."""

    def __init__(
        self,
        *,
        repo: AppointmentRepository,
        catalog: ClinicCatalog,
        clock: Clock,
        id_generator: IdGenerator,
        code_generator: CodeGenerator,
        slot_signer: SlotTokenSigner,
        appointment_signer: AppointmentTokenSigner,
        resource_id: UUID = DEFAULT_RESOURCE_ID,
    ) -> None:
        self._repo = repo
        self._catalog = catalog
        self._clock = clock
        self._id_generator = id_generator
        self._code_generator = code_generator
        self._slot_signer = slot_signer
        self._appointment_signer = appointment_signer
        self._resource_id = resource_id

    async def execute(
        self,
        *,
        slot_id: str,
        patient_name: str,
        patient_dob: date,
        actor: str = "patient",
        idempotency_completion: IdempotencyCompletion | None = None,
    ) -> VerifiedAppointmentResult:
        """Validate slot, timing, and patient details, then create appointment with code retry."""
        now = self._clock.now()
        payload = self._slot_signer.verify(slot_id, now=now)
        validate_slot_scope(payload=payload, target_appointment_id=None)

        schedule = self._catalog.get_schedule()
        today_local = now.astimezone(schedule.time_zone).date()
        if patient_dob > today_local:
            raise ValidationDomainError("Patient date of birth cannot be in the future.")

        clean_name = " ".join(patient_name.split())
        patient_name_key = normalize_patient_name(clean_name)
        type_spec = self._catalog.get_appointment_type(payload.type_id)
        ends_at_local = validate_slot_timing(
            starts_at=payload.starts_at,
            type_spec=type_spec,
            now=now,
            schedule=schedule,
        )

        now_utc = now.astimezone(UTC)
        candidate = Appointment(
            id=self._id_generator.generate(now_utc),
            confirmation_code=self._code_generator.generate(),
            type_id=payload.type_id,
            resource_id=self._resource_id,
            patient_name=clean_name,
            patient_name_key=patient_name_key,
            patient_dob=patient_dob,
            starts_at=payload.starts_at.astimezone(UTC),
            ends_at=ends_at_local.astimezone(UTC),
            status=AppointmentStatus.BOOKED,
            version=1,
            created_at=now_utc,
            updated_at=now_utc,
        )
        created = await self._repo.create(
            candidate,
            actor=actor,
            code_generator=self._code_generator,
            idempotency_completion=idempotency_completion,
        )

        token, expires_at = self._appointment_signer.sign(appointment_id=created.id, now=now_utc)
        return VerifiedAppointmentResult(
            appointment=created,
            verification_token=token,
            verification_token_expires_at=expires_at,
        )


class GetAppointment:
    """Load a single appointment by ID after verifying its X-Appointment-Token."""

    def __init__(
        self,
        *,
        repo: AppointmentRepository,
        clock: Clock,
        appointment_signer: AppointmentTokenSigner,
    ) -> None:
        self._repo = repo
        self._clock = clock
        self._appointment_signer = appointment_signer

    async def execute(
        self,
        *,
        appointment_id: UUID,
        verification_token: str,
    ) -> Appointment:
        """Verify token scope/expiry and load the appointment."""
        now = self._clock.now()
        self._appointment_signer.verify(
            verification_token,
            expected_appointment_id=appointment_id,
            now=now,
        )
        appointment = await self._repo.get_by_id(appointment_id)
        if appointment is None:
            raise AppointmentNotFoundError("Appointment not found.")
        return appointment


class SearchAppointments:
    """Verify a patient by confirmation code or name+DOB with server-side lockout enforcement."""

    def __init__(
        self,
        *,
        repo: AppointmentRepository,
        clock: Clock,
        appointment_signer: AppointmentTokenSigner,
        lockout_store: VerificationLockoutStore,
        hasher: DomainSeparatedHasher,
    ) -> None:
        self._repo = repo
        self._clock = clock
        self._appointment_signer = appointment_signer
        self._lockout_store = lockout_store
        self._hasher = hasher

    async def by_code(
        self,
        *,
        code: str,
        client_key_hash: str,
    ) -> list[VerifiedAppointmentResult]:
        """Look up an appointment by confirmation code while enforcing target & IP lockouts."""
        now = self._clock.now().astimezone(UTC)
        normalized = normalize_confirmation_code(code)
        target_key_hash = self._hasher.hash_lockout_code(normalized)

        async def _lookup() -> tuple[bool, list[VerifiedAppointmentResult]]:
            if not is_valid_confirmation_code(normalized):
                return False, []
            appointment = await self._repo.find_by_confirmation_code(normalized)
            if appointment is None:
                return False, []
            token, expires_at = self._appointment_signer.sign(
                appointment_id=appointment.id, now=now
            )
            return True, [
                VerifiedAppointmentResult(
                    appointment=appointment,
                    verification_token=token,
                    verification_token_expires_at=expires_at,
                )
            ]

        return await self._lockout_store.run_with_lockout(
            target_key_hash=target_key_hash,
            client_key_hash=client_key_hash,
            now=now,
            lookup=_lookup,
        )

    async def by_patient(
        self,
        *,
        name: str,
        dob: date,
        client_key_hash: str,
        include_recent: bool = False,
    ) -> list[VerifiedAppointmentResult]:
        """Look up appointments by normalized patient name + exact DOB with lockout enforcement."""
        now = self._clock.now().astimezone(UTC)
        name_key = normalize_patient_name(name)
        target_key_hash = self._hasher.hash_lockout_name(name)

        async def _lookup() -> tuple[bool, list[VerifiedAppointmentResult]]:
            matches = await self._repo.find_by_patient(
                patient_name_key=name_key,
                patient_dob=dob,
                now=now,
                include_recent=include_recent,
            )
            results: list[VerifiedAppointmentResult] = []
            for appt in matches:
                token, expires_at = self._appointment_signer.sign(appointment_id=appt.id, now=now)
                results.append(
                    VerifiedAppointmentResult(
                        appointment=appt,
                        verification_token=token,
                        verification_token_expires_at=expires_at,
                    )
                )
            return len(results) > 0, results

        return await self._lockout_store.run_with_lockout(
            target_key_hash=target_key_hash,
            client_key_hash=client_key_hash,
            now=now,
            lookup=_lookup,
        )


class RescheduleAppointment:
    """Reschedule an existing appointment to a new time of the same appointment type."""

    def __init__(
        self,
        *,
        repo: AppointmentRepository,
        catalog: ClinicCatalog,
        clock: Clock,
        slot_signer: SlotTokenSigner,
        appointment_signer: AppointmentTokenSigner,
    ) -> None:
        self._repo = repo
        self._catalog = catalog
        self._clock = clock
        self._slot_signer = slot_signer
        self._appointment_signer = appointment_signer

    async def execute(
        self,
        *,
        appointment_id: UUID,
        slot_id: str,
        verification_token: str,
        expected_version: int,
        actor: str = "patient",
        idempotency_completion: IdempotencyCompletion | None = None,
    ) -> Appointment:
        """Enforce token, slot scope, same-type invariant, timing, state, and optimistic version."""
        now = self._clock.now()
        self._appointment_signer.verify(
            verification_token,
            expected_appointment_id=appointment_id,
            now=now,
        )
        payload = self._slot_signer.verify(slot_id, now=now)
        validate_slot_scope(payload=payload, target_appointment_id=appointment_id)

        appointment = await self._repo.get_by_id(appointment_id)
        if appointment is None:
            raise AppointmentNotFoundError("Appointment not found.")

        appointment.check_version(expected_version)
        validate_reschedule_same_type(
            current_type_id=appointment.type_id,
            slot_type_id=payload.type_id,
        )

        schedule = self._catalog.get_schedule()
        type_spec = self._catalog.get_appointment_type(appointment.type_id)
        ends_at_local = validate_slot_timing(
            starts_at=payload.starts_at,
            type_spec=type_spec,
            now=now,
            schedule=schedule,
        )
        updated = appointment.reschedule(
            new_starts_at=payload.starts_at,
            new_ends_at=ends_at_local,
            now=now,
        )
        return await self._repo.update(
            updated,
            expected_version=expected_version,
            event_type="rescheduled",
            actor=actor,
            idempotency_completion=idempotency_completion,
        )


class CancelAppointment:
    """Soft-cancel a future appointment."""

    def __init__(
        self,
        *,
        repo: AppointmentRepository,
        clock: Clock,
        appointment_signer: AppointmentTokenSigner,
    ) -> None:
        self._repo = repo
        self._clock = clock
        self._appointment_signer = appointment_signer

    async def execute(
        self,
        *,
        appointment_id: UUID,
        verification_token: str,
        expected_version: int,
        actor: str = "patient",
        idempotency_completion: IdempotencyCompletion | None = None,
    ) -> Appointment:
        """Verify token, check version/state, and soft-cancel."""
        now = self._clock.now()
        self._appointment_signer.verify(
            verification_token,
            expected_appointment_id=appointment_id,
            now=now,
        )
        appointment = await self._repo.get_by_id(appointment_id)
        if appointment is None:
            raise AppointmentNotFoundError("Appointment not found.")
        appointment.check_version(expected_version)
        cancelled = appointment.cancel(now)
        return await self._repo.update(
            cancelled,
            expected_version=expected_version,
            event_type="cancelled",
            actor=actor,
            idempotency_completion=idempotency_completion,
        )


class ConfirmAppointment:
    """Confirm attendance for a future booked appointment."""

    def __init__(
        self,
        *,
        repo: AppointmentRepository,
        clock: Clock,
        appointment_signer: AppointmentTokenSigner,
    ) -> None:
        self._repo = repo
        self._clock = clock
        self._appointment_signer = appointment_signer

    async def execute(
        self,
        *,
        appointment_id: UUID,
        verification_token: str,
        expected_version: int,
        actor: str = "patient",
        idempotency_completion: IdempotencyCompletion | None = None,
    ) -> Appointment:
        """Verify token, check version/state, and transition booked -> confirmed."""
        now = self._clock.now()
        self._appointment_signer.verify(
            verification_token,
            expected_appointment_id=appointment_id,
            now=now,
        )
        appointment = await self._repo.get_by_id(appointment_id)
        if appointment is None:
            raise AppointmentNotFoundError("Appointment not found.")
        appointment.check_version(expected_version)
        confirmed = appointment.confirm(now)
        return await self._repo.update(
            confirmed,
            expected_version=expected_version,
            event_type="confirmed",
            actor=actor,
            idempotency_completion=idempotency_completion,
        )


class ReplaceAppointment:
    """Atomically cancel an appointment and book a replacement (supporting type changes)."""

    def __init__(
        self,
        *,
        repo: AppointmentRepository,
        catalog: ClinicCatalog,
        clock: Clock,
        id_generator: IdGenerator,
        code_generator: CodeGenerator,
        slot_signer: SlotTokenSigner,
        appointment_signer: AppointmentTokenSigner,
    ) -> None:
        self._repo = repo
        self._catalog = catalog
        self._clock = clock
        self._id_generator = id_generator
        self._code_generator = code_generator
        self._slot_signer = slot_signer
        self._appointment_signer = appointment_signer

    async def execute(
        self,
        *,
        appointment_id: UUID,
        slot_id: str,
        verification_token: str,
        expected_version: int,
        actor: str = "patient",
        idempotency_completion: IdempotencyCompletion | None = None,
    ) -> ReplaceAppointmentResult:
        """Cancel original and insert replacement atomically with confirmation-code retry."""
        now = self._clock.now()
        self._appointment_signer.verify(
            verification_token,
            expected_appointment_id=appointment_id,
            now=now,
        )
        payload = self._slot_signer.verify(slot_id, now=now)
        validate_slot_scope(payload=payload, target_appointment_id=appointment_id)

        original = await self._repo.get_by_id(appointment_id)
        if original is None:
            raise AppointmentNotFoundError("Appointment not found.")
        original.check_version(expected_version)

        schedule = self._catalog.get_schedule()
        type_spec = self._catalog.get_appointment_type(payload.type_id)
        ends_at_local = validate_slot_timing(
            starts_at=payload.starts_at,
            type_spec=type_spec,
            now=now,
            schedule=schedule,
        )

        cancelled = original.cancel(now)
        now_utc = now.astimezone(UTC)

        replacement = Appointment(
            id=self._id_generator.generate(now_utc),
            confirmation_code=self._code_generator.generate(),
            type_id=payload.type_id,
            resource_id=original.resource_id,
            patient_name=original.patient_name,
            patient_name_key=original.patient_name_key,
            patient_dob=original.patient_dob,
            starts_at=payload.starts_at.astimezone(UTC),
            ends_at=ends_at_local.astimezone(UTC),
            status=AppointmentStatus.BOOKED,
            version=1,
            created_at=now_utc,
            updated_at=now_utc,
        )
        cancelled_saved, new_saved = await self._repo.replace(
            cancelled=cancelled,
            expected_version=expected_version,
            replacement=replacement,
            actor=actor,
            code_generator=self._code_generator,
            idempotency_completion=idempotency_completion,
        )

        token, expires_at = self._appointment_signer.sign(appointment_id=new_saved.id, now=now_utc)
        return ReplaceAppointmentResult(
            cancelled_appointment=cancelled_saved,
            new_appointment=new_saved,
            verification_token=token,
            verification_token_expires_at=expires_at,
        )


class CheckInsurance:
    """Check whether a patient's insurance plan is accepted, ambiguous, or not accepted."""

    def __init__(self, *, catalog: ClinicCatalog) -> None:
        self._catalog = catalog

    def execute(self, plan_query: str) -> InsuranceMatch:
        """Evaluate plan_query against the seed insurance catalog without guessing."""
        return match_insurance_plan(plan_query, self._catalog.get_insurance_config())


class GetClinicInfo:
    """Return hospital details, office hours, and FAQs from the immutable seed catalog."""

    def __init__(self, *, catalog: ClinicCatalog) -> None:
        self._catalog = catalog

    def execute(self) -> ClinicInfoResponse:
        """Return validated clinic information."""
        return self._catalog.get_clinic_info()


class CreateHandoff:
    """Record a staff handoff request and return clinic contact info for the patient."""

    def __init__(
        self,
        *,
        repo: AppointmentRepository,
        catalog: ClinicCatalog,
        clock: Clock,
        id_generator: IdGenerator,
    ) -> None:
        self._repo = repo
        self._catalog = catalog
        self._clock = clock
        self._id_generator = id_generator

    async def execute(
        self,
        *,
        reason: str,
        conversation_ref: str | None = None,
    ) -> HandoffCreationResult:
        """Persist a handoff record and return phone + office hours summary."""
        cleaned_reason = reason.strip()
        if not cleaned_reason:
            raise ValidationDomainError("Handoff reason must not be empty.")

        now_utc = self._clock.now().astimezone(UTC)
        record = HandoffRecord(
            id=self._id_generator.generate(now_utc),
            reason=cleaned_reason,
            conversation_ref=conversation_ref,
            status=HandoffStatus.RECORDED,
            created_at=now_utc,
        )
        saved = await self._repo.create_handoff(record)
        info = self._catalog.get_clinic_info()
        return HandoffCreationResult(
            record=saved,
            clinic_phone=info.hospital.phone,
            office_hours_summary=self._catalog.get_office_hours_summary(),
        )

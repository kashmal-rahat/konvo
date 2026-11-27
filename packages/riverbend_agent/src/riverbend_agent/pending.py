"""Two-phase commit PendingAction models, canonical SHA-256 hashing, and PII sealing."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
from datetime import date, datetime, timedelta
from typing import Any
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from riverbend_contracts import (
    AppointmentTypeId,
    PatientInput,
    PendingActionSummary,
    PendingActionType,
)

DEFAULT_PENDING_ACTION_TTL_MINUTES = 10
_SEALER_VERSION_PREFIX = "v1."
_SEALER_HKDF_INFO = b"riverbend:pending_action:v1"
_NONCE_BYTES = 12


class PendingActionIntegrityError(Exception):
    """Raised when a sealed PendingAction payload fails decryption or integrity checks."""


class PendingActionSealer:
    """AES-256-GCM sealer keeping raw patient name/DOB out of ADK session state."""

    def __init__(self, master_key: str | bytes) -> None:
        raw = master_key.encode("utf-8") if isinstance(master_key, str) else master_key
        if not raw or not raw.strip():
            msg = "PendingActionSealer requires a non-empty master key."
            raise ValueError(msg)
        derived = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=None,
            info=_SEALER_HKDF_INFO,
        ).derive(raw)
        self._aesgcm = AESGCM(derived)

    def seal_patient(self, *, name: str, dob: date, aad: str) -> str:
        """Encrypt canonical patient name and DOB bound to AAD; returns opaque v1 token."""
        clean_name = " ".join(name.split())
        validated = PatientInput(name=clean_name, dob=dob)
        plaintext = json.dumps(
            {"name": validated.name, "dob": validated.dob.isoformat()},
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        nonce = os.urandom(_NONCE_BYTES)
        ciphertext = self._aesgcm.encrypt(nonce, plaintext, aad.encode("utf-8"))
        encoded = base64.urlsafe_b64encode(nonce + ciphertext).rstrip(b"=").decode("ascii")
        return f"{_SEALER_VERSION_PREFIX}{encoded}"

    def unseal_patient(self, sealed: str, *, aad: str) -> tuple[str, date]:
        """Decrypt and validate a sealed patient payload; raises PendingActionIntegrityError."""
        if not sealed.startswith(_SEALER_VERSION_PREFIX):
            raise PendingActionIntegrityError("Unsupported sealed payload version.")
        encoded = sealed.removeprefix(_SEALER_VERSION_PREFIX)
        padding = "=" * (-len(encoded) % 4)
        try:
            blob = base64.urlsafe_b64decode(encoded + padding)
        except Exception as exc:
            raise PendingActionIntegrityError("Malformed sealed payload encoding.") from exc
        if len(blob) <= _NONCE_BYTES:
            raise PendingActionIntegrityError("Sealed payload is truncated.")
        nonce = blob[:_NONCE_BYTES]
        ciphertext = blob[_NONCE_BYTES:]
        try:
            plaintext = self._aesgcm.decrypt(nonce, ciphertext, aad.encode("utf-8"))
            parsed = json.loads(plaintext.decode("utf-8"))
            patient = PatientInput.model_validate(parsed)
        except (InvalidTag, UnicodeDecodeError, json.JSONDecodeError, ValidationError) as exc:
            raise PendingActionIntegrityError("Sealed payload failed integrity check.") from exc
        return patient.name, patient.dob


def booking_aad(*, pending_action_id: str, slot_id: str) -> str:
    """Build deterministic AAD binding a sealed booking payload to one PendingAction and slot."""
    return f"{pending_action_id}:{slot_id}"


def compute_pending_action_hash(
    *,
    action_type: PendingActionType,
    slot_id: str | None = None,
    appointment_id: UUID | None = None,
    expected_version: int | None = None,
    sealed_patient_payload: str | None = None,
) -> str:
    """Compute canonical SHA-256 hex digest over execution-critical PendingAction arguments.

    For BOOK actions, hashes the AES-256-GCM ``sealed_patient_payload`` ciphertext (already
    AAD-bound to ``pending_action_id:slot_id``) rather than plaintext name/DOB so stored
    digests cannot be offline-brute-forced to recover PII.
    """
    payload: dict[str, Any] = {
        "action_type": action_type.value,
        "appointment_id": str(appointment_id) if appointment_id is not None else None,
        "expected_version": expected_version,
        "slot_id": slot_id,
    }
    if action_type == PendingActionType.BOOK:
        payload["sealed_patient_payload"] = sealed_patient_payload
    canonical = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


class PendingActionArgs(BaseModel):
    """Structured arguments for a two-phase commit action (never stores plaintext PII)."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    action_type: PendingActionType
    slot_id: str | None = None
    appointment_id: UUID | None = None
    expected_version: int | None = Field(default=None, ge=1)
    type_id: AppointmentTypeId | None = None
    type_name: str | None = None
    starts_at: AwareDatetime | None = None
    ends_at: AwareDatetime | None = None
    original_type_id: AppointmentTypeId | None = None
    original_type_name: str | None = None
    original_starts_at: AwareDatetime | None = None
    sealed_patient_payload: str | None = Field(default=None, repr=False)


class PendingAction(BaseModel):
    """Persisted two-phase commit record with canonical args hash, idempotency key, and TTL."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    pending_action_id: str = Field(min_length=1, max_length=128)
    action_type: PendingActionType
    idempotency_key: str = Field(min_length=1, max_length=128)
    args: PendingActionArgs
    args_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    readback: str = Field(min_length=1)
    advisory_note: str | None = None
    created_at: AwareDatetime
    expires_at: AwareDatetime
    proposed_at_turn: int = Field(default=0, ge=0)

    def is_expired(self, now: datetime) -> bool:
        """Return True when the pending action has reached or passed its expiry timestamp."""
        return now >= self.expires_at

    def to_summary(self) -> PendingActionSummary:
        """Project to the shared PendingActionSummary DTO for widget cards and history."""
        return PendingActionSummary(
            pending_action_id=self.pending_action_id,
            action_type=self.action_type,
            readback=self.readback,
            expires_at=self.expires_at,
            advisory_note=self.advisory_note,
        )

    def verify_integrity(self, sealer: PendingActionSealer | None = None) -> bool:
        """Recompute canonical SHA-256 args_hash and verify sealed booking AAD integrity."""
        if self.args.action_type != self.action_type:
            return False

        if self.action_type == PendingActionType.BOOK:
            if (
                sealer is None
                or self.args.slot_id is None
                or self.args.sealed_patient_payload is None
            ):
                return False
            aad = booking_aad(
                pending_action_id=self.pending_action_id,
                slot_id=self.args.slot_id,
            )
            try:
                sealer.unseal_patient(self.args.sealed_patient_payload, aad=aad)
            except PendingActionIntegrityError:
                return False

        expected = compute_pending_action_hash(
            action_type=self.action_type,
            slot_id=self.args.slot_id,
            appointment_id=self.args.appointment_id,
            expected_version=self.args.expected_version,
            sealed_patient_payload=self.args.sealed_patient_payload,
        )
        return hmac.compare_digest(expected, self.args_hash)


def _new_pending_action_id() -> str:
    return secrets.token_urlsafe(16)


def create_book_pending_action(
    *,
    slot_id: str,
    type_id: AppointmentTypeId,
    type_name: str,
    starts_at: datetime,
    ends_at: datetime,
    display_time: str,
    patient_name: str,
    patient_dob: date,
    sealer: PendingActionSealer,
    now: datetime,
    proposed_at_turn: int,
    ttl_minutes: int = DEFAULT_PENDING_ACTION_TTL_MINUTES,
) -> PendingAction:
    """Create a BOOK PendingAction sealing patient PII with AES-256-GCM."""
    action_id = _new_pending_action_id()
    aad = booking_aad(pending_action_id=action_id, slot_id=slot_id)
    clean_name = " ".join(patient_name.split())
    sealed = sealer.seal_patient(name=clean_name, dob=patient_dob, aad=aad)
    args_hash = compute_pending_action_hash(
        action_type=PendingActionType.BOOK,
        slot_id=slot_id,
        sealed_patient_payload=sealed,
    )
    readback = f"Book {type_name} on {display_time}."
    return PendingAction(
        pending_action_id=action_id,
        action_type=PendingActionType.BOOK,
        idempotency_key=f"pa-{action_id}",
        args=PendingActionArgs(
            action_type=PendingActionType.BOOK,
            slot_id=slot_id,
            type_id=type_id,
            type_name=type_name,
            starts_at=starts_at,
            ends_at=ends_at,
            sealed_patient_payload=sealed,
        ),
        args_hash=args_hash,
        readback=readback,
        advisory_note=None,
        created_at=now,
        expires_at=now + timedelta(minutes=ttl_minutes),
        proposed_at_turn=proposed_at_turn,
    )


def create_reschedule_pending_action(
    *,
    appointment_id: UUID,
    expected_version: int,
    slot_id: str,
    type_id: AppointmentTypeId,
    type_name: str,
    original_starts_at: datetime,
    original_display_time: str,
    new_starts_at: datetime,
    new_ends_at: datetime,
    new_display_time: str,
    advisory_note: str | None,
    now: datetime,
    proposed_at_turn: int,
    ttl_minutes: int = DEFAULT_PENDING_ACTION_TTL_MINUTES,
) -> PendingAction:
    """Create a RESCHEDULE PendingAction for the same appointment type."""
    action_id = _new_pending_action_id()
    args_hash = compute_pending_action_hash(
        action_type=PendingActionType.RESCHEDULE,
        slot_id=slot_id,
        appointment_id=appointment_id,
        expected_version=expected_version,
    )
    readback = (
        f"Reschedule {type_name} from {original_display_time} to {new_display_time} "
        "(keeping your existing confirmation code)."
    )
    return PendingAction(
        pending_action_id=action_id,
        action_type=PendingActionType.RESCHEDULE,
        idempotency_key=f"pa-{action_id}",
        args=PendingActionArgs(
            action_type=PendingActionType.RESCHEDULE,
            slot_id=slot_id,
            appointment_id=appointment_id,
            expected_version=expected_version,
            type_id=type_id,
            type_name=type_name,
            starts_at=new_starts_at,
            ends_at=new_ends_at,
            original_type_id=type_id,
            original_type_name=type_name,
            original_starts_at=original_starts_at,
        ),
        args_hash=args_hash,
        readback=readback,
        advisory_note=advisory_note,
        created_at=now,
        expires_at=now + timedelta(minutes=ttl_minutes),
        proposed_at_turn=proposed_at_turn,
    )


def create_cancel_pending_action(
    *,
    appointment_id: UUID,
    expected_version: int,
    type_id: AppointmentTypeId,
    type_name: str,
    starts_at: datetime,
    display_time: str,
    advisory_note: str | None,
    now: datetime,
    proposed_at_turn: int,
    ttl_minutes: int = DEFAULT_PENDING_ACTION_TTL_MINUTES,
) -> PendingAction:
    """Create a CANCEL PendingAction."""
    action_id = _new_pending_action_id()
    args_hash = compute_pending_action_hash(
        action_type=PendingActionType.CANCEL,
        appointment_id=appointment_id,
        expected_version=expected_version,
    )
    readback = f"Cancel {type_name} on {display_time}."
    return PendingAction(
        pending_action_id=action_id,
        action_type=PendingActionType.CANCEL,
        idempotency_key=f"pa-{action_id}",
        args=PendingActionArgs(
            action_type=PendingActionType.CANCEL,
            appointment_id=appointment_id,
            expected_version=expected_version,
            type_id=type_id,
            type_name=type_name,
            starts_at=starts_at,
        ),
        args_hash=args_hash,
        readback=readback,
        advisory_note=advisory_note,
        created_at=now,
        expires_at=now + timedelta(minutes=ttl_minutes),
        proposed_at_turn=proposed_at_turn,
    )


def create_confirm_pending_action(
    *,
    appointment_id: UUID,
    expected_version: int,
    type_id: AppointmentTypeId,
    type_name: str,
    starts_at: datetime,
    display_time: str,
    now: datetime,
    proposed_at_turn: int,
    ttl_minutes: int = DEFAULT_PENDING_ACTION_TTL_MINUTES,
) -> PendingAction:
    """Create a CONFIRM PendingAction for attendance confirmation."""
    action_id = _new_pending_action_id()
    args_hash = compute_pending_action_hash(
        action_type=PendingActionType.CONFIRM,
        appointment_id=appointment_id,
        expected_version=expected_version,
    )
    readback = f"Confirm attendance for {type_name} on {display_time}."
    return PendingAction(
        pending_action_id=action_id,
        action_type=PendingActionType.CONFIRM,
        idempotency_key=f"pa-{action_id}",
        args=PendingActionArgs(
            action_type=PendingActionType.CONFIRM,
            appointment_id=appointment_id,
            expected_version=expected_version,
            type_id=type_id,
            type_name=type_name,
            starts_at=starts_at,
        ),
        args_hash=args_hash,
        readback=readback,
        advisory_note=None,
        created_at=now,
        expires_at=now + timedelta(minutes=ttl_minutes),
        proposed_at_turn=proposed_at_turn,
    )


def create_replace_pending_action(
    *,
    appointment_id: UUID,
    expected_version: int,
    slot_id: str,
    original_type_id: AppointmentTypeId,
    original_type_name: str,
    original_starts_at: datetime,
    original_display_time: str,
    new_type_id: AppointmentTypeId,
    new_type_name: str,
    new_starts_at: datetime,
    new_ends_at: datetime,
    new_display_time: str,
    advisory_note: str | None,
    now: datetime,
    proposed_at_turn: int,
    ttl_minutes: int = DEFAULT_PENDING_ACTION_TTL_MINUTES,
) -> PendingAction:
    """Create an atomic REPLACE PendingAction naming both cancel and new booking."""
    action_id = _new_pending_action_id()
    args_hash = compute_pending_action_hash(
        action_type=PendingActionType.REPLACE,
        slot_id=slot_id,
        appointment_id=appointment_id,
        expected_version=expected_version,
    )
    readback = (
        f"Cancel your {original_type_name} on {original_display_time} and book a new "
        f"{new_type_name} on {new_display_time} with a new confirmation code."
    )
    return PendingAction(
        pending_action_id=action_id,
        action_type=PendingActionType.REPLACE,
        idempotency_key=f"pa-{action_id}",
        args=PendingActionArgs(
            action_type=PendingActionType.REPLACE,
            slot_id=slot_id,
            appointment_id=appointment_id,
            expected_version=expected_version,
            type_id=new_type_id,
            type_name=new_type_name,
            starts_at=new_starts_at,
            ends_at=new_ends_at,
            original_type_id=original_type_id,
            original_type_name=original_type_name,
            original_starts_at=original_starts_at,
        ),
        args_hash=args_hash,
        readback=readback,
        advisory_note=advisory_note,
        created_at=now,
        expires_at=now + timedelta(minutes=ttl_minutes),
        proposed_at_turn=proposed_at_turn,
    )

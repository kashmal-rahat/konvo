# ADR-009: Seal PendingAction Booking Patient Data with AES-256-GCM

* **Status:** Accepted (approved by project owner, 2026-11-27)
* **Date:** 2026-11-27
* **Deciders:** Project Owner, Engineering
* **Related Docs:** `docs/history/PLAN.md` §5.3 & §5.5, `docs/history/MILESTONES.md` M5 & M7, `docs/ARCHITECTURE.md` ("Rotating secrets")

## Context and Problem Statement

Two requirements in the approved design pull in opposite directions for new appointment bookings (`PendingActionType.BOOK`):

1. **Zero raw patient PII in ADK session state (`docs/history/MILESTONES.md` M5, `AGENTS.md` §7):** `riverbend_agent` session state persisted via `DatabaseSessionService` (`agent_sessions`) must not store raw patient names or dates of birth, and stored hashes must not allow offline brute-force recovery of PII.
2. **Zero-LLM, cross-instance web button commits (`docs/history/PLAN.md` §5.3 & M7):** When a patient clicks **Confirm** on the booking readback card in a subsequent HTTP request (potentially landing on a different Cloud Run instance), `conversation-gateway` executes `POST /v1/appointments` directly with **no LLM call**. That API call requires `{slot_id, patient: {name, dob}}`.

`docs/history/PLAN.md` §5.3 specifies storing canonical arguments and a SHA-256 hash on `PendingAction`, but does not specify encrypting booking patient fields inside `PendingAction`.

## Decision Drivers

* Satisfy zero raw patient name/DOB persisted in ADK session state and prevent offline dictionary attacks against `args_hash`.
* Preserve stateless, cross-instance, zero-LLM button commits in `conversation-gateway` (M7) without introducing a new infrastructure store or a new Secret Manager secret.
* Keep `PendingAction.readback` (which may be surfaced in `/history` via `PendingActionSummary`) free of raw name and DOB, while still returning `patient_readback` in `propose_booking`'s tool response for in-turn conversational readback. (Although `patient_readback` is never written to ADK session state, ADK persists tool calls and tool responses—including `propose_booking`'s own `patient_name`/`patient_dob` call arguments—in the session event history in `agent_sessions`, which `docs/history/PLAN.md` §5.5 explicitly treats as a patient-data store with the same encryption, IAM, audit, and 30-day retention controls.)

## Considered Options

### Option 1: Store plaintext `patient_name` and `patient_dob` in `PendingAction`
* **Pros:** Simplest implementation; matches a literal reading of `docs/history/PLAN.md` §5.3.
* **Cons:** Violates M5's "zero raw name/DOB persisted in state" invariant; raw PII sits in the JSONB state column of `agent_sessions` until cleared or expired, and hashing plaintext name/DOB with unkeyed SHA-256 allows offline brute-force recovery.

### Option 2: Seal booking patient payload with AES-256-GCM using an HKDF subkey derived from `HASH_HMAC_KEY` *(Chosen)*
* **Pros:** Zero raw name/DOB appears in ADK session state or `PendingAction.readback`. Authenticated encryption (AES-256-GCM with 96-bit random nonce and AAD bound to `f"{pending_action_id}:{slot_id}"`) works seamlessly across Cloud Run instances with zero extra stores or secrets. Hashing `sealed_patient_payload` (ciphertext) in `args_hash` eliminates offline PII reversal.
* **Cons:** Introduces a cryptographic dependency on `HASH_HMAC_KEY` for in-flight pending bookings (max 10-minute TTL); deviates from `docs/history/PLAN.md` §5.3 by adding an application-layer envelope over booking args.

### Option 3: Introduce a dedicated Secret Manager key (`PENDING_ACTION_ENCRYPTION_KEY`) or server-side ephemeral Redis/Postgres hold table
* **Pros:** Decouples pending-booking encryption from `HASH_HMAC_KEY` rotation.
* **Cons:** Adds new infrastructure or secret-management surface not budgeted in v1 Terraform (M10); a separate table still stores PII in Postgres unless encrypted.

## Decision Outcome

**Chosen option: Option 2 — Seal booking patient data with AES-256-GCM derived from `HASH_HMAC_KEY` via RFC 5869 HKDF-SHA256 (`info = b"riverbend:pending_action:v1"`).**

* `PendingActionSealer` derives an isolated 32-byte AES-256-GCM key from `HASH_HMAC_KEY` (already provisioned in Secret Manager for both services).
* `propose_booking` seals `{name, dob}` with AAD `f"{pending_action_id}:{slot_id}"`, stores only the `v1.<base64url>` ciphertext in `PendingActionArgs.sealed_patient_payload`, and computes `args_hash` over canonical JSON containing the ciphertext (never plaintext PII).
* `propose_booking` returns `patient_readback` (`"<Full Name>, born <Month D, YYYY>"`) only in its tool response dict—never in `PendingAction.readback` or ADK session state. Note that `patient_readback` is not ephemeral in storage: ADK saves tool call arguments (which already contain `patient_name` and `patient_dob`) and tool responses in the session event history inside `agent_sessions`, which `docs/history/PLAN.md` §5.5 treats as a patient-data store under the same controls (AES-256 encryption at rest, IAM-only access, audit logging, and 30-day retention).
* `commit_pending_action` (and M7 direct button commits) unseal the payload immediately before calling `POST /v1/appointments`, verify AAD and `args_hash`, and clear `pending_action` upon completion.

## Operational Consequences

* **Impact of rotating `HASH_HMAC_KEY`:** Rotating `HASH_HMAC_KEY` invalidates any **in-flight pending bookings** (at most a 10-minute window); affected patients receive `pending_action_invalid` on confirm and simply re-propose their booking cleanly. This joins the existing `HASH_HMAC_KEY` rotation impacts (resetting active verification lockout windows and pending idempotency lookups) and is documented under "Rotating secrets" in `docs/ARCHITECTURE.md` (M11).


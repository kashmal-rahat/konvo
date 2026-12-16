# Riverbend Scheduling API Reference

Machine-readable specification: [openapi.yaml](openapi.yaml) (OpenAPI 3.1.0, generated directly from FastAPI + `riverbend_contracts` and drift-checked in CI).

## Required capabilities, mapped to our routes

The requirements list ten capabilities with example shapes; the exact routes are documented here. Each one exists. Where the shape differs, the reason is personal data in URLs or the AIP-136 custom-method style:

| Required capability | Example shape | Our route | Why it differs |
|---|---|---|---|
| List appointment types | `GET /appointment-types` | `GET /v1/appointment-types` | Same (versioned) |
| Availability for a type and date range | `GET /availability?type=&from=&to=` | `GET /v1/availability?type=&from=&to=` | Same; returns HMAC-signed `slot_id`s, the only thing a booking accepts |
| Book (captures name and date of birth) | `POST /appointments` | `POST /v1/appointments` | Same; body is `{slot_id, patient: {name, dob}}`, returns the confirmation code |
| Look up by id | `GET /appointments/{id}` | `GET /v1/appointments/{id}` | Same; needs the `X-Appointment-Token` that verification issues |
| Look up by confirmation code, or by name and date of birth | `GET /appointments?code=` | `POST /v1/appointments:search` with `{code}` or `{name, dob}` | A code, name or date of birth in a query string ends up in access logs and traces, so lookup is a POST with a JSON body. It is also the verification step: brute-force lockout applies and it returns the token |
| Reschedule (same type enforced server-side) | `PATCH /appointments/{id}` | `PATCH /v1/appointments/{id}` | Same; the schema has no `type_id`, a slot of another type returns `422 type_change_not_allowed`, and a database trigger blocks type changes |
| Cancel | `DELETE /appointments/{id}` | `POST /v1/appointments/{id}:cancel` | A cancelled appointment is kept (status `cancelled`) for audit and for lookup by code, so it is a state change, not a deletion (AIP-136 custom method) |
| Confirm | `POST /appointments/{id}/confirm` | `POST /v1/appointments/{id}:confirm` | Same operation in AIP-136 custom-method form |
| Insurance check | `GET /insurance?plan=` | `GET /v1/insurance?plan=` | Same; answers `accepted`, `not_accepted` or `ambiguous` with candidates |
| Clinic info and FAQs | `GET /clinic-info` | `GET /v1/clinic-info` | Same |

One route goes beyond the requirements: `POST /v1/appointments/{id}:replace` cancels an appointment and books one of another type in one transaction, so a patient changing type is never left with no appointment.

---

All business routes are versioned under `/v1`. All appointment timestamps are returned in the hospital's local timezone (`America/Denver`, RFC 3339 with offset `-07:00` MST or `-06:00` MDT). All error responses conform to **RFC 9457 (`application/problem+json`)**.

---

## Security, Privacy & Protocol Conventions

### Zero PII in URLs, Logs, and Traces
- Patient names, dates of birth, and confirmation codes **never** appear in URL paths or query strings.
- Patient lookup uses `POST /v1/appointments:search` with a JSON body rather than `GET` query parameters.
- All `/v1/*` responses include `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`.
- OpenTelemetry tracing propagates W3C `traceparent` and filters exported span attributes through a strict allow-list (excluding `url.query` and message bodies).

### Caller Authentication & Trusted Headers
- **Production / Cloud Run (`APP_ENV != "local"` or `K_SERVICE` set):** Every `/v1/*` endpoint requires `Authorization: Bearer <google-oidc-id-token>` issued by Google for `TRUSTED_GATEWAY_SA_EMAIL` with `email_verified: true` and matching `ID_TOKEN_AUDIENCE`. Failures return **`401 unauthenticated`** with `WWW-Authenticate: Bearer` (distinct from patient `403 verification_failed` so the agent never prompts a patient to re-verify on service-auth errors). Probes (`/health/live`, `/health/ready`) are exempt.
  - **Important Cloud Run header requirement:** The gateway **must** send its ID token in `Authorization: Bearer`, **not** in `X-Serverless-Authorization`. Cloud Run documents stripping the cryptographic signature from `X-Serverless-Authorization` before forwarding the request to the container, which causes in-container OIDC verification to fail.
- **Trusted Gateway Scoping Headers:** `X-Client-Ip-Hash` and `X-Session-Ref-Hash` (64-char lowercase hex domain-separated HMAC-SHA256 digests derived from `HASH_HMAC_KEY`) are honored **only** when the caller is an authenticated gateway service account (or explicitly enabled via `TRUST_LOCAL_GATEWAY_HEADERS=true` in `APP_ENV=local` without `K_SERVICE`). Untrusted callers' headers are silently ignored and derived from the socket peer IP prefix (IPv4 `/24`, IPv6 `/64`).
  - On all five mutating appointment routes (`POST /v1/appointments`, `PATCH /v1/appointments/{id}`, `:cancel`, `:confirm`, `:replace`), a trusted gateway **must** supply a valid `X-Session-Ref-Hash`; omitting it returns **`400 validation_error`** so distinct patient sessions never share a fallback idempotency scope.

### Patient Proof (`X-Appointment-Token`) & Brute-Force Lockout
- `POST /v1/appointments`, `POST /v1/appointments:search`, and `POST /v1/appointments/{id}:replace` mint an opaque, HMAC-signed, appointment-scoped `verification_token` (15-minute fixed TTL).
- Reading, rescheduling, cancelling, confirming, replacing, or querying scoped availability (`for_appointment_id`) requires that token in the `X-Appointment-Token` header.
- An expired token with a valid signature and matching appointment scope returns **`403 verification_expired`** (never incrementing lockout counters), distinct from **`403 verification_failed`**.
- `POST /v1/appointments:search` enforces server-side brute-force protection in `verification_attempts`: max **5 failures/hour** per normalized patient name or confirmation code hash, and **20 failures/hour** per `X-Client-Ip-Hash`, triggering a 15-minute lockout (`429 verification_locked` with `Retry-After`).

### Optimistic Concurrency (`ETag` / `If-Match`)
- Appointment responses include a strong RFC 9110 `ETag` (for example, `ETag: "1"`).
- `PATCH /v1/appointments/{id}`, `:cancel`, `:confirm`, and `:replace` require a matching strong `If-Match` header (wildcards `*` and weak `W/...` ETags are rejected with `412 precondition_failed`).

### Idempotent Mutations (`Idempotency-Key`)
- All five appointment mutation routes (`POST /v1/appointments`, `PATCH /v1/appointments/{id}`, `:cancel`, `:confirm`, `:replace`) require `Idempotency-Key` (1–128 printable ASCII characters; missing/blank returns `400 idempotency_key_required`).
- Keys are scoped to `(caller, session_ref_hash, route, key)` with a domain-separated HMAC `request_hash` check (`422 idempotency_key_reused` on payload mismatch).
- `in_progress` rows carry a **10-second lease** (`409 idempotency_in_progress` while active; crashed workers' leases can be taken over after expiry).
- On 5xx / unhandled errors, the `in_progress` row is deleted so immediate retries succeed cleanly.
- Completed successes store zero raw PII or bearer tokens and replay the appointment's **current state** plus a freshly minted `verification_token` (for book/`:replace`). Deterministic 4xx failures replay the stored RFC 9457 error.

---

## Endpoints

### Health Probes

| Method | Path | Success | Errors | Description |
|---|---|---|---|---|
| `GET` | `/health/live` | `200 HealthResponse` | — | Process liveness probe. |
| `GET` | `/health/ready` | `200 HealthResponse` | `503 service_unavailable` | Readiness probe verifying database connectivity. |

### Clinic Catalog, Insurance & Handoffs

| Method | Path | Success | Errors | Description |
|---|---|---|---|---|
| `GET` | `/v1/appointment-types` | `200 list[AppointmentType]` | `401` | Lists the 4 canonical outpatient appointment types (`new-patient` 60m, `follow-up` 30m, `annual-physical` 45m, `lab-work` 15m). |
| `GET` | `/v1/clinic-info` | `200 ClinicInfoResponse` | `401` | Returns hospital address, phone, directions, parking, transit, office hours, holiday closed dates, and FAQs. |
| `GET` | `/v1/insurance?plan=<str>` | `200 InsuranceCheckResponse` | `401`, `422` | Deterministically classifies a plan as `accepted`, `ambiguous` (with grounded `candidates`, e.g., bare `BCBS`, `Blue Cross`, `Medicaid`, `Medicare Advantage`, `Aetna PPO`), or `not_accepted`. |
| `POST` | `/v1/handoffs` | `201 HandoffResponse` | `400`, `401`, `422` | Records a staff handoff request (`{reason, conversation_ref?}`) and returns clinic phone and office-hours summary. |

### Availability

| Method | Path | Success | Errors | Description |
|---|---|---|---|---|
| `GET` | `/v1/availability` | `200 AvailabilityResponse` | `401`, `403`, `422` | Returns per-day summaries (`days`), a time-spread (or `preferred_time`-ranked) page of HMAC-signed open slots (`slots`), and an HMAC-signed `next_cursor`. |

**Query Parameters:**
- `type` *(required)*: `new-patient` \| `follow-up` \| `annual-physical` \| `lab-work`
- `from`, `to` *(required)*: `YYYY-MM-DD` local dates (`today <= from <= to`, max 31-day span, `to` at most 60 days after today; the window is set by `MAX_BOOKING_HORIZON_DAYS`)
- `time_from`, `time_to`, `preferred_time` *(optional)*: local wall-clock `HH:MM`
- `limit` *(optional)*: `1..20` (default `6`)
- `cursor` *(optional)*: opaque HMAC-signed cursor bound to exact query parameters
- `for_appointment_id` *(optional UUID)*: ignores that appointment's own booking and binds returned `slot_id`s to it; **requires** that appointment's `X-Appointment-Token` header (`403` if missing/invalid/expired).

### Appointments (AIP-136 Custom Methods)

| Method | Path | Required Headers | Request Body | Success | Errors |
|---|---|---|---|---|---|
| `POST` | `/v1/appointments` | `Idempotency-Key` *(+ `X-Session-Ref-Hash` from trusted gateway)* | `{slot_id, patient: {name, dob}}` | `201 AppointmentWithToken` + `ETag`, `Location` | `400`, `401`, `403`, `409`, `422` |
| `POST` | `/v1/appointments:search` | *(optional `X-Client-Ip-Hash`)* | `{code}` **or** `{name, dob, include_recent?}` | `200 SearchAppointmentsResponse` | `400`, `401`, `422`, `429`, `503` |
| `GET` | `/v1/appointments/{appointment_id}` | `X-Appointment-Token` | — | `200 AppointmentResponse` + `ETag` | `401`, `403`, `404`, `422` |
| `PATCH` | `/v1/appointments/{appointment_id}` | `X-Appointment-Token`, `If-Match`, `Idempotency-Key` *(+ `X-Session-Ref-Hash`)* | `{slot_id}` *(same type only; `type_id` forbidden)* | `200 AppointmentResponse` + `ETag` | `400`, `401`, `403`, `404`, `409`, `412`, `422` |
| `POST` | `/v1/appointments/{appointment_id}:cancel` | `X-Appointment-Token`, `If-Match`, `Idempotency-Key` *(+ `X-Session-Ref-Hash`)* | — | `200 AppointmentResponse` + `ETag` | `400`, `401`, `403`, `404`, `409`, `412`, `422` |
| `POST` | `/v1/appointments/{appointment_id}:confirm` | `X-Appointment-Token`, `If-Match`, `Idempotency-Key` *(+ `X-Session-Ref-Hash`)* | — | `200 AppointmentResponse` + `ETag` | `400`, `401`, `403`, `404`, `409`, `412`, `422` |
| `POST` | `/v1/appointments/{appointment_id}:replace` | `X-Appointment-Token`, `If-Match`, `Idempotency-Key` *(+ `X-Session-Ref-Hash`)* | `{slot_id}` *(any appointment type)* | `200 ReplaceAppointmentResponse` + `ETag`, `Location` | `400`, `401`, `403`, `404`, `409`, `412`, `422` |

**Appointment State & Rule Highlights:**
- **Immutable type on reschedule:** `PATCH` rejects extra `type_id` fields (`422 validation_error`) and rejects a `slot_id` of a different type (`422 type_change_not_allowed`); a PostgreSQL `BEFORE UPDATE` trigger also blocks `type_id` mutation. Use `:replace` to atomically cancel and book a new appointment type with a new confirmation code.
- **Reschedule resets confirmation:** `confirmed` → `booked` on `PATCH`, preserving `id` and `confirmation_code`.
- **Search behavior:** `{code}` returns the appointment regardless of status or date (flagged `status` and `is_past`). `{name, dob}` returns upcoming non-cancelled appointments by default, plus recent past/cancelled appointments when `include_recent: true`.

---

## Conversation Gateway (Web Chat API)

The public `conversation-gateway` serves the embeddable widget and browser chat endpoints on the same origin. All state-changing `/v1/chat/*` requests enforce `Origin` CSRF verification and use an `HttpOnly; Secure; SameSite=Lax; __Host-riverbend_session` signed browser session cookie (no `Max-Age`, 15-minute server-side sliding idle timeout).

| Method | Path | Request Body | Success | Errors |
|---|---|---|---|---|
| `POST` | `/v1/chat/sessions` | Optional `{access_code}` (`ChatSessionCreateRequest`, 1–64 chars, `extra="forbid"`, max 4 KiB body) | `201 ChatSessionResponse` + `Set-Cookie` | `403`, `413`, `422`, `429` |
| `GET` | `/v1/chat/sessions/current/history` | — | `200 ChatHistoryResponse` (DOBs redacted, codes masked to last 4) | `401` |
| `POST` | `/v1/chat/sessions/current/messages` | `{text}` **or** `{event: "confirm"\|"decline", pending_action_id}` | `200 text/event-stream` (`token`, `slots`, `pending_action`, `handoff`, `done`, `error`) | `401`, `403`, `409`, `422`, `429` |
| `POST` | `/v1/chat/sessions/current:end` | — | `200 {"session_active": false}` + cookie cleared | `403` |

### Streaming SSE `done` Event (`ChatDoneSsePayload`)
- Every turn (typed text, Confirm/Decline buttons, timeout, degraded fallback, and `session_expired`) terminates with `event: done` carrying `{degraded: bool, pending_active: bool, banner?: str, outcome?: object}`.
- `pending_active` is computed from persisted session state **after** all turn state updates (including stale-proposal clearing at the end of any typed turn that neither commits nor creates a new pending action). When `pending_active` is `false`, the widget removes any displayed confirmation card.

### Shared Chat Access Code Gate (`POST /v1/chat/sessions`)
- Controlled by `CHAT_ACCESS_MODE` (`required` by default in code; `disabled` must be set explicitly, e.g., local Compose). Outside `APP_ENV=local` or on Cloud Run (`K_SERVICE`), `CHAT_ACCESS_CODE` must be at least 12 characters after normalisation or the gateway refuses to start and fails `/health/ready`.
- **Check order:** `Origin` CSRF → per-IP session-creation rate limit → per-IP access-code lockout → access-code verification → session creation.
- **Normalisation & comparison:** both input and configured secret are trimmed, stripped of `-` and whitespace, uppercased, and mapped for Crockford look-alikes (`I`/`L` → `1`, `O` → `0`), then compared via `hmac.compare_digest` over domain-separated `HMAC(subkey("access_code"), value)`.
- **No body or empty `access_code`:** returns **`403 access_code_required`** and is **not** counted toward lockout (allowing the widget to probe cleanly on page load).
- **Non-empty wrong `access_code`:** returns **`403 access_code_invalid`** (never a `verification_*` code) and counts toward lockout.
- **Brute-force lockout:** after **5 wrong codes** per client-IP hash within **15 minutes**, all attempts from that IP hash (even the right code) return **`429 rate_limited`** with `Retry-After` until the 15-minute lockout expires (monotonic clock, per instance).
- **Oversized request body (`> 4 KiB`):** rejected before full buffering with **`413`** `application/problem+json` (`code="validation_error"`) without echoing the payload.
- **Invalid/oversized payload (`> 64` chars, extra fields, malformed JSON):** returns **`422 validation_error`** without echoing the submitted code.
- **`disabled` mode:** the request body is optional and ignored.

### Voice Call Routes (behind `VOICE_ENABLED`)

When `VOICE_ENABLED=true`, the gateway exposes voice capability discovery and a WebSocket voice call endpoint sharing the browser session cookie, Origin CSRF checks, per-IP rate limiter, and per-session row lease lock with web chat.

| Method / Protocol | Path | Auth / Checks | Success | Refusals |
|---|---|---|---|---|
| `GET` | `/v1/voice/config` | None (no session required) | `200 {"enabled": bool}` (`Cache-Control: no-store`) | — |
| `WS` (`GET` upgrade) | `/v1/chat/sessions/current/voice` | `VOICE_ENABLED`, `Origin` (`ws`→`http`, `wss`→`https`, `X-Forwarded-Proto`), active session cookie, IP rate limit, instance concurrency cap, session lease (2 s wait), rolling 24 h `voice_calls` limits, pipeline startup (15 s budget) | Accepted WebSocket, initial `ready` frame | Pre-accept close (`1008` / HTTP 403) for disabled voice or disallowed Origin; post-accept `error` JSON frame + close code below |

#### Binary Audio Frames
- **Widget → Gateway:** raw 16 kHz PCM16LE mono frames (normally 2,048 bytes / 64 ms; rejected with `4400` if > 6,400 bytes, odd byte length, or exceeding 1.5× real-time beyond a 5 s burst).
- **Gateway → Widget:** 4-byte little-endian unsigned `reply_id` header followed by 24 kHz PCM16LE mono audio bytes.

#### Widget → Gateway JSON Messages (max 1,024 UTF-8 bytes)

| `type` | Fields | Meaning |
|---|---|---|
| `playback_done` | `reply_id` (positive int) | All audio for `reply_id` finished playing out of the speaker. |
| `latency` | `reply_id` (positive int), `ms` (finite number) | Browser-measured end-of-speech to first-audio latency (logged only when `0 <= ms <= 60000`). |
| `end` | *(none)* | Caller ended the call (gateway drains up to 15 s for any in-flight write `outcome` before closing `1000`). |

#### Gateway → Widget JSON Messages

| `type` | Fields | Meaning |
|---|---|---|
| `ready` | `max_seconds` | Call accepted; audio may now be streamed up to `max_seconds`. |
| `state` | `state` (`listening` \| `thinking` \| `working` \| `speaking`) | Current call activity state. |
| `caller_caption` | `text`, `final` | Interim (replaces previous) or final caller transcript caption. |
| `agent_caption` | `reply_id`, `text`, `final` | Incremental or final redacted agent caption linked to `reply_id`. |
| `reply_end` | `reply_id` | All audio chunks for uncut `reply_id` have been sent. |
| `clear` | *(none)* | Stop playback immediately and drop queued audio. |
| `proposal` | `summary` | Pending confirmation summary (`PendingActionSummary` shape). |
| `outcome` | `outcome` | Deterministic commit outcome (SSE `done.outcome` shape plus redacted `message`). |
| `ending` | `reason` | Graceful teardown started (`caller_ended`, `disconnected`, `silence`, `time_limit`, `turn_limit`, `session_ended`, `lease_lost`, `slow_client`, `error`). |
| `error` | `code`, `message` | Patient-facing refusal or protocol error sent immediately before closing. |

#### WebSocket Close Codes

| Close Code | `error.code` | Meaning |
|---|---|---|
| `1000` | *(none)* | Normal call end. |
| `4400` | `invalid_message` | Oversized/odd binary frame, invalid/oversized JSON, unknown message type, or upstream audio flood. |
| `4401` | `session_expired` | Missing/invalid/expired chat session cookie, or session ended in another tab mid-call. |
| `4408` | `rate_limited` | Per-IP message rate limit exceeded. |
| `4409` | `turn_in_progress` | Session lease is already held by another chat turn or voice call. |
| `4429` | `voice_limit_reached` | Rolling 24-hour per-session or total voice call/minute cap reached. |
| `4503` | `voice_busy` | Gateway instance reached `VOICE_MAX_CALLS_PER_INSTANCE` (default 4) concurrent calls. |
| `1011` | `voice_unavailable` | Voice runtime unavailable, phrase bank/pipeline startup failed or timed out, lease lost, or internal error. |

---

## RFC 9457 Error Codes

Every error response uses `Content-Type: application/problem+json`:

```json
{
  "type": "/problems/slot_unavailable",
  "title": "Slot unavailable",
  "status": 409,
  "detail": "The requested time slot overlaps an existing appointment.",
  "code": "slot_unavailable",
  "instance": "/v1/appointments",
  "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736"
}
```

| HTTP Status | `code` | Meaning |
|---|---|---|
| `400` | `idempotency_key_required` | Missing or empty `Idempotency-Key` header on a mutating route. |
| `400` | `validation_error` | Unparseable HTTP request body or missing `X-Session-Ref-Hash` from trusted gateway on a mutating route. |
| `401` | `unauthenticated` | Missing or invalid service-to-service gateway OIDC ID token (`WWW-Authenticate: Bearer`). |
| `403` | `verification_failed` | Missing, invalid, or wrong-scope patient `X-Appointment-Token`. |
| `403` | `verification_expired` | Valid `X-Appointment-Token` passed its 15-min TTL (does **not** increment lockout). |
| `403` | `access_code_required` | Shared chat access code missing/empty on `POST /v1/chat/sessions` (not counted toward lockout). |
| `403` | `access_code_invalid` | Shared chat access code did not match on `POST /v1/chat/sessions` (counted toward lockout). |
| `404` | `appointment_not_found` | Requested appointment ID does not exist. |
| `404` | `not_found` | Unmatched HTTP route. |
| `405` | `method_not_allowed` | HTTP method not allowed for this route (includes RFC 9110 `Allow` header). |
| `409` | `slot_unavailable` | Double-booking conflict on the clinic resource (`EXCLUDE USING gist`). |
| `409` | `patient_conflict` | Patient already has an overlapping non-cancelled appointment. |
| `409` | `invalid_state` | Invalid lifecycle transition (e.g., modifying past/cancelled or confirming non-booked). |
| `409` | `idempotency_in_progress` | Another request with the same `Idempotency-Key` currently holds an active 10 s lease (or lease was lost). |
| `412` | `precondition_failed` | Missing, invalid, weak, wildcard, or stale `If-Match` ETag. |
| `422` | `slot_in_past` | Slot start time is in the past or equal to current time. |
| `422` | `insufficient_lead_time` | Slot is in the future but inside the 60-minute minimum booking lead time. |
| `422` | `outside_office_hours` | Slot starts/ends outside clinic office hours or off the 15-minute grid. |
| `422` | `clinic_closed` | Clinic is closed on the requested date (Sunday or holiday in `closedDates`). |
| `422` | `type_change_not_allowed` | Reschedule attempted to change appointment type; cancel and book anew (or use `:replace`). |
| `422` | `slot_scope_mismatch` | Scoped `slot_id` used for plain booking or a different appointment ID. |
| `422` | `invalid_slot_id` | Malformed or forged `slot_id` signature. |
| `422` | `slot_expired` | Signed `slot_id` passed its 15-minute validity window. |
| `422` | `idempotency_key_reused` | `Idempotency-Key` reused with a different request payload or `If-Match` version. |
| `422` | `invalid_date_range` | Inverted range, span > 31 days, or date beyond the booking window (60 days by default, `MAX_BOOKING_HORIZON_DAYS`). |
| `422` | `validation_error` | Schema/input validation failure (includes non-PII `errors[]` list). |
| `429` | `verification_locked` | Brute-force lockout active (includes `Retry-After` header). |
| `429` | `rate_limited` | Gateway per-IP rate limit or 15-minute access-code lockout active (includes `Retry-After`). |
| `503` | `service_unavailable` | Readiness dependency unhealthy or verification lock temporarily busy (`Retry-After`). |
| `500` | `internal_error` | Unhandled server error or exhausted confirmation-code retries (never exposes stack traces). |


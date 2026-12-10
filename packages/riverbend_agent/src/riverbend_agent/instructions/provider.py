"""Dynamic InstructionProvider composing core.md, channel profile, and Denver calendar context."""

from __future__ import annotations

import hashlib
from datetime import date, datetime, time, timedelta
from importlib import resources
from zoneinfo import ZoneInfo

from google.adk.agents.readonly_context import ReadonlyContext
from opentelemetry import trace

from riverbend_agent.clock import Clock
from riverbend_agent.state import (
    ReadableState,
    get_temp_medical_advice_refusal,
    read_session_state,
)
from riverbend_contracts import DEFAULT_BOOKING_HORIZON_DAYS, Channel

_DEFAULT_TIME_ZONE = "America/Denver"


def _load_instruction_file(*parts: str) -> str:
    root = resources.files("riverbend_agent.instructions")
    target = root
    for part in parts:
        target = target.joinpath(part)
    return target.read_text(encoding="utf-8").strip()


def _format_local_day(day: date, time_zone: ZoneInfo) -> str:
    # Anchor at local noon so DST transition days (02:00 switch) reflect the day's zone.
    noon_local = datetime.combine(day, time(12, 0), tzinfo=time_zone)
    return f"{noon_local.strftime('%a')} {day.isoformat()} ({noon_local.tzname() or ''})"


def format_denver_calendar(
    now: datetime,
    *,
    time_zone: ZoneInfo,
    booking_horizon_days: int = DEFAULT_BOOKING_HORIZON_DAYS,
) -> list[str]:
    """List every clinic-local date in the booking window (today through today + horizon).

    The last date matches scheduling-api's own check (``today + max_horizon_days`` is still
    bookable), so a date missing from this list really is past the booking window.
    """
    today_local = now.astimezone(time_zone).date()
    return [
        _format_local_day(today_local + timedelta(days=offset), time_zone)
        for offset in range(booking_horizon_days + 1)
    ]


class InstructionProvider:
    """ADK InstructionProvider callable injecting time, booking-window calendar, and state."""

    def __init__(
        self,
        *,
        channel: Channel,
        clock: Clock,
        time_zone: str = _DEFAULT_TIME_ZONE,
        booking_horizon_days: int = DEFAULT_BOOKING_HORIZON_DAYS,
    ) -> None:
        if booking_horizon_days < 1:
            msg = "booking_horizon_days must be at least 1."
            raise ValueError(msg)
        self._channel = channel
        self._booking_horizon_days = booking_horizon_days
        self._clock = clock
        self._time_zone_name = time_zone
        self._time_zone = ZoneInfo(time_zone)

        core_text = _load_instruction_file("core.md")
        channel_text = _load_instruction_file("channel", f"{channel.value}.md")
        self._base_instruction = f"{core_text}\n\n{channel_text}"
        self._instruction_hash = hashlib.sha256(self._base_instruction.encode("utf-8")).hexdigest()

    @property
    def channel(self) -> Channel:
        """Return the configured channel profile."""
        return self._channel

    @property
    def instruction_hash(self) -> str:
        """Return the deterministic SHA-256 digest of the base instruction files."""
        return self._instruction_hash

    @property
    def base_instruction(self) -> str:
        """Return the static composed base instruction (core.md + channel profile)."""
        return self._base_instruction

    def render_context(
        self,
        state: ReadableState | None,
        *,
        refusal_directive: str | None = None,
    ) -> str:
        """Build the dynamic per-turn context block from clinic time, calendar, and state."""
        resolved_state: ReadableState = state if state is not None else {}
        now = self._clock.now()
        local_now = now.astimezone(self._time_zone)
        weekday = local_now.strftime("%a")
        tz_abbr = local_now.tzname() or ""
        current_str = (
            f"{weekday} {local_now.strftime('%Y-%m-%d %H:%M')} {tz_abbr} ({self._time_zone_name})"
        )

        calendar_lines = format_denver_calendar(
            now, time_zone=self._time_zone, booking_horizon_days=self._booking_horizon_days
        )
        session_state = read_session_state(resolved_state)
        is_verified = session_state.has_active_verification(now)

        context_lines = [
            "## Dynamic Turn Context",
            f"- current_clinic_time: {current_str}",
            f"- patient_verified: {'true' if is_verified else 'false'}",
            f"- instruction_hash: {self._instruction_hash[:12]}",
        ]

        pending = session_state.pending_action
        if pending is not None and not pending.is_expired(now):
            context_lines.append(
                f"- active_pending_action: id={pending.pending_action_id} "
                f"type={pending.action_type.value}"
            )
        else:
            context_lines.append("- active_pending_action: none")

        outcome = session_state.last_action_outcome
        if outcome is not None:
            code_note = f" (code ending {outcome.code_last4})" if outcome.code_last4 else ""
            context_lines.append(
                f"- last_action_outcome: [{outcome.status}] {outcome.summary}{code_note}"
            )

        directive = (
            refusal_directive
            if refusal_directive is not None
            else get_temp_medical_advice_refusal(resolved_state)
        )
        if directive is not None:
            context_lines.append(f"- MANDATORY_TURN_DIRECTIVE: {directive}")

        first_day, last_day = calendar_lines[0], calendar_lines[-1]
        context_lines.append(
            f"- booking_window: {first_day.rsplit(' (', 1)[0]} through "
            f"{last_day.rsplit(' (', 1)[0]} ({self._booking_horizon_days} days ahead)"
        )
        context_lines.append(f"- last_bookable_date: {last_day}")
        context_lines.append("- booking_window_calendar:")
        context_lines.extend(f"  - {day_line}" for day_line in calendar_lines)

        return "\n".join(context_lines)

    def __call__(self, ctx: ReadonlyContext) -> str:
        """Build the per-turn system instruction and attach instruction_hash to active OTel span."""
        span = trace.get_current_span()
        if span.is_recording():
            span.set_attribute("riverbend.instruction_hash", self._instruction_hash)
        return f"{self._base_instruction}\n\n{self.render_context(ctx.state)}"

"""Dynamic InstructionProvider composing core.md, channel profile, and Denver calendar context."""

from __future__ import annotations

import hashlib
from datetime import datetime, time, timedelta
from importlib import resources
from zoneinfo import ZoneInfo

from google.adk.agents.readonly_context import ReadonlyContext
from opentelemetry import trace

from riverbend_agent.clock import Clock
from riverbend_agent.state import (
    get_temp_medical_advice_refusal,
    read_session_state,
)
from riverbend_contracts import Channel

_CALENDAR_DAYS = 21
_DEFAULT_TIME_ZONE = "America/Denver"


def _load_instruction_file(*parts: str) -> str:
    root = resources.files("riverbend_agent.instructions")
    target = root
    for part in parts:
        target = target.joinpath(part)
    return target.read_text(encoding="utf-8").strip()


def format_denver_calendar(now: datetime, *, time_zone: ZoneInfo) -> list[str]:
    """Generate an exact 21-day clinic-local calendar resilient to DST transitions."""
    today_local = now.astimezone(time_zone).date()
    lines: list[str] = []
    for offset in range(_CALENDAR_DAYS):
        day = today_local + timedelta(days=offset)
        # Anchor at local noon so DST transition days (02:00 switch) reflect the day's zone.
        noon_local = datetime.combine(day, time(12, 0), tzinfo=time_zone)
        weekday = noon_local.strftime("%a")
        tz_abbr = noon_local.tzname() or ""
        lines.append(f"{weekday} {day.isoformat()} ({tz_abbr})")
    return lines


class InstructionProvider:
    """ADK InstructionProvider callable injecting time, 21-day calendar, and non-PII state."""

    def __init__(
        self,
        *,
        channel: Channel,
        clock: Clock,
        time_zone: str = _DEFAULT_TIME_ZONE,
    ) -> None:
        self._channel = channel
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

    def __call__(self, ctx: ReadonlyContext) -> str:
        """Build the per-turn system instruction and attach instruction_hash to active OTel span."""
        span = trace.get_current_span()
        if span.is_recording():
            span.set_attribute("riverbend.instruction_hash", self._instruction_hash)

        now = self._clock.now()
        local_now = now.astimezone(self._time_zone)
        weekday = local_now.strftime("%a")
        tz_abbr = local_now.tzname() or ""
        current_str = (
            f"{weekday} {local_now.strftime('%Y-%m-%d %H:%M')} {tz_abbr} ({self._time_zone_name})"
        )

        calendar_lines = format_denver_calendar(now, time_zone=self._time_zone)
        session_state = read_session_state(ctx.state)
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

        refusal_directive = get_temp_medical_advice_refusal(ctx.state)
        if refusal_directive is not None:
            context_lines.append(f"- MANDATORY_TURN_DIRECTIVE: {refusal_directive}")

        context_lines.append("- next_21_days_calendar:")
        context_lines.extend(f"  - {day_line}" for day_line in calendar_lines)

        return f"{self._base_instruction}\n\n" + "\n".join(context_lines)

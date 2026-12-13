"""Per-call voice screening wrapper sharing one task per exact text across gate and ingress."""

from __future__ import annotations

import asyncio
import contextlib
import time

import structlog

from riverbend_agent.policy.screening import (
    ModelArmorScreener,
    SafetyClassifier,
    ScreeningResult,
    screen_user_input,
)

logger = structlog.get_logger(__name__)


class VoiceTurnScreener:
    """One per call, shared by VoiceTurnGate and the held-turn wrapper (V3.1).

    Each exact caller text is screened at most once; cancelling a waiter does not cancel
    the shared screening task, while ``aclose()`` at call end cancels and awaits all tasks.
    """

    def __init__(
        self,
        *,
        classifier: SafetyClassifier,
        model_armor: ModelArmorScreener,
        budget_seconds: float,
    ) -> None:
        self._classifier = classifier
        self._model_armor = model_armor
        self._budget_seconds = budget_seconds
        self._tasks: dict[str, asyncio.Task[ScreeningResult]] = {}

    async def _run_screen(self, text: str) -> ScreeningResult:
        started_at = time.monotonic()
        result = await screen_user_input(
            text,
            classifier=self._classifier,
            model_armor=self._model_armor,
            is_structured_button_event=False,
            budget_seconds=self._budget_seconds,
        )
        logger.info(
            "voice_screening_latency",
            duration_ms=round(max(0.0, (time.monotonic() - started_at) * 1000.0), 1),
            action=result.action.value,
            tier=result.tier,
            classifier_failed_open=result.classifier_failed_open,
            model_armor_failed_open=result.model_armor_failed_open,
        )
        return result

    async def screen(self, text: str) -> ScreeningResult:
        """Screen ``text`` once per call and return its ScreeningResult."""
        task = self._tasks.get(text)
        if task is None or task.cancelled():
            task = asyncio.create_task(self._run_screen(text))
            self._tasks[text] = task
        return await asyncio.shield(task)

    async def aclose(self) -> None:
        """Cancel and await all running screening tasks when the call ends."""
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

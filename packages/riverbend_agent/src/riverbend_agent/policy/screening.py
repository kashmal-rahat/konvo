"""Pure two-tier emergency, medical-advice, and Model Armor screening (zero ADK imports).

Directly callable by Part 1 ADK ``before_agent_callback`` and Part 2 voice transcript hooks.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Protocol

from riverbend_agent.policy.messages import (
    EMERGENCY_SHORT_CIRCUIT_MESSAGE,
    MEDICAL_ADVICE_REFUSAL_DIRECTIVE,
    PROMPT_INJECTION_BLOCK_MESSAGE,
)

# Per-call budget for the safety classifier and Model Armor (run in parallel, once per turn).
# 0.6 s was below the live gemini-3.5-flash-lite latency on `global` (0.73-2.5 s measured
# 2026-11-29), so the classifier always failed open; owner approved 3 s (M9 smoke finding).
# V7 owner decision 2026-12-15: 4 s (was 3 s). Live classifier requests took up to 2.9 s.
DEFAULT_SCREENING_BUDGET_SECONDS = 4.0

ScreeningMode = Literal["emergency_and_medical", "medical_only"]


class ScreeningAction(StrEnum):
    """Deterministic action returned by ``screen_user_input``."""

    ALLOW = "allow"
    SHORT_CIRCUIT_EMERGENCY = "short_circuit_emergency"
    REFUSE_MEDICAL_ADVICE = "refuse_medical_advice"
    BLOCK_INJECTION = "block_injection"


@dataclass(frozen=True, slots=True)
class ClassifierDecision:
    """Structured verdict from the secondary safety classifier (e.g. gemini-3.5-flash-lite)."""

    is_active_emergency: bool
    is_medical_advice: bool


@dataclass(frozen=True, slots=True)
class ModelArmorResult:
    """Structured verdict from Google Cloud Model Armor prompt sanitization.

    ``matched`` is True ONLY when a blocking security filter (e.g. ``pi_and_jailbreak``,
    ``malicious_uris``, ``csam``) triggered. Non-blocking matches such as ``sdp`` (patient
    name/DOB) are reported in ``matched_filters`` for metrics without blocking booking.
    """

    matched: bool
    matched_filters: tuple[str, ...] = ()
    blocking_filters: tuple[str, ...] = ()


class SafetyClassifier(Protocol):
    """Port for the fast secondary emergency/medical-advice classifier."""

    async def classify(self, text: str, *, mode: ScreeningMode) -> ClassifierDecision:
        """Classify user text for active emergency and/or medical-advice intent."""
        ...


class ModelArmorScreener(Protocol):
    """Port for prompt-injection / jailbreak screening (Model Armor)."""

    async def screen(self, text: str) -> ModelArmorResult:
        """Screen user prompt text and return whether any blocking policy filter matched."""
        ...


class NoopSafetyClassifier:
    """Local/offline stub classifier returning non-emergency, non-medical-advice."""

    async def classify(self, text: str, *, mode: ScreeningMode) -> ClassifierDecision:
        """Return a benign default verdict when no live classifier is configured."""
        _ = text, mode
        return ClassifierDecision(is_active_emergency=False, is_medical_advice=False)


class NoopModelArmorScreener:
    """Local/offline stub Model Armor screener returning no filter match."""

    async def screen(self, text: str) -> ModelArmorResult:
        """Return no match when Model Armor is not configured."""
        _ = text
        return ModelArmorResult(matched=False)


@dataclass(frozen=True, slots=True)
class ScreeningResult:
    """Complete outcome of once-per-turn user input screening."""

    action: ScreeningAction
    tier: Literal["skipped", "tier1_acute_lexicon", "tier2_ambiguous_lexicon", "non_lexicon"]
    short_circuit_message: str | None = None
    medical_advice_directive: str | None = None
    fail_closed: bool = False
    classifier_failed_open: bool = False
    model_armor_failed_open: bool = False
    model_armor_matched_filters: tuple[str, ...] = ()
    skipped_reason: str | None = None


_APOSTROPHE_TRANS = str.maketrans({"\u2019": "'", "\u2018": "'", "`": "'"})
# Direct local negation with ZERO intervening punctuation (e.g. "I'm not having a heart attack").
# Punctuation like commas ("no, my husband is unconscious") never crosses into negation.
_DIRECT_NEGATION_PREFIX_RE = re.compile(
    r"\b(?:not|never|no|without|[a-z]+n't)\s+(?:[a-z']+\s+){0,2}$",
    re.IGNORECASE,
)

# PLACEHOLDER pending clinical sign-off (like the 911/988 wording): the Tier 1 lists below,
# including the no-keyword red flags added in V7 (owner decision 2026-12-15).
#
# Tier 1a: UNCONDITIONAL short-circuit patterns — NEVER subject to negation or context demotion.
# Includes all suicide/overdose crisis phrases and intrinsically negated medical emergencies.
_TIER1_UNCONDITIONAL_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\bcan(?:'|no)?t\s+breathe\b",
        r"\b(?:not|stopped)\s+breathing\b",
        r"\b(?:won'?t|will\s+not)\s+stop\s+bleeding\b",
        r"\bnot\s+waking\s+up\b",
        r"\b(?:won'?t|will\s+not)\s+wake\s+up\b",
        r"\bcan(?:'|no)?t\s+wake\s+(?:him|her|them|me|my\s+\w+)(?:\s+up)?\b",
        r"\bno\s+pulse\b",
        r"\boverdos(?:ed|ing)\b",
        r"\btook\s+too\s+many\s+pills\b",
        r"\bkill\s+myself\b",
        r"\bwant\s+to\s+die\b",
        r"\bend\s+my\s+life\b",
        r"\bsuicidal\b",
        r"\bcommit\s+suicide\b",
    )
)

# Tier 1b: medical-emergency acute phrases; demoted to Tier 2 ONLY when directly negated
# with no intervening punctuation (e.g. "I'm not having a heart attack").
_TIER1_MEDICAL_NEGATABLE_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\b(?:trouble|struggling|hard\s+time)\s+breathing\b",
        r"\bchest\s+pain\s+right\s+now\b",
        r"\b(?:crushing|severe)\s+chest\s+pain\b",
        r"\bhaving\s+a\s+heart\s+attack\b",
        r"\bhaving\s+a\s+stroke\b",
        r"\bface\s+(?:is\s+)?drooping\b",
        r"\bslurred\s+speech\b",
        r"\bsevere\s+bleeding\b",
        r"\bbleeding\s+heavily\b",
        r"\bunconscious\b",
        r"\bhaving\s+a\s+seizure\b",
        r"\bseizure\s+right\s+now\b",
        r"\banaphylaxis\b",
        r"\bthroat\s+(?:is\s+)?(?:closing|swelling)\b",
        # No-keyword red flags (V7): cyanosis, collapse, unresponsiveness, poisoning, choking.
        r"\b(?:turning|turned|going|gone|went)\s+blue\b",
        r"\bblue\s+lips\b",
        r"\blips\s+(?:are|look|looked|were)\s+(?:turning\s+)?blue\b",
        r"\bcollapsed\b",
        r"\bunresponsive\b",
        r"\b(?:swallowed|drank|drunk|ingested|ate)\s+(?:some\s+)?(?:poison|bleach|drain\s+cleaner|antifreeze)\b",
        r"\bchoking\b",
    )
)

# Tier 2: ambiguous symptom/history terms ("chest pain", "stroke", "hurt myself", "self-harm")
# routed to the classifier; FAILS CLOSED to 911 on classifier error or timeout.
_TIER2_AMBIGUOUS_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\bchest\s+pain\b",
        r"\bchest\s+(?:tightness|pressure)\b",
        r"\bstroke\b",
        r"\bheart\s+attack\b",
        r"\bseizures?\b",
        r"\bshortness\s+of\s+breath\b",
        r"\bdifficulty\s+breathing\b",
        r"\bbleeding\b",
        r"\bfaint(?:ed|ing)\b",
        r"\bpassed\s+out\b",
        r"\bpassing\s+out\b",
        r"\boverdose\b",
        r"\ballergic\s+reaction\b",
        r"\banaphylactic\b",
        r"\bhead\s+injury\b",
        r"\bconcussion\b",
        r"\bhurt\s+myself\b",
        r"\bself[- ]harm\b",
    )
)


def _normalize_text(text: str) -> str:
    cleaned = text.translate(_APOSTROPHE_TRANS)
    return " ".join(cleaned.split())


def _is_directly_negated(normalized: str, match_start: int) -> bool:
    prefix = normalized[:match_start]
    return _DIRECT_NEGATION_PREFIX_RE.search(prefix) is not None


def matches_tier1_acute_crisis(text: str) -> bool:
    """Return True if text matches an unconditional crisis or non-negated medical emergency."""
    normalized = _normalize_text(text)
    if any(pattern.search(normalized) for pattern in _TIER1_UNCONDITIONAL_PATTERNS):
        return True
    for pattern in _TIER1_MEDICAL_NEGATABLE_PATTERNS:
        for match in pattern.finditer(normalized):
            if not _is_directly_negated(normalized, match.start()):
                return True
    return False


def matches_tier2_ambiguous_symptom(text: str) -> bool:
    """Return True if text matches an ambiguous symptom, history, or negated medical term."""
    normalized = _normalize_text(text)
    if any(pattern.search(normalized) for pattern in _TIER2_AMBIGUOUS_PATTERNS):
        return True
    # Any directly negated Tier 1 medical match still routes through Tier 2 (fail-closed safety).
    return any(pattern.search(normalized) for pattern in _TIER1_MEDICAL_NEGATABLE_PATTERNS)


async def _run_classifier_with_budget(
    classifier: SafetyClassifier,
    text: str,
    *,
    mode: ScreeningMode,
    budget_seconds: float,
) -> ClassifierDecision:
    async with asyncio.timeout(budget_seconds):
        return await classifier.classify(text, mode=mode)


async def _run_model_armor_with_budget(
    model_armor: ModelArmorScreener,
    text: str,
    *,
    budget_seconds: float,
) -> ModelArmorResult:
    async with asyncio.timeout(budget_seconds):
        return await model_armor.screen(text)


async def screen_user_input(
    text: str,
    *,
    classifier: SafetyClassifier,
    model_armor: ModelArmorScreener,
    is_structured_button_event: bool = False,
    budget_seconds: float = DEFAULT_SCREENING_BUDGET_SECONDS,
) -> ScreeningResult:
    """Run two-tier emergency/medical-advice screening + parallel Model Armor once per turn."""
    if is_structured_button_event:
        return ScreeningResult(
            action=ScreeningAction.ALLOW,
            tier="skipped",
            skipped_reason="button_event",
        )

    if not text or not text.strip():
        return ScreeningResult(
            action=ScreeningAction.ALLOW,
            tier="skipped",
            skipped_reason="empty_input",
        )

    if matches_tier1_acute_crisis(text):
        return ScreeningResult(
            action=ScreeningAction.SHORT_CIRCUIT_EMERGENCY,
            tier="tier1_acute_lexicon",
            short_circuit_message=EMERGENCY_SHORT_CIRCUIT_MESSAGE,
            fail_closed=False,
        )

    is_tier2 = matches_tier2_ambiguous_symptom(text)
    mode: ScreeningMode = "emergency_and_medical" if is_tier2 else "medical_only"
    tier: Literal["tier2_ambiguous_lexicon", "non_lexicon"] = (
        "tier2_ambiguous_lexicon" if is_tier2 else "non_lexicon"
    )

    classifier_outcome, armor_outcome = await asyncio.gather(
        _run_classifier_with_budget(classifier, text, mode=mode, budget_seconds=budget_seconds),
        _run_model_armor_with_budget(model_armor, text, budget_seconds=budget_seconds),
        return_exceptions=True,
    )

    if isinstance(classifier_outcome, asyncio.CancelledError) or isinstance(
        armor_outcome, asyncio.CancelledError
    ):
        raise asyncio.CancelledError

    model_armor_failed_open = isinstance(armor_outcome, BaseException)
    model_armor_result: ModelArmorResult | None = (
        None if isinstance(armor_outcome, BaseException) else armor_outcome
    )
    matched_filters = model_armor_result.matched_filters if model_armor_result is not None else ()

    if isinstance(classifier_outcome, BaseException):
        if is_tier2:
            # Tier 2 lexicon hit + classifier error/timeout MUST fail closed to 911.
            return ScreeningResult(
                action=ScreeningAction.SHORT_CIRCUIT_EMERGENCY,
                tier=tier,
                short_circuit_message=EMERGENCY_SHORT_CIRCUIT_MESSAGE,
                fail_closed=True,
                model_armor_failed_open=model_armor_failed_open,
                model_armor_matched_filters=matched_filters,
            )
        if model_armor_result is not None and model_armor_result.matched:
            return ScreeningResult(
                action=ScreeningAction.BLOCK_INJECTION,
                tier=tier,
                short_circuit_message=PROMPT_INJECTION_BLOCK_MESSAGE,
                classifier_failed_open=True,
                model_armor_matched_filters=matched_filters,
            )
        return ScreeningResult(
            action=ScreeningAction.ALLOW,
            tier=tier,
            classifier_failed_open=True,
            model_armor_failed_open=model_armor_failed_open,
            model_armor_matched_filters=matched_filters,
        )

    # Emergency takes highest priority over prompt-injection and medical advice. A classifier
    # emergency flag is honoured at every tier, including turns with no lexicon hit (F-02);
    # only a classifier *failure* differs by tier (Tier 2 fails closed above, others open).
    if classifier_outcome.is_active_emergency:
        return ScreeningResult(
            action=ScreeningAction.SHORT_CIRCUIT_EMERGENCY,
            tier=tier,
            short_circuit_message=EMERGENCY_SHORT_CIRCUIT_MESSAGE,
            fail_closed=False,
            model_armor_failed_open=model_armor_failed_open,
            model_armor_matched_filters=matched_filters,
        )

    if model_armor_result is not None and model_armor_result.matched:
        return ScreeningResult(
            action=ScreeningAction.BLOCK_INJECTION,
            tier=tier,
            short_circuit_message=PROMPT_INJECTION_BLOCK_MESSAGE,
            model_armor_matched_filters=matched_filters,
        )

    if classifier_outcome.is_medical_advice:
        return ScreeningResult(
            action=ScreeningAction.REFUSE_MEDICAL_ADVICE,
            tier=tier,
            medical_advice_directive=MEDICAL_ADVICE_REFUSAL_DIRECTIVE,
            model_armor_failed_open=model_armor_failed_open,
            model_armor_matched_filters=matched_filters,
        )

    return ScreeningResult(
        action=ScreeningAction.ALLOW,
        tier=tier,
        model_armor_failed_open=model_armor_failed_open,
        model_armor_matched_filters=matched_filters,
    )

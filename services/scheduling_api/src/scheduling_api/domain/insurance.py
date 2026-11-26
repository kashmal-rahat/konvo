"""Deterministic, never-guessing insurance plan matcher grounded in seed data."""

from __future__ import annotations

import re
import unicodedata

from riverbend_contracts import InsuranceConfig, InsuranceStatus
from scheduling_api.domain.errors import ValidationDomainError
from scheduling_api.domain.models import InsuranceMatch

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_NOISE_WORDS = frozenset({"insurance", "plan"})


def _normalize_words(raw: str) -> frozenset[str]:
    decomposed = unicodedata.normalize("NFKD", raw)
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    cleaned = _NON_ALNUM_RE.sub(" ", stripped.casefold()).strip()
    return frozenset(tok for tok in cleaned.split() if tok not in _NOISE_WORDS)


# Curated word-set aliases (order-independent) mapping to canonical seed plan names.
# Plan-type suffixes like PPO/HMO/Part B and Medicare Advantage are deliberately NOT listed
# here so they never resolve as accepted outright.
_ACCEPTED_WORD_SETS: dict[frozenset[str], str] = {
    frozenset({"aetna"}): "Aetna",
    frozenset({"anthem"}): "Anthem Blue Cross Blue Shield",
    frozenset({"anthem", "bcbs"}): "Anthem Blue Cross Blue Shield",
    frozenset({"anthem", "blue", "cross"}): "Anthem Blue Cross Blue Shield",
    frozenset({"anthem", "blue", "shield"}): "Anthem Blue Cross Blue Shield",
    frozenset({"anthem", "blue", "cross", "shield"}): "Anthem Blue Cross Blue Shield",
    frozenset({"anthem", "blue", "cross", "and", "shield"}): "Anthem Blue Cross Blue Shield",
    frozenset({"anthem", "colorado"}): "Anthem Blue Cross Blue Shield",
    frozenset({"anthem", "blue", "cross", "shield", "of", "colorado"}): (
        "Anthem Blue Cross Blue Shield"
    ),
    frozenset({"cigna"}): "Cigna",
    frozenset({"cigna", "health"}): "Cigna",
    frozenset({"humana"}): "Humana",
    frozenset({"medicare"}): "Medicare",
    frozenset({"original", "medicare"}): "Medicare",
    frozenset({"traditional", "medicare"}): "Medicare",
    frozenset({"colorado", "medicaid"}): "Colorado Medicaid (Health First Colorado)",
    frozenset({"health", "first", "colorado"}): "Colorado Medicaid (Health First Colorado)",
    frozenset({"health", "first", "colorado", "medicaid"}): (
        "Colorado Medicaid (Health First Colorado)"
    ),
    frozenset({"co", "medicaid"}): "Colorado Medicaid (Health First Colorado)",
    frozenset({"unitedhealthcare"}): "UnitedHealthcare",
    frozenset({"united", "healthcare"}): "UnitedHealthcare",
    frozenset({"united", "health", "care"}): "UnitedHealthcare",
    frozenset({"united", "health"}): "UnitedHealthcare",
    frozenset({"uhc"}): "UnitedHealthcare",
}

# Explicit ambiguous word sets (bare regional/program names that must clarify before deciding).
_AMBIGUOUS_WORD_SETS: dict[frozenset[str], tuple[str, ...]] = {
    frozenset({"bcbs"}): ("Anthem Blue Cross Blue Shield",),
    frozenset({"blue", "cross"}): ("Anthem Blue Cross Blue Shield",),
    frozenset({"blue", "shield"}): ("Anthem Blue Cross Blue Shield",),
    frozenset({"blue", "cross", "shield"}): ("Anthem Blue Cross Blue Shield",),
    frozenset({"blue", "cross", "and", "shield"}): ("Anthem Blue Cross Blue Shield",),
    frozenset({"bluecross"}): ("Anthem Blue Cross Blue Shield",),
    frozenset({"blueshield"}): ("Anthem Blue Cross Blue Shield",),
    frozenset({"bluecross", "blueshield"}): ("Anthem Blue Cross Blue Shield",),
    frozenset({"medicaid"}): ("Colorado Medicaid (Health First Colorado)",),
    frozenset({"state", "medicaid"}): ("Colorado Medicaid (Health First Colorado)",),
    frozenset({"medicare", "advantage"}): ("Medicare",),
    frozenset({"medicare", "part", "c"}): ("Medicare",),
}

# Ordered carrier fallback rules evaluated before not_accepted.
# Private carriers precede generic Medicare/Medicaid so queries like "Aetna Medicare Advantage"
# and "UHC Medicare Advantage" surface the administering carrier's seed plan as the candidate.
_CARRIER_FALLBACK_RULES: tuple[tuple[frozenset[str], str], ...] = (
    (frozenset({"aetna"}), "Aetna"),
    (frozenset({"anthem"}), "Anthem Blue Cross Blue Shield"),
    (frozenset({"bcbs"}), "Anthem Blue Cross Blue Shield"),
    (frozenset({"blue", "cross"}), "Anthem Blue Cross Blue Shield"),
    (frozenset({"blue", "shield"}), "Anthem Blue Cross Blue Shield"),
    (frozenset({"bluecross"}), "Anthem Blue Cross Blue Shield"),
    (frozenset({"blueshield"}), "Anthem Blue Cross Blue Shield"),
    (frozenset({"cigna"}), "Cigna"),
    (frozenset({"humana"}), "Humana"),
    (frozenset({"unitedhealthcare"}), "UnitedHealthcare"),
    (frozenset({"uhc"}), "UnitedHealthcare"),
    (frozenset({"united", "healthcare"}), "UnitedHealthcare"),
    (frozenset({"united", "health", "care"}), "UnitedHealthcare"),
    (frozenset({"united", "health"}), "UnitedHealthcare"),
    (frozenset({"health", "first", "colorado"}), "Colorado Medicaid (Health First Colorado)"),
    (frozenset({"medicaid"}), "Colorado Medicaid (Health First Colorado)"),
    (frozenset({"medicare"}), "Medicare"),
)


def match_insurance_plan(query: str, config: InsuranceConfig) -> InsuranceMatch:
    """Match a user-supplied insurance plan query deterministically against seed data."""
    words = _normalize_words(query)
    if not words:
        raise ValidationDomainError("Insurance plan name must not be empty.")

    accepted_by_words = {_normalize_words(plan): plan for plan in config.accepted_plans}
    accepted_set = set(config.accepted_plans)

    # 1. Exact word-set hit against seed acceptedPlans
    if words in accepted_by_words:
        return InsuranceMatch(
            status=InsuranceStatus.ACCEPTED,
            query=query.strip(),
            matched_plan=accepted_by_words[words],
            candidates=(),
            notes=config.notes,
        )

    # 2. Curated word-set alias table (verified present in seed acceptedPlans)
    alias_target = _ACCEPTED_WORD_SETS.get(words)
    if alias_target is not None and alias_target in accepted_set:
        return InsuranceMatch(
            status=InsuranceStatus.ACCEPTED,
            query=query.strip(),
            matched_plan=alias_target,
            candidates=(),
            notes=config.notes,
        )

    # 3. Known ambiguous word sets (never guess)
    raw_candidates = _AMBIGUOUS_WORD_SETS.get(words)
    if raw_candidates is not None:
        grounded_candidates = tuple(c for c in raw_candidates if c in accepted_set)
        if grounded_candidates:
            return InsuranceMatch(
                status=InsuranceStatus.AMBIGUOUS,
                query=query.strip(),
                matched_plan=None,
                candidates=grounded_candidates,
                notes=config.notes,
            )

    # 4. Carrier-variant / Medicare Advantage fallback -> ambiguous with carrier's seed plan
    for required_words, canonical_plan in _CARRIER_FALLBACK_RULES:
        if required_words.issubset(words) and canonical_plan in accepted_set:
            return InsuranceMatch(
                status=InsuranceStatus.AMBIGUOUS,
                query=query.strip(),
                matched_plan=None,
                candidates=(canonical_plan,),
                notes=config.notes,
            )

    # 5. Fallback: not accepted
    return InsuranceMatch(
        status=InsuranceStatus.NOT_ACCEPTED,
        query=query.strip(),
        matched_plan=None,
        candidates=(),
        notes=config.notes,
    )

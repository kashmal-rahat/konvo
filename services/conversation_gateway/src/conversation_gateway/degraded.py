"""Degraded-mode static clinic catalog FAQ responder (served during model or API outages)."""

from __future__ import annotations

import json
from pathlib import Path

from riverbend_contracts import SeedData


def _format_office_hours(seed: SeedData) -> str:
    oh = seed.office_hours
    parts = [
        f"Mon-Wed & Fri {oh.monday.open}-{oh.monday.close}"
        if oh.monday
        else "Mon-Wed & Fri Closed",
        f"Thu {oh.thursday.open}-{oh.thursday.close}" if oh.thursday else "Thu Closed",
        f"Sat {oh.saturday.open}-{oh.saturday.close}" if oh.saturday else "Sat Closed",
        "Sun Closed" if oh.sunday is None else f"Sun {oh.sunday.open}-{oh.sunday.close}",
    ]
    return ", ".join(parts) + f" ({seed.hospital.time_zone})"


class DegradedResponder:
    """Serves grounded static clinic FAQs + phone/hours banner without any LLM or API calls."""

    def __init__(self, seed: SeedData) -> None:
        self._seed = seed
        self._hours_summary = _format_office_hours(seed)

    @classmethod
    def from_seed_file(cls, path: str | Path) -> DegradedResponder:
        """Load and validate the immutable hospital seed JSON file."""
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(SeedData.model_validate(raw))

    @property
    def seed_data(self) -> SeedData:
        """Validated hospital seed data loaded for degraded mode and STT vocabulary."""
        return self._seed

    @property
    def clinic_phone(self) -> str:
        """Clinic phone number from seed data."""
        return self._seed.hospital.phone

    @property
    def office_hours_summary(self) -> str:
        """Formatted office-hours summary from seed data."""
        return self._hours_summary

    def banner(self) -> str:
        """Short non-blocking banner informing patients of degraded live scheduling availability."""
        return (
            f"Online scheduling is temporarily unavailable. For appointments, please call "
            f"{self._seed.hospital.name} Outpatient Scheduling at {self._seed.hospital.phone} "
            f"during office hours ({self._hours_summary})."
        )

    def reply(self, user_text: str) -> str:
        """Return grounded static FAQ answer if matched, always paired with phone/hours guidance."""
        lower = user_text.lower()
        hosp = self._seed.hospital
        addr = hosp.address
        full_address = f"{addr.street}, {addr.suite}, {addr.city}, {addr.state} {addr.postal_code}"

        snippets: list[str] = []
        if any(k in lower for k in ("hour", "open", "close", "saturday", "sunday", "thursday")):
            snippets.append(f"Office hours: {self._hours_summary}. {self._seed.office_hours.notes}")
        if any(k in lower for k in ("park", "lot")):
            snippets.append(f"Parking: {hosp.parking}")
        if any(k in lower for k in ("direction", "get there", "interstate", "highway", "route")):
            snippets.append(f"Directions: {hosp.directions}")
        if any(k in lower for k in ("bus", "transit", "public")):
            snippets.append(f"Public transit: {hosp.public_transit}")
        if any(k in lower for k in ("address", "located", "location", "where")):
            snippets.append(f"Address: {full_address}.")
        if any(k in lower for k in ("phone", "call", "number", "contact")):
            snippets.append(f"Phone: {hosp.phone}.")
        if any(k in lower for k in ("bring", "id", "medication")):
            snippets.append(self._seed.faq[0].answer)
        if any(k in lower for k in ("early", "arrive", "arrival")):
            snippets.append(self._seed.faq[1].answer)
        if any(k in lower for k in ("cancel", "24 hour", "policy")):
            snippets.append(self._seed.faq[2].answer)

        if snippets:
            body = " ".join(dict.fromkeys(snippets))
            return f"{body}\n\n{self.banner()}"
        return self.banner()

"""Vertex AI client keyword-argument helper for all voice models (F35)."""

from __future__ import annotations

from typing import Any

from riverbend_agent.config import AgentSettings


def vertex_client_kwargs(settings: AgentSettings, location: str) -> dict[str, Any]:
    """Return ``google.genai.Client`` kwargs targeting Vertex AI with explicit project and location.

    ADK's ``Gemini(client_kwargs={"location": ...})`` raises ``ValueError`` when no Google
    environment variables select Vertex AI. Passing ``enterprise=True``, ``project``, and
    ``location`` works with zero environment variables set (F35).
    """
    project = (settings.google_cloud_project or "").strip()
    if not project:
        msg = "GOOGLE_CLOUD_PROJECT is required to build a Vertex AI voice client."
        raise ValueError(msg)
    cleaned_location = location.strip()
    if not cleaned_location:
        msg = "A non-empty Vertex AI location is required."
        raise ValueError(msg)
    return {
        "enterprise": True,
        "project": project,
        "location": cleaned_location,
    }

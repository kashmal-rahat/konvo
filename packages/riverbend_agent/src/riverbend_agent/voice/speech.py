"""Process-shared Vertex AI STT and TTS adapter builders (V3.1 §1)."""

from __future__ import annotations

from collections.abc import Sequence

from google.adk.live import GeminiSTT, GeminiTTS
from google.adk.models.google_llm import Gemini
from google.genai import types

from riverbend_agent.config import AgentSettings
from riverbend_agent.voice.vertex import vertex_client_kwargs

MAX_STT_CUSTOM_VOCABULARY_TERMS = 99
VOICE_STT_LANGUAGE_CODES: tuple[str, ...] = ("en-US",)


def _normalize_vocabulary(custom_vocabulary: Sequence[str] | None) -> list[str] | None:
    if not custom_vocabulary:
        return None
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in custom_vocabulary:
        term = raw.strip()
        if not term or term in seen:
            continue
        seen.add(term)
        cleaned.append(term)
    if len(cleaned) > MAX_STT_CUSTOM_VOCABULARY_TERMS:
        msg = f"STT custom_vocabulary must contain fewer than 100 terms (got {len(cleaned)})."
        raise ValueError(msg)
    return cleaned or None


def build_voice_stt(
    settings: AgentSettings,
    *,
    custom_vocabulary: Sequence[str] | None = None,
) -> GeminiSTT:
    """Build the process-shared Vertex AI GeminiSTT adapter with en-US transcription."""
    terms = _normalize_vocabulary(custom_vocabulary)
    llm = Gemini(
        model=settings.voice_stt_model,
        client_kwargs=vertex_client_kwargs(settings, settings.voice_stt_location),
    )
    transcription_config = types.AudioTranscriptionConfig(
        language_codes=list(VOICE_STT_LANGUAGE_CODES),
        custom_vocabulary=terms,
    )
    return GeminiSTT(
        model=llm,
        audio_transcription_config=transcription_config,
    )


def build_voice_tts(settings: AgentSettings) -> GeminiTTS:
    """Build the process-shared Vertex AI GeminiTTS adapter with configured voice."""
    llm = Gemini(
        model=settings.voice_tts_model,
        client_kwargs=vertex_client_kwargs(settings, settings.voice_tts_location),
    )
    return GeminiTTS(
        model=llm,
        speech_config=settings.voice_tts_voice,
    )

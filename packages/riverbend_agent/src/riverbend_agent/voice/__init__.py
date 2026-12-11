"""Voice cascade agent, turn gate, pipeline, speech adapters, and events (Part 2)."""

from riverbend_agent.voice.agent import (
    VoiceAgentServices,
    build_voice_agent,
    build_voice_text_model,
)
from riverbend_agent.voice.callbacks import VoiceCallbacks, build_voice_callbacks
from riverbend_agent.voice.events import (
    AgentCaption,
    AudioOut,
    CallEnded,
    CallEnding,
    CallerCaption,
    ClearAudio,
    EndReason,
    Outcome,
    Proposal,
    ReplyEnd,
    StateChanged,
    VoiceCallContext,
    VoiceCallState,
    VoiceEvent,
    VoicePipeline,
    VoicePipelineFactory,
)
from riverbend_agent.voice.factory import DEFAULT_VOICE_APP_NAME, CascadeVoicePipelineFactory
from riverbend_agent.voice.held_turns import HeldTurnCallbacks, HeldTurnIngress
from riverbend_agent.voice.history import (
    RESUME_PROMPT_TEXT,
    ClassifiedRequest,
    RequestKind,
    classify_request,
    clean_markers_for_model,
    repair_tool_order,
)
from riverbend_agent.voice.hooks import NOOP_VOICE_TURN_HOOKS, NoopVoiceTurnHooks, VoiceTurnHooks
from riverbend_agent.voice.pipeline import (
    DEFAULT_END_DRAIN_TIMEOUT_SECONDS,
    MAX_QUEUED_AUDIO_BYTES,
    CascadeVoicePipeline,
)
from riverbend_agent.voice.screening import VoiceTurnScreener
from riverbend_agent.voice.speech import (
    MAX_STT_CUSTOM_VOCABULARY_TERMS,
    build_voice_stt,
    build_voice_tts,
)
from riverbend_agent.voice.tagged_speech import (
    ReplyCounter,
    TaggedEgress,
    parse_audio_mime,
    tag_audio_mime,
)
from riverbend_agent.voice.turn_gate import VoiceTurnGate
from riverbend_agent.voice.vertex import vertex_client_kwargs

__all__ = [
    "DEFAULT_END_DRAIN_TIMEOUT_SECONDS",
    "DEFAULT_VOICE_APP_NAME",
    "MAX_QUEUED_AUDIO_BYTES",
    "MAX_STT_CUSTOM_VOCABULARY_TERMS",
    "NOOP_VOICE_TURN_HOOKS",
    "RESUME_PROMPT_TEXT",
    "AgentCaption",
    "AudioOut",
    "CallEnded",
    "CallEnding",
    "CallerCaption",
    "CascadeVoicePipeline",
    "CascadeVoicePipelineFactory",
    "ClassifiedRequest",
    "ClearAudio",
    "EndReason",
    "HeldTurnCallbacks",
    "HeldTurnIngress",
    "NoopVoiceTurnHooks",
    "Outcome",
    "Proposal",
    "ReplyCounter",
    "ReplyEnd",
    "RequestKind",
    "StateChanged",
    "TaggedEgress",
    "VoiceAgentServices",
    "VoiceCallContext",
    "VoiceCallState",
    "VoiceCallbacks",
    "VoiceEvent",
    "VoicePipeline",
    "VoicePipelineFactory",
    "VoiceTurnGate",
    "VoiceTurnHooks",
    "VoiceTurnScreener",
    "build_voice_agent",
    "build_voice_callbacks",
    "build_voice_stt",
    "build_voice_text_model",
    "build_voice_tts",
    "classify_request",
    "clean_markers_for_model",
    "parse_audio_mime",
    "repair_tool_order",
    "tag_audio_mime",
    "vertex_client_kwargs",
]

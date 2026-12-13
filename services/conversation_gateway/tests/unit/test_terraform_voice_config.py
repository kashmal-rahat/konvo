"""Config parity tests checking Terraform voice variables & monitoring against GatewaySettings."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from conversation_gateway.config import GatewaySettings

REPO_ROOT = Path(__file__).resolve().parents[4]
TF_DIR = REPO_ROOT / "infra" / "terraform"
TF_VARIABLES = TF_DIR / "variables.tf"
TF_MAIN = TF_DIR / "main.tf"
TF_TFVARS_EXAMPLE = TF_DIR / "terraform.tfvars.example"
TF_MONITORING = TF_DIR / "modules" / "monitoring" / "main.tf"

EXPECTED_VOICE_TF_VARS: tuple[str, ...] = (
    "voice_enabled",
    "voice_text_model",
    "voice_fallback_model",
    "voice_stt_model",
    "voice_tts_model",
    "voice_text_location",
    "voice_stt_location",
    "voice_tts_location",
    "voice_tts_voice",
    "voice_max_call_seconds",
    "voice_max_calls_per_instance",
    "voice_max_calls_per_session_per_day",
    "voice_max_minutes_per_session_per_day",
    "voice_max_minutes_per_day",
    "voice_phrase_bank_min_interval_seconds",
)


def _extract_tf_var_defaults(text: str) -> dict[str, object]:
    """Parse variable blocks in variables.tf and extract literal string/bool/number defaults."""
    blocks = re.finditer(
        r'variable\s+"([^"]+)"\s*\{(.*?)\n\}',
        text,
        flags=re.DOTALL,
    )
    defaults: dict[str, object] = {}
    for match in blocks:
        name = match.group(1)
        body = match.group(2)
        default_match = re.search(r"^\s*default\s*=\s*(.+)$", body, flags=re.MULTILINE)
        if default_match is None:
            continue
        raw = default_match.group(1).strip()
        if raw.startswith('"') and raw.endswith('"'):
            defaults[name] = raw[1:-1]
        elif raw == "true":
            defaults[name] = True
        elif raw == "false":
            defaults[name] = False
        elif raw.isdigit():
            defaults[name] = int(raw)
        elif re.fullmatch(r"\d+\.\d+", raw):
            defaults[name] = float(raw)
        else:
            defaults[name] = raw
    return defaults


def _extract_gateway_block(text: str) -> str:
    match = re.search(
        r'module\s+"conversation_gateway"\s*\{(.*?)\n\}',
        text,
        flags=re.DOTALL,
    )
    assert match is not None, "module conversation_gateway not found in infra/terraform/main.tf"
    return match.group(1)


def _extract_plain_env_vars(gateway_block: str) -> dict[str, str]:
    block_match = re.search(
        r"plain_env_vars\s*=\s*\{(.*?)\n\s*\}",
        gateway_block,
        flags=re.DOTALL,
    )
    assert block_match is not None, "plain_env_vars not found in conversation_gateway module"
    env_vars: dict[str, str] = {}
    for line in block_match.group(1).splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        kv = re.match(r"^([A-Z0-9_]+)\s*=\s*(.+)$", stripped)
        if kv is not None:
            env_vars[kv.group(1)] = kv.group(2).strip()
    return env_vars


@pytest.mark.unit
def test_terraform_voice_variables_match_gateway_settings_names_and_defaults() -> None:
    """V6 AC 5: Every voice Terraform variable and gateway env var matches GatewaySettings."""
    tf_vars_text = TF_VARIABLES.read_text(encoding="utf-8")
    tf_main_text = TF_MAIN.read_text(encoding="utf-8")
    tf_example_text = TF_TFVARS_EXAMPLE.read_text(encoding="utf-8")

    # VOICE_SPEECH_MODE must never be set in Terraform (V6 §1).
    for path, content in (
        (TF_VARIABLES, tf_vars_text),
        (TF_MAIN, tf_main_text),
        (TF_TFVARS_EXAMPLE, tf_example_text),
    ):
        assert "VOICE_SPEECH_MODE" not in content, f"VOICE_SPEECH_MODE forbidden in {path}"
        assert "voice_speech_mode" not in content, f"voice_speech_mode forbidden in {path}"

    defaults = _extract_tf_var_defaults(tf_vars_text)
    gateway_fields = GatewaySettings.model_fields

    # Every declared voice_* variable in Terraform must match a real GatewaySettings field.
    declared_voice_vars = sorted(name for name in defaults if name.startswith("voice_"))
    assert declared_voice_vars == sorted(EXPECTED_VOICE_TF_VARS)

    for var_name in EXPECTED_VOICE_TF_VARS:
        assert var_name in gateway_fields, f"{var_name} missing from GatewaySettings"
        expected_default = gateway_fields[var_name].default
        assert defaults[var_name] == expected_default, (
            f"Terraform default for {var_name} ({defaults[var_name]!r}) != "
            f"GatewaySettings default ({expected_default!r})"
        )

    assert defaults["voice_enabled"] is False

    # Every VOICE_* env var wired into conversation_gateway must match GatewaySettings and var.*.
    gateway_block = _extract_gateway_block(tf_main_text)
    plain_env = _extract_plain_env_vars(gateway_block)
    voice_env = {k: v for k, v in plain_env.items() if k.startswith("VOICE_")}
    expected_env_keys = {name.upper() for name in EXPECTED_VOICE_TF_VARS}
    assert set(voice_env) == expected_env_keys

    for var_name in EXPECTED_VOICE_TF_VARS:
        env_key = var_name.upper()
        assert f"var.{var_name}" in voice_env[env_key]


@pytest.mark.unit
def test_terraform_gateway_cloud_run_voice_settings() -> None:
    """V6 §1: Gateway uses timeout_seconds=900, 1 CPU, 1 GiB, default concurrency 80, no HTTP/2."""
    gateway_block = _extract_gateway_block(TF_MAIN.read_text(encoding="utf-8"))
    assert re.search(r"\btimeout_seconds\s*=\s*900\b", gateway_block) is not None
    assert re.search(r'\bcpu\s*=\s*"1"(?:\s|$)', gateway_block) is not None
    assert re.search(r'\bmemory\s*=\s*"1Gi"(?:\s|$)', gateway_block) is not None
    assert "http2" not in gateway_block.lower()


@pytest.mark.unit
def test_terraform_monitoring_voice_metrics_alerts_and_text_only_breaker() -> None:
    """V6 §2: Four voice log-based metrics, AND error-rate alert, and text-only breaker alert."""
    monitoring = TF_MONITORING.read_text(encoding="utf-8")

    # 1. Explicit log-based metrics for all four events.
    assert 'jsonPayload.event=\\"voice_call_ended\\"' in monitoring
    assert "EXTRACT(jsonPayload.reason)" in monitoring
    assert 'jsonPayload.event=\\"voice_call_result\\"' in monitoring
    assert "EXTRACT(jsonPayload.result)" in monitoring
    assert 'jsonPayload.event=\\"voice_turn_latency\\"' in monitoring
    assert "EXTRACT(jsonPayload.first_audio_ms)" in monitoring
    assert 'jsonPayload.event=\\"voice_client_latency\\"' in monitoring
    assert "EXTRACT(jsonPayload.ms)" in monitoring

    # 2. Voice error-rate alert: AND combiner, > 10% over 3600s, excl. disconnected, >= 5 calls.
    assert 'resource "google_monitoring_alert_policy" "voice_call_error_rate"' in monitoring
    alert_match = re.search(
        r'resource\s+"google_monitoring_alert_policy"\s+"voice_call_error_rate"\s*\{(.*?)\n\}',
        monitoring,
        flags=re.DOTALL,
    )
    assert alert_match is not None
    alert_body = alert_match.group(1)
    assert 'combiner              = "AND"' in alert_body or 'combiner = "AND"' in alert_body
    assert "denominator_filter" in alert_body
    assert "denominator_aggregations" in alert_body
    assert (
        'alignment_period     = "3600s"' in alert_body or 'alignment_period = "3600s"' in alert_body
    )
    assert 'metric.labels.result=\\"error\\"' in alert_body
    assert 'metric.labels.result!=\\"disconnected\\"' in alert_body
    assert "threshold_value = 0.1" in alert_body
    assert "threshold_value = 4" in alert_body

    # 3. Circuit-breaker alert scoped to text ("web") only so voice openings do not page.
    cb_match = re.search(
        r'resource\s+"google_logging_metric"\s+"circuit_breaker_open"\s*\{(.*?)\n\}',
        monitoring,
        flags=re.DOTALL,
    )
    assert cb_match is not None
    assert 'jsonPayload.channel=\\"web\\"' in cb_match.group(1)

    # 4. Dashboard excludes 1xx WebSocket requests from HTTP request latency panel.
    assert 'metric.labels.response_code_class!=\\"1xx\\"' in monitoring


@pytest.mark.unit
async def test_voice_runtime_default_factory_uses_4s_pacing_live_and_0s_fake() -> None:
    """I2 cond. 4: VoiceRuntime.build uses 4.0 s PhraseBank pacing in live mode, 0.0 s in fake."""
    import json
    from datetime import UTC, datetime

    import httpx
    from google.adk.sessions import InMemorySessionService
    from pydantic import SecretStr

    from conversation_gateway.config import ClientIpMode, LlmMode, VoiceSpeechMode
    from conversation_gateway.voice.runtime import VoiceRuntime
    from riverbend_agent.client import NoopIdTokenProvider, SchedulingApiClient
    from riverbend_agent.clock import FixedClock
    from riverbend_contracts import SeedData

    seed_path = REPO_ROOT / "config" / "seed" / "riverbend-seed-data.json"
    seed = SeedData.model_validate(json.loads(seed_path.read_text(encoding="utf-8")))
    clock = FixedClock(datetime(2026, 12, 1, 9, 0, tzinfo=UTC))
    api_client = SchedulingApiClient(
        base_url="https://scheduling-api.internal.example",
        http_client=httpx.AsyncClient(base_url="https://scheduling-api.internal.example"),
        id_token_provider=NoopIdTokenProvider(),
    )

    live_settings = GatewaySettings(
        app_env="production",
        llm_mode=LlmMode.LIVE,
        voice_enabled=True,
        google_genai_use_enterprise=True,
        google_cloud_project="test-project",
        google_cloud_location="global",
        gcp_region="us-central1",
        model_armor_template_id="riverbend-armor",
        scheduling_api_url="https://scheduling-api.internal.example",
        id_token_audience="https://scheduling-api.internal.example",
        hash_hmac_key=SecretStr("test-hash-key-minimum-length"),
        session_cookie_key=SecretStr("test-cookie-key-minimum-len"),
        client_ip_mode=ClientIpMode.DIRECT_CLOUD_RUN,
        chat_access_code=SecretStr("TEST-CODE-0000-0000"),
    )
    fake_settings = GatewaySettings(
        app_env="local",
        llm_mode=LlmMode.STUB,
        voice_enabled=True,
        voice_speech_mode=VoiceSpeechMode.FAKE,
        google_cloud_project=None,
        google_cloud_location=None,
        chat_access_mode="disabled",
        scheduling_api_url="http://127.0.0.1:8001",
        hash_hmac_key=SecretStr("test-hash-key-minimum-length"),
        session_cookie_key=SecretStr("test-cookie-key-minimum-len"),
        client_ip_mode=ClientIpMode.LOCAL_PEER,
    )

    live_runtime = VoiceRuntime.build(
        settings=live_settings,
        api_client=api_client,
        clock=clock,
        session_service=InMemorySessionService(),
        seed_data=seed,
    )
    fake_runtime = VoiceRuntime.build(
        settings=fake_settings,
        api_client=api_client,
        clock=clock,
        session_service=InMemorySessionService(),
        seed_data=seed,
    )
    try:
        assert live_runtime.phrase_bank is not None
        assert live_runtime.phrase_bank.min_interval_seconds == 4.0
        assert fake_runtime.phrase_bank is not None
        assert fake_runtime.phrase_bank.min_interval_seconds == 0.0
    finally:
        await live_runtime.aclose()
        await fake_runtime.aclose()
        await api_client.aclose()

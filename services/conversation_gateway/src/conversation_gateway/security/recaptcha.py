"""Optional reCAPTCHA Enterprise verification hook (gated by ENABLE_RECAPTCHA)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Protocol

import httpx
import structlog

from riverbend_agent.client import AccessTokenProvider, GoogleAccessTokenProvider

logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class RecaptchaResult:
    """Decision returned by a RecaptchaVerifier on session creation."""

    allowed: bool
    score: float | None = None
    reason: str | None = None


class RecaptchaVerifier(Protocol):
    """Protocol for verifying reCAPTCHA Enterprise assessment tokens."""

    async def verify(self, token: str | None, *, expected_action: str) -> RecaptchaResult:
        """Validate a reCAPTCHA token and risk score."""
        ...


class NoopRecaptchaVerifier:
    """Stubbed verifier used when ENABLE_RECAPTCHA=false (v1 default)."""

    async def verify(self, token: str | None, *, expected_action: str) -> RecaptchaResult:
        """Always allow when reCAPTCHA enforcement is disabled."""
        del token, expected_action
        return RecaptchaResult(allowed=True, score=None, reason="disabled")


class GoogleRecaptchaEnterpriseVerifier:
    """Production reCAPTCHA Enterprise REST assessment verifier."""

    def __init__(
        self,
        *,
        project_id: str,
        site_key: str,
        min_score: float = 0.5,
        timeout_seconds: float = 2.0,
        token_provider: AccessTokenProvider | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._project_id = project_id
        self._site_key = site_key
        self._min_score = min_score
        self._timeout_seconds = timeout_seconds
        self._token_provider: AccessTokenProvider = token_provider or GoogleAccessTokenProvider()
        self._client = http_client or httpx.AsyncClient()
        self._owns_client = http_client is None

    async def aclose(self) -> None:
        """Close the owned HTTP client."""
        if self._owns_client:
            await self._client.aclose()

    async def verify(self, token: str | None, *, expected_action: str) -> RecaptchaResult:
        """Assess a reCAPTCHA token against reCAPTCHA Enterprise within timeout budget."""
        if not token or not token.strip():
            return RecaptchaResult(allowed=False, reason="missing_token")

        url = (
            f"https://recaptchaenterprise.googleapis.com/v1/projects/{self._project_id}/assessments"
        )
        body = {
            "event": {
                "token": token.strip(),
                "siteKey": self._site_key,
                "expectedAction": expected_action,
            }
        }
        try:
            async with asyncio.timeout(self._timeout_seconds):
                access_token = await self._token_provider.get_access_token()
                headers: dict[str, str] = {}
                if access_token:
                    headers["Authorization"] = f"Bearer {access_token}"
                response = await self._client.post(
                    url,
                    json=body,
                    headers=headers,
                )
            if response.status_code != 200:
                logger.warning("recaptcha_assessment_http_error", status_code=response.status_code)
                return RecaptchaResult(allowed=False, reason="assessment_http_error")
            payload = response.json()
        except TimeoutError:
            logger.warning("recaptcha_assessment_timeout")
            return RecaptchaResult(allowed=False, reason="assessment_timeout")
        except Exception as exc:
            logger.warning("recaptcha_assessment_error", error_type=type(exc).__name__)
            return RecaptchaResult(allowed=False, reason="assessment_error")

        token_props = payload.get("tokenProperties") if isinstance(payload, dict) else None
        if not isinstance(token_props, dict) or token_props.get("valid") is not True:
            return RecaptchaResult(allowed=False, reason="invalid_token")

        action = token_props.get("action")
        if action and str(action) != expected_action:
            return RecaptchaResult(allowed=False, reason="action_mismatch")

        risk = payload.get("riskAnalysis") if isinstance(payload, dict) else None
        score_raw = risk.get("score") if isinstance(risk, dict) else None
        if not isinstance(score_raw, (int, float)) or isinstance(score_raw, bool):
            return RecaptchaResult(allowed=False, reason="missing_score")

        score = float(score_raw)
        if score < self._min_score:
            return RecaptchaResult(allowed=False, score=score, reason="low_score")
        return RecaptchaResult(allowed=True, score=score)

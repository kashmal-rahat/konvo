"""Probe the eval judge and agent models on the configured Gemini location before an eval run.

Usage: ``uv run python -m riverbend_evals.probe_models`` (from ``evals/``, or with ``evals`` on
``PYTHONPATH``). Reads ``GOOGLE_CLOUD_PROJECT``, ``GOOGLE_CLOUD_LOCATION``, ``EVAL_JUDGE_MODEL``,
``AGENT_MODEL`` and ``AGENT_FALLBACK_MODEL`` from the environment. Prints one line per call
(model, HTTP outcome, latency) and a per-model summary; never prints the project ID.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from dataclasses import dataclass

from google import genai
from google.genai import errors, types

_PROMPT = 'Reply with JSON only: {"ok": true}'
_CALLS_PER_MODEL = 4


@dataclass(frozen=True)
class ProbeResult:
    """Outcome of one probe call."""

    model: str
    outcome: str
    seconds: float


async def _probe_once(client: genai.Client, model: str) -> ProbeResult:
    start = time.monotonic()
    try:
        await client.aio.models.generate_content(
            model=model,
            contents=_PROMPT,
            config=types.GenerateContentConfig(response_mime_type="application/json"),
        )
    except errors.APIError as exc:
        return ProbeResult(model, f"HTTP {exc.code}", time.monotonic() - start)
    except Exception as exc:  # report any failure type; the probe never crashes
        return ProbeResult(model, type(exc).__name__, time.monotonic() - start)
    return ProbeResult(model, "HTTP 200", time.monotonic() - start)


async def probe(models: list[str], *, location: str) -> list[ProbeResult]:
    """Call each model a few times, sequentially, and return every result."""
    client = genai.Client(
        vertexai=True, project=os.environ["GOOGLE_CLOUD_PROJECT"], location=location
    )
    results: list[ProbeResult] = []
    for model in models:
        for _ in range(_CALLS_PER_MODEL):
            results.append(await _probe_once(client, model))
    return results


def main() -> None:
    """Probe the judge, main and fallback models and print the results."""
    location = os.environ.get("GOOGLE_CLOUD_LOCATION", "global")
    models = [
        os.environ.get("EVAL_JUDGE_MODEL", "gemini-3.5-flash-lite"),
        os.environ.get("AGENT_MODEL", "gemini-3.8-flash"),
        os.environ.get("AGENT_FALLBACK_MODEL", "gemini-3.5-flash-lite"),
    ]
    results = asyncio.run(probe(models, location=location))
    print(f"location={location}")
    for r in results:
        print(f"{r.model}\t{r.outcome}\t{r.seconds:.2f}s")
    failed = False
    for model in models:
        mine = [r for r in results if r.model == model]
        ok = [r for r in mine if r.outcome == "HTTP 200"]
        print(f"SUMMARY {model}: {len(ok)}/{len(mine)} ok")
        failed = failed or not ok
    sys.exit(1 if failed else 0)


if __name__ == "__main__":  # pragma: no cover
    main()

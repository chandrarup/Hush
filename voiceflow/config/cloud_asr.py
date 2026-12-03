"""Cloud server ASR settings: config defaults with HUSH_* environment overrides.

The GKE ConfigMap sets the environment, so switching ``HUSH_ASR_BACKEND`` back
to ``whisper`` and restarting the pods is the rollback path.

Cleanup tiers (user-facing name → stored level):

    off    → none    Gemini VERBATIM, no cleanup
    low    → light   Gemini SMART, no cleanup (default)
    medium → medium  Gemini SMART + deterministic rule pass (<5 ms)
    high   → high    Gemini SMART + cleaner.py LLM with a hard timeout
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from .defaults import DEFAULT_CONFIG

BACKENDS = {"whisper", "gemini-live"}
LEVEL_ALIASES = {"off": "none", "low": "light"}
_ENV = {
    "backend": "HUSH_ASR_BACKEND",
    "gemini_model": "HUSH_GEMINI_LIVE_MODEL",
    "gemini_location": "HUSH_GEMINI_LOCATION",
    "gemini_prewarm": "HUSH_GEMINI_PREWARM",
    "cleanup_timeout_seconds": "HUSH_CLEANUP_TIMEOUT_SECONDS",
    "cleanup_provider": "HUSH_CLEANUP_PROVIDER",
    "cleanup_model": "HUSH_CLEANUP_MODEL",
}


@dataclass(frozen=True)
class CloudAsrSettings:
    backend: str
    gemini_model: str
    gemini_location: str
    gemini_prewarm: bool
    cleanup_timeout_seconds: float
    cleanup_provider: str
    cleanup_model: str
    project: str


def normalize_cleanup_level(level: str) -> str:
    level = str(level or "").strip().lower()
    return LEVEL_ALIASES.get(level, level)


def cloud_asr_settings(config: dict | None = None) -> CloudAsrSettings:
    values = {**DEFAULT_CONFIG["cloud_asr"], **((config or {}).get("cloud_asr") or {})}
    for key, variable in _ENV.items():
        override = os.getenv(variable, "").strip()
        if override:
            values[key] = override
    backend = str(values["backend"]).strip().lower()
    if backend not in BACKENDS:
        backend = "whisper"
    try:
        timeout = min(max(float(values["cleanup_timeout_seconds"]), 0.1), 30.0)
    except (TypeError, ValueError):
        timeout = float(DEFAULT_CONFIG["cloud_asr"]["cleanup_timeout_seconds"])
    prewarm = values["gemini_prewarm"]
    if isinstance(prewarm, str):
        prewarm = prewarm.strip().lower() not in {"0", "false", "no", "off"}
    provider = str(values["cleanup_provider"]).strip().lower()
    return CloudAsrSettings(
        backend=backend,
        gemini_model=str(values["gemini_model"]).strip(),
        gemini_location=str(values["gemini_location"]).strip() or "global",
        gemini_prewarm=bool(prewarm),
        cleanup_timeout_seconds=timeout,
        cleanup_provider=provider if provider in {"local", "gemini"} else "local",
        cleanup_model=str(values["cleanup_model"]).strip(),
        project=os.getenv("GOOGLE_CLOUD_PROJECT", "").strip(),
    )

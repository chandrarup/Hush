"""FastAPI dashboard and cloud transcription service for Hush.

The desktop starts this app in UI-only mode on loopback. The VM runs it as the
cloud service, where it owns transcription, cleanup, snippets, and history.

Serves:
  GET  /              → dashboard HTML
  GET  /history       → transcription entries (JSON)
  GET  /stats         → word count, wpm, days
  GET  /health        → unauthenticated container health probe
  GET  /status        → authenticated app state
  POST /transcribe    → transcribe a browser-uploaded WAV file
  POST /settings      → update cleanup level, hotkey display name
  DELETE /history     → clear all history
  DELETE /history/{id}→ delete one entry
  GET  /events        → Server-Sent Events stream for live updates
  WS   /ws/transcribe → live desktop audio and transcript events
"""

import asyncio
from datetime import datetime, timezone
import hmac
import io
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import threading
import time
import uuid
import wave
from typing import Any, Callable
from urllib.parse import urlsplit

import numpy as np

try:
    from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
    from fastapi.responses import StreamingResponse, JSONResponse, FileResponse, RedirectResponse, Response
    from fastapi.staticfiles import StaticFiles
    from starlette.routing import Match
    import uvicorn
    _FASTAPI_OK = True
except ImportError:
    _FASTAPI_OK = False

from ..core import history as _history
from ..core.cleaner import clean_transcript, clean_transcript_with_status
from ..config import load_config
from ..config.cloud_asr import cloud_asr_settings, normalize_cleanup_level
from ..config.snippets import (
    SNIPPETS_PATH,
    add_snippet,
    expand_snippets,
    get_snippets_snapshot,
    is_exact_shortcut,
    load_snippets,
    remove_snippet,
    SnippetConflictError,
    update_snippet,
)
from ..config.paths import CONFIG_PATH
from ..config.defaults import DEFAULT_CONFIG
from ..cloud.managed_state import (
    ManagedStateError,
    account_owner,
    get_managed_state,
    initialize_managed_state,
    managed_state_enabled,
)
from ..cloud.password_identity import (
    PasswordIdentity,
    PasswordSignInRejected,
    PasswordSignInUnavailable,
)
from ..platform.factory import get_platform_services


def _configured_whisper_model() -> str:
    """Return the cloud Whisper model selected at container startup."""
    return os.getenv("HUSH_WHISPER_MODEL", "base.en").strip() or "base.en"


def _configured_whisper_beam_size() -> int:
    """Return a bounded beam size; one favors latency on CPU-only VMs."""
    try:
        beam_size = int(os.getenv("HUSH_WHISPER_BEAM_SIZE", "5"))
    except ValueError:
        return 5
    return min(max(beam_size, 1), 10)


# ── Shared state (updated by main.py) ─────────────────────────────── #
_state: dict[str, Any] = {
    "status":        "idle",       # idle | recording | processing
    "status_updated_at": 0,        # Startup Idle must not override another replica's activity.
    "cleanup_level": "light",      # none | light | medium | high
    "hotkey":        "ctrl_l",
    "asr_engine":    "whisper",
    "ollama_model":  "llama3.2:3b",
    "web_model":     pathlib.Path(_configured_whisper_model()).name,
}

def update_state(**kwargs):
    """Thread-safe state update called from main.py."""
    if account_owner.get():
        return
    if "status" in kwargs:
        kwargs.setdefault("status_updated_at", time.time() * 1000)
    _state.update(kwargs)


# ── SSE subscriber list ────────────────────────────────────────────── #
_subscribers: list[tuple[str, asyncio.Queue]] = []
_sub_lock = threading.Lock()
_event_loop: asyncio.AbstractEventLoop | None = None
_hotkey_updater: Callable[[str], bool] | None = None
_runtime_config_updater: Callable[[dict[str, Any]], None] | None = None
_desktop_account_client = None
_onboarding_reconnect_event = threading.Event()

_VALID_CLEANUP_LEVELS = {"none", "light", "medium", "high"}
_VALID_ASR_ENGINES = {"auto", "parakeet", "whisper"}
_WEB_AUDIO_SAMPLE_RATE = 16_000
_WEB_AUDIO_MAX_BYTES = 10 * 1024 * 1024
_WEB_AUDIO_MAX_SECONDS = 60
_web_transcriber: Any | None = None
_web_transcriber_init_lock = threading.Lock()
_gemini_transcriber: Any | None = None
_gemini_maintenance: asyncio.Task | None = None
_web_transcribe_lock = threading.Lock()
_cloud_work_slots = threading.BoundedSemaphore(2)


def _standby_idle_seconds() -> float:
    """How long an opened, not yet started, dictation connection may wait."""
    try:
        return max(5.0, float(os.getenv("HUSH_STANDBY_IDLE_SECONDS", "170")))
    except ValueError:
        return 170.0
_web_status_lock = threading.Lock()
_web_active_transcriptions: dict[str, int] = {}
_history_enabled = True
_managed_startup_error: str | None = None
_active_cloud_sessions: dict[str, dict[str, Any]] = {}
_cloud_sessions_lock = threading.Lock()
_CLOUD_PARTIAL_INTERVAL_SECONDS = 0.75
_CLOUD_MIN_PARTIAL_SECONDS = 0.75
_CLOUD_MAX_AUDIO_SAMPLES = _WEB_AUDIO_SAMPLE_RATE * 10 * 60
_CLOUD_MAX_CHUNK_BYTES = 256 * 1024
_CLOUD_SAMPLE_WIDTHS = {"float32le": 4, "s16le": 2}


class WebAudioError(ValueError):
    """Raised when a browser upload is not a supported PCM WAV file."""


def _decode_web_wav(payload: bytes) -> np.ndarray:
    """Decode a mono, 16 kHz, 16-bit PCM WAV upload into float32 audio."""
    if not payload:
        raise WebAudioError("Choose a non-empty audio file.")
    if len(payload) > _WEB_AUDIO_MAX_BYTES:
        raise WebAudioError("Audio file exceeds the 10 MB limit.")

    try:
        with wave.open(io.BytesIO(payload), "rb") as wav_file:
            channels = wav_file.getnchannels()
            sample_width = wav_file.getsampwidth()
            sample_rate = wav_file.getframerate()
            frame_count = wav_file.getnframes()
            compression = wav_file.getcomptype()
            if compression != "NONE":
                raise WebAudioError("Audio must use uncompressed PCM WAV encoding.")
            if channels != 1 or sample_width != 2 or sample_rate != _WEB_AUDIO_SAMPLE_RATE:
                raise WebAudioError("Audio must be mono 16-bit PCM WAV at 16 kHz.")
            if frame_count > _WEB_AUDIO_SAMPLE_RATE * _WEB_AUDIO_MAX_SECONDS:
                raise WebAudioError("Audio must be 60 seconds or shorter.")
            pcm_bytes = wav_file.readframes(frame_count)
    except (EOFError, wave.Error) as exc:
        raise WebAudioError("Audio could not be read as a WAV file.") from exc

    audio = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float32) / 32768.0
    if audio.size == 0:
        raise WebAudioError("Choose a non-empty audio file.")
    return audio


async def _read_web_audio(request: Any) -> bytes:
    """Read an upload incrementally and stop as soon as it exceeds the limit."""
    chunks: list[bytes] = []
    total_bytes = 0
    async for chunk in request.stream():
        total_bytes += len(chunk)
        if total_bytes > _WEB_AUDIO_MAX_BYTES:
            raise WebAudioError("Audio file exceeds the 10 MB limit.")
        chunks.append(chunk)
    return b"".join(chunks)


def _get_web_transcriber():
    """Load the configured English Whisper model once, on the first request."""
    global _web_transcriber
    if _web_transcriber is None:
        with _web_transcriber_init_lock:
            if _web_transcriber is None:
                from ..core.transcriber import create_transcriber

                _web_transcriber = create_transcriber(
                    engine="whisper",
                    model=_configured_whisper_model(),
                    language="en",
                    compute_type_cpu="int8",
                    beam_size=_configured_whisper_beam_size(),
                )
    return _web_transcriber


def _transcribe_web_audio(audio: np.ndarray) -> str:
    """Trim silence and serialize model access for predictable CPU usage."""
    from ..core.vad import trim_silence

    trimmed = trim_silence(audio, sample_rate=_WEB_AUDIO_SAMPLE_RATE)
    vocabulary = get_managed_state().get_settings().get("vocabulary", []) if account_owner.get() else []
    with _web_transcribe_lock:
        transcriber = _get_web_transcriber()
        return (transcriber.transcribe(trimmed, vocab=vocabulary) if vocabulary else transcriber.transcribe(trimmed)).strip()


def _get_gemini_transcriber():
    """One Live API client and connection pool per replica."""
    global _gemini_transcriber
    if _gemini_transcriber is None:
        from ..core.transcriber import GeminiLiveTranscriber

        settings = cloud_asr_settings()
        _gemini_transcriber = GeminiLiveTranscriber(
            settings.gemini_model, settings.project, settings.gemini_location,
            prewarm=settings.gemini_prewarm,
        )
    return _gemini_transcriber


def _warm_gemini_cleaner(model: str) -> None:
    """Open the cleanup connection at startup; the first call otherwise pays ~2 s of TLS and auth."""
    from ..core.cleaner import _call_gemini

    try:
        _call_gemini("ok", "Repeat the input.", model, 0.0, 8, 10.0)
    except Exception as exc:
        print(f"[api] Gemini cleanup warmup failed: {type(exc).__name__}")


def _pcm16_from_float32(audio: np.ndarray) -> np.ndarray:
    return (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2")


def _live_recording_wav(audio: np.ndarray) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as recording:
        recording.setnchannels(1)
        recording.setsampwidth(2)
        recording.setframerate(_WEB_AUDIO_SAMPLE_RATE)
        pcm16 = audio.astype("<i2") if audio.dtype == np.int16 else _pcm16_from_float32(audio)
        recording.writeframes(pcm16.tobytes())
    return output.getvalue()


def _allowed_web_hosts() -> set[str]:
    """Return hostnames permitted to serve the browser dashboard and API."""
    configured = {
        host.strip().lower()
        for host in os.getenv("HUSH_ALLOWED_HOSTS", "").split(",")
        if host.strip()
    }
    return {"127.0.0.1", "localhost", "::1", *configured}


def _team_token() -> str:
    """Return the shared token from Secret Manager in the managed VM runtime."""
    if managed_state_enabled():
        try:
            return get_managed_state().team_token
        except ManagedStateError:
            return ""
    return os.getenv("HUSH_TEAM_TOKEN", "").strip()


def _cloud_mode_enabled() -> bool:
    """Return whether this process is the remotely exposed cloud service."""
    return os.getenv("HUSH_SERVER_MODE", "").strip().lower() == "cloud"


def _validate_cloud_configuration() -> None:
    """Fail closed when a remotely exposed service has no authentication token."""
    if _cloud_mode_enabled() and not _team_token():
        raise RuntimeError("HUSH_TEAM_TOKEN is required when HUSH_SERVER_MODE=cloud.")


def _token_matches(provided: str | None) -> bool:
    expected = _team_token()
    return bool(expected and provided and hmac.compare_digest(provided.encode(), expected.encode()))


def _request_token(request: Any) -> str | None:
    authorization = request.headers.get("authorization", "")
    if authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None


def _request_token_is_valid(request: Any) -> bool:
    """Require the configured token when present; loopback development stays token-free."""
    token = _team_token()
    if not token:
        return not _cloud_mode_enabled()
    if _request_token(request) is not None:
        return _token_matches(_request_token(request))
    return _cloud_mode_enabled() and _browser_session_is_valid(
        request.cookies.get(_BROWSER_SESSION_COOKIE, ""), token
    )


_BROWSER_SESSION_COOKIE = "__Host-hush-session"
_BROWSER_SESSION_SECONDS = 24 * 60 * 60


def _sign_browser_session(payload: str, token: str) -> str:
    return hmac.new(token.encode(), f"hush-browser-session:{payload}".encode(), "sha256").hexdigest()


def _create_browser_session(token: str) -> str:
    expires = int(time.time()) + _BROWSER_SESSION_SECONDS
    payload = f"{expires}.{uuid.uuid4().hex}"
    return f"{payload}.{_sign_browser_session(payload, token)}"


def _browser_session_is_valid(value: str, token: str) -> bool:
    payload, _, signature = value.rpartition(".")
    expires, _, _nonce = payload.partition(".")
    if not expires.isascii() or not expires.isdecimal() or len(expires) > 12:
        return False
    if int(expires) <= time.time() or not signature.isascii():
        return False
    return hmac.compare_digest(signature, _sign_browser_session(payload, token))


def _is_public_http_path(path: str) -> bool:
    """Keep only the dashboard shell, static assets, and health probe public."""
    return path in {
        "/", "/health", "/ready", "/browser-session", "/account", "/account/session",
        "/account/desktop/authorize", "/account/desktop/exchange", "/account/desktop/session",
    } or path.startswith("/ui/")


def _account_preview_enabled() -> bool:
    return _account_mode() or (_cloud_mode_enabled() and os.getenv("HUSH_ACCOUNT_PREVIEW") == "1")


def _account_mode() -> bool:
    return _cloud_mode_enabled() and os.getenv("HUSH_ACCOUNT_MODE") == "1"


_ACCOUNT_COOKIE = "__Host-hush-account"


async def _resolve_account(token: str, *, kind: str = "browser") -> tuple[str, int] | None:
    from sqlalchemy.exc import SQLAlchemyError

    try:
        return await asyncio.to_thread(
            get_managed_state().account_sessions().resolve_with_expiry, token, kind=kind,
        )
    except (ManagedStateError, SQLAlchemyError):
        return None


async def _account_credentials(websocket_or_request):
    token = _request_token(websocket_or_request)
    if token:
        return await _resolve_account(token, kind="desktop")
    return await _resolve_account(websocket_or_request.cookies.get(_ACCOUNT_COOKIE, ""))


def _request_origin_is_trusted(request: Any) -> bool:
    """Require an allowed host and a matching same-origin browser request."""
    request_host = urlsplit(f"//{request.headers.get('host', '')}").hostname
    if not request_host or request_host.lower() not in _allowed_web_hosts():
        return False

    origin = request.headers.get("origin")
    if not origin:
        return False
    parsed_origin = urlsplit(origin)
    return (
        parsed_origin.scheme in {"http", "https"}
        and parsed_origin.netloc.lower() == request.headers.get("host", "").lower()
        and (parsed_origin.hostname or "").lower() in _allowed_web_hosts()
    )


def _change_web_transcription_count(delta: int) -> None:
    """Keep shared status accurate while browser transcriptions overlap."""
    owner = account_owner.get()
    with _web_status_lock:
        count = max(0, _web_active_transcriptions.get(owner, 0) + delta)
        if count:
            _web_active_transcriptions[owner] = count
        else:
            _web_active_transcriptions.pop(owner, None)
        status = "processing" if count else "idle"
    update_state(status=status)
    push_event({"type": "status", "value": status})


def _cloud_sessions_snapshot() -> list[dict[str, Any]]:
    with _cloud_sessions_lock:
        return [
            {k: v for k, v in session.items() if k != "_owner"}
            for session in _active_cloud_sessions.values() if session["_owner"] == account_owner.get()
        ]


def _cloud_activity_status() -> str:
    sessions = [s for s in _cloud_sessions_snapshot() if s.get("status") in {"recording", "processing"}]
    with _web_status_lock:
        uploads_running = bool(_web_active_transcriptions.get(account_owner.get()))
    if any(s["status"] == "recording" for s in sessions):
        return "recording"
    return "processing" if sessions or uploads_running else "idle"


def _set_cloud_session(session_id: str, **values: Any) -> None:
    with _cloud_sessions_lock:
        session = _active_cloud_sessions.setdefault(session_id, {
            "session_id": session_id, "_owner": account_owner.get(),
        })
        session.update(values)
        # Audio arrives in small blocks; transcript/status changes carry the UI
        # updates, avoiding one SSE event and auth lookup for every audio block.
        if set(values) == {"seconds"}:
            return
        event = {k: v for k, v in session.items() if k != "_owner"}
    push_event({"type": "live_session", "session": event})


def _remove_cloud_session(session_id: str) -> None:
    with _cloud_sessions_lock:
        _active_cloud_sessions.pop(session_id, None)


def _cloud_cleanup_kwargs(cleanup_level: str, app_name: str | None) -> dict[str, Any]:
    """Cleaner arguments from the settings stored on the VM or in Cloud SQL."""
    if managed_state_enabled():
        try:
            saved_settings = get_managed_state().get_settings()
        except ManagedStateError:
            saved_settings = _state
        config = {
            "llm": {
                **DEFAULT_CONFIG.get("llm", {}),
                "cleanup_level": saved_settings.get("cleanup_level", "light"),
                "ollama_model": saved_settings.get("ollama_model", "llama3.2:3b"),
            }
        }
    else:
        config = load_config()
    llm_cfg = config.get("llm", {})
    level = cleanup_level if cleanup_level in _VALID_CLEANUP_LEVELS else llm_cfg.get(
        "cleanup_level", "light"
    )
    asr_settings = cloud_asr_settings()
    return {
        "level": level,
        "docker_llm_url": llm_cfg.get(
            "docker_llm_url", "http://localhost:12434/engines/llama.cpp/v1"
        ),
        "docker_llm_model": llm_cfg.get("docker_llm_model", ""),
        "ollama_model": llm_cfg.get("ollama_model", "llama3.2:3b"),
        "ollama_base_url": os.getenv(
            "HUSH_OLLAMA_BASE_URL",
            llm_cfg.get("ollama_base_url", "http://localhost:11434"),
        ),
        "temperature": llm_cfg.get("temperature", 0.1),
        "max_tokens": llm_cfg.get("max_tokens", 500),
        "app_context": app_name,
        "provider": asr_settings.cleanup_provider,
        "gemini_model": asr_settings.cleanup_model,
        "timeout_s": asr_settings.cleanup_timeout_seconds,
    }


def _clean_cloud_transcript(raw_text: str, cleanup_level: str, app_name: str | None) -> str:
    """Run snippet expansion and cleanup using configuration stored on the VM."""
    snippets = load_snippets()
    if is_exact_shortcut(raw_text, snippets):
        return expand_snippets(raw_text, snippets)
    return clean_transcript(raw_text, **_cloud_cleanup_kwargs(cleanup_level, app_name)).strip()


def _tiered_cloud_cleanup(raw_text: str, cleanup_level: str, app_name: str | None) -> tuple[str, str]:
    """Gemini backend tiers: none/light bypass, medium rule pass, high LLM with a deadline."""
    snippets = load_snippets()
    if is_exact_shortcut(raw_text, snippets):
        return expand_snippets(raw_text, snippets), "snippet"
    if cleanup_level in {"none", "light"}:
        return raw_text.strip(), "bypass"
    if cleanup_level == "medium":
        from ..core.text_rules import rule_cleanup

        return rule_cleanup(raw_text), "rules"
    text, status = clean_transcript_with_status(raw_text, **_cloud_cleanup_kwargs(cleanup_level, app_name))
    return text.strip(), status


def register_hotkey_updater(updater: Callable[[str], bool]) -> None:
    """Register the application callback used to apply a new hotkey immediately."""
    global _hotkey_updater
    _hotkey_updater = updater


def register_runtime_config_updater(updater: Callable[[dict[str, Any]], None]) -> None:
    """Register the application callback for settings changed at runtime."""
    global _runtime_config_updater
    _runtime_config_updater = updater


def register_desktop_account(client) -> None:
    global _desktop_account_client
    _desktop_account_client = client


async def _account_history_from_cloud(method: str, path: str, params: dict | None = None):
    """Ask Hush Cloud for the signed-in account's history on behalf of the desktop dashboard.

    The desktop app keeps no history of its own. Its dashboard shows the
    account's history by asking the cloud service with the desktop session,
    which never reaches the browser. Returns ``(status, body)``, or ``None``
    when this is not the desktop app, nobody is signed in, or the service
    cannot be reached; the page then falls back to the cloud dashboard link.
    """
    client = _desktop_account_client
    if _history_enabled or _cloud_mode_enabled() or client is None:
        return None
    call = getattr(client, "cloud_api", None)
    if call is None:
        return None
    try:
        status, body = await asyncio.to_thread(call, method, path, params)
    except Exception:
        return None
    # An expired or revoked session is "not available", never a sign-in error
    # for the local page, which would otherwise show its connection screen.
    if status in {401, 403} or status >= 500:
        return None
    return status, body


async def _change_account_history(method: str, path: str):
    result = await _account_history_from_cloud(method, path)
    if result is None:
        return JSONResponse(
            {"error": "Could not reach your Hush Cloud history. Open the cloud dashboard to manage it."},
            status_code=409,
        )
    status, body = result
    if status == 200:
        return {"ok": True}
    message = body.get("error") if isinstance(body, dict) else None
    return JSONResponse(
        {"error": message if isinstance(message, str) else "Hush Cloud could not change your history."},
        status_code=404 if status == 404 else 409,
    )


def _history_source_headers(available: bool) -> dict[str, str]:
    source = "cloud"
    if not available:
        # "signed-out" tells the page to drop rows it already shows; a plain
        # outage ("unavailable") lets it keep them.
        try:
            signed_in = bool(_desktop_account_client.status().get("connected"))
        except Exception:
            signed_in = False
        source = "unavailable" if signed_in else "signed-out"
    return {"X-Hush-History-Source": source, "Cache-Control": "no-store"}


def begin_onboarding_reconnect_window() -> None:
    """Clear the reconnect signal before Hush resumes an unfinished setup."""
    _onboarding_reconnect_event.clear()


def wait_for_onboarding_reconnect(timeout_seconds: float) -> bool:
    """Wait briefly for the existing onboarding page to resume permission polling."""
    return _onboarding_reconnect_event.wait(timeout_seconds)


def push_event(event: dict):
    """
    Push a live event to all connected dashboard clients.
    Thread-safe — called from the pipeline thread.
    """
    global _event_loop
    owner = account_owner.get()
    if event.get("type") == "status" and "updated_at" not in event:
        event = {**event, "updated_at": time.time() * 1000 if owner else _state.get("status_updated_at", 0)}
    if _event_loop is None or _event_loop.is_closed():
        return

    is_level = event.get("type") == "audio_level"

    def _do_push():
        with _sub_lock:
            for subscriber_owner, q in _subscribers:
                if subscriber_owner != owner:
                    continue
                # Voice-level ticks are decoration: never let them fill a slow
                # tab's queue and push out a status or transcript event.
                if is_level and q.qsize() >= max(1, q.maxsize // 2):
                    continue
                try:
                    q.put_nowait(event)
                except asyncio.QueueFull:
                    pass

    _event_loop.call_soon_threadsafe(_do_push)


# ── App ───────────────────────────────────────────────────────────── #

if _FASTAPI_OK:
    app = FastAPI(title="Hush", docs_url=None, redoc_url=None)

    _source_ui_dir = pathlib.Path(__file__).parent / "ui"
    _bundle_ui_dir = pathlib.Path(sys.executable).parent.parent / "Resources" / "ui"
    _UI_DIR = _source_ui_dir if _source_ui_dir.exists() else _bundle_ui_dir

    @app.middleware("http")
    async def _require_authenticated_api(request: Request, call_next):
        """Reject untrusted hosts, unauthenticated APIs, and cross-origin writes."""
        # Infrastructure probes use Pod IP Host headers. Only these read-only
        # probe handlers bypass the application's canonical-host boundary.
        if request.method == "GET" and request.url.path in {"/health", "/ready"}:
            return await call_next(request)
        request_host = urlsplit(f"//{request.headers.get('host', '')}").hostname
        if not request_host or request_host.lower() not in _allowed_web_hosts():
            return JSONResponse({"error": "Untrusted host."}, status_code=403)
        owner = ""
        public = _is_public_http_path(request.url.path)
        if not public:
            if _account_mode():
                credentials = await _account_credentials(request)
                if not credentials:
                    return JSONResponse(
                        {"error": "Sign in to Hush.", "account_mode": True},
                        status_code=401, headers={"Cache-Control": "no-store"},
                    )
                owner = credentials[0]
                request.state.account_expires_at = credentials[1]
            elif not _request_token_is_valid(request):
                return JSONResponse({"error": "Invalid or missing team token."}, status_code=401)
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            native = _account_mode() and request.url.path in {
                "/account/desktop/exchange", "/account/desktop/session",
            }
            if not native and not _request_origin_is_trusted(request):
                return JSONResponse({"error": "Cross-origin request rejected."}, status_code=403)
        scope = account_owner.set(owner)
        try:
            response = await call_next(request)
        finally:
            account_owner.reset(scope)
        if _cloud_mode_enabled() and not public:
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.middleware("http")
    async def _log_http_request(request: Request, call_next):
        """Write one safe, structured result for each HTTP request."""
        started = time.monotonic()
        request_id = uuid.uuid4().hex
        status_code = 500
        error_class = None
        try:
            response = await call_next(request)
            status_code = response.status_code
            response.headers["X-Request-ID"] = request_id
            return response
        except Exception as exc:
            error_class = type(exc).__name__
            raise
        finally:
            route = next(
                (candidate.path for candidate in app.routes
                 if candidate.matches(request.scope)[0] == Match.FULL),
                "<unmatched>",
            )
            record = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "severity": "ERROR" if status_code >= 500 else "INFO",
                "event": "http_request",
                "method": request.method,
                "route": route,
                "status_code": status_code,
                "duration_ms": round((time.monotonic() - started) * 1000, 2),
                "request_id": request_id,
                "release_sha": os.getenv("HUSH_RELEASE_SHA", "unknown"),
            }
            if error_class:
                record["error_class"] = error_class
            print(json.dumps(record, separators=(",", ":")), flush=True)

    @app.on_event("startup")
    async def _startup():
        global _event_loop, _managed_startup_error, _gemini_maintenance
        _managed_startup_error = None
        if _account_preview_enabled():
            if not managed_state_enabled():
                raise RuntimeError("Hush accounts require managed PostgreSQL.")
            PasswordIdentity(os.getenv("HUSH_IDENTITY_API_KEY", ""))
        if managed_state_enabled():
            try:
                managed = await asyncio.to_thread(initialize_managed_state)
                if not _account_mode():
                    saved_settings = await asyncio.to_thread(managed.get_settings)
                    for key in ("cleanup_level", "hotkey", "asr_engine", "ollama_model"):
                        if key in saved_settings:
                            _state[key] = saved_settings[key]
            except Exception as exc:
                _managed_startup_error = str(exc)
                raise RuntimeError(
                    "Hush could not initialize its managed state dependencies."
                ) from exc
        _validate_cloud_configuration()
        if _account_mode():
            await asyncio.to_thread(get_managed_state().verify_account_isolation)
        if os.getenv("HUSH_WARM_MODEL") == "1":
            # Whisper stays loaded with Gemini selected: it is the per-request fallback.
            await asyncio.to_thread(_get_web_transcriber)
        asr_settings = cloud_asr_settings()
        if asr_settings.backend == "gemini-live":
            _gemini_maintenance = asyncio.create_task(
                _get_gemini_transcriber().maintain(("SMART", "VERBATIM")))
            if asr_settings.cleanup_provider == "gemini":
                asyncio.get_running_loop().run_in_executor(None, _warm_gemini_cleaner, asr_settings.cleanup_model)
        print(f"[api] Cloud ASR backend: {asr_settings.backend}")
        _event_loop = asyncio.get_running_loop()
        if _history_enabled:
            _history.init_db()
        print("[api] Server ready at http://localhost:57327")

    @app.on_event("shutdown")
    async def _shutdown():
        if _gemini_maintenance is not None:
            _gemini_maintenance.cancel()
        if _gemini_transcriber is not None:
            await _gemini_transcriber.close()
        if managed_state_enabled():
            await asyncio.to_thread(get_managed_state().close)

    # ── Dashboard HTML ──────────────────────────────────────────── #

    @app.get("/")
    async def index(request: Request):
        if _account_mode() and not await _account_credentials(request):
            return RedirectResponse("/account", status_code=303, headers={"Cache-Control": "no-store"})
        html_path = _UI_DIR / "index.html"
        if html_path.exists():
            return FileResponse(str(html_path))
        return JSONResponse({"error": "Dashboard UI not found"}, status_code=404)

    @app.get("/ui/{path:path}")
    async def static_files(path: str):
        ui_root = _UI_DIR.resolve()
        file_path = (ui_root / path).resolve()
        try:
            file_path.relative_to(ui_root)
        except ValueError:
            return JSONResponse({"error": "Not found"}, status_code=404)
        if file_path.is_file():
            return FileResponse(str(file_path))
        return JSONResponse({"error": "Not found"}, status_code=404)

    # ── REST endpoints ──────────────────────────────────────────── #

    @app.get("/account")
    async def account_page():
        if not _account_preview_enabled():
            return JSONResponse({"error": "Not found."}, status_code=404)
        return FileResponse(_UI_DIR / "account.html", headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": (
                "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; img-src data:; "
                "connect-src 'self'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'"
            ),
        })

    @app.api_route("/account/session", methods=["GET", "POST", "DELETE"])
    async def account_session(request: Request):
        from sqlalchemy.exc import SQLAlchemyError

        from ..cloud.account_sessions import SESSION_SECONDS

        if not _account_preview_enabled():
            return JSONResponse({"error": "Not found."}, status_code=404)
        headers = {"Cache-Control": "no-store"}
        if request.method != "GET" and urlsplit(request.headers.get("origin", "")).scheme != "https":
            return JSONResponse({"error": "HTTPS is required."}, status_code=403, headers=headers)
        cookie = _ACCOUNT_COOKIE
        token = request.cookies.get(cookie, "")
        try:
            sessions = get_managed_state().account_sessions()
            if request.method == "GET":
                connected = await asyncio.to_thread(sessions.resolve, token) is not None
                return JSONResponse({"connected": connected, **({"dashboard": True} if _account_mode() else {})}, headers=headers)
            if request.method == "DELETE":
                await asyncio.to_thread(sessions.revoke, token)
                response = JSONResponse({"connected": False}, headers=headers)
                response.delete_cookie(cookie, secure=True, httponly=True, samesite="strict")
                return response
            if request.headers.get("content-type", "").split(";", 1)[0].lower() != "application/json":
                return JSONResponse({"error": "Expected JSON."}, status_code=415, headers=headers)
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > 32_768:
                    return JSONResponse({"error": "Request is too large."}, status_code=413, headers=headers)
                body.extend(chunk)
            try:
                credentials = json.loads(body)
            except ValueError:
                credentials = None
            if not isinstance(credentials, dict) or not all(
                isinstance(credentials.get(key), str) for key in ("email", "password")
            ):
                return JSONResponse({"error": "Enter an email and password."}, status_code=400, headers=headers)
            email, password = credentials["email"], credentials["password"]
            if not await asyncio.to_thread(sessions.allow_login_attempt, email):
                return JSONResponse({"error": "Try signing in again later."}, status_code=429, headers=headers)
            identity = PasswordIdentity(os.environ["HUSH_IDENTITY_API_KEY"])
            invited = await asyncio.to_thread(sessions.invited_ids)
            user_id = await asyncio.to_thread(identity.authenticate, email, password, invited_user_ids=invited)
            new_token = await asyncio.to_thread(sessions.issue, user_id, replace_token=token)
            if new_token is None:
                raise PasswordSignInRejected
            response = JSONResponse({"connected": True, **({"dashboard": True} if _account_mode() else {})}, headers=headers)
            response.set_cookie(cookie, new_token, max_age=SESSION_SECONDS, secure=True, httponly=True, samesite="strict")
            return response
        except PasswordSignInRejected:
            return JSONResponse({"error": "Sign-in was rejected."}, status_code=401, headers=headers)
        except (ManagedStateError, PasswordSignInUnavailable, SQLAlchemyError):
            return JSONResponse({"error": "Sign-in is temporarily unavailable."}, status_code=503, headers=headers)

    @app.post("/browser-session")
    async def start_browser_session(request: Request):
        if not _cloud_mode_enabled() or _account_mode():
            return JSONResponse({"error": "Not found."}, status_code=404)
        if urlsplit(request.headers.get("origin", "")).scheme != "https":
            return JSONResponse({"error": "HTTPS is required."}, status_code=403)
        token = _team_token()
        provided = _request_token(request)
        if not token or not provided or not hmac.compare_digest(provided.encode(), token.encode()):
            return JSONResponse({"error": "Invalid or missing team token."}, status_code=401)
        response = JSONResponse({"connected": True}, headers={"Cache-Control": "no-store"})
        response.set_cookie(
            _BROWSER_SESSION_COOKIE,
            _create_browser_session(token),
            max_age=_BROWSER_SESSION_SECONDS,
            secure=True,
            httponly=True,
            samesite="strict",
        )
        return response

    @app.post("/account/desktop/{action}")
    async def desktop_account_exchange(action: str, request: Request):
        from sqlalchemy.exc import SQLAlchemyError

        headers = {"Cache-Control": "no-store"}
        if not _account_mode() or action not in {"authorize", "exchange"}:
            return JSONResponse({"error": "Not found."}, status_code=404, headers=headers)
        if action == "authorize" and urlsplit(request.headers.get("origin", "")).scheme != "https":
            return JSONResponse({"error": "HTTPS is required."}, status_code=403, headers=headers)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 512:
                return JSONResponse({"error": "Request is too large."}, status_code=413, headers=headers)
            body.extend(chunk)
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if not isinstance(data, dict) or not all(isinstance(value, str) for value in data.values()):
            return JSONResponse({"error": "Invalid sign-in request."}, status_code=400, headers=headers)
        try:
            sessions = get_managed_state().account_sessions()
            if action == "authorize":
                browser_token = request.cookies.get(_ACCOUNT_COOKIE, "")
                code = await asyncio.to_thread(sessions.authorize_desktop, browser_token, data.get("challenge", ""))
                if code:
                    return JSONResponse({"code": code}, headers=headers)
            else:
                result = await asyncio.to_thread(
                    sessions.exchange_desktop, data.get("code", ""), data.get("verifier", ""),
                )
                if result:
                    return JSONResponse({"token": result[0], "expires_at": result[1]}, headers=headers)
        except (ManagedStateError, SQLAlchemyError):
            return JSONResponse({"error": "Sign-in is temporarily unavailable."}, status_code=503, headers=headers)
        return JSONResponse({"error": "Desktop sign-in was rejected."}, status_code=401, headers=headers)

    @app.api_route("/account/desktop/session", methods=["GET", "DELETE"])
    async def desktop_account_session(request: Request):
        from sqlalchemy.exc import SQLAlchemyError

        headers = {"Cache-Control": "no-store"}
        if not _account_mode():
            return JSONResponse({"error": "Not found."}, status_code=404, headers=headers)
        token = _request_token(request) or ""
        if request.method == "DELETE":
            try:
                sessions = get_managed_state().account_sessions()
                await asyncio.to_thread(sessions.revoke, token, kind="desktop")
            except (ManagedStateError, SQLAlchemyError):
                return JSONResponse({"error": "Sign-out is temporarily unavailable."}, status_code=503, headers=headers)
            return JSONResponse({"connected": False}, headers=headers)
        resolved = await _resolve_account(token, kind="desktop")
        if not resolved:
            return JSONResponse({"error": "Sign in to Hush."}, status_code=401, headers=headers)
        return JSONResponse({"connected": True, "expires_at": resolved[1]}, headers=headers)

    @app.delete("/browser-session")
    async def end_browser_session():
        if not _cloud_mode_enabled():
            return JSONResponse({"error": "Not found."}, status_code=404)
        response = JSONResponse({"connected": False}, headers={"Cache-Control": "no-store"})
        response.delete_cookie(_BROWSER_SESSION_COOKIE, secure=True, httponly=True, samesite="strict")
        return response

    @app.get("/health")
    async def get_health():
        return {"status": "ok"}

    @app.get("/internal/demo-error")
    async def demo_error(request: Request):
        """A disabled-by-default, authenticated 5xx for observability demos."""
        if os.getenv("HUSH_ENABLE_DEMO_ERROR") != "1" or not _team_token():
            return JSONResponse({"error": "Not found"}, status_code=404)
        if not _token_matches(_request_token(request)):
            return JSONResponse({"error": "Invalid or missing team token."}, status_code=401)
        return JSONResponse({"error": "Controlled demonstration error"}, status_code=503)

    @app.get("/ready")
    async def get_readiness():
        """Report whether every required managed dependency is usable."""
        if pathlib.Path("/tmp/hush-draining").exists():
            return JSONResponse({"status": "not-ready", "reason": "draining"}, status_code=503)
        if _managed_startup_error:
            return JSONResponse(
                {"status": "not-ready", "error": "managed state initialization failed"},
                status_code=503,
            )
        if not managed_state_enabled():
            return {"status": "ready", "mode": "local", "release_sha": os.getenv("HUSH_RELEASE_SHA", "unknown")}
        checks = await asyncio.to_thread(get_managed_state().check_ready)
        checks["model"] = os.getenv("HUSH_WARM_MODEL") != "1" or _web_transcriber is not None
        if not all(checks.values()):
            return JSONResponse(
                {"status": "not-ready", "checks": checks}, status_code=503
            )
        return {"status": "ready", "mode": "managed", "checks": checks,
                "release_sha": os.getenv("HUSH_RELEASE_SHA", "unknown")}

    @app.get("/history")
    async def get_history(limit: int = 200, offset: int = 0):
        if not _history_enabled:
            result = await _account_history_from_cloud(
                "GET", "/history", {"limit": limit, "offset": offset},
            )
            entries = result[1] if result and result[0] == 200 and isinstance(result[1], list) else None
            return JSONResponse(
                [entry for entry in entries or [] if isinstance(entry, dict)],
                headers=_history_source_headers(entries is not None),
            )
        return _history.get_entries(limit=limit, offset=offset)

    @app.get("/stats")
    async def get_stats():
        if not _history_enabled:
            empty = {"total_words": 0, "avg_wpm": 0, "active_days": 0}
            result = await _account_history_from_cloud("GET", "/stats")
            if result and result[0] == 200 and isinstance(result[1], dict):
                return {
                    key: value if isinstance(value := result[1].get(key), (int, float)) else 0
                    for key in empty
                }
            return empty
        return _history.get_stats()

    @app.get("/status")
    async def get_status(request: Request):
        saved = {}
        if managed_state_enabled():
            try:
                saved = await asyncio.to_thread(lambda: get_managed_state().get_settings())
            except ManagedStateError:
                pass
        sessions = _cloud_sessions_snapshot()
        if account_owner.get():
            status = _cloud_activity_status()
            defaults = {
                "cleanup_level": "light", "hotkey": "ctrl_l", "asr_engine": "whisper",
                "ollama_model": "llama3.2:3b", "web_model": pathlib.Path(_configured_whisper_model()).name,
            }
            return {
                **defaults, **saved, "account_mode": True, "status": status,
                "live_sessions": sessions, "account_expires_at": request.state.account_expires_at,
            }
        state = {**_state, **saved, "live_sessions": sessions}
        if _desktop_account_client is not None and not _cloud_mode_enabled():
            state["desktop_account"] = _desktop_account_client.status()
        return state

    @app.post("/desktop-account/{action}")
    async def local_desktop_account(action: str):
        if _cloud_mode_enabled() or _desktop_account_client is None:
            return JSONResponse({"error": "Desktop sign-in is unavailable."}, status_code=404)
        try:
            if action == "connect":
                _desktop_account_client.connect()
            elif action == "disconnect":
                await asyncio.to_thread(_desktop_account_client.disconnect)
            else:
                return JSONResponse({"error": "Not found."}, status_code=404)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)
        return _desktop_account_client.status()

    @app.post("/transcribe")
    async def post_transcribe(request: Request):
        if not _cloud_work_slots.acquire(blocking=False):
            return JSONResponse(
                {"error": "This replica is busy. Please retry shortly."},
                status_code=429, headers={"Retry-After": "2"},
            )
        try:
            return await _post_transcribe(request)
        finally:
            _cloud_work_slots.release()

    async def _post_transcribe(request: Request):
        if not _history_enabled:
            return JSONResponse(
                {"error": "Diagnostic upload is available on the cloud dashboard only."},
                status_code=409,
            )
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > _WEB_AUDIO_MAX_BYTES:
                    return JSONResponse(
                        {"error": "Audio file exceeds the 10 MB limit."},
                        status_code=413,
                    )
            except ValueError:
                return JSONResponse({"error": "Invalid Content-Length header."}, status_code=400)

        try:
            payload = await _read_web_audio(request)
            audio = _decode_web_wav(payload)
        except WebAudioError as exc:
            status_code = 413 if "10 MB limit" in str(exc) else 400
            return JSONResponse({"error": str(exc)}, status_code=status_code)

        upload: dict[str, Any] | None = None
        if managed_state_enabled():
            try:
                upload = await asyncio.to_thread(
                    get_managed_state().store_upload,
                    payload,
                    request.headers.get("x-hush-filename"),
                )
            except ManagedStateError as exc:
                print(f"[api] Cloud Storage upload failed: {exc}")
                return JSONResponse(
                    {"error": "The recording could not be stored."}, status_code=503
                )

        _change_web_transcription_count(1)
        try:
            text = await asyncio.to_thread(_transcribe_web_audio, audio)
            if account_owner.get() and not await _account_credentials(request):
                if upload:
                    await asyncio.to_thread(get_managed_state().remove_recording, uuid.UUID(upload["id"]))
                return JSONResponse({"error": "Sign in again to continue."}, status_code=401)
            history_id = None
            if text:
                history_id = _history.save_entry(
                    raw=text,
                    clean=text,
                    level="none",
                    app="Web upload",
                    client_id="web-upload",
                    status="final",
                )
                entry = _history.get_entry(history_id)
                if entry:
                    push_event({"type": "new_entry", "entry": entry})
            if upload is not None:
                await asyncio.to_thread(
                    get_managed_state().complete_upload,
                    upload["id"],
                    history_id,
                )
                upload["status"] = "completed"
            response: dict[str, Any] = {"text": text, "history_id": history_id}
            if upload is not None:
                response["upload"] = (
                    {key: upload[key] for key in ("id", "original_filename", "size_bytes", "status")}
                    if account_owner.get() else upload
                )
            return response
        except RuntimeError as exc:
            print(f"[api] Web transcriber unavailable: {type(exc).__name__}")
            if upload is not None:
                await asyncio.to_thread(
                    get_managed_state().fail_upload,
                    upload["id"],
                    "transcription model unavailable",
                )
            return JSONResponse(
                {"error": "The transcription model could not be loaded."},
                status_code=503,
            )
        except Exception as exc:
            print(f"[api] Browser transcription failed: {type(exc).__name__}")
            if upload is not None:
                try:
                    await asyncio.to_thread(
                        get_managed_state().fail_upload,
                        upload["id"],
                        "transcription failed",
                    )
                except Exception:
                    pass
            return JSONResponse({"error": "Transcription failed."}, status_code=500)
        finally:
            _change_web_transcription_count(-1)

    @app.post("/settings")
    async def post_settings(request: Request):
        try:
            data = await request.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return JSONResponse({"error": "A settings object is required."}, status_code=400)
        allowed = {"cleanup_level", "hotkey", "asr_engine", "ollama_model"}
        if isinstance(data.get("cleanup_level"), str):
            data["cleanup_level"] = normalize_cleanup_level(data["cleanup_level"])
        if "cleanup_level" in data and data["cleanup_level"] not in _VALID_CLEANUP_LEVELS:
            return JSONResponse({"error": "Invalid cleanup level."}, status_code=400)
        if "asr_engine" in data and data["asr_engine"] not in _VALID_ASR_ENGINES:
            return JSONResponse({"error": "Invalid speech recognition engine."}, status_code=400)
        if "ollama_model" in data and (
            not isinstance(data["ollama_model"], str) or not data["ollama_model"].strip()
        ):
            return JSONResponse({"error": "A valid language model is required."}, status_code=400)
        if "hotkey" in data:
            if not isinstance(data["hotkey"], str) or not data["hotkey"].strip():
                return JSONResponse({"error": "A valid hotkey is required."}, status_code=400)
            if _hotkey_updater is not None and not _hotkey_updater(data["hotkey"]):
                return JSONResponse({"error": "Could not apply the selected hotkey."}, status_code=400)
        if account_owner.get():
            settings = {key: data[key] for key in allowed - {"hotkey"} if key in data}
            if "vocabulary" in data:
                words = data["vocabulary"]
                if not isinstance(words, list) or len(words) > 100 or not all(
                    isinstance(word, str) and 0 < len(word.strip()) <= 80 for word in words
                ):
                    return JSONResponse({"error": "Provide up to 100 vocabulary terms of 80 characters each."}, status_code=400)
                settings["vocabulary"] = list(dict.fromkeys(word.strip() for word in words))
            managed = get_managed_state()
            await asyncio.to_thread(managed.set_settings, settings)
            return {"ok": True, "state": await asyncio.to_thread(managed.get_settings), "restart_required": []}
        for k, v in data.items():
            if k in allowed:
                _state[k] = v
        runtime_updates = {
            key: data[key]
            for key in ("cleanup_level", "asr_engine", "ollama_model")
            if key in data
        }
        if runtime_updates and _runtime_config_updater is not None:
            _runtime_config_updater(runtime_updates)
        # Persist cleanup_level to config if changed
        if "cleanup_level" in data:
            _persist_cleanup_level(data["cleanup_level"])
        if "asr_engine" in data or "ollama_model" in data:
            _persist_runtime_settings(runtime_updates)
        if "hotkey" in data:
            _persist_hotkey(data["hotkey"])
        return {
            "ok": True,
            "state": dict(_state),
            "restart_required": ["asr_engine"] if "asr_engine" in data else [],
        }

    @app.get("/snippets")
    async def get_snippets():
        if not _history_enabled:
            return {"path": "cloud", "snippets": [], "version": ""}
        snippets, version = get_snippets_snapshot()
        return {
            "path": "cloud-sql" if managed_state_enabled() else str(SNIPPETS_PATH),
            "snippets": [
                {**snippet, "index": index, "version": version}
                for index, snippet in enumerate(snippets)
            ],
            "version": version,
        }

    @app.post("/snippets")
    async def post_snippet(request: Request):
        if not _history_enabled:
            return JSONResponse(
                {"error": "Manage snippets from the cloud dashboard."}, status_code=409
            )
        try:
            data = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return JSONResponse({"error": "Malformed JSON."}, status_code=400)
        if not isinstance(data, dict):
            return JSONResponse({"error": "A snippet object is required."}, status_code=400)
        try:
            snippets = add_snippet(
                data.get("name", ""),
                data.get("shortcut", ""),
                data.get("text", ""),
            )
            return {"ok": True, "snippets": snippets}
        except (AttributeError, TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @app.put("/snippets/{snippet_index}")
    async def put_snippet(snippet_index: int, request: Request):
        if not _history_enabled:
            return JSONResponse(
                {"error": "Manage snippets from the cloud dashboard."}, status_code=409
            )
        try:
            data = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return JSONResponse({"error": "Malformed JSON."}, status_code=400)
        if not isinstance(data, dict):
            return JSONResponse({"error": "A snippet object is required."}, status_code=400)
        try:
            snippets = update_snippet(
                snippet_index,
                data.get("name", ""),
                data.get("shortcut", ""),
                data.get("text", ""),
            )
            return {"ok": True, "snippets": snippets}
        except IndexError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (AttributeError, TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @app.delete("/snippets/{snippet_index}")
    async def delete_snippet(snippet_index: int, version: str | None = None):
        if not _history_enabled:
            return JSONResponse(
                {"error": "Manage snippets from the cloud dashboard."}, status_code=409
            )
        if not version:
            return JSONResponse(
                {"error": "A snippet list version is required."},
                status_code=428,
            )
        try:
            return {"ok": True, "snippets": remove_snippet(snippet_index, version)}
        except SnippetConflictError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except IndexError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)

    @app.delete("/history")
    async def clear_history():
        if not _history_enabled:
            return await _change_account_history("DELETE", "/history")
        if account_owner.get():
            await asyncio.to_thread(get_managed_state().remove_all_transcript_recordings)
        await asyncio.to_thread(_history.clear_all)
        return {"ok": True}

    @app.delete("/history/{entry_id}")
    async def delete_entry(entry_id: int):
        if not _history_enabled:
            return await _change_account_history("DELETE", f"/history/{int(entry_id)}")
        if account_owner.get():
            if not await asyncio.to_thread(_history.get_entry, entry_id):
                return JSONResponse({"error": "Transcript not found."}, status_code=404)
            await asyncio.to_thread(get_managed_state().remove_transcript_recordings, entry_id)
        await asyncio.to_thread(_history.delete_entry, entry_id)
        return {"ok": True}

    @app.get("/recordings")
    async def recordings():
        if not account_owner.get():
            return JSONResponse({"error": "Not found."}, status_code=404)
        return await asyncio.to_thread(get_managed_state().list_recordings)

    @app.get("/recordings/{recording_id}")
    async def download_recording(recording_id: uuid.UUID, request: Request):
        if not account_owner.get():
            return JSONResponse({"error": "Not found."}, status_code=404)
        contents = await asyncio.to_thread(get_managed_state().read_recording, recording_id)
        if not await _account_credentials(request):
            return JSONResponse({"error": "Sign in to Hush."}, status_code=401)
        if contents is None:
            return JSONResponse({"error": "Recording not found."}, status_code=404)
        return Response(contents, media_type="audio/wav", headers={
            "Content-Disposition": 'attachment; filename="hush-recording.wav"',
            "X-Content-Type-Options": "nosniff",
        })

    @app.delete("/recordings/{recording_id}")
    async def delete_recording(recording_id: uuid.UUID):
        if not account_owner.get() or not await asyncio.to_thread(
            get_managed_state().remove_recording, recording_id,
        ):
            return JSONResponse({"error": "Recording not found."}, status_code=404)
        return {"ok": True}

    # ── Live cloud transcription ─────────────────────────────────── #

    @app.websocket("/ws/transcribe")
    async def websocket_transcribe(websocket: WebSocket):
        from sqlalchemy.exc import SQLAlchemyError

        if not _history_enabled:
            await websocket.close(code=1008, reason="Cloud transcription is disabled locally.")
            return
        provided_token = _request_token(websocket) or ""
        owner = ""
        if _account_mode():
            host = urlsplit(f"//{websocket.headers.get('host', '')}").hostname
            identity = await _resolve_account(provided_token, kind="desktop") if host in _allowed_web_hosts() else None
            if not identity or identity[1] - time.time() < 150:
                await websocket.close(code=1008, reason="Sign in again before recording.")
                return
            owner = identity[0]
        elif not _token_matches(provided_token):
            await websocket.close(code=1008, reason="Invalid or missing team token.")
            return

        await websocket.accept()
        # A desktop client may open this connection before the hotkey is pressed.
        # It is told so here, and it holds no work slot until its valid start
        # message arrives.
        try:
            await websocket.send_json({"type": "standby_ready"})
        except (WebSocketDisconnect, RuntimeError, OSError):
            return
        accepted_at = time.monotonic()
        slot_held = False
        session_id = uuid.uuid4().hex[:16]
        client_id = "unknown"
        app_name: str | None = None
        cleanup_level = "light"
        asr_settings = cloud_asr_settings()
        use_gemini = asr_settings.backend == "gemini-live"
        sample_width = 4
        encoding = "float32le"
        audio_chunks: list[np.ndarray] = []
        total_samples = 0
        last_partial_at = 0.0
        last_partial_text = ""
        partial_task: asyncio.Task | None = None
        ready_snapshot: asyncio.Task | None = None
        gemini_session = None
        preview_pump: asyncio.Task | None = None
        interim = {"text": ""}
        interim_ready = asyncio.Event()
        session_registered = False
        final_sent = False
        disconnected = False
        raw_text = ""
        clean_text = ""
        from ..core.live_preview import TranscriptPreview

        preview_state = TranscriptPreview() if os.getenv("HUSH_SEGMENT_PREVIEW") == "1" else None
        early_transcript = os.getenv("HUSH_EARLY_TRANSCRIPT") == "1"
        latency_metrics = os.getenv("HUSH_LATENCY_METRICS") == "1"
        timings = {}
        owner_scope = account_owner.set(owner)
        next_check = time.monotonic() + 2

        async def verify_session():
            if owner and not await _resolve_account(provided_token, kind="desktop"):
                raise WebAudioError("Sign in again to continue.")

        async def share_preview(event):
            if owner:
                try:
                    snapshot = {"activity": _cloud_activity_status(), "updated_at": time.time() * 1000, **event}
                    await asyncio.to_thread(get_managed_state().publish_live_snapshot, session_id, snapshot)
                except Exception:
                    # Dictation remains usable if the optional preview relay is unavailable.
                    print("[api] Could not share the live preview across replicas.")

        async def deliver(event):
            nonlocal disconnected
            if not disconnected:
                try:
                    await websocket.send_json(event)
                except (WebSocketDisconnect, RuntimeError, OSError):
                    disconnected = True
            push_event(event)

        async def emit_partial(text, end_sample, verify=True):
            nonlocal last_partial_text
            if verify:
                await verify_session()
            if text and text != last_partial_text:
                last_partial_text = text
                metadata = preview_state.update(text, end_sample) if preview_state else {}
                _set_cloud_session(session_id, partial=text, **metadata)
                event = {
                    "type": "partial_transcript", "session_id": session_id,
                    "client_id": client_id, "text": text, **metadata,
                }
                await deliver(event)
                await share_preview({**event, "session": {
                    "session_id": session_id, "client_id": client_id,
                    "status": "recording", "seconds": round(end_sample / _WEB_AUDIO_SAMPLE_RATE, 1), "partial": text,
                    **metadata,
                }})

        async def transcribe_partial(audio):
            try:
                text = await asyncio.to_thread(_transcribe_web_audio, audio)
            except Exception as exc:
                print(f"[api] Preview decode unavailable: {type(exc).__name__}")
                return "", audio.size
            await emit_partial(text, audio.size)
            return text, audio.size

        def on_interim(text):
            interim["text"] = text
            interim_ready.set()

        async def pump_previews():
            # Gemini interim results arrive faster than previews are useful; send the newest only.
            # The receive loop re-verifies the account every 2 s, so previews skip that lookup.
            while True:
                await interim_ready.wait()
                interim_ready.clear()
                await emit_partial(interim["text"], total_samples, verify=False)

        def whisper_audio() -> np.ndarray:
            audio = np.concatenate(audio_chunks)
            return audio.astype(np.float32) / 32768.0 if audio.dtype == np.int16 else audio

        try:
            try:
                start_message = json.loads(
                    await asyncio.wait_for(websocket.receive_text(), timeout=_standby_idle_seconds())
                )
            except asyncio.TimeoutError:
                await websocket.close(code=1000, reason="Idle standby connection expired.")
                return
            except (TypeError, ValueError):
                start_message = None
            if not isinstance(start_message, dict):
                await websocket.send_json({
                    "type": "error",
                    "message": "The cloud session start message is invalid.",
                })
                return

            context = start_message.get("context", {})
            client_id = str(start_message.get("client_id", "")).strip()[:128]
            app_name = str(context.get("app", "")).strip()[:200] if isinstance(context, dict) else ""
            cleanup_level = normalize_cleanup_level(start_message.get("cleanup_level", "light"))
            encoding = start_message.get("encoding")
            valid_start = (
                start_message.get("type") == "start"
                and client_id
                and start_message.get("sample_rate") == _WEB_AUDIO_SAMPLE_RATE
                and start_message.get("channels") == 1
                and encoding in _CLOUD_SAMPLE_WIDTHS
                and cleanup_level in _VALID_CLEANUP_LEVELS
            )
            if not valid_start:
                await websocket.send_json({
                    "type": "error",
                    "message": "The cloud session settings are invalid.",
                })
                return
            sample_width = _CLOUD_SAMPLE_WIDTHS[encoding]
            if owner and time.monotonic() - accepted_at > 2:
                # The connection waited: apply the sign-in rule again before recording.
                identity = await _resolve_account(provided_token, kind="desktop")
                if not identity or identity[0] != owner or identity[1] - time.time() < 150:
                    await websocket.close(code=1008, reason="Sign in again before recording.")
                    return
            if not _cloud_work_slots.acquire(blocking=False):
                await websocket.send_json({"type": "error", "message": "This replica is busy. Please retry shortly."})
                await websocket.close(code=1013)
                return
            slot_held = True
            if owner:
                saved = await asyncio.to_thread(get_managed_state().get_settings)
                cleanup_level = normalize_cleanup_level(saved.get("cleanup_level", "light"))
                if cleanup_level not in _VALID_CLEANUP_LEVELS:
                    cleanup_level = "light"
            if use_gemini:
                gemini_session = _get_gemini_transcriber().start(
                    "VERBATIM" if cleanup_level == "none" else "SMART", on_interim)
                preview_pump = asyncio.create_task(pump_previews())
            session_registered = True
            _set_cloud_session(
                session_id,
                client_id=client_id,
                app=app_name or None,
                status="recording",
                partial="",
                seconds=0.0,
            )
            update_state(status="recording")
            push_event({"type": "status", "value": "recording"})
            await websocket.send_json({"type": "session_started", "session_id": session_id})
            await share_preview({"type": "live_session", "session": {
                "session_id": session_id, "client_id": client_id, "status": "recording", "seconds": 0,
            }})

            while True:
                if owner and time.monotonic() >= next_check:
                    await verify_session()
                    next_check = time.monotonic() + 2
                if owner:
                    try:
                        message = await asyncio.wait_for(websocket.receive(), timeout=2)
                    except asyncio.TimeoutError:
                        await verify_session()
                        continue
                else:
                    message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    disconnected = True
                    final_started = time.monotonic()
                    break

                payload = message.get("bytes")
                if payload is not None:
                    if not payload or len(payload) % sample_width:
                        raise WebAudioError(f"Audio chunks must contain {encoding} samples.")
                    if len(payload) > _CLOUD_MAX_CHUNK_BYTES:
                        raise WebAudioError("An audio chunk exceeded the 256 KB limit.")
                    remaining = _CLOUD_MAX_AUDIO_SAMPLES - total_samples
                    payload = payload[:remaining * sample_width]
                    total_samples += len(payload) // sample_width
                    if sample_width == 2:
                        chunk = np.frombuffer(payload, dtype="<i2").copy()
                    else:
                        chunk = np.frombuffer(payload, dtype="<f4").copy()
                        if not np.isfinite(chunk).all():
                            raise WebAudioError("Audio chunks must contain finite samples.")
                        chunk = np.clip(chunk, -1.0, 1.0)
                        if use_gemini:
                            chunk = _pcm16_from_float32(chunk)
                    audio_chunks.append(chunk)
                    seconds = total_samples / _WEB_AUDIO_SAMPLE_RATE
                    _set_cloud_session(session_id, seconds=round(seconds, 1))
                    if use_gemini:
                        gemini_session.accept_chunk(chunk.tobytes())
                        if preview_pump.done():
                            preview_pump.result()  # Surface preview errors.
                        if total_samples >= _CLOUD_MAX_AUDIO_SAMPLES:
                            final_started = time.monotonic()
                            break
                        continue
                    if sample_width == 2:
                        audio_chunks[-1] = chunk.astype(np.float32) / 32768.0
                    if total_samples >= _CLOUD_MAX_AUDIO_SAMPLES:
                        final_started = time.monotonic()
                        break
                    now = time.monotonic()
                    if partial_task is not None and partial_task.done():
                        partial_task.result()  # Surface errors without dropping the audio receiver.
                    should_emit_partial = (
                        seconds >= _CLOUD_MIN_PARTIAL_SECONDS
                        and now - last_partial_at >= _CLOUD_PARTIAL_INTERVAL_SECONDS
                        and (partial_task is None or partial_task.done())
                    )
                    if should_emit_partial:
                        last_partial_at = now
                        # Only one preview decode per session; keep receiving microphone blocks.
                        partial_task = asyncio.create_task(transcribe_partial(np.concatenate(audio_chunks)))
                    continue

                text_payload = message.get("text")
                if text_payload is None:
                    continue
                try:
                    control = json.loads(text_payload)
                except json.JSONDecodeError as exc:
                    raise WebAudioError("Cloud control message is invalid JSON.") from exc
                if control.get("type") != "end_of_audio":
                    raise WebAudioError("Unsupported cloud control message.")
                final_started = time.monotonic()
                break

            if not total_samples:
                raise WebAudioError("No microphone audio was received.")

            update_state(status="processing")
            _set_cloud_session(session_id, status="processing")
            push_event({"type": "status", "value": "processing"})
            end_sample = total_samples
            asr_started = time.monotonic()
            try:
                if use_gemini:
                    result = await gemini_session.finalize()
                    preview_pump.cancel()
                    raw_text = result.text
                    timings["asr_backend"] = "gemini-live"
                    timings["asr_status"] = result.status
                    timings.update({f"gemini_{key}": value for key, value in result.timings.items()})
                    if result.status in {"error", "timeout"}:
                        print(f"[api] Gemini Live {result.status}; falling back to Whisper: {result.error}")
                        timings["asr_backend"] = "whisper-fallback"
                        raw_text = await asyncio.to_thread(_transcribe_web_audio, whisper_audio()) or raw_text
                    elif result.status == "incomplete":
                        print("[api] Gemini Live left words uncommitted; re-decoding the full recording")
                        try:
                            redecoded = await asyncio.to_thread(_transcribe_web_audio, whisper_audio())
                        except Exception as exc:
                            print(f"[api] Full-recording re-decode unavailable: {type(exc).__name__}")
                            redecoded = ""
                        if len((redecoded or "").split()) > len(raw_text.split()):
                            raw_text = redecoded
                            timings["asr_backend"] = "whisper-fallback"
                else:
                    partial_result = await partial_task if partial_task is not None else None
                    raw_text = partial_result[0] if partial_result and partial_result[1] == end_sample else await asyncio.to_thread(_transcribe_web_audio, whisper_audio())
            except Exception as exc:
                print(f"[api] Final decode unavailable: {type(exc).__name__}")
                raw_text = raw_text or last_partial_text or interim["text"]
                timings["asr_status"] = "recovered"
            raw_text = raw_text or last_partial_text or interim["text"]
            timings["final_asr_ms"] = round((time.monotonic() - asr_started) * 1000, 2)
            await verify_session()
            # Show the complete spoken words while cleanup and persistence finish.
            if raw_text and raw_text != last_partial_text:
                preview = {"type": "partial_transcript", "session_id": session_id, "client_id": client_id, "text": raw_text}
                if preview_state:
                    preview.update(preview_state.update(raw_text, end_sample))
                last_partial_text = raw_text
                await deliver(preview)
            clean_text = ""
            history_id = None
            history_status = None

            async def save_history():
                nonlocal history_id, history_status
                history_started = time.monotonic()
                try:
                    history_id = await asyncio.to_thread(
                        _history.save_entry, raw=raw_text,
                        clean=clean_text,
                        level=cleanup_level,
                        app=app_name or None,
                        client_id=client_id,
                        status="final",
                    )
                    history_status = "saved"
                except (ManagedStateError, SQLAlchemyError, OSError, sqlite3.Error):
                    history_status = "failed"
                    print("[api] Could not save history for a completed transcript.")
                await verify_session()
                timings["history_ms"] = round((time.monotonic() - history_started) * 1000, 2)

            if raw_text:
                cleanup_started = time.monotonic()
                try:
                    if use_gemini:
                        clean_text, timings["cleanup_status"] = await asyncio.to_thread(
                            _tiered_cloud_cleanup, raw_text, cleanup_level, app_name or None,
                        )
                    else:
                        clean_text = await asyncio.to_thread(
                            _clean_cloud_transcript, raw_text, cleanup_level, app_name or None,
                        )
                except Exception as exc:
                    print(f"[api] Cleanup unavailable: {type(exc).__name__}")
                    timings["cleanup_status"] = "recovered"
                clean_text = clean_text or raw_text
                timings["cleanup_ms"] = round((time.monotonic() - cleanup_started) * 1000, 2)
                timings["cleanup_level"] = cleanup_level
                await verify_session()
                if early_transcript and clean_text and not use_gemini:
                    ready_event = {
                        "type": "transcript_ready",
                        "session_id": session_id,
                        "client_id": client_id,
                        "text": clean_text,
                    }
                    if latency_metrics:
                        timings["release_to_text_ready_ms"] = round((time.monotonic() - final_started) * 1000, 2)
                        ready_event["timings"] = dict(timings)
                    await deliver(ready_event)
                    if owner:
                        ready_snapshot = asyncio.create_task(share_preview(ready_event))
                if not use_gemini:
                    await save_history()
                    if not early_transcript and history_id is not None:
                        entry = await asyncio.to_thread(_history.get_entry, history_id)
                        if entry:
                            push_event({"type": "new_entry", "entry": entry})

            _set_cloud_session(session_id, status="final", partial=clean_text)
            activity = _cloud_activity_status()
            activity_updated_at = time.time() * 1000
            update_state(status=activity, status_updated_at=activity_updated_at)
            push_event({"type": "status", "value": activity, "updated_at": activity_updated_at})
            final_event = {
                "type": "final_transcript", "activity": activity, "updated_at": activity_updated_at,
                "session_id": session_id,
                "raw": raw_text,
                "text": clean_text,
                "history_id": history_id,
                "words": len(clean_text.split()),
            }
            if preview_state:
                final_event.update(preview_state.finish())
            if use_gemini and raw_text:
                final_event["history_status"] = "pending"
            elif history_status:
                final_event["history_status"] = history_status
            if latency_metrics:
                timings["audio_samples"] = end_sample
                timings["release_to_delivery_ms"] = round((time.monotonic() - final_started) * 1000, 2)
                final_event["timings"] = timings
            await deliver(final_event)
            final_sent = True
            if ready_snapshot is not None:
                await ready_snapshot  # Publish the terminal acknowledgment after the ready snapshot.
            await share_preview(final_event)
            if use_gemini and raw_text:
                # The text is already typed on the Mac; persistence follows off the critical path.
                await save_history()
                saved_event = {"type": "history_saved", "session_id": session_id,
                               "history_id": history_id, "history_status": history_status,
                               "history_ms": timings.get("history_ms")}
                try:
                    await websocket.send_json(saved_event)
                except Exception:
                    pass  # The desktop client closes after the final transcript.
                if history_id is not None:
                    entry = await asyncio.to_thread(_history.get_entry, history_id)
                    if entry:
                        push_event({"type": "new_entry", "entry": entry})
            # Archiving is still completed before releasing the work slot, but no
            # longer delays the text returned to the Mac or browser.
            if raw_text and owner and history_id is not None:
                try:
                    managed = get_managed_state()
                    recording = await asyncio.to_thread(
                        managed.store_upload, _live_recording_wav(whisper_audio()), "Hush dictation.wav",
                    )
                    if await _resolve_account(provided_token, kind="desktop"):
                        await asyncio.to_thread(managed.complete_upload, recording["id"], history_id)
                    else:
                        await asyncio.to_thread(managed.remove_recording, uuid.UUID(recording["id"]))
                except (ManagedStateError, SQLAlchemyError):
                    print("[api] Could not store the live recording; transcript delivery succeeded.")
        except WebSocketDisconnect:
            if slot_held:  # A standby connection that closes unused is routine.
                print(f"[api] Cloud client disconnected: session={session_id}")
        except WebAudioError as exc:
            await websocket.send_json({"type": "error", "message": str(exc)})
            push_event({
                "type": "session_error",
                "session_id": session_id,
                "message": str(exc),
            })
        except Exception as exc:
            print(f"[api] Cloud transcription failed for session {session_id}: {type(exc).__name__}")
            if not final_sent:
                await verify_session()
                recovered = clean_text or raw_text or last_partial_text or interim["text"]
                event = {"type": "final_transcript", "session_id": session_id,
                         "text": recovered, "raw": raw_text or recovered,
                         "history_id": None, "history_status": "failed",
                         "words": len(recovered.split())}
                await deliver(event)
                final_sent = True
                await share_preview(event)
        finally:
            try:
                if preview_pump is not None:
                    preview_pump.cancel()
                if gemini_session is not None:
                    await gemini_session.close()
                if ready_snapshot is not None:
                    await ready_snapshot
                if partial_task is not None:
                    try:
                        await partial_task
                    except Exception:
                        pass
                if session_registered and not final_sent:
                    _set_cloud_session(session_id, status="closed")
                    await share_preview({"type": "session_error", "session_id": session_id,
                                         "message": ""})
            finally:
                try:
                    if slot_held:
                        _cloud_work_slots.release()

                    if session_registered:
                        _remove_cloud_session(session_id)
                        status = _cloud_activity_status()
                        update_state(status=status)
                        push_event({
                            "type": "live_session",
                            "session": {"session_id": session_id, "status": "closed"},
                        })
                        push_event({"type": "status", "value": status})
                finally:
                    account_owner.reset(owner_scope)

    # ── SSE live events ─────────────────────────────────────────── #

    @app.get("/events")
    async def sse_events(request: Request):
        q: asyncio.Queue = asyncio.Queue(maxsize=50)
        subscriber = (account_owner.get(), q)
        with _sub_lock:
            _subscribers.append(subscriber)

        async def generate():
            seen = {}
            next_snapshot_at = 0.0
            try:
                while True:
                    if await request.is_disconnected() or (subscriber[0] and not await _account_credentials(request)):
                        break
                    if subscriber[0] and time.monotonic() >= next_snapshot_at:
                        next_snapshot_at = time.monotonic() + 0.35
                        try:
                            snapshots = await asyncio.to_thread(get_managed_state().live_snapshots)
                            if not await _account_credentials(request):
                                break
                            for snapshot in snapshots:
                                if seen.get(snapshot["session_id"]) != snapshot["revision"]:
                                    yield f"data: {json.dumps(snapshot['event'])}\n\n"
                            seen = {item["session_id"]: item["revision"] for item in snapshots}
                        except ManagedStateError:
                            pass
                    try:
                        event = await asyncio.wait_for(q.get(), timeout=0.35 if subscriber[0] else 25)
                        if subscriber[0] and not await _account_credentials(request):
                            break
                        yield f"data: {json.dumps(event)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": heartbeat\n\n"
            finally:
                with _sub_lock:
                    if subscriber in _subscribers:
                        _subscribers.remove(subscriber)

        return StreamingResponse(generate(), media_type="text/event-stream")

    # ── Onboarding ──────────────────────────────────────────────── #

    @app.get("/onboarding")
    async def onboarding_page():
        html_path = _UI_DIR / "onboarding.html"
        if html_path.exists():
            return FileResponse(str(html_path), headers={"Cache-Control": "no-store"})
        return JSONResponse({"error": "Onboarding UI not found"}, status_code=404)

    @app.post("/onboarding/complete")
    async def onboarding_complete():
        permissions = get_platform_services().permissions
        snapshot = await asyncio.to_thread(permissions.get_all_permissions)
        if not all(snapshot.get(key) is True for key in ("microphone", "input_monitoring", "accessibility")):
            return JSONResponse({"error": "Finish enabling permissions before continuing."}, status_code=409)
        permissions.mark_onboarded()
        return {"ok": True}

    @app.api_route("/onboarding/state", methods=["GET", "POST"])
    async def onboarding_state(request: Request):
        permissions = get_platform_services().permissions
        if request.method == "POST":
            try:
                body = await request.json()
                permissions.save_onboarding_step(body.get("step") if isinstance(body, dict) else None)
            except (ValueError, TypeError):
                return JSONResponse({"error": "Choose a setup step from 1 to 5."}, status_code=400)
        return JSONResponse({"step": permissions.onboarding_step()}, headers={"Cache-Control": "no-store"})

    @app.post("/onboarding/start")
    async def onboarding_start():
        get_platform_services().permissions.begin_onboarding()
        return {"ok": True}

    @app.post("/onboarding/reconnect")
    async def onboarding_reconnect():
        _onboarding_reconnect_event.set()
        return {"ok": True}

    @app.get("/permissions")
    async def get_permissions():
        return JSONResponse(
            await asyncio.to_thread(get_platform_services().permissions.get_all_permissions),
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/permissions/request/{perm_type}")
    async def request_permission(perm_type: str):
        permissions = get_platform_services().permissions
        ok = await asyncio.to_thread(permissions.request_permission, perm_type)
        response = {"ok": ok}
        if getattr(permissions, "last_permission_request_opened_settings", False):
            response["opened_settings"] = True
        return response

    @app.post("/permissions/open/{perm_type}")
    async def open_permission(perm_type: str):
        ok = await asyncio.to_thread(get_platform_services().permissions.open_system_settings, perm_type)
        return {"ok": ok}


def _persist_cleanup_level(level: str):
    """Write cleanup_level back to the project-local config.toml."""
    _persist_config_updates({"cleanup_level": level})


def _persist_runtime_settings(settings: dict[str, Any]) -> None:
    """Persist settings whose values can change from the dashboard."""
    _persist_config_updates(settings)


def _persist_config_updates(settings: dict[str, Any]) -> None:
    """Update config.toml atomically without discarding unrelated settings."""
    if managed_state_enabled():
        try:
            managed = get_managed_state()
            for key, value in settings.items():
                managed.set_setting(key, value)
        except Exception as exc:
            print(f"[api] Could not persist managed settings: {exc}")
        return
    temporary_path: str | None = None
    try:
        import toml
        cfg = toml.load(str(CONFIG_PATH)) if CONFIG_PATH.exists() else {}
        if "cleanup_level" in settings:
            cfg.setdefault("llm", {})["cleanup_level"] = settings["cleanup_level"]
        if "asr_engine" in settings:
            cfg.setdefault("asr", {})["engine"] = settings["asr_engine"]
        if "ollama_model" in settings:
            cfg.setdefault("llm", {})["ollama_model"] = settings["ollama_model"]
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=CONFIG_PATH.parent,
            prefix=f".{CONFIG_PATH.name}.", suffix=".tmp", delete=False,
        ) as temporary:
            toml.dump(cfg, temporary)
            temporary.flush()
            os.fsync(temporary.fileno())
            temporary_path = temporary.name
        os.replace(temporary_path, CONFIG_PATH)
    except Exception as e:
        if temporary_path:
            try:
                os.unlink(temporary_path)
            except OSError:
                pass
        print(f"[api] Could not persist settings: {e}")


def _persist_hotkey(key: str):
    """Write the selected hotkey back to the project-local config.toml."""
    if managed_state_enabled():
        try:
            get_managed_state().set_setting("hotkey", key)
        except Exception as exc:
            print(f"[api] Could not persist managed hotkey: {exc}")
        return
    try:
        import toml
        cfg = toml.load(str(CONFIG_PATH)) if CONFIG_PATH.exists() else {}
        cfg.setdefault("hotkey", {})["key"] = key
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(CONFIG_PATH, "w") as f:
            toml.dump(cfg, f)
    except Exception as e:
        print(f"[api] Could not persist hotkey: {e}")


# ── Server launcher ────────────────────────────────────────────────── #

def start_server(
    host: str = "127.0.0.1",
    port: int = 57327,
    *,
    history_enabled: bool = True,
):
    """Start uvicorn in a background daemon thread. Non-blocking."""
    global _history_enabled
    if not _FASTAPI_OK:
        print("[api] FastAPI/uvicorn not installed — dashboard unavailable.")
        return
    _history_enabled = history_enabled

    def _run():
        uvicorn.run(
            app,
            host=host,
            port=port,
            log_level="warning",
            access_log=False,
        )

    t = threading.Thread(target=_run, daemon=True, name="api-server")
    t.start()
    print(f"[api] Dashboard starting at http://{host}:{port}")
    return t

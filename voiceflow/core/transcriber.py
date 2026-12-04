"""
transcriber.py — ASR with dual-engine support.

Engine A: NVIDIA Parakeet TDT 0.6B v3  (BEST for English on Apple Silicon)
  - 10× faster than Whisper large-v3-turbo
  - Higher accuracy (WER 6.32% vs 7.44%)
  - Runs on Apple Silicon GPU via MPS backend
  - Requires: uv sync --extra parakeet --no-dev

Engine B: faster-whisper  (fallback, supports 100+ languages)
  - Good multilingual support
  - Runs on CPU (int8) or CUDA GPU (float16)
  - Requires: uv sync --no-dev

Config controls which engine is used:
  [asr]
  engine = "parakeet"      # or "whisper"
  model = "nvidia/parakeet-tdt-0.6b-v3"   # for parakeet
  model = "large-v3-turbo"                 # for whisper

Engine C: Gemini 3.5 Transcribe Live (cloud server, streaming)
  - Stateful start / accept_chunk / finalize session over the Live API
  - Manual endpointing: the hotkey release sends activity_end
  - Selected with HUSH_ASR_BACKEND=gemini-live (see voiceflow.config.cloud_asr)
"""

import asyncio
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import numpy as np

# ── Engine A: Parakeet via HuggingFace transformers ───────────────── #
try:
    import torch
    from transformers import pipeline as hf_pipeline
    _TRANSFORMERS_AVAILABLE = True
except ImportError:
    _TRANSFORMERS_AVAILABLE = False
    torch = None

# ── Engine B: faster-whisper ──────────────────────────────────────── #
try:
    from faster_whisper import WhisperModel
    _FASTER_WHISPER_AVAILABLE = True
except ImportError:
    _FASTER_WHISPER_AVAILABLE = False
    WhisperModel = None


# ──────────────────────────────────────────────────────────────────── #
#  Device detection                                                     #
# ──────────────────────────────────────────────────────────────────── #

def _best_torch_device() -> str:
    """Return the best available torch device: mps > cuda > cpu."""
    if torch is None:
        return "cpu"
    if hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
        return "mps"  # Apple Silicon GPU
    if torch.cuda.is_available():
        return "cuda"
    return "cpu"


def _best_ctranslate_device() -> tuple[str, str]:
    """Return (device, compute_type) for faster-whisper / ctranslate2."""
    if torch is not None and torch.cuda.is_available():
        return "cuda", "float16"
    return "cpu", "int8"


# ──────────────────────────────────────────────────────────────────── #
#  Engine A — Parakeet                                                  #
# ──────────────────────────────────────────────────────────────────── #

class ParakeetTranscriber:
    """
    NVIDIA Parakeet TDT 0.6B v3 via HuggingFace transformers.
    10× faster than Whisper large-v3-turbo on Apple Silicon.
    English-only (+ 25 European languages as of v3).

    First run downloads ~2.4 GB, cached in ~/.cache/huggingface/.
    """

    def __init__(self, model_name: str = "nvidia/parakeet-tdt-0.6b-v3"):
        if not _TRANSFORMERS_AVAILABLE:
            raise RuntimeError(
                "transformers/torch not installed.\n"
                "Run: uv sync --extra parakeet --no-dev"
            )

        device = _best_torch_device()
        print(
            f"[transcriber] Loading Parakeet '{model_name}' on {device}…\n"
            f"  First run downloads ~2.4 GB (cached after that)."
        )

        # HuggingFace ASR pipeline handles everything
        self._pipe = hf_pipeline(
            "automatic-speech-recognition",
            model=model_name,
            device=device,
        )
        self.sample_rate = 16000
        print(f"[transcriber] Parakeet ready on {device}.")

    def transcribe(self, audio: np.ndarray, vocab: list[str] | None = None) -> str:
        """
        Transcribe float32 numpy array at 16kHz.
        vocab is accepted for API compatibility but not used by Parakeet.
        """
        if len(audio) == 0:
            return ""
        try:
            # Pipeline expects {"array": ..., "sampling_rate": ...}
            result = self._pipe({"array": audio, "sampling_rate": self.sample_rate})
            text = result.get("text", "").strip()
            print(f"[transcriber] Parakeet raw: {repr(text)}")
            return text
        except Exception as e:
            print(f"[transcriber] Parakeet error: {e}")
            return ""


# ──────────────────────────────────────────────────────────────────── #
#  Engine B — Whisper (faster-whisper)                                  #
# ──────────────────────────────────────────────────────────────────── #

class WhisperTranscriber:
    """
    faster-whisper wrapper. Good fallback and handles 100+ languages.
    """

    def __init__(
        self,
        model_name: str = "large-v3-turbo",
        language: str = "en",
        compute_type_gpu: str = "float16",
        compute_type_cpu: str = "int8",
        beam_size: int = 5,
    ):
        if not _FASTER_WHISPER_AVAILABLE:
            raise RuntimeError(
                "faster-whisper not installed. Run: uv sync --no-dev"
            )

        self.language = language
        self.beam_size = beam_size
        try:
            cpu_threads = min(max(int(os.getenv("HUSH_WHISPER_CPU_THREADS", "4")), 1), 16)
        except ValueError:
            cpu_threads = 4

        device, compute_type = _best_ctranslate_device()
        # Honour explicit config overrides
        if device == "cuda":
            compute_type = compute_type_gpu
        else:
            compute_type = compute_type_cpu

        print(
            f"[transcriber] Loading Whisper '{model_name}' "
            f"on {device} ({compute_type})…"
        )
        try:
            self.model = WhisperModel(model_name, device=device, compute_type=compute_type, cpu_threads=cpu_threads)
            print(f"[transcriber] Whisper '{model_name}' ready.")
        except Exception as e:
            print(f"[transcriber] GPU init failed ({e}), retrying on CPU…")
            self.model = WhisperModel(model_name, device="cpu", compute_type="int8", cpu_threads=cpu_threads)
            print(f"[transcriber] Whisper '{model_name}' ready on CPU.")

    def transcribe(self, audio: np.ndarray, vocab: list[str] | None = None) -> str:
        if len(audio) == 0:
            return ""

        initial_prompt = ", ".join(vocab) if vocab else None

        try:
            segments, _ = self.model.transcribe(
                audio,
                language=self.language,
                beam_size=self.beam_size,
                vad_filter=True,
                initial_prompt=initial_prompt,
            )
            texts = [seg.text.strip() for seg in segments]
            raw = " ".join(t for t in texts if t)
            print(f"[transcriber] Whisper raw: {repr(raw)}")
            return raw
        except Exception as e:
            print(f"[transcriber] Whisper error: {e}")
            return ""


# ──────────────────────────────────────────────────────────────────── #
#  Engine C — Gemini Live streaming                                      #
# ──────────────────────────────────────────────────────────────────── #

GEMINI_SAMPLE_RATE = 16_000


def _words(text: str) -> list[str]:
    return [w.strip(".,!?;:\"'()-").lower() for w in text.split()]


def _word_tail(text: str, prefix: str) -> str | None:
    """Words of ``text`` after ``prefix``, ignoring case and punctuation; None if it doesn't start with it."""
    words, head = text.split(), _words(prefix)
    if _words(" ".join(words[:len(head)])) != head:
        return None
    return " ".join(words[len(head):])


def _same_opening(text: str, other: str, n: int = 3) -> bool:
    a, b = _words(text), _words(other)
    n = min(n, len(a), len(b))
    return n > 0 and a[:n] == b[:n]


@dataclass
class GeminiLiveResult:
    text: str
    status: str  # ok | incomplete | too_short | silent | timeout | error
    timings: dict = field(default_factory=dict)
    error: str | None = None


class GeminiLiveTranscriber:
    """Shared Live API client with one pre-connected session per transcription mode.

    Each dictation gets its own Live connection, so back-to-back presses never
    share transcription state. Taking a pooled connection starts the next one.
    """

    FINAL_TIMEOUT_S = 8.0
    # Extra wait for a late commit when shown words are still uncommitted at release.
    LATE_FINAL_GRACE_S = 1.5
    # Gemini closes Live sessions idle for 45-60 s (1008 "session idle timeout").
    MAX_IDLE_S = 40.0
    # Shorter recordings are accidental taps: no speech can be recognised.
    MIN_AUDIO_S = 0.3
    # int16 peak below this is digital silence (about -66 dBFS).
    SILENT_PEAK = 16

    def __init__(self, model: str, project: str, location: str = "global", prewarm: bool = True):
        self.model = model
        self.project = project
        self.location = location
        self.prewarm_enabled = prewarm
        self._client = None
        self._pool: dict[str, asyncio.Task] = {}

    def _get_client(self):
        if self._client is None:
            from google import genai

            self._client = genai.Client(enterprise=True, project=self.project or None, location=self.location)
        return self._client

    def _config(self, mode: str):
        from google.genai import types

        return types.LiveConnectConfig(
            response_modalities=["TEXT"],
            realtime_input_config=types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(disabled=True),
            ),
            input_audio_transcription=types.AudioTranscriptionConfig(mode=mode, language_codes=["en-US"]),
        )

    async def _connect(self, mode: str):
        started = time.monotonic()
        manager = self._get_client().aio.live.connect(model=self.model, config=self._config(mode))
        session = await manager.__aenter__()
        connected_at = time.monotonic()
        return manager, session, round((connected_at - started) * 1000, 1), connected_at

    async def prewarm(self, mode: str) -> None:
        if self.prewarm_enabled and mode not in self._pool:
            self._pool[mode] = asyncio.create_task(self._connect(mode))

    @staticmethod
    async def _discard(task: asyncio.Task) -> None:
        if not task.done():
            task.cancel()
            return
        if task.cancelled() or task.exception() is not None:
            return
        try:
            await task.result()[0].__aexit__(None, None, None)
        except Exception:
            pass

    def start(self, mode: str, on_interim: Callable[[str], None] | None = None) -> "GeminiLiveSession":
        """Begin one dictation. Audio may be accepted before the connection is ready."""
        mode = "VERBATIM" if mode == "VERBATIM" else "SMART"
        task = self._pool.pop(mode, None)
        if task is not None and task.done():
            stale = task.cancelled() or task.exception() is not None or (
                time.monotonic() - task.result()[3] > self.MAX_IDLE_S)
            if stale:
                asyncio.create_task(self._discard(task))
                task = None
        prewarmed = task is not None
        if task is None:
            task = asyncio.create_task(self._connect(mode))
        if self.prewarm_enabled:
            self._pool[mode] = asyncio.create_task(self._connect(mode))
        return GeminiLiveSession(self, mode, task, prewarmed, on_interim)

    async def maintain(self, modes: tuple[str, ...], interval_s: float = 10.0) -> None:
        """Keep one fresh pre-connected session per mode so idle replicas stay warm."""
        while True:
            for mode in modes:
                task = self._pool.get(mode)
                if task is None:
                    await self.prewarm(mode)
                elif task.done() and (task.cancelled() or task.exception() is not None or
                                      time.monotonic() - task.result()[3] > self.MAX_IDLE_S - interval_s):
                    self._pool.pop(mode, None)
                    asyncio.create_task(self._discard(task))
                    await self.prewarm(mode)
            await asyncio.sleep(interval_s)

    async def close(self) -> None:
        pool, self._pool = self._pool, {}
        for task in pool.values():
            await self._discard(task)


class GeminiLiveSession:
    """One push-to-talk turn: activity_start, PCM16 chunks, activity_end, final text.

    Every accepted chunk is kept for the bounded recording, so a
    pooled connection that Gemini already closed is replaced once and the
    whole turn replayed before any text is lost.
    """

    def __init__(self, owner: GeminiLiveTranscriber, mode: str, connect_task: asyncio.Task,
                 prewarmed: bool, on_interim: Callable[[str], None] | None):
        self._owner = owner
        self._mode = mode
        self._smart = mode == "SMART"
        self._connect_task = connect_task
        self._on_interim = on_interim
        self._accepted: list[bytes] = []
        self._cursor = 0
        self._wakeup = asyncio.Event()
        self._end_requested = False
        self._retried = False
        self._receiver: asyncio.Task | None = None
        self._manager = None
        self._session = None
        self._finals: list[str] = []
        self._interim = ""
        self._recovery_text = ""
        self._final_seen = asyncio.Event()
        self._end_sent = False
        self._done = asyncio.Event()
        self._error: str | None = None
        self._samples = 0
        self._peak = 0
        self._closed = False
        self.timings: dict = {"prewarmed": prewarmed}
        self._sender = asyncio.create_task(self._send_loop())

    @property
    def audio_seconds(self) -> float:
        return self._samples / GEMINI_SAMPLE_RATE

    def text(self) -> str:
        return " ".join([*self._finals, self._interim]).strip() or self._recovery_text

    def _committed(self) -> str:
        return " ".join(self._finals)

    def _on_interim_text(self, raw: str) -> None:
        text = " ".join(raw.split())
        committed = self._committed()
        tail = _word_tail(text, committed) if committed else None
        self._interim = text if tail is None else tail

    def _on_final_text(self, raw: str) -> None:
        # After a long pause Gemini can commit only the first segment while the
        # interim already holds later words; those must survive the commit.
        text = " ".join(raw.split())
        shown = self.text()
        committed = self._committed()
        if not self._smart or not committed:
            self._finals = [*self._finals, text]
        elif _word_tail(committed, text) is not None:
            pass
        elif _word_tail(text, committed) is not None or _same_opening(text, committed):
            self._finals = [text]
        else:
            self._finals = [*self._finals, text]
        self._interim = _word_tail(shown, self._committed()) or ""
        self._final_seen.set()

    def accept_chunk(self, pcm16: bytes) -> None:
        """Queue little-endian int16 mono audio; never blocks the caller."""
        if self._closed or self._end_requested:
            return
        samples = np.frombuffer(pcm16, dtype="<i2")
        if samples.size:
            self._samples += samples.size
            self._peak = max(self._peak, int(np.abs(samples.astype(np.int32)).max()))
        self._accepted.append(pcm16)
        self._wakeup.set()

    def _fail(self, exc: BaseException) -> None:
        self._error = self._error or f"{type(exc).__name__}: {exc}"[:300]
        self._done.set()

    async def _open(self, connect_task: asyncio.Task) -> None:
        from google.genai import types

        self._manager, self._session, connect_ms, connected_at = await connect_task
        self.timings.setdefault("connect_ms", connect_ms)
        self.timings.setdefault("pool_idle_ms", round((time.monotonic() - connected_at) * 1000, 1))
        self._receiver = asyncio.create_task(self._receive_loop(self._session))
        await self._session.send_realtime_input(activity_start=types.ActivityStart())

    async def _pump(self) -> None:
        from google.genai import types

        while True:
            while self._cursor < len(self._accepted):
                await self._session.send_realtime_input(audio=types.Blob(
                    data=self._accepted[self._cursor], mime_type=f"audio/pcm;rate={GEMINI_SAMPLE_RATE}"))
                self._cursor += 1
            if self._end_requested:
                return
            self._wakeup.clear()
            if self._cursor >= len(self._accepted) and not self._end_requested:
                await self._wakeup.wait()

    async def _drop_connection(self) -> None:
        if self._receiver is not None and not self._receiver.done():
            self._receiver.cancel()
        manager, self._manager, self._session = self._manager, None, None
        if manager is not None:
            try:
                await manager.__aexit__(None, None, None)
            except Exception:
                pass

    async def _reconnect(self, exc: BaseException) -> bool:
        """Replace a dead connection once and replay all audio, including after a pause."""
        if self._retried or self._closed:
            return False
        self._retried = True
        self.timings["reconnected"] = type(exc).__name__
        await self._drop_connection()
        self._recovery_text = self.text()
        self._finals = []
        self._interim = ""
        self._cursor = 0
        self._end_sent = False
        self._error = None
        self._done.clear()
        self._connect_task = asyncio.create_task(self._owner._connect(self._mode))
        await self._open(self._connect_task)
        return True

    async def _send_loop(self) -> None:
        try:
            try:
                await self._open(self._connect_task)
                await self._pump()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not await self._reconnect(exc):
                    raise
                await self._pump()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._fail(exc)

    def _publish(self) -> None:
        if self._on_interim is not None:
            try:
                self._on_interim(self.text())
            except Exception:
                pass

    async def _receive_loop(self, session) -> None:
        try:
            while not self._done.is_set():
                async for message in session.receive():
                    activity = message.voice_activity
                    if activity is not None and self._end_sent and str(
                            activity.voice_activity_type).endswith("ACTIVITY_END"):
                        # The ACTIVITY_END ack arrives after any transcript; silence gets only the ack.
                        self._done.set()
                    content = message.server_content
                    if content is None:
                        continue
                    interim = content.interim_input_transcription
                    if interim and interim.text and interim.text.strip():
                        self._on_interim_text(interim.text)
                        self._publish()
                    final = content.input_transcription
                    if final and final.text and final.text.strip():
                        self._on_final_text(final.text)
                        self._publish()
                    if self._end_sent and (content.generation_complete or content.turn_complete):
                        self._done.set()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Before release a closed connection surfaces again on the next send,
            # where the sender can replace it; afterwards it ends the turn.
            if self._end_sent:
                self._fail(exc)

    async def _end_turn(self, deadline: float) -> None:
        from google.genai import types

        self._end_sent = True
        await self._session.send_realtime_input(activity_end=types.ActivityEnd())
        await asyncio.wait_for(self._done.wait(), max(deadline - time.monotonic(), 0.1))

    async def finalize(self) -> GeminiLiveResult:
        """Signal the key release and wait for the committed transcript."""
        started = time.monotonic()
        deadline = started + self._owner.FINAL_TIMEOUT_S
        self._end_requested = True
        self._wakeup.set()
        if self.audio_seconds < self._owner.MIN_AUDIO_S or self._peak < self._owner.SILENT_PEAK:
            status = "too_short" if self.audio_seconds < self._owner.MIN_AUDIO_S else "silent"
            await self.close()
            return GeminiLiveResult("", status, {**self.timings, "finalize_ms": 0.0})
        status = "ok"
        try:
            await asyncio.wait_for(self._sender, self._owner.FINAL_TIMEOUT_S)
            if self._error is None:
                self.timings["flush_ms"] = round((time.monotonic() - started) * 1000, 1)
                try:
                    await self._end_turn(deadline)
                except asyncio.TimeoutError:
                    raise
                except Exception as exc:
                    self._fail(exc)
                if self._error is not None:
                    error = self._error
                    if await self._reconnect(RuntimeError(error)):
                        await self._pump()
                        await self._end_turn(deadline)
        except asyncio.TimeoutError:
            status = "timeout"
        except Exception as exc:
            self._fail(exc)
        if self._error:
            status = "error"
        elif status == "ok" and self._finals and self._interim:
            self._final_seen.clear()
            try:
                await asyncio.wait_for(self._final_seen.wait(), self._owner.LATE_FINAL_GRACE_S)
            except asyncio.TimeoutError:
                pass
            if self._interim:
                status = "incomplete"
        self.timings["finalize_ms"] = round((time.monotonic() - started) * 1000, 1)
        text = self.text()
        await self.close()
        return GeminiLiveResult(text, status, dict(self.timings), self._error)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._done.set()
        self._wakeup.set()
        if not self._sender.done():
            self._sender.cancel()
        opened = self._receiver is not None
        if opened:
            await self._drop_connection()
        if not self._connect_task.done():
            self._connect_task.cancel()
        elif not opened:
            await GeminiLiveTranscriber._discard(self._connect_task)


def pcm16_to_float32(pcm16: bytes | np.ndarray) -> np.ndarray:
    samples = np.frombuffer(pcm16, dtype="<i2") if isinstance(pcm16, bytes) else pcm16
    return samples.astype(np.float32) / 32768.0


# ──────────────────────────────────────────────────────────────────── #
#  Factory                                                              #
# ──────────────────────────────────────────────────────────────────── #

def create_transcriber(
    engine: str = "auto",
    model: str = "",
    language: str = "en",
    compute_type_gpu: str = "float16",
    compute_type_cpu: str = "int8",
    beam_size: int = 5,
):
    """
    Create the best available transcriber based on engine config.

    engine = "auto"     → try Parakeet first (faster), fall back to Whisper
    engine = "parakeet" → use Parakeet (English, fastest)
    engine = "whisper"  → use Whisper (multilingual)

    model = ""          → use sensible default for chosen engine
    """
    # Auto: prefer Parakeet when a supported accelerator is available.
    if engine == "auto":
        engine = "parakeet" if _TRANSFORMERS_AVAILABLE and _best_torch_device() != "cpu" else "whisper"
        print(f"[transcriber] Auto-selected engine: {engine}")

    if engine == "parakeet":
        effective_model = model or "nvidia/parakeet-tdt-0.6b-v3"
        try:
            return ParakeetTranscriber(effective_model)
        except Exception as e:
            print(f"[transcriber] Parakeet unavailable ({e}), falling back to Whisper.")
            engine = "whisper"

    # Whisper
    effective_model = model or "large-v3-turbo"
    return WhisperTranscriber(
        model_name=effective_model,
        language=language,
        compute_type_gpu=compute_type_gpu,
        compute_type_cpu=compute_type_cpu,
        beam_size=beam_size,
    )

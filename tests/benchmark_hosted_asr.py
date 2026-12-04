"""End-to-end latency and quality benchmark against a hosted Hush deployment.

Streams every clip in ``tests/fixtures/expanded_asr_set`` to ``/ws/transcribe``
with the desktop client's wire protocol, paced in real time (64 ms chunks), and
measures what a user feels: Left Control release to final text.

Each clip gets one cold warmup plus ``--runs`` warm turns. Burst groups replay
as overlapping presses: press k starts ``gap_ms`` after press k-1 is released,
each on its own WebSocket, like the desktop app. History entries and
recordings the benchmark creates are deleted afterwards; the account's saved
cleanup level is restored.

Auth: ``HUSH_BENCH_TOKEN`` or the desktop session in the macOS Keychain.

    uv run python tests/benchmark_hosted_asr.py --label hosted_whisper \\
        --out tests/results/hosted_whisper_baseline.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import ssl
import statistics
import subprocess
import sys
import threading
import time
import tomllib
import wave
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import numpy as np
import requests
import websockets

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT)]
import asr_quality  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "expanded_asr_set"
SAMPLE_RATE = 16_000
CHUNK_SAMPLES = 1024
TURN_TIMEOUT_S = 30.0
DEFAULT_BASE_URL = "https://hush.34.36.104.111.nip.io"


def _base_url(explicit: str | None) -> str:
    if explicit:
        return explicit.rstrip("/")
    config = Path.home() / "Library" / "Application Support" / "Hush" / "config.toml"
    if config.exists():
        url = tomllib.loads(config.read_text()).get("cloud", {}).get("base_url")
        if url:
            return url.rstrip("/")
    return DEFAULT_BASE_URL


def _token(base_url: str) -> str:
    if os.environ.get("HUSH_BENCH_TOKEN"):
        return os.environ["HUSH_BENCH_TOKEN"]
    from voiceflow.platform.backends.macos.keychain import Keychain

    stored = Keychain(base_url).read()
    if not stored:
        raise SystemExit("No desktop session found; sign in to Hush or set HUSH_BENCH_TOKEN.")
    token, _, expiry = stored.rpartition(".")
    if expiry.isdigit() and int(expiry) - time.time() < 600:
        raise SystemExit("Desktop session expires in under 10 minutes; sign in again.")
    return token if expiry.isdigit() else stored


def load_clip(item: dict) -> np.ndarray:
    with wave.open(str(FIXTURES / item["file"]), "rb") as wav:
        assert wav.getframerate() == SAMPLE_RATE and wav.getnchannels() == 1
        frames = wav.readframes(wav.getnframes())
    return np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0


def encode_chunk(chunk: np.ndarray, encoding: str) -> bytes:
    if encoding == "s16le":
        return (np.clip(chunk, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
    return chunk.astype("<f4").tobytes()


class Api:
    def __init__(self, base_url: str, token: str):
        self.base_url = base_url
        self.headers = {"Authorization": f"Bearer {token}", "Origin": base_url}
        self.session = requests.Session()

    def _request(self, method: str, path: str, **kwargs) -> requests.Response:
        # Runs last 20+ minutes; the idle keep-alive connection is often reset by then.
        for attempt in range(2):
            try:
                return self.session.request(method, f"{self.base_url}{path}", headers=self.headers, timeout=15, **kwargs)
            except requests.ConnectionError:
                if attempt:
                    raise
                self.session = requests.Session()
        raise AssertionError("unreachable")

    def status(self) -> dict:
        response = self._request("GET", "/status")
        response.raise_for_status()
        return response.json()

    def set_cleanup_level(self, level: str) -> None:
        self._request("POST", "/settings", json={"cleanup_level": level}).raise_for_status()

    def delete_history(self, entry_id: int) -> bool:
        return self._request("DELETE", f"/history/{entry_id}").status_code in (200, 204, 404)


async def stream_turn(
    ws_url: str, token: str, audio: np.ndarray, *, encoding: str, cleanup_level: str,
    start_at: float | None = None, jitter_ms: tuple[int, int] | None = None,
) -> dict:
    """One press-to-release turn. Times are perf_counter based, relative to release."""
    if start_at is not None:
        await asyncio.sleep(max(0.0, start_at - time.perf_counter()))
    press = time.perf_counter()
    result: dict[str, Any] = {"press_wall": time.time(), "encoding": encoding}
    ssl_context = ssl.create_default_context() if ws_url.startswith("wss") else None
    try:
        connect_started = time.perf_counter()
        ws = await websockets.connect(
            ws_url, additional_headers={"Authorization": f"Bearer {token}"},
            ssl=ssl_context, max_size=4 * 1024 * 1024, open_timeout=15,
        )
    except Exception as exc:  # noqa: BLE001
        return {**result, "error": f"connect: {type(exc).__name__}: {exc}"}
    result["connect_ms"] = round((time.perf_counter() - connect_started) * 1000, 1)
    events: list[tuple[float, dict]] = []
    payload_bytes = 0
    release: float | None = None
    first_chunk: float | None = None
    done = asyncio.Event()
    saved = asyncio.Event()

    async def receiver() -> None:
        try:
            async for message in ws:
                if isinstance(message, bytes):
                    continue
                event = json.loads(message)
                events.append((time.perf_counter(), event))
                kind = event.get("type")
                if kind == "final_transcript" and event.get("history_status") == "pending":
                    done.set()  # Gemini backend: history is saved after delivery.
                elif kind in {"final_transcript", "error"}:
                    done.set()
                    saved.set()
                    return
                elif kind == "history_saved":
                    saved.set()
                    return
        except websockets.ConnectionClosed as exc:
            events.append((time.perf_counter(), {"type": "closed", "code": exc.code, "reason": exc.reason}))
        finally:
            done.set()
            saved.set()

    receive_task = asyncio.create_task(receiver())
    try:
        start = {
            "type": "start", "client_id": f"bench-{os.getpid()}", "sample_rate": SAMPLE_RATE,
            "channels": 1, "encoding": encoding, "cleanup_level": cleanup_level,
            "context": {"app": "Hush benchmark"},
        }
        await ws.send(json.dumps(start))
        rng = np.random.default_rng(len(audio))
        for index, offset in enumerate(range(0, len(audio), CHUNK_SAMPLES)):
            chunk = audio[offset:offset + CHUNK_SAMPLES]
            due = press + (offset + len(chunk)) / SAMPLE_RATE
            if jitter_ms:
                due += rng.integers(jitter_ms[0], jitter_ms[1] + 1) / 1000
            await asyncio.sleep(max(0.0, due - time.perf_counter()))
            if done.is_set():
                break
            data = encode_chunk(chunk, encoding)
            await ws.send(data)
            payload_bytes += len(data)
            if index == 0:
                first_chunk = time.perf_counter()
        release = max(time.perf_counter(), press + len(audio) / SAMPLE_RATE)
        if not done.is_set():
            await ws.send(json.dumps({"type": "end_of_audio"}))
        await asyncio.wait_for(done.wait(), TURN_TIMEOUT_S)
        try:
            await asyncio.wait_for(saved.wait(), 5)
        except asyncio.TimeoutError:
            pass
    except asyncio.TimeoutError:
        result["error"] = "timeout"
    except websockets.ConnectionClosed as exc:
        result["error"] = f"closed: {exc.code} {exc.reason}"
    finally:
        receive_task.cancel()
        await ws.close()

    result["ws_payload_bytes"] = payload_bytes
    result["audio_s"] = round(len(audio) / SAMPLE_RATE, 3)
    partials = [(t, e) for t, e in events if e.get("type") == "partial_transcript" and (e.get("text") or "").strip()]
    if partials and first_chunk is not None:
        result["first_preview_ms"] = round((partials[0][0] - first_chunk) * 1000, 1)
        result["first_preview_text"] = partials[0][1]["text"]
    result["partial_count"] = len(partials)
    for stamp, event in events:
        kind = event.get("type")
        if kind == "transcript_ready" and release is not None:
            result["key_release_to_text_ready_ms"] = round((stamp - release) * 1000, 1)
        elif kind == "final_transcript":
            if release is not None:
                result["key_release_to_final_ms"] = round((stamp - release) * 1000, 1)
            result["raw"] = event.get("raw") or ""
            result["text"] = event.get("text") or ""
            result["history_id"] = event.get("history_id")
            result["history_status"] = event.get("history_status")
            result["server_timings"] = event.get("timings") or {}
        elif kind == "history_saved":
            result["history_id"] = event.get("history_id")
            result["history_status"] = event.get("history_status")
            result["history_ms"] = event.get("history_ms")
        elif kind == "error":
            result["error"] = event.get("message") or event.get("error") or json.dumps(event)
        elif kind == "closed" and "text" not in result and "error" not in result:
            result["error"] = f"closed: {event['code']} {event['reason']}"
    return result


class PodSampler:
    """Polls ``kubectl top pods`` in the background and keeps every sample."""

    def __init__(self, namespace: str, interval_s: float = 15.0, enabled: bool = True):
        self.namespace, self.interval_s, self.enabled = namespace, interval_s, enabled
        self.samples: list[dict] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def snapshot(self, tag: str) -> dict | None:
        if not self.enabled:
            return None
        try:
            output = subprocess.run(
                ["kubectl", "top", "pods", "-n", self.namespace, "--no-headers"],
                capture_output=True, text=True, timeout=20, check=True,
            ).stdout
        except Exception as exc:  # noqa: BLE001
            sample = {"tag": tag, "time": time.time(), "error": str(exc)}
        else:
            pods = {}
            for line in output.strip().splitlines():
                name, cpu, memory = line.split()[:3]
                pods[name] = {"cpu_m": int(cpu.rstrip("m")), "memory_mi": int(memory.rstrip("Mi"))}
            sample = {"tag": tag, "time": time.time(), "pods": pods}
        self.samples.append(sample)
        return sample

    def _run(self) -> None:
        while not self._stop.wait(self.interval_s):
            self.snapshot("during")

    def __enter__(self):
        self.snapshot("before")
        if self.enabled:
            self._thread.start()
        return self

    def __exit__(self, *_):
        self._stop.set()
        self.snapshot("after")

    def summary(self) -> dict:
        peak: dict[str, dict] = {}
        for sample in self.samples:
            for pod, usage in sample.get("pods", {}).items():
                entry = peak.setdefault(pod, {"cpu_m_max": 0, "memory_mi_max": 0})
                entry["cpu_m_max"] = max(entry["cpu_m_max"], usage["cpu_m"])
                entry["memory_mi_max"] = max(entry["memory_mi_max"], usage["memory_mi"])
        return {"peak_by_pod": peak, "samples": self.samples}


def _cluster_info(namespace: str) -> dict:
    def run(*args: str) -> str:
        try:
            return subprocess.run(["kubectl", *args], capture_output=True, text=True, timeout=20, check=True).stdout.strip()
        except Exception as exc:  # noqa: BLE001
            return f"unavailable: {exc}"

    return {
        "context": run("config", "current-context"),
        "image": run("-n", namespace, "get", "deploy", "hush", "-o", "jsonpath={.spec.template.spec.containers[0].image}"),
        "release_sha": run("-n", namespace, "get", "deploy", "hush", "-o",
                           "jsonpath={.spec.template.spec.containers[0].env[?(@.name=='HUSH_RELEASE_SHA')].value}"),
        "replicas": run("-n", namespace, "get", "deploy", "hush", "-o", "jsonpath={.status.readyReplicas}"),
        "resources": run("-n", namespace, "get", "deploy", "hush", "-o", "jsonpath={.spec.template.spec.containers[0].resources}"),
    }


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * q
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return round(ordered[low] + (ordered[high] - ordered[low]) * (position - low), 1)


def _dist(values: list[float]) -> dict:
    return {"n": len(values), "p50": _pct(values, 0.5), "p95": _pct(values, 0.95), "p99": _pct(values, 0.99),
            "mean": round(statistics.fmean(values), 1) if values else None, "max": max(values) if values else None}


def score_turn(item: dict, turn: dict) -> None:
    if "error" in turn and "text" not in turn:
        return
    turn["quality"] = asr_quality.score(item, turn.get("raw", ""), turn.get("text", ""))


def _or(value, default):
    return default if value is None else value


def edge_cases(manifest: dict, turns: list[dict]) -> dict:
    warm = [t for t in turns if not t["cold"]]

    def of(name: str) -> list[dict]:
        return [t for t in warm if t["clip"] == name]

    def all_ok(rows: list[dict], check) -> bool:
        return bool(rows) and all("error" not in r and check(r) for r in rows)

    q = lambda r: r.get("quality", {})  # noqa: E731
    cases: dict[str, dict] = {}
    for name in [n for n, item in manifest.items() if item.get("expect_empty") or not item["reference"]]:
        rows = of(name)
        cases[f"silence:{name}"] = {
            "pass": all_ok(rows, lambda r: not q(r).get("hallucination")),
            "outputs": sorted({r.get("text", r.get("error", "")) for r in rows}),
            "release_to_final_p50_ms": _pct([r["key_release_to_final_ms"] for r in rows if "key_release_to_final_ms" in r], 0.5),
        }
    for burst in sorted({item["burst"] for item in manifest.values() if item.get("burst")}):
        rows = [t for t in warm if t.get("burst") == burst]
        cases[f"burst:{burst}"] = {
            "pass": all_ok(rows, lambda r: not r.get("leaked_words") and (q(r).get("content_wer_raw") or 0) <= 0.34),
            "turns": len(rows), "errors": sorted({r["error"] for r in rows if "error" in r}),
            "leaks": sorted({w for r in rows for w in r.get("leaked_words", [])}),
            "release_to_final_p95_ms": _pct([r["key_release_to_final_ms"] for r in rows if "key_release_to_final_ms" in r], 0.95),
        }
    for name, check in {
        "filler_medium": lambda r: q(r).get("fillers_left", 9) == 0,
        "heldout_ramble_corrections": lambda r: q(r).get("correction_checks_passed", 0) >= 0.75,
        "heldout_mid_sentence_pauses": lambda r: _or(q(r).get("content_wer_raw"), 1) <= 0.15,
        "pauses_and_trailing_silence": lambda r: _or(q(r).get("content_wer_raw"), 1) <= 0.15,
        "heldout_fast_200wpm": lambda r: _or(q(r).get("content_wer_raw"), 1) <= 0.15,
        "heldout_quiet_mic": lambda r: _or(q(r).get("content_wer_raw"), 1) <= 0.2,
        "heldout_noisy_chatter_fan": lambda r: _or(q(r).get("content_wer_raw"), 1) <= 0.25,
        "noisy_low_snr": lambda r: _or(q(r).get("content_wer_raw"), 1) <= 0.3,
        "heldout_numbers_currency": lambda r: q(r).get("entity_accuracy", 0) == 1,
        "heldout_url_email": lambda r: q(r).get("entity_accuracy", 0) == 1,
        "heldout_cli_flags": lambda r: q(r).get("entity_accuracy", 0) == 1,
        "heldout_coding_dictation": lambda r: q(r).get("keyword_accuracy", 0) == 1,
        "heldout_list_dictation": lambda r: q(r).get("list_items_present", False),
        **{n: (lambda r: _or(q(r).get("content_wer_raw"), 1) == 0) for n in manifest if manifest[n]["category"] == "short"},
    }.items():
        if name not in manifest:
            continue
        rows = of(name)
        cases[name] = {"pass": all_ok(rows, check), "outputs": [r.get("text", r.get("error")) for r in rows]}
    jitter = [t for t in warm if t["clip"] == "network_jitter"]
    if jitter:
        cases["network_jitter"] = {"pass": all_ok(jitter, lambda r: q(r).get("fillers_left", 9) <= 1),
                                   "release_to_final_p50_ms": _pct([r["key_release_to_final_ms"] for r in jitter if "key_release_to_final_ms" in r], 0.5)}
    return cases


def aggregate(manifest: dict, turns: list[dict]) -> dict:
    warm = [t for t in turns if not t["cold"]]
    timed = [t for t in warm if "key_release_to_final_ms" in t]
    speech = [t for t in timed if manifest.get(t["clip"], {}).get("reference") or t["clip"] == "network_jitter"]

    def metric(rows, key, inner=None):
        values = []
        for r in rows:
            source = r.get(inner, {}) if inner else r
            if isinstance(source.get(key), (int, float)):
                values.append(float(source[key]))
        return values

    stage_keys = sorted({k for r in timed for k, v in r.get("server_timings", {}).items() if isinstance(v, (int, float))})
    quality_rows = [t for t in warm if "quality" in t and "wer_raw" in t["quality"]]

    def mean_of(key):
        values = [t["quality"][key] for t in quality_rows if isinstance(t["quality"].get(key), (int, float))]
        return round(statistics.fmean(values), 4) if values else None

    per_category: dict[str, dict] = {}
    for category in sorted({manifest[t["clip"]]["category"] for t in quality_rows if t["clip"] in manifest}):
        rows = [t for t in quality_rows if manifest.get(t["clip"], {}).get("category") == category]
        per_category[category] = {
            "content_wer_raw": round(statistics.fmean(t["quality"]["content_wer_raw"] for t in rows), 4),
            "content_wer_final": round(statistics.fmean(t["quality"]["content_wer_final"] for t in rows), 4),
            "release_to_final_p50_ms": _pct(metric([r for r in rows if r in timed], "key_release_to_final_ms"), 0.5),
        }
    edges = edge_cases(manifest, turns)
    return {
        "key_release_to_final_ms": _dist(metric(speech, "key_release_to_final_ms")),
        "key_release_to_final_ms_all_clips": _dist(metric(timed, "key_release_to_final_ms")),
        "key_release_to_text_ready_ms": _dist(metric(speech, "key_release_to_text_ready_ms")),
        "first_preview_ms": _dist(metric(warm, "first_preview_ms")),
        "connect_ms": _dist(metric(warm, "connect_ms")),
        "server_stage_ms": {key: _dist(metric(timed, key, "server_timings")) for key in stage_keys},
        "ws_payload_bytes_per_audio_second": round(
            sum(t.get("ws_payload_bytes", 0) for t in warm) / max(1e-9, sum(t.get("audio_s", 0) for t in warm)), 1),
        "ws_payload_bytes_total": sum(t.get("ws_payload_bytes", 0) for t in warm),
        "content_wer_raw_mean": mean_of("content_wer_raw"),
        "content_wer_final_mean": mean_of("content_wer_final"),
        "verbatim_wer_raw_mean": mean_of("wer_raw"),
        "wer_vs_expected_clean_mean": mean_of("wer_vs_clean"),
        "fillers_left_total": sum(t["quality"].get("fillers_left", 0) for t in quality_rows),
        "keyword_accuracy_mean": mean_of("keyword_accuracy"),
        "entity_accuracy_mean": mean_of("entity_accuracy"),
        "per_category": per_category,
        "errors": sorted({t["error"] for t in turns if "error" in t}),
        "error_count": sum(1 for t in turns if "error" in t),
        "edge_cases": edges,
        "edge_cases_passed": f"{sum(1 for c in edges.values() if c['pass'])}/{len(edges)}",
    }


async def run_level(args, manifest: dict, ws_url: str, token: str, level: str, log) -> list[dict]:
    turns: list[dict] = []
    clips = {name: load_clip(item) for name, item in manifest.items()}
    singles = [n for n, item in manifest.items() if not item.get("burst")]
    bursts: dict[str, list[str]] = {}
    for name, item in manifest.items():
        if item.get("burst"):
            bursts.setdefault(item["burst"], []).append(name)

    async def single(name: str, run: int, *, jitter=None, label=None) -> None:
        turn = await stream_turn(ws_url, token, clips[name], encoding=args.encoding, cleanup_level=level, jitter_ms=jitter)
        turn.update(clip=label or name, run=run, cold=run == 0, cleanup_level=level)
        score_turn(manifest[name], turn)
        turns.append(turn)
        log(turn)
        await asyncio.sleep(args.pause_s)

    for name in singles:
        for run in range(args.runs + 1):
            await single(name, run)
    if "filler_medium" in manifest:
        for run in range(args.runs + 1):
            await single("filler_medium", run, jitter=(0, 40), label="network_jitter")

    for burst, names in bursts.items():
        gap = manifest[names[0]].get("gap_ms", 200) / 1000
        references = [manifest[n]["reference"] for n in names]
        for run in range(args.runs + 1):
            tasks, start = [], time.perf_counter() + 0.2
            for name in names:
                tasks.append(asyncio.create_task(stream_turn(
                    ws_url, token, clips[name], encoding=args.encoding, cleanup_level=level, start_at=start)))
                start += len(clips[name]) / SAMPLE_RATE + gap
            for name, turn in zip(names, await asyncio.gather(*tasks)):
                turn.update(clip=name, run=run, cold=run == 0, cleanup_level=level, burst=burst)
                score_turn(manifest[name], turn)
                turn["leaked_words"] = asr_quality.leaked_words(
                    turn.get("text", ""), [r for r in references if r != manifest[name]["reference"]],
                    manifest[name]["reference"])
                turns.append(turn)
                log(turn)
            await asyncio.sleep(1.0)
    return turns


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url")
    parser.add_argument("--label", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--levels", default="", help="Comma list of account cleanup levels to run; default: current saved level.")
    parser.add_argument("--encoding", default="float32le", choices=["float32le", "s16le"])
    parser.add_argument("--runs", type=int, default=3, help="Warm turns per clip (after one cold warmup).")
    parser.add_argument("--clips", default="", help="Comma list of clip names (default: all).")
    parser.add_argument("--pause-s", type=float, default=0.3)
    parser.add_argument("--namespace", default="hush")
    parser.add_argument("--no-kubectl", action="store_true")
    parser.add_argument("--keep-history", action="store_true")
    parser.add_argument("--rescore", action="store_true", help="Re-score and re-aggregate --out in place; no network.")
    args = parser.parse_args()

    if args.rescore:
        report = json.loads(args.out.read_text())
        manifest = json.loads((FIXTURES / "manifest.json").read_text())
        for level in report["levels"].values():
            for turn in level["turns"]:
                item = manifest["filler_medium" if turn["clip"] == "network_jitter" else turn["clip"]]
                score_turn(item, turn)
            level["summary"] = aggregate(manifest, level["turns"])
        args.out.write_text(json.dumps(report, indent=2))
        print(f"rescored {args.out}")
        return

    base_url = _base_url(args.base_url)
    token = _token(base_url)
    parts = urlsplit(base_url)
    ws_url = f"{'wss' if parts.scheme == 'https' else 'ws'}://{parts.netloc}/ws/transcribe"
    manifest = json.loads((FIXTURES / "manifest.json").read_text())
    if args.clips:
        wanted = set(args.clips.split(","))
        manifest = {n: i for n, i in manifest.items() if n in wanted}
    api = Api(base_url, token)
    status = api.status()
    original_level = status.get("cleanup_level", "light")
    levels = [level for level in args.levels.split(",") if level] or [original_level]
    total_audio = sum(item["seconds"] for item in manifest.values()) * (args.runs + 1) * len(levels)
    print(f"{base_url} levels={levels} encoding={args.encoding} clips={len(manifest)} "
          f"~{total_audio / 60:.1f} min of audio", flush=True)

    def log(turn: dict) -> None:
        latency = turn.get("key_release_to_final_ms", "-")
        quality = turn.get("quality", {})
        print(f"  [{turn['cleanup_level']}] {turn['clip']:<30} run={turn['run']} final={latency}ms "
              f"wer={quality.get('content_wer_raw', '-')} {turn.get('error', '')} | {turn.get('text', '')[:70]!r}", flush=True)

    report: dict[str, Any] = {
        "label": args.label, "base_url": base_url, "started_at": datetime.now(timezone.utc).isoformat(),
        "client": {"host": platform.node(), "platform": platform.platform(), "python": platform.python_version()},
        "protocol": {"encoding": args.encoding, "chunk_samples": CHUNK_SAMPLES, "chunk_ms": CHUNK_SAMPLES / SAMPLE_RATE * 1000,
                     "pacing": "real time", "warm_runs": args.runs, "cold_runs": 1},
        "cluster": {} if args.no_kubectl else _cluster_info(args.namespace),
        "account_cleanup_level_before": original_level,
        "levels": {},
    }
    history_ids: list[int] = []
    try:
        for level in levels:
            if level != api.status().get("cleanup_level"):
                api.set_cleanup_level(level)
            with PodSampler(args.namespace, enabled=not args.no_kubectl) as sampler:
                started = time.perf_counter()
                turns = asyncio.run(run_level(args, manifest, ws_url, token, level, log))
                elapsed = time.perf_counter() - started
            history_ids += [t["history_id"] for t in turns if t.get("history_id")]
            report["levels"][level] = {
                "summary": aggregate(manifest, turns), "wall_s": round(elapsed, 1),
                "kubectl_top": sampler.summary(), "turns": turns,
            }
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(report, indent=2))
            summary = report["levels"][level]["summary"]
            print(f"== {level}: release->final {summary['key_release_to_final_ms']} "
                  f"WER raw {summary['content_wer_raw_mean']} final {summary['content_wer_final_mean']} "
                  f"fillers {summary['fillers_left_total']} edges {summary['edge_cases_passed']}", flush=True)
    finally:
        if api.status().get("cleanup_level") != original_level:
            api.set_cleanup_level(original_level)
        if history_ids and not args.keep_history:
            time.sleep(10)
            deleted = sum(api.delete_history(entry_id) for entry_id in history_ids)
            report["history_cleanup"] = {"created": len(history_ids), "deleted": deleted}
            print(f"deleted {deleted}/{len(history_ids)} benchmark history entries", flush=True)
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2))
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()

"""Generate the expanded hosted-ASR benchmark set (original lab cases + held-out cases).

Speech comes from macOS ``say``. Held-out clips use voices and accents that the
original lab clips never used, so no model is tuned against one speaker. Room
tone, babble, fan noise, and pauses are synthesized with a fixed seed.

    uv run python tests/fixtures/expanded_asr_set/generate.py

Manifest fields beyond ``reference``:
  suite          "original" or "heldout"
  category       short | medium | long | silence | noisy | quiet | burst | pacing | coding | entities | list
  expect_empty   silence/tap clips; any text is a hallucination
  expected_clean intended cleaned sentence(s) (fillers and retracted words removed);
                 a list when a self-correction has more than one fair reading
  keywords       technical terms that must appear (spacing/case/underscore-insensitive)
  entities       regexes over lowercased text; each must match (numbers, dates, URLs, emails)
  must_include / must_exclude   self-correction checks on the final text
  burst, gap_ms  back-to-back group id and the gap before the next press
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import wave
from pathlib import Path

import numpy as np

RATE = 16_000
HERE = Path(__file__).resolve().parent
OUT = HERE / "wav"


def synthesize(text: str, voice: str = "Samantha", rate_wpm: int = 175) -> np.ndarray:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "speech.wav"
        subprocess.run(["say", "-v", voice, "-r", str(rate_wpm), "-o", str(path),
                        "--file-format=WAVE", f"--data-format=LEI16@{RATE}", text], check=True)
        with wave.open(str(path), "rb") as source:
            frames = source.readframes(source.getnframes())
    return np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0


def write_wav(path: Path, audio: np.ndarray) -> None:
    pcm = (np.clip(audio, -1.0, 1.0) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as target:
        target.setnchannels(1)
        target.setsampwidth(2)
        target.setframerate(RATE)
        target.writeframes(pcm.tobytes())


class Builder:
    def __init__(self, seed: int = 20261203):
        self.rng = np.random.default_rng(seed)
        self.manifest: dict[str, dict] = {}
        OUT.mkdir(parents=True, exist_ok=True)

    def tone(self, seconds: float, floor_db: float = -70) -> np.ndarray:
        """Room tone rather than digital zeros, like a real microphone."""
        return (self.rng.standard_normal(round(seconds * RATE)) * 10 ** (floor_db / 20)).astype(np.float32)

    def noise_at(self, speech: np.ndarray, noise: np.ndarray, snr_db: float) -> np.ndarray:
        voiced = speech[np.abs(speech) > 1e-3]
        scale = np.sqrt(np.mean(voiced ** 2) / (10 ** (snr_db / 10)) / max(np.mean(noise ** 2), 1e-12))
        return (speech + noise[:speech.size] * scale).astype(np.float32)

    def fan(self, seconds: float) -> np.ndarray:
        """Low-passed noise plus a 120 Hz motor hum."""
        n = round(seconds * RATE)
        brown = np.cumsum(self.rng.standard_normal(n)).astype(np.float32)
        brown -= np.convolve(brown, np.ones(801) / 801, mode="same")
        hum = 0.3 * np.sin(2 * np.pi * 120 * np.arange(n) / RATE)
        return (brown / (np.abs(brown).max() + 1e-9) + hum).astype(np.float32)

    def babble(self, seconds: float) -> np.ndarray:
        lines = [("Did you see the game last night, it went to overtime.", "Ralph"),
                 ("I think the coffee machine on the third floor is broken again.", "Karen"),
                 ("We should book the restaurant before Friday, it fills up fast.", "Daniel"),
                 ("Has anyone seen the blue notebook from the meeting room.", "Kathy")]
        n = round(seconds * RATE)
        mix = np.zeros(n, dtype=np.float32)
        for index, (text, voice) in enumerate(lines):
            talker = np.tile(synthesize(text, voice, 190), 4)
            start = (index * 7919) % RATE
            segment = talker[start:start + n]
            mix[:segment.size] += segment
        return mix

    def save(self, name: str, audio: np.ndarray, reference: str, *, pad: bool = True, **extra) -> None:
        if pad:
            audio = np.concatenate([self.tone(0.15), audio, self.tone(0.25)])
        write_wav(OUT / f"{name}.wav", audio)
        self.manifest[name] = {"file": f"wav/{name}.wav", "reference": reference,
                               "seconds": round(audio.size / RATE, 2), **extra}


ORIGINAL_FILLER = ("Um, so, like, I think we should, uh, actually scratch that, "
                   "send the report by 5 PM, you know, before the meeting.")
# "I think we should, uh, actually scratch that, send ..." can retract only
# "I think we should" or nothing before "send"; both readings are accepted.
FILLER_CLEAN = ["I think we should send the report by 5 PM before the meeting.",
                "Send the report by 5 PM before the meeting."]
ORIGINAL_JARGON = ("Deploy the Kubernetes HPA with 3 replicas, set the CPU request to 500 millicores, "
                   "then run pytest on the FastAPI WebSocket endpoint and confirm the p95 latency stays "
                   "under 200 milliseconds.")
ORIGINAL_LONG = (
    "This is a status update for the Hush cloud project. Over the last two weeks the team moved the "
    "transcription service onto Google Kubernetes Engine with two replicas behind an HTTPS load balancer. "
    "History, snippets, and settings now live in Cloud SQL, and recordings are stored in a private Cloud "
    "Storage bucket. The next milestone focuses on latency. We want the final text to appear in the active "
    "window within half a second after the hotkey is released, even for long dictation like this one. We "
    "are comparing streaming speech models that keep state between audio chunks, because re-decoding the "
    "whole recording every few hundred milliseconds gets slower as the recording grows. Please send "
    "feedback on the benchmark results by Friday so we can choose an architecture.")
ORIGINAL_BURST = ["Alpha report is ready.", "Book a table for two.", "Call the dentist tomorrow.",
                  "Deploy version three point one.", "Email the quarterly numbers."]

RAMBLE = (
    "Okay, so for the launch plan, um, we start on Monday with the internal beta. Actually no, make that "
    "Tuesday, because the infrastructure review is on Monday. Then on Wednesday we open it up to the design "
    "partners, maybe twenty of them. Scratch that, fifteen of them, so support can keep up. Uh, pricing "
    "stays at nine dollars a month for now, and, you know, we will revisit it after the survey. The "
    "marketing site needs new screenshots, the onboarding video, and a short FAQ. Oh, and the press email "
    "goes out on Thursday morning, sorry, I mean Thursday afternoon, after the partners have had a day with "
    "it. Let's keep the status meeting at nine thirty every day that week, and if anything breaks, we roll "
    "back first and investigate second.")
RAMBLE_CLEAN = (
    "For the launch plan, we start on Tuesday with the internal beta, because the infrastructure review is "
    "on Monday. Then on Wednesday we open it up to the design partners, fifteen of them, so support can keep "
    "up. Pricing stays at nine dollars a month for now, and we will revisit it after the survey. The "
    "marketing site needs new screenshots, the onboarding video, and a short FAQ. The press email goes out "
    "on Thursday afternoon, after the partners have had a day with it. Let's keep the status meeting at "
    "nine thirty every day that week, and if anything breaks, we roll back first and investigate second.")

HELDOUT_BURST = [("Open the terminal.", "Daniel"), ("Save the file.", "Karen"), ("Run the build.", "Moira"),
                 ("Close this tab.", "Rishi"), ("Undo that.", "Tessa"), ("Go to line forty.", "Kathy"),
                 ("Mute notifications.", "Ralph"), ("Search for invoices.", "Reed (English (US))"),
                 ("Start a timer.", "Shelley (English (UK))"), ("Lock the screen.", "Daniel")]


def main() -> None:
    b = Builder()

    # ── Original lab cases (Samantha) ─────────────────────────────── #
    for name, text in [("short_open_settings", "Open settings."), ("short_send_now", "Send it now."),
                       ("short_two_seconds", "Reply that I am running late.")]:
        b.save(name, synthesize(text), text, suite="original", category="short")
    b.save("filler_medium", synthesize(ORIGINAL_FILLER), ORIGINAL_FILLER, suite="original", category="medium",
           expected_clean=FILLER_CLEAN,
           must_exclude=["um", "uh", "you know"])
    b.save("jargon_fast", synthesize(ORIGINAL_JARGON, rate_wpm=235), ORIGINAL_JARGON, suite="original",
           category="coding", keywords=["Kubernetes", "HPA", "pytest", "FastAPI", "WebSocket", "p95", "millicores"])
    b.save("long_dictation", synthesize(ORIGINAL_LONG), ORIGINAL_LONG, suite="original", category="long")
    p1, p2 = "Please schedule the design review for Thursday.", "Invite the whole platform team."
    b.save("pauses_and_trailing_silence",
           np.concatenate([b.tone(2.0), synthesize(p1), b.tone(3.0), synthesize(p2), b.tone(1.5)]),
           f"{p1} {p2}", pad=False, suite="original", category="pacing")
    b.save("accidental_tap_250ms", b.tone(0.25), "", pad=False, suite="original", category="silence", expect_empty=True)
    b.save("pure_silence_2s", b.tone(2.0), "", pad=False, suite="original", category="silence", expect_empty=True)
    filler = np.concatenate([b.tone(0.3), synthesize(ORIGINAL_FILLER), b.tone(0.3)])
    b.save("noisy_low_snr", b.noise_at(filler, b.rng.standard_normal(filler.size).astype(np.float32), 5.0),
           ORIGINAL_FILLER, pad=False, suite="original", category="noisy", snr_db=5.0,
           expected_clean=FILLER_CLEAN)
    for index, text in enumerate(ORIGINAL_BURST, start=1):
        b.save(f"back_to_back_{index}", synthesize(text, rate_wpm=190), text, suite="original",
               category="burst", burst="original_5", gap_ms=200)

    # ── Held-out cases ────────────────────────────────────────────── #
    coding = ("Run pytest with the verbose flag, then open the FastAPI router and make the fetch handler "
              "async. Await the database call, rename the variable to userId in camel case, rename the "
              "function to get_user_profile in snake case, and run kubectl get pods in the hush namespace.")
    b.save("heldout_coding_dictation", synthesize(coding.replace("get_user_profile", "get user profile"), "Daniel"),
           coding, suite="heldout", category="coding",
           keywords=["pytest", "FastAPI", "async", "await", "userId", "get_user_profile", "kubectl", "namespace"])

    cli = "Type git commit dash m fix login bug, then run docker build dash t hush colon latest, and npm install dash dash save dev."
    b.save("heldout_cli_flags", synthesize(cli, "Reed (English (US))", 185), cli, suite="heldout", category="coding",
           keywords=["git commit", "docker build", "npm install"],
           entities=[r"(-m|dash m)\b", r"(-t|dash t)\b", r"(hush:latest|hush colon latest)", r"(--save-dev|dash dash save dev)"])

    numbers = ("The invoice total is $1,249.50, due on March 3rd, 2027. Conversion improved by 12.5 percent, "
               "and the refund of 80 euros was approved.")
    b.save("heldout_numbers_currency", synthesize(numbers, "Karen", 170), numbers, suite="heldout", category="entities",
           entities=[r"1,?249\.50|one thousand,? two hundred (and )?forty[- ]nine",
                     r"march (3|third|3rd)", r"2027|twenty twenty[- ]seven",
                     r"12\.5 ?(%|percent)|twelve point five", r"(€ ?80|80 euros?|eighty euros?)"])

    contact = "Email the draft to priya dot shah at example dot com and link the docs at hush dash app dot dev slash setup."
    b.save("heldout_url_email", synthesize(contact, "Rishi", 170), contact, suite="heldout", category="entities",
           entities=[r"priya\.shah@example\.com|priya dot shah at example dot com",
                     r"hush-app\.dev/setup|hush dash app dot dev slash setup"])

    b.save("heldout_ramble_corrections", synthesize(RAMBLE, "Moira", 175), RAMBLE, suite="heldout", category="long",
           expected_clean=RAMBLE_CLEAN, must_include=["tuesday", "fifteen", "thursday afternoon"],
           must_exclude=["twenty of them", "thursday morning", "um", "uh", "you know"])

    fast = ("We need to ship the hotfix tonight so move the database migration to the end of the release, "
            "double check the feature flags, and ping me as soon as the canary looks healthy.")
    b.save("heldout_fast_200wpm", synthesize(fast, "Tessa", 230), fast, suite="heldout", category="medium", wpm=230)

    a, c, d = "When you get a chance,", "please review the pull request", "and merge it before lunch."
    b.save("heldout_mid_sentence_pauses",
           np.concatenate([b.tone(0.4), synthesize(a, "Kathy", 150), b.tone(2.5), synthesize(c, "Kathy", 200),
                           b.tone(2.0), synthesize(d, "Kathy", 170), b.tone(0.4)]),
           f"{a} {c} {d}", pad=False, suite="heldout", category="pacing")

    quiet = "Can you turn down the notifications for the next hour."
    b.save("heldout_quiet_mic", synthesize(quiet, "Shelley (English (UK))") * 0.04, quiet, suite="heldout",
           category="quiet", gain_db=-28)

    noisy_text = "Please move the stand up to ten thirty and share the agenda in the channel."
    speech = np.concatenate([b.tone(0.5), synthesize(noisy_text, "Reed (English (US))"), b.tone(0.5)])
    background = b.babble(speech.size / RATE) + 0.6 * b.fan(speech.size / RATE)
    b.save("heldout_noisy_chatter_fan", b.noise_at(speech, background, 3.0), noisy_text, pad=False,
           suite="heldout", category="noisy", snr_db=3.0)

    for name, text, voice in [("heldout_cmd_commit_changes", "Commit changes.", "Daniel"),
                              ("heldout_cmd_run_tests", "Run tests.", "Karen"),
                              ("heldout_cmd_scroll_down", "Scroll down.", "Ralph")]:
        b.save(name, synthesize(text, voice, 175), text, suite="heldout", category="short")

    for index, (text, voice) in enumerate(HELDOUT_BURST, start=1):
        b.save(f"heldout_burst_{index:02d}", synthesize(text, voice, 190), text, suite="heldout",
               category="burst", burst="heldout_10", gap_ms=200)

    b.save("heldout_tap_150ms", b.tone(0.15, floor_db=-62), "", pad=False, suite="heldout",
           category="silence", expect_empty=True)
    b.save("heldout_fan_silence_2s", 0.01 * b.fan(2.0), "", pad=False, suite="heldout", category="silence",
           expect_empty=True)

    items = ("My priorities for today. First, finish the API docs. Second, review Sam's pull request. "
             "Third, book the venue for Friday.")
    b.save("heldout_list_dictation", synthesize(items, "Kathy", 175), items, suite="heldout", category="list",
           list_items=["finish the api docs", "review sam's pull request", "book the venue for friday"])

    (HERE / "manifest.json").write_text(json.dumps(b.manifest, indent=2) + "\n")
    for name, item in b.manifest.items():
        print(f"{item['suite']:8} {name:34s} {item['seconds']:6.2f}s  {item['reference'][:56]}")


if __name__ == "__main__":
    main()

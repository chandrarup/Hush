# Hosted ASR comparison: Gemini Live vs faster-whisper tiny.en on GKE

Date: 2026-12-03. Cluster `hush-m5` (GKE Autopilot, us-central1), namespace `hush`,
endpoint `https://hush.34.36.104.111.nip.io`, 2 replicas at 1 vCPU / 2 GiB each.

| Run | Image | Release SHA | Raw data |
|---|---|---|---|
| Whisper baseline | `hush@sha256:3ce323b1…` | `dc80bf8` | `hosted_whisper_baseline.json` |
| Gemini Live | `hush@sha256:75f25f10…` (`v3.1.0`) | `017df27` | `hosted_gemini_results.json` |

Both runs used the same 40-clip set (`tests/fixtures/expanded_asr_set`, about 17 minutes of
audio per tier), streamed from a MacBook over the public internet in 64 ms chunks at real-time
pace. Each clip ran once cold and three times warm. The set also included the network-jitter
case and two overlapping "burst" groups (5 and 10 presses). Latency below is measured from the
warm speech turns (n = 111 per tier). "Release to final" is the time from the key being released
to the client receiving `final_transcript`, so it includes the network round trip.

The Whisper baseline ran with the account at `high`. The hosted Whisper image has no LLM
cleaner configured, so its cleanup step is a no-op. It is therefore comparable to every Gemini tier.

## 1. Verdict

**Roll out Gemini Live as the hosted default with cleanup tier `low`; keep Whisper behind the flag.**

- **Latency.** Release to final is 3.9× faster at p50 and 8.6× faster at p95
  (389 / 608 ms vs 1,513 / 5,251 ms). The worst Gemini turn (748 ms) is faster than the
  Whisper median.
- **Accuracy.** Content WER is 7.8% at `low` (4.5% at `off`) vs 17.1% for Whisper.
  Keyword accuracy is 100% vs 62%, and the edge-case checks pass 20/26 vs 15/26.
- **Load.** There were zero errors and zero "replica busy" responses. Pod CPU peaked at
  133 m vs about 950 m, and the HPA did not scale (Whisper scaled to 4–6 pods).
- **Rollback.** `infra/milestone5/asr-backend.sh whisper` was exercised live and works.
  A Gemini failure with no text also falls back to Whisper inside the same turn.

**Do not use `high` as a default.** Flash-Lite rewrites add about 1.2 s at p95 and raise
content WER from 7.8% to 19.1% by paraphrasing and summarising. **`medium` is
indistinguishable from `low`** on this set, because Gemini SMART mode already removes fillers
and the rule pass only adds about 1 ms.

Known risks to watch after rollout (section 5):

- SMART mode can produce *fluent but wrong* sentences on very noisy or paused speech.
- Proper nouns can drift ("Sam's" → "sample", "hush" → "hash").

## 2. Latency vs hosted Whisper

Client-measured, warm speech turns, in ms:

| Backend / tier | p50 | p95 | p99 | max | First preview p50 | Server release→delivery p50 |
|---|---:|---:|---:|---:|---:|---:|
| Whisper tiny.en (baseline) | 1,513 | 5,251 | 6,310 | 6,604 | 1,604 | 1,366 |
| Gemini `off` (VERBATIM) | 401 | 610 | 759 | 778 | 830 | 344 |
| Gemini `low` (SMART) | **389** | **608** | 741 | 748 | 829 | 335 |
| Gemini `medium` (SMART + rules) | 394 | 613 | 737 | 745 | 834 | 337 |
| Gemini `high` (SMART + Flash-Lite) | 436 | 1,760 | 2,418 | 2,948 | 826 | 371 |

Where the time goes on Gemini `low` (server-side p50):

| Stage | p50 |
|---|---:|
| Pooled Live session handoff | 66 ms (every turn prewarmed) |
| Flush of audio buffered before the session was ready | 0.5 ms |
| `activity_end` → final transcript | 293 ms |
| Tier cleanup | 13 ms |

History is saved after the transcript is sent, so it is off the critical path.

Whisper's time goes mostly to the final re-decode on a 1-vCPU pod (`final_asr_ms` p50 1,284,
p95 5,010). That decode grows with clip length and contention. Per category:

| Category | Whisper p50 | Gemini `low` p50 |
|---|---:|---:|
| short commands | 1,166 | 373 |
| medium | 1,421 | 450 |
| coding | 2,134 | 479 |
| long dictation (49 s) | 3,896 | 712 |
| noisy | 3,479 | 415 |
| burst | 1,363 | 367 |

Burst p95, from key release to final:

| Burst group | Whisper | Gemini |
|---|---:|---:|
| 5 presses | 5,507 ms | 428–467 ms |
| 10 presses | 3,050 ms, plus 2 "replica busy" errors | 422–447 ms, no errors |

**Payload reduction.** The wire format changed from float32 to int16 PCM, which cut payload
from 63,759 to 32,000 B per audio second (−49.8%). For example, the filler clip dropped from
587 KB to 294 KB. The server accepts both encodings, so existing desktop clients keep working;
this was verified live against both backends.

**First preview.** The first preview arrives 830 ms after key press vs 1,604 ms. This now
reflects Gemini's interim cadence rather than a CPU re-decode loop.

## 3. Local vs hosted delta

| Setting | p50 | p95 |
|---|---:|---:|
| Local Gemini Live (earlier lab run) | 368 | 658 |
| Local verification of this branch, `low` | 381 | 539 |
| Hosted GKE, `low` | 389 | 608 |
| Hosted GKE, `off` | 401 | 610 |

Hosting adds about 10–20 ms at p50, and p95 is within noise of local. The pod's own overhead is
small (66 ms handoff, 13 ms cleanup). The remaining roughly 55 ms between server delivery
(335 ms) and the client (389 ms) is the client-to-GKE network round trip, which also exists for
Whisper. GKE reaches Gemini over Private Google Access, so the extra hop costs nothing
measurable.

## 4. Accuracy

Content WER ignores fillers and scores against the better of the verbatim and the cleaned
reference. Verbatim WER is strict.

| Metric | Whisper | Gemini `off` | Gemini `low` | Gemini `medium` | Gemini `high` |
|---|---:|---:|---:|---:|---:|
| Content WER | 17.1% | **4.5%** | 7.8% | 7.8% | 19.1% |
| Verbatim WER | 17.3% | 4.5% | 12.9% | 12.9% | 12.9% (raw) |
| Fillers left (all turns) | 36 | 36 (by design) | **0** | 0 | 0 |
| Keyword accuracy | 62% | 100% | 100% | 100% | 98% |
| Entity accuracy | 52% | 77% | 77% | 77% | 83% |

Per-category content WER:

| Category | Whisper | `off` | `low` / `medium` | `high` (final) |
|---|---:|---:|---:|---:|
| short | 0% | 0% | 0% | 4.6% |
| medium | 1.5% | 1.5% | 4.5% | 42.9% |
| coding | 17.1% | 4.5% | 7.9% | 17.8% |
| entities | 8.4% | 6.2% | 6.2% | 9.8% |
| burst | 27.1% | 5.6% | 5.6% | 5.6% |
| long | 5.1% | 1.6% | 3.2% | 86.8% |
| noisy | 48.8% | 17.9% | 25.0% | 38.1% |
| pacing (pauses) | 13.3% | 6.7% | 40.0% | 40.6% |
| list | 25.0% | 0% | 25.0% | 45.0% |

Side-by-side examples (warm run 1):

| Clip | Whisper | Gemini `low` |
|---|---|---|
| filler_medium | "Um, so, like, I think we should, ah, actually scratch that, send the report by 5pm, you know, before the meeting." | "Send the report by 5:00 p.m. Before the meeting." |
| heldout_cli_flags | fails the entity check | `Type git commit -m "fix login bug", then run docker build -t hush:latest and npm install --save-dev.` |
| heldout_url_email | "Email the draft to prei.shar at example.com and link the docs at hush-app.dev slash setup." | "Email the draft to priya.shah@example.com and link the docs at hash-app.dev/setup." |
| heldout_list_dictation | "My priority for today. First, finish the API docs. Second, review SAM's pull request. Third, book of any of our Friday." | "My priorities for today:\n1. Finish the API docs\n2. Review sample request\n3. Book the venue for Friday" |
| heldout_mid_sentence_pauses (ref: "…review the pull request and merge it before lunch.") | "When you get a chance, please remove the pull request. And route it to our lunch." | "Please review the pull request when you get a chance. I reviewed it before lunch." |
| heldout_noisy_chatter_fan (ref: "Please move the stand up to ten thirty and share the agenda in the channel.") | "We need to move the stands up at 30 and barely at that end of the cattle." | "Please post the minutes of the last board meeting and share the agenda in the channel." |

What `high` does on top of `low`. Flash-Lite rewrites rather than cleans:

| Input | `high` output |
|---|---|
| "Reply that I am running late." | "Send a reply stating that I am running late." |
| "Can you turn down the notifications for the next hour?" | "Please mute notifications for the next hour." |
| filler clip | "Submit the report before the 5:00 p.m. meeting." |
| long dictation | condensed into a structured summary (86.8% WER) |

`high` does fix some things, for example "due on March 3, 2027" (which passes the
numbers/entities check) and backticks around code. Its cost in latency and fidelity is too high
for a default.

## 5. Edge-case matrix

Columns are Whisper, then Gemini `off`, `low`, `medium` and `high`. P = pass, F = fail.

| Case | Whisper | `off` | `low` | `medium` | `high` | Note |
|---|:-:|:-:|:-:|:-:|:-:|---|
| Accidental tap 250 ms | P | P | P | P | P | Gemini about 60–80 ms, Whisper 86 ms |
| Tap 150 ms | P | P | P | P | P | about 95 ms on both |
| Pure silence 2 s | P | P | P | P | P | Gemini about 310 ms (waits for the activity-end ack), Whisper 82 ms |
| Fan noise, 2 s, no speech | P | P | P | P | P | |
| Burst, 5 presses | P | P | P | P | P | Whisper p95 5.5 s |
| Burst, 10 presses | F | F | F | F | F | Gemini: "Mute notifications" heard as "View notifications". Whisper: busy errors plus a leaked word |
| Filler removal | F | F* | P | P | P | *`off` keeps fillers by design |
| Ramble with self-corrections | F | F* | P | P | F | `high` reorders the plan; *verbatim by design |
| Mid-sentence pauses | F | P | F | F | F | SMART drops "merge" and invents "I reviewed it" |
| Pauses + trailing silence | P | P | P | P | P | |
| Fast 200 wpm | P | P | P | P | P | |
| Quiet mic | P | P | P | P | P | |
| Noisy chatter + fan | F | F | F | F | F | Whisper garbles; `off` gives a fragment; SMART invents a fluent sentence |
| Low-SNR filler clip | P | P | P | P | P | |
| Numbers / currency | F | F | F | F | P | Gemini's "the 3rd of March" is right; the scorer's regex is strict |
| URL + email | F | F | F | F | F | Gemini gets the email and hears "hush" as "hash"; Whisper misses the email |
| CLI flags | F | P | P | P | P | |
| Coding dictation | F | P | P | P | P | |
| List dictation | F | P | F | F | F | SMART hears "Sam's pull request" as "sample request" (verbatim gets it) |
| Short commands (6 clips) | P | P | P | P | P | |
| Network jitter | F | F* | P | P | P | Gemini about 445 ms vs Whisper 1,259 ms |
| **Total** | **15/26** | **19/26** | **20/26** | **20/26** | **20/26** | |

The failure modes are different in kind. Whisper's errors look wrong ("route it to our lunch"),
so a user notices. Gemini SMART's errors read as plausible English ("I reviewed it before lunch",
"post the minutes of the last board meeting"), so they can slip through. They appeared on 2 of 25
speech clips, both deliberately adversarial (long pauses, overlapping chatter). If this shows up
in real use, the mitigation is to use `off` (VERBATIM) for noisy input or to raise the pause
handling. The tier is a per-account setting, so this needs no deploy.

## 6. Infrastructure and cost impact

Resource use during the benchmarks:

| | Whisper | Gemini Live |
|---|---|---|
| Peak pod CPU | 907–978 m (about 100% of request) | 65–133 m |
| Peak pod memory | 787–929 MiB | 254–378 MiB |
| Pods during the run | HPA scaled 2 → 4–6 | stayed at 2 |
| Errors | 2 "replica busy" | 0 |

ASR is no longer CPU-bound on the pods. Remaining pod work is WebSocket relay, history and the
Whisper fallback model kept loaded.

Published prices (checked 2026-12-03; verify before budgeting):

- GKE Autopilot general-purpose pod, us-central1: $0.0445 per vCPU-hour, $0.0049225 per
  GiB-hour, $0.0001389 per GiB-hour ephemeral
  ([GKE pricing](https://cloud.google.com/kubernetes-engine/pricing)). The current pod
  (1 vCPU / 2 GiB / 1 GiB) costs about $0.0545 per hour, or about $39.8 per pod-month.
- `gemini-3.5-transcribe-live`: $3.50 per 1M audio input tokens (about $0.005 per minute) and
  $21 per 1M output tokens. Google quotes a blended rate of about **$0.009 per audio minute**
  ([Gemini API pricing](https://ai.google.dev/gemini-api/docs/pricing)).
- `gemini-3.5-flash-lite` (`high` tier only): $0.30 per 1M input and $2.50 per 1M output tokens.

What this means:

- **Compute.** Whisper needed 4–6 pods under this load (about $160–240 per month if sustained).
  Gemini handled it on the 2-pod floor (about $80 per month).
  - With Gemini as the primary backend, the pod request could later shrink, for example to
    0.5 vCPU / 1 GiB (about $20 per pod-month).
  - That would slow the Whisper fallback, so it is a follow-up, not part of this change.
- **API.** Cost scales with held-key audio minutes, not wall time. Idle pooled sessions send no
  audio, so the pool's 30–40 s reconnect cycle carries no token cost.
  - *Illustrative assumption:* 1,000 dictations a day at 10 s each is about 167 audio minutes
    a day, or about $1.50 a day (about $45 per month) at $0.009 per minute.
- **`high` tier.** Flash-Lite adds roughly $0.0003 per turn (*estimate*: about 450 input and
  60 output tokens), so it is not a cost concern; its problems are latency and fidelity.
- **Net.** The cost shifts from fixed or scaled CPU to per-minute API spend. At low or moderate
  usage it is cheaper than keeping extra Whisper replicas warm. At very high sustained volume,
  the per-minute charge would dominate.

Operational changes in this rollout:

- The runtime Google service account `hush-runtime` gained `roles/aiplatform.user`, used via
  Workload Identity. No API keys are stored.
- The Vertex AI API was enabled.
- The configmap now carries `HUSH_ASR_BACKEND=gemini-live`.
- New dependency on Gemini Live availability. A Gemini error with no text falls back to Whisper
  in the same turn.
- Gemini closes idle Live sessions after 45–60 s; this was probed: 45 s is OK, 60 s is closed.
  The pool now refreshes sessions older than 30 s and caps age at 40 s. A session that dies
  anyway is reconnected and the turn's audio replayed; verified live after 65 s idle, recovering
  in 479 ms.
  - The first deployed build (`d6ccd6e`) lacked this fix and hit one idle-timeout fallback; the
    benchmarked build had none.

## 7. Recommendation

1. Keep `HUSH_ASR_BACKEND=gemini-live` (live now) with `low` as the default tier.
2. Keep `medium` as an alias. It costs nothing, but on this set it adds nothing measurable over
   SMART mode.
3. Offer `high` only as an opt-in "rewrite" mode, and label it as such.
4. Keep faster-whisper tiny.en loaded as the in-turn fallback. Use `asr-backend.sh whisper`
   for instant rollback.
5. Follow-ups:
   - right-size pod requests;
   - track SMART's fluent-error rate and proper-noun drift on real traffic;
   - loosen the date/number scorer regex in `tests/asr_quality.py`.

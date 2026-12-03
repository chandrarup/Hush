# Hush account UI and live transcription

Status: implemented in source; preview available; deployment and installed-build review pending.

## User requirements

- Match the clean setup treatment on sign-in, Connect your Mac, and loopback return pages.
- Put connection state inside the dashboard header. Connected means a valid Mac account session, not an active recording.
- New partial/final text, history events, and periodic history refresh must preserve scroll position.
- Keep receiving audio while partial recognition runs. Show spoken text before cleanup finishes and avoid unnecessary decoding at release.
- Show live previews across GKE replicas without sharing data between accounts.
- Keep the installed app unchanged until the user approves the preview.

## Implementation

Account screens share a quiet surface, purple microphone badge, clear heading,
readable supporting text, full-width primary action, secondary sign-out action,
focus styles, and light/dark palettes. The callback explains that the exchange is
still finishing; it does not claim that receipt of a code proves sign-in success.

The dashboard places account state beside global controls in the header. Green
means the Mac has a current account session. Its tooltip explains that holding
the hotkey starts recording. Browser-account sessions use a distinct label.

Live updates do not call scroll-to-top/bottom. Scroll anchoring is disabled in
page content, repeated identical history results avoid DOM replacement, and a
feed update retains its scroll offset. Terminal sessions reject delayed partials
or status snapshots so cleaned text remains visible.

One asynchronous partial task per session decodes a snapshot while the receiver
continues consuming audio. Preview scheduling is eligible every 750 ms after at
least 750 ms of audio; these are scheduling thresholds, not achieved latency.
No backlog of partial tasks is created. Final recognition reuses a completed
preview only if it covers exactly the received sample count. Otherwise it decodes
the entire recording. Full raw text is displayed before cleanup. History writes
run outside the event loop. The final transcript is returned before recording
archival; storage failures cannot turn that final into a transcription error.
Cleanup releases work capacity and resets the account context even on cancellation.

## Replica previews and rollout

Migration `005_live_snapshots.sql` adds one latest preview per account/session,
protected by forced PostgreSQL row-level security and verified at startup.
Significant session changes replace the snapshot; individual microphone blocks
do not create database writes or SSE events. Account SSE connections check for
changed snapshots every 350 ms, alongside the existing immediate local queue.
Snapshots expire from reads after 90 seconds. Old rows are physically removed on
the next publish by that account; expiry is not a promise of immediate deletion.
The relay uses the existing Cloud SQL service and adds queries/writes; validate
load and cost with realistic concurrency before claiming a latency SLO.

New cloud code requires migration 005 before readiness succeeds. Existing release
migrations are additive, and rolling back app code leaves this table unused.
Do not install the ad-hoc signed desktop build without review: replacing it can
require macOS permission entries to be re-added. Deployment is a separate step.

## Verification

Agreed seams: rendered browser behavior and public streaming API. ASR and storage
are substituted in contract tests; native microphone and live cloud timing are
outside those tests.

- Three latency regressions failed against the previous API and pass after the
  change: uninterrupted audio intake, exact-preview reuse, and final-before-archive.
- Cancellation regression verifies subsequent sessions can still start.
- Browser regression checks header placement/green state, stable scroll, final
  text after stale status/partial, mobile width, account/connect/return screens,
  and script errors. Run the preview and then `playwright-cli run-code` with
  `scripts/check_account_ui.js` from a tab at the preview URL.
- `tests/test_live_replicas.py` is opt-in. With a disposable local PostgreSQL URL,
  it starts two independent ASGI apps, applies all migrations as a non-bypass
  runtime role, and verifies live partials across replicas, owner isolation,
  revocation, archive failure, and relay outage. It uses deterministic ASR and
  never contacts Google Cloud or uploads real audio.
- Full Python suite and final UI review results are recorded in the completion
  report; source checks do not establish a new deployed latency measurement.

## Preview

Run `python3 scripts/preview_account_ui.py` and open
`http://127.0.0.1:57402/review`. All data is synthetic and account writes are disabled.

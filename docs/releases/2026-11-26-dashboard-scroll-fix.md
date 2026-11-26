# Cloud dashboard scroll fix — November 26, 2026

The user reported a down-and-back scroll after dictating while viewing the
cloud dashboard. The previous test checked only a settled scroll offset after
history updates and missed browser navigation caused by desktop text insertion.

## Reproduction and cause

Click the non-editable transcript panel, then replay the Unicode keyboard events
sent by `MacOSTextInjector._quartz`: character spaces with virtual key 0/KeyA.
Chrome handles these as page-down navigation. The browser reproduction reached
1768 px from an initial zero position. Live transcript DOM updates in isolation
stayed at zero. The installed injection configuration was `auto`, whose first
strategy is Quartz Unicode typing.

A capture-phase keydown handler now cancels generated spaces on read-only
surfaces before the default browser action starts. Physical Space keys retain
normal page navigation. Input, textarea, select, and content-editable targets
continue receiving dictated spaces. This changes the cloud page's behavior
without replacing or re-signing the installed Mac app.

## Regression evidence

`scripts/check_dashboard_scroll.js` samples every animation frame, so a transient
jump cannot pass by returning to its original offset. It checks Home updates,
History, editable-field spaces and normal physical Space navigation at 1512 px
and 390 px viewport widths. The initial test failed at 1768 px before the guard.
All eight checks passed against the deployed cloud HTML, with maximum unintended
scroll of zero on both Home and History. These browser checks use synthetic
history/API responses and browser key events.

The existing ten account/dashboard browser checks also passed against the local
source preview. The backend, model, schema and Mac bundle were unchanged.

## Release

- Application source commit: `c55f23a007b9b95644b73494ddbca76d812693c3`.
- Cloud Build: `33b0d730-af88-4780-bb25-a60d5dce65fb`, successful.
- Image: `sha256:d5cd9902acd20a1ed655f085c56f117aaab739c8a5ffe2d7b798c260fc855ca4`.
- Deployment revision: 25. The HTML layer was built on the previously verified
  immutable 1.1.3 image; a Git runtime-path comparison confirmed only index.html
  changed from that backend release.
- Four consecutive public readiness checks passed with this source commit, plus
  sign-in page and protected-history boundary checks. Public dashboard HTML
  matched the corrected source byte for byte.
- Installed Mac app remains 1.1.3. Its sign-in and all three permissions were
  checked after deployment and remained enabled.
- Previous revision 24/image `sha256:a1953d31a4bfa0cd6c7841cc3df2e72779a8577f900eb6a3aa39714ea772f488`
  is the application rollback target. No database migration was needed.

Refresh an already-open cloud tab once to load the corrected keyboard handler.
Subsequent dictation and history refreshes require no manual page refresh.

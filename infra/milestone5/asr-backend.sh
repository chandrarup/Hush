#!/usr/bin/env bash
# Switch the live speech recognition backend without re-applying the full manifests.
#
#   ./asr-backend.sh gemini-live [image@sha256:...]   enable Gemini Live (optionally roll a new image)
#   ./asr-backend.sh whisper                          roll back to faster-whisper tiny.en
#
# Only the hush-config keys below and, when given, the container image change;
# every other live setting (secrets, release env) is preserved.
source "$(dirname "$0")/common.sh"
set -euo pipefail

backend="${1:-}"
image="${2:-}"
if [[ "$backend" != "gemini-live" && "$backend" != "whisper" ]]; then
  echo "Usage: $0 gemini-live|whisper [image@sha256:digest]" >&2
  exit 2
fi

if [[ "$backend" == "gemini-live" ]]; then
  gcloud projects add-iam-policy-binding "$GOOGLE_CLOUD_PROJECT" \
    --member="serviceAccount:hush-runtime@${GOOGLE_CLOUD_PROJECT}.iam.gserviceaccount.com" \
    --role=roles/aiplatform.user --condition=None --format=none
  cleanup_provider=gemini
else
  cleanup_provider=local
fi

kubectl -n "$HUSH_NAMESPACE" patch configmap hush-config --type merge -p "{\"data\":{
  \"HUSH_ASR_BACKEND\":\"$backend\",
  \"HUSH_GEMINI_LIVE_MODEL\":\"gemini-3.5-transcribe-live\",
  \"HUSH_GEMINI_LOCATION\":\"global\",
  \"HUSH_GEMINI_PREWARM\":\"1\",
  \"HUSH_CLEANUP_PROVIDER\":\"$cleanup_provider\",
  \"HUSH_CLEANUP_MODEL\":\"gemini-3.5-flash-lite\",
  \"HUSH_CLEANUP_TIMEOUT_SECONDS\":\"2.5\"}}"

if [[ -n "$image" ]]; then
  kubectl -n "$HUSH_NAMESPACE" set image deployment/hush "hush=$image"
else
  # ConfigMap changes reach pods only on restart.
  kubectl -n "$HUSH_NAMESPACE" rollout restart deployment/hush
fi
kubectl -n "$HUSH_NAMESPACE" rollout status deployment/hush --timeout=900s
kubectl -n "$HUSH_NAMESPACE" logs deployment/hush --tail=200 | grep -m1 "Cloud ASR backend" || true

#!/usr/bin/env bash
# Run the desktop app from this folder (the deployed main code) against Hush Cloud.
# Sign-in is by account: use "Connect your Mac" in the page that opens.
cd "$(dirname "${BASH_SOURCE[0]}")"
export HUSH_CLOUD_URL="https://hush.34.36.104.111.nip.io"
export HUSH_ACCOUNT_MODE=1
unset HUSH_TEAM_TOKEN
exec uv run --no-dev python -m voiceflow.app.main

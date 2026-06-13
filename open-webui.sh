#!/usr/bin/env bash
# Quick-access launcher for the community Hermes WebUI (nesquena/hermes-webui).
# Starts the server on 127.0.0.1:8787 if it isn't already running, then opens
# it in the default browser. Safe to click repeatedly — it won't double-start.
set -euo pipefail

REPO="$HOME/hermes-webui"
URL="http://127.0.0.1:8787"
export HERMES_WEBUI_PORT=8787 HERMES_WEBUI_HOST=127.0.0.1

# Already up? skip straight to the browser.
if ! curl -fsS -o /dev/null --max-time 2 "$URL/" 2>/dev/null; then
  cd "$REPO"
  nohup ./start.sh > "$REPO/.run.log" 2>&1 &
  # Wait up to ~30s for the server to answer.
  for _ in $(seq 1 30); do
    sleep 1
    if curl -fsS -o /dev/null --max-time 2 "$URL/" 2>/dev/null; then break; fi
  done
fi

xdg-open "$URL" >/dev/null 2>&1 &

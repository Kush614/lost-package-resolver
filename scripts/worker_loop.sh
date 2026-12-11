#!/usr/bin/env bash
# Keep the worker alive: restart it every time it dies (used when recording the demo).
cd "$(dirname "$0")/.."
while true; do
  scripts/worker.sh
  echo "=============== worker exited $(date +%T); restarting ===============" >&2
  sleep 2
done

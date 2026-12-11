#!/usr/bin/env bash
# Start (or restart after a kill) the worker under Diagrid. Same command every time:
# the app ID and the workflow instance IDs are what let the run resume.
cd "$(dirname "$0")/.."
export PATH="$HOME/.local/bin:$PATH"
exec uv run diagrid dev run -f dev.yaml --approve

#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

VENV="${VENV:-/data/tenan/venvs/feishu-bot}"
exec "$VENV/bin/python" bot.py "$@"

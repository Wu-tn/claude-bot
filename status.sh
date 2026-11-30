#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

PID_FILE="$PWD/run/bot.pid"
if [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
  echo "运行中：pid $(cat "$PID_FILE")"
  exit 0
fi
echo "未运行"
exit 1

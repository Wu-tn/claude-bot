#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

mkdir -p run logs
chmod 700 run logs 2>/dev/null || true

PID_FILE="$PWD/run/bot.pid"
if [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
  echo "已在运行：pid $(cat "$PID_FILE")"
  exit 0
fi

nohup ./run.sh >> logs/stdout.log 2>&1 &
echo $! > "$PID_FILE"
sleep 1

if kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
  echo "已启动：pid $(cat "$PID_FILE")"
  echo "日志：$PWD/logs/bot.log 和 $PWD/logs/stdout.log"
else
  echo "启动失败，查看：$PWD/logs/stdout.log" >&2
  rm -f "$PID_FILE"
  exit 1
fi

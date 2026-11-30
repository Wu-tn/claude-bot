#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

PID_FILE="$PWD/run/bot.pid"
if [ ! -f "$PID_FILE" ]; then
  echo "未运行（没有 pid 文件）"
  exit 0
fi

PID="$(cat "$PID_FILE")"
if ! kill -0 "$PID" 2>/dev/null; then
  echo "进程不存在，清理 pid 文件"
  rm -f "$PID_FILE"
  exit 0
fi

kill "$PID"
for _ in $(seq 1 20); do
  if ! kill -0 "$PID" 2>/dev/null; then
    rm -f "$PID_FILE"
    echo "已停止"
    exit 0
  fi
  sleep 0.5
done

kill -9 "$PID" 2>/dev/null || true
rm -f "$PID_FILE"
echo "已强制停止"

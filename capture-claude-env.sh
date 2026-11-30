#!/usr/bin/env bash
# 把当前 shell 的 Claude 认证/模型环境变量写入 .env（只报告变量名，不回显值）。
# 适用于本机 claude 没有持久登录、依赖 ANTHROPIC_* 环境变量的情况。
set -euo pipefail
cd "$(dirname "$0")"
umask 077

ENV_FILE="$PWD/.env"
if [ ! -f "$ENV_FILE" ]; then
  echo "缺少 $ENV_FILE" >&2
  exit 1
fi

names=(
  ANTHROPIC_BASE_URL
  ANTHROPIC_AUTH_TOKEN
  ANTHROPIC_API_KEY
  ANTHROPIC_MODEL
  CLAUDE_CODE_OAUTH_TOKEN
)

written=()
for name in "${names[@]}"; do
  value="${!name:-}"
  [ -n "$value" ] || continue
  tmp="${ENV_FILE}.tmp.$$"
  awk -v key="$name" 'index($0, key "=") != 1' "$ENV_FILE" > "$tmp"
  printf '%s=%s\n' "$name" "$value" >> "$tmp"
  mv "$tmp" "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  written+=("$name")
done

if [ ${#written[@]} -eq 0 ]; then
  echo "当前 shell 没有可写入的 Claude 认证/模型变量。"
  echo "可以先执行 claude auth login，或手动在 .env 中配置。"
  exit 1
fi

echo "已写入 $ENV_FILE（600）：${written[*]}"
echo "变量值未回显。若使用了会过期的 token，请留意失效时间。"

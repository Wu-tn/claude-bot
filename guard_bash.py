#!/usr/bin/env python3
"""Claude Code PreToolUse hook for Bash: block destructive commands.

Exit code 2 blocks the tool call and feeds stderr back to Claude.
This is a heuristic guard, NOT a security sandbox: commands run as the
bot user and can still be destructive via arbitrary scripts.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

LOG_PATH = Path("/data/tenan/claude-bot/logs/guard.log")

# Patterns are matched against the raw command (with line continuations joined).
DENY_PATTERNS: tuple[tuple[str, str], ...] = (
    # Docker deletions
    (r"(?i)\bdocker\s+(rm|rmi)\b", "docker rm/rmi 会删除容器或镜像"),
    (r"(?i)\bdocker\s+(system|volume|container|image|builder|network)\s+(prune|rm)\b",
     "docker prune/rm 会删除数据"),
    (r"(?i)\bdocker\s+compose\s+down\b[^\n]*(?:--volumes|-v)\b",
     "docker compose down -v 会删除卷"),
    # Recursive deletion
    (r"(?i)\bfind\b[^\n]*\s-delete\b", "find -delete 会删除文件"),
    (r"(?i)\bfind\b[^\n]*\s-exec(?:dir)?\s+(?:rm|rmdir|unlink)\b",
     "find -exec rm 会删除文件"),
    (r"(?i)\bgit\s+(?:clean|reset\s+--hard|checkout\s+--|restore)\b",
     "git clean/reset/checkout/restore 会丢弃未提交改动"),
    # Command words. The leading delimiter class deliberately excludes '-'
    # so that `docker run --rm` is not mistaken for `rm`.
    (r"(?i)(?:^|[\s;&|(`\"'/])(rm|rmdir|unlink|shred|truncate|dd|"
     r"mkfs(?:\.[a-z0-9]+)?|wipefs|blkdiscard)\b",
     "删除/清空/格式化类命令不允许"),
    # Script-level deletion
    (r"(?i)\bos\.(?:remove|unlink|rmdir)\b|\bshutil\.rmtree\b|"
     r"\.unlink\s*\(|\brmtree\s*\(",
     "脚本内删除文件的操作不允许"),
    # Dangerous system operations
    (r"(?i)\bsudo\b", "不允许使用 sudo"),
    (r"(?i)\b(?:shutdown|reboot|poweroff|halt)\b", "不允许关机/重启"),
    # Protected paths
    (r"(?i)claude-bot", "不允许通过 Bash 访问机器人自身目录/配置"),
    (r"(?i)(?:^|[^a-z0-9_])\.claude(?:[^a-z0-9_]|$)",
     "不允许通过 Bash 访问 .claude；Claude Code 记忆请用 Read 工具只读查看"),
)


def check_command(command: str) -> str | None:
    normalized = command.replace("\\\n", " ")
    for pattern, reason in DENY_PATTERNS:
        if re.search(pattern, normalized):
            return reason
    return None


def check_scope(command: str) -> str | None:
    """按当前会话的允许目录拦截明显的 /data 越界路径。"""
    allowed_raw = os.environ.get("CLAUDE_BOT_ALLOWED_DIRS", "")
    read_raw = os.environ.get("CLAUDE_BOT_READ_DIRS", "")
    chunks = [
        chunk for chunk in (allowed_raw + os.pathsep + read_raw).split(os.pathsep)
        if chunk.strip()
    ]
    if not chunks:
        return None

    roots: list[Path] = []
    for chunk in chunks:
        try:
            roots.append(Path(chunk).resolve())
        except OSError:
            continue
    if not roots:
        return None

    if re.search(r"(?i)\bcd\s+\.\.", command):
        return "不允许 cd .. 跳出当前会话目录"

    for match in re.finditer(
        r"(?<![\w.-])(/data(?:/[^\s'\"`;|&<>()]*)?)", command
    ):
        raw_path = match.group(1)
        try:
            target = Path(raw_path).resolve()
        except OSError:
            target = Path(raw_path)
        if not any(target == root or target.is_relative_to(root) for root in roots):
            return f"路径不在当前会话允许的目录内：{target}"
    return None


def main() -> int:
    raw = sys.stdin.read()
    if not raw.strip():
        return 0
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError):
        return 0
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return 0
    command = str(tool_input.get("command") or "")
    reason = check_command(command)
    if not reason:
        reason = check_scope(command.replace("\\\n", " "))
    if not reason:
        return 0

    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as log:
            log.write(
                f"{time.strftime('%Y-%m-%d %H:%M:%S')} BLOCK [{reason}] "
                f"{command[:1000]}\n"
            )
        os.chmod(LOG_PATH, 0o600)
    except OSError:
        pass

    print(
        f"Blocked by non-destructive guard: {reason}。"
        "不允许删除/清空文件或格式化；请改用创建/追加类命令，或让用户手动执行。",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main())

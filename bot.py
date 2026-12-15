#!/usr/bin/env python3
"""飞书长连接机器人：飞书消息 -> claude -p（受限模式）-> 飞书回复。

设计要点：
- 事件回调只做去重、鉴权、入队和立即回执，绝不在回调里跑 claude。
  lark-oapi 的 WS 回调在 asyncio 事件循环里同步执行，心跳也在这个循环里，
  回调阻塞会导致 ping 停止、服务端断开并重投事件。
- claude 以 --restricted 运行：文件工具只能访问工作目录 + CLAUDE_ADD_DIRS，
  默认不提供 Bash/WebFetch，拒绝 bypassPermissions，MCP/slash 命令关闭。
- 所有运行时文件都在本目录及 /data/tenan 内；不写系统目录。
"""
from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from pathlib import Path

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateMessageRequest,
    CreateMessageRequestBody,
    PatchMessageRequest,
    PatchMessageRequestBody,
)
from lark_oapi.core.exception import EventException

BASE_DIR = Path(__file__).resolve().parent
DATA_ROOT = Path("/data/tenan").resolve()
ALLOWED_ROOT = Path("/data").resolve()
CLAUDE_PROJECTS_DIR = (Path.home() / ".claude" / "projects").resolve()
DEFAULT_WORKDIR = DATA_ROOT / "agent-workspace"
RUN_DIR = BASE_DIR / "run"
SESSION_FILE = RUN_DIR / "sessions.json"
SESSION_MEMORY_DIR = RUN_DIR / "session-memory"
STATIC_BINDINGS_FILE = RUN_DIR / "chat-dirs.json"
DYNAMIC_BINDINGS_FILE = RUN_DIR / "chat-bindings.json"
MEMORY_FILE = RUN_DIR / "MEMORY.md"
ENV_FILE = BASE_DIR / ".env"
LOG = logging.getLogger("claude-bot")
MENTION_RE = re.compile(r"@_user_\d+")

HELP_TEXT = """claude-bot 命令：
/help                 查看本帮助
/whoami               查看你的 open_id 和当前 chat_id
/dir                  查看当前 chat 绑定的工作目录
/dir <路径>           管理员：给当前 chat 绑定工作目录
/dir reset            管理员：解绑当前 chat 的工作目录
/new                  重置当前 Claude 会话（保留目录/会话记忆/模型）
/stop                 打断当前 chat 正在执行的任务
/session              查看当前 session ID 和手动恢复命令
/remember <内容>      添加当前会话记忆（会先 AI 润色）
/memory               查看当前会话记忆
/model [name|reset]   查看或切换当前会话模型

直接发文本/富文本（含公式） = 执行任务；当前 chat 必须先绑定工作目录。"""

PLACEHOLDER_VALUES = {"", "cli_xxx", "xxx", "your_app_id", "your_app_secret", "请填写"}
PERMISSION_MODES = {"acceptEdits", "auto", "manual", "dontAsk", "plan"}
DEFAULT_TOOLS = "Read,Grep,Glob,Edit,Write,Bash"
LOG_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}


def _post_element_text(element) -> str:
    if not isinstance(element, dict):
        return ""
    tag = element.get("tag")
    if tag == "text":
        return str(element.get("text") or "")
    if tag == "a":
        text = str(element.get("text") or "")
        href = element.get("href")
        if href and href not in text:
            return f"{text} ({href})" if text else str(href)
        return text
    if tag == "at":
        return str(element.get("text") or element.get("user_name") or "@用户")
    if tag in {"code_block", "md"}:
        return str(element.get("text") or element.get("content") or "")
    if tag == "img":
        return "[图片]"
    if tag == "media":
        return "[媒体]"
    if tag == "emotion":
        return "[表情]"
    if tag == "hr":
        return "\n---\n"
    if tag == "file":
        return "[文件]"
    text = element.get("text") or element.get("content")
    if isinstance(text, (str, int, float)):
        return str(text)
    return ""


def extract_post_text(raw: str) -> str:
    """把飞书 post 富文本内容拼成纯文本（公式/LaTeX 原样保留）。"""
    try:
        data = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return ""
    if not isinstance(data, dict):
        return ""

    if "title" not in data and "content" not in data:
        for key in ("zh_cn", "en_us", "ja_jp"):
            if isinstance(data.get(key), dict):
                data = data[key]
                break
        else:
            for value in data.values():
                if isinstance(value, dict) and (
                        "title" in value or "content" in value):
                    data = value
                    break

    parts: list[str] = []
    title = data.get("title")
    if isinstance(title, str) and title.strip():
        parts.append(title.strip())

    blocks = data.get("content")
    if isinstance(blocks, list):
        for line in blocks:
            if not isinstance(line, list):
                continue
            line_parts = [
                _post_element_text(element) for element in line
            ]
            line_text = "".join(part for part in line_parts if part)
            if line_text:
                parts.append(line_text)
    elif isinstance(blocks, str) and blocks.strip():
        parts.append(blocks.strip())

    return "\n".join(parts).strip()


class ConfigError(Exception):
    """配置缺失或非法。"""


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

def load_env(path: Path) -> None:
    """极简 .env 解析；已存在的真实环境变量优先。"""
    if not path.exists():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ConfigError(f"无法读取 {path}: {exc}") from exc

    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


def _env(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    return value.strip()


def _env_int(name: str, default: int, minimum: int | None = None,
             maximum: int | None = None) -> int:
    raw = _env(name, str(default))
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} 必须是整数，当前为 {raw!r}") from exc
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name} 不能小于 {minimum}，当前为 {value}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{name} 不能大于 {maximum}，当前为 {value}")
    return value


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name, "true" if default else "false").lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} 必须是 true/false，当前为 {raw!r}")


def _env_list(name: str) -> list[str]:
    return [item for item in re.split(r"[,\s]+", _env(name)) if item]


def _resolve_path(value: str) -> Path:
    return Path(value).expanduser().resolve()


def _ensure_within(path: Path, label: str, errors: list[str]) -> None:
    try:
        path.relative_to(ALLOWED_ROOT)
    except ValueError:
        errors.append(f"{label} 必须位于 {ALLOWED_ROOT} 内：{path}")


def _resolve_claude_bin(errors: list[str]) -> str:
    raw = _env("CLAUDE_BIN", "claude")
    resolved = shutil.which(raw)
    if not resolved:
        errors.append(f"找不到 claude 可执行文件：{raw!r}（检查 CLAUDE_BIN 或 PATH）")
        return raw
    return str(Path(resolved).resolve())


@dataclass(frozen=True)
class Config:
    app_id: str
    app_secret: str
    domain: str
    allowed_open_ids: frozenset[str]
    admin_open_ids: frozenset[str]
    p2p_admin_only: bool
    stream_progress: bool
    card_progress: bool
    require_chat_binding: bool
    static_bindings_file: Path
    dynamic_bindings_file: Path
    workdir: Path
    add_dirs: tuple[Path, ...]
    read_dirs: tuple[Path, ...]
    claude_bin: str
    claude_timeout: int
    soft_timeout: int
    restricted: bool
    protect_self: bool
    permission_mode: str
    tools: str
    extra_args: tuple[str, ...]
    workers: int
    max_queue: int
    dedup_ttl: int
    max_reply_chars: int
    max_reply_chunks: int
    ack_text: str
    session_memory: bool
    memory_enabled: bool
    memory_max_chars: int
    session_file: Path
    memory_file: Path
    log_level: int
    lark_log_level: lark.LogLevel
    log_dir: Path

    @classmethod
    def from_env(cls) -> "Config":
        errors: list[str] = []

        app_id = _env("FEISHU_APP_ID")
        app_secret = _env("FEISHU_APP_SECRET")
        if app_id in PLACEHOLDER_VALUES:
            errors.append("FEISHU_APP_ID 未填写")
        if app_secret in PLACEHOLDER_VALUES:
            errors.append("FEISHU_APP_SECRET 未填写")

        domain = _env("FEISHU_DOMAIN", lark.FEISHU_DOMAIN)
        if not domain.startswith(("https://", "http://")):
            errors.append(f"FEISHU_DOMAIN 必须以 http(s):// 开头：{domain!r}")

        allowed_open_ids = frozenset(_env_list("ALLOWED_OPEN_IDS"))
        admin_open_ids = frozenset(_env_list("ADMIN_OPEN_IDS"))
        p2p_admin_only = _env_bool("CLAUDE_P2P_ADMIN_ONLY", True)
        stream_progress = _env_bool("CLAUDE_STREAM_PROGRESS", True)
        card_progress = _env_bool("CLAUDE_CARD_PROGRESS", True)
        require_chat_binding = _env_bool("CLAUDE_REQUIRE_CHAT_BINDING", True)

        workdir = _resolve_path(_env("CLAUDE_WORKDIR", str(DEFAULT_WORKDIR)))
        _ensure_within(workdir, "CLAUDE_WORKDIR", errors)
        if workdir == ALLOWED_ROOT:
            errors.append(f"CLAUDE_WORKDIR 不能是 {ALLOWED_ROOT} 根目录")

        add_dirs: list[Path] = []
        for item in _env_list("CLAUDE_ADD_DIRS"):
            path = _resolve_path(item)
            _ensure_within(path, "CLAUDE_ADD_DIRS", errors)
            if path == ALLOWED_ROOT:
                errors.append(f"CLAUDE_ADD_DIRS 不能直接使用 {ALLOWED_ROOT}，请指定子目录")
            if not path.exists():
                errors.append(f"CLAUDE_ADD_DIRS 中的目录不存在：{path}")
            elif not path.is_dir():
                errors.append(f"CLAUDE_ADD_DIRS 不是目录：{path}")
            elif path not in add_dirs:
                add_dirs.append(path)

        read_dirs: list[Path] = []
        for item in _env_list("CLAUDE_READ_DIRS"):
            path = _resolve_path(item)
            if not path.exists():
                errors.append(f"CLAUDE_READ_DIRS 中的目录不存在：{path}")
            elif not path.is_dir():
                errors.append(f"CLAUDE_READ_DIRS 不是目录：{path}")
            elif not (path.is_relative_to(ALLOWED_ROOT)
                      or path.is_relative_to(CLAUDE_PROJECTS_DIR)):
                errors.append(
                    "CLAUDE_READ_DIRS 只允许 /data 或 "
                    f"{CLAUDE_PROJECTS_DIR} 下的目录：{path}"
                )
            elif path == ALLOWED_ROOT:
                errors.append(f"CLAUDE_READ_DIRS 不能直接使用 {ALLOWED_ROOT}，请指定子目录")
            elif path not in read_dirs:
                read_dirs.append(path)

        claude_bin = _resolve_claude_bin(errors)
        claude_timeout = _env_int("CLAUDE_TIMEOUT", 7200, minimum=0, maximum=604800)
        soft_timeout = _env_int("CLAUDE_SOFT_TIMEOUT", 1800, minimum=0, maximum=604800)
        restricted = _env_bool("CLAUDE_RESTRICTED", True)
        protect_self = _env_bool("CLAUDE_PROTECT_SELF", True)
        if protect_self and restricted and workdir.is_relative_to(BASE_DIR):
            errors.append(
                "CLAUDE_PROTECT_SELF=true 时 CLAUDE_WORKDIR 不能位于机器人自身目录内；"
                f"建议使用 {DEFAULT_WORKDIR}"
            )

        session_memory = _env_bool("CLAUDE_SESSION_MEMORY", True)
        memory_enabled = _env_bool("CLAUDE_MEMORY", True)
        memory_max_chars = _env_int(
            "CLAUDE_MEMORY_MAX_CHARS", 16000, minimum=1000, maximum=200000
        )

        permission_mode = _env("CLAUDE_PERMISSION_MODE",
                               "acceptEdits" if restricted else "")
        if permission_mode and permission_mode not in PERMISSION_MODES:
            errors.append(
                f"CLAUDE_PERMISSION_MODE 不支持：{permission_mode!r}，"
                f"可选 {sorted(PERMISSION_MODES)}"
            )
        if restricted and permission_mode == "bypassPermissions":
            errors.append("受限模式下不允许 CLAUDE_PERMISSION_MODE=bypassPermissions")

        tools = _env("CLAUDE_TOOLS", DEFAULT_TOOLS if restricted else "")
        try:
            extra_args = tuple(shlex.split(_env("CLAUDE_EXTRA_ARGS")))
        except ValueError as exc:
            errors.append(f"CLAUDE_EXTRA_ARGS 引号不匹配：{exc}")
            extra_args = ()

        workers = _env_int("WORKERS", 4, minimum=1, maximum=32)
        max_queue = _env_int("MAX_QUEUE", 8, minimum=1, maximum=100)
        dedup_ttl = _env_int("DEDUP_TTL", 3600, minimum=60, maximum=86400)
        max_reply_chars = _env_int("MAX_REPLY_CHARS", 8000, minimum=500, maximum=30000)
        max_reply_chunks = _env_int("MAX_REPLY_CHUNKS", 4, minimum=1, maximum=10)
        ack_text = _env("ACK_TEXT", "收到，处理中…")

        level_name = _env("LOG_LEVEL", "INFO").upper()
        level = LOG_LEVELS.get(level_name)
        if level is None:
            errors.append(f"LOG_LEVEL 无效：{level_name!r}，可选 {sorted(LOG_LEVELS)}")
            level = logging.INFO
        lark_level = getattr(lark.LogLevel, level_name, lark.LogLevel.INFO)

        if errors:
            raise ConfigError("\n".join(errors))

        return cls(
            app_id=app_id,
            app_secret=app_secret,
            domain=domain,
            allowed_open_ids=allowed_open_ids,
            admin_open_ids=admin_open_ids,
            p2p_admin_only=p2p_admin_only,
            stream_progress=stream_progress,
            card_progress=card_progress,
            require_chat_binding=require_chat_binding,
            static_bindings_file=STATIC_BINDINGS_FILE,
            dynamic_bindings_file=DYNAMIC_BINDINGS_FILE,
            workdir=workdir,
            add_dirs=tuple(add_dirs),
            read_dirs=tuple(read_dirs),
            claude_bin=claude_bin,
            claude_timeout=claude_timeout,
            soft_timeout=soft_timeout,
            restricted=restricted,
            protect_self=protect_self,
            permission_mode=permission_mode,
            session_memory=session_memory,
            memory_enabled=memory_enabled,
            memory_max_chars=memory_max_chars,
            session_file=SESSION_FILE,
            memory_file=MEMORY_FILE,
            tools=tools,
            extra_args=extra_args,
            workers=workers,
            max_queue=max_queue,
            dedup_ttl=dedup_ttl,
            max_reply_chars=max_reply_chars,
            max_reply_chunks=max_reply_chunks,
            ack_text=ack_text,
            log_level=level,
            lark_log_level=lark_level,
            log_dir=BASE_DIR / "logs",
        )

    def prepare_paths(self) -> None:
        """创建目录并收紧本目录权限（仅限 /data/tenan 内）。"""
        try:
            BASE_DIR.chmod(0o700)
        except OSError:
            pass

        self.workdir.mkdir(parents=True, exist_ok=True)
        if self.workdir == DEFAULT_WORKDIR or self.workdir.is_relative_to(BASE_DIR):
            try:
                self.workdir.chmod(0o700)
            except OSError:
                pass

        self.log_dir.mkdir(parents=True, exist_ok=True)
        try:
            self.log_dir.chmod(0o700)
        except OSError:
            pass

        RUN_DIR.mkdir(parents=True, exist_ok=True)
        try:
            RUN_DIR.chmod(0o700)
        except OSError:
            pass
        SESSION_MEMORY_DIR.mkdir(parents=True, exist_ok=True)
        try:
            SESSION_MEMORY_DIR.chmod(0o700)
        except OSError:
            pass
        for path in SESSION_MEMORY_DIR.glob("*.md"):
            try:
                path.chmod(0o600)
            except OSError:
                pass
        for path in (self.session_file, self.memory_file,
                     self.static_bindings_file, self.dynamic_bindings_file):
            if path.exists():
                try:
                    path.chmod(0o600)
                except OSError:
                    pass

        if ENV_FILE.exists():
            try:
                ENV_FILE.chmod(0o600)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 任务队列 / 去重
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Task:
    chat_id: str
    message_id: str
    sender_id: str
    prompt: str
    created_at: float
    card_message_id: str | None = None


class ChatQueueFull(Exception):
    """单个 chat 的等待队列已满。"""


class ChatTaskQueue:
    """按 chat_id 隔离的任务队列与公平调度器。

    - 每个 chat 拥有独立的 FIFO 队列（上限 max_per_chat），互不挤占额度。
    - 同一 chat 同一时刻最多只有一个任务处于运行中；其他 worker 只会领取其他
      就绪 chat 的任务，彻底消除跨会话队头阻塞。
    - 多个 chat 就绪时按轮询顺序公平分配 worker。
    """

    def __init__(self, max_per_chat: int) -> None:
        self._max_per_chat = max_per_chat
        self._cond = threading.Condition()
        self._queues: dict[str, deque[Task]] = {}
        self._running: set[str] = set()
        self._ready: deque[str] = deque()
        self._ready_set: set[str] = set()

    def is_full(self, chat_id: str) -> bool:
        with self._cond:
            q = self._queues.get(chat_id)
            return q is not None and len(q) >= self._max_per_chat

    def chat_backlog(self, chat_id: str) -> tuple[int, int]:
        """返回 (当前 chat 前方任务数, 全局运行中的 chat 数)。"""
        with self._cond:
            q = self._queues.get(chat_id)
            queued = len(q) if q is not None else 0
            ahead = (1 if chat_id in self._running else 0) + queued
            return ahead, len(self._running)

    def put_nowait(self, task: Task) -> int:
        with self._cond:
            chat_id = task.chat_id
            q = self._queues.get(chat_id)
            if q is not None and len(q) >= self._max_per_chat:
                raise ChatQueueFull(chat_id)
            if q is None:
                q = deque()
                self._queues[chat_id] = q
            ahead = (1 if chat_id in self._running else 0) + len(q)
            q.append(task)
            if chat_id not in self._running and chat_id not in self._ready_set:
                self._ready.append(chat_id)
                self._ready_set.add(chat_id)
                self._cond.notify()
            return ahead

    def get(self, timeout: float | None = None,
            stop: threading.Event | None = None) -> Task | None:
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while True:
                if stop is not None and stop.is_set():
                    return None
                while self._ready:
                    chat_id = self._ready.popleft()
                    self._ready_set.discard(chat_id)
                    q = self._queues.get(chat_id)
                    if q:
                        task = q.popleft()
                        self._running.add(chat_id)
                        return task
                    self._queues.pop(chat_id, None)
                if deadline is None:
                    self._cond.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    self._cond.wait(timeout=remaining)

    def task_done(self, chat_id: str) -> None:
        with self._cond:
            self._running.discard(chat_id)
            q = self._queues.get(chat_id)
            if q:
                if chat_id not in self._ready_set:
                    self._ready.append(chat_id)
                    self._ready_set.add(chat_id)
                    self._cond.notify()
            else:
                self._queues.pop(chat_id, None)

    def notify_all(self) -> None:
        with self._cond:
            self._cond.notify_all()


class Dedup:
    """带 TTL 和容量上限的事件去重。"""

    def __init__(self, ttl: int, max_size: int = 20000) -> None:
        self._ttl = ttl
        self._max = max_size
        self._items: OrderedDict[str, float] = OrderedDict()
        self._lock = threading.Lock()

    def seen(self, key: str) -> bool:
        if not key:
            return False
        now = time.time()
        with self._lock:
            while self._items:
                oldest_key, ts = next(iter(self._items.items()))
                if now - ts > self._ttl or len(self._items) >= self._max:
                    self._items.popitem(last=False)
                else:
                    break
            if key in self._items:
                return True
            self._items[key] = now
            return False


# ---------------------------------------------------------------------------
# 会话记忆 / 长期记忆
# ---------------------------------------------------------------------------

MEMORY_HEADER = "# 长期记忆\n"
_MEMORY_LOCK = threading.Lock()


class SessionStore:
    """chat_id -> Claude session_id 的持久映射（600，机器人目录内）。"""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._data: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except Exception:
            LOG.exception("读取会话状态失败：%s", self._path)
            return
        if isinstance(raw, dict):
            self._data = {
                str(key): value
                for key, value in raw.items()
                if isinstance(value, dict)
            }

    def get(self, chat_id: str) -> str | None:
        with self._lock:
            entry = self._data.get(chat_id)
            if isinstance(entry, dict):
                session_id = entry.get("session_id")
                if isinstance(session_id, str) and session_id:
                    return session_id
        return None

    def set(self, chat_id: str, session_id: str) -> None:
        if not chat_id or not session_id:
            return
        with self._lock:
            entry = self._data.get(chat_id)
            if not isinstance(entry, dict):
                entry = {}
            entry["session_id"] = session_id
            entry["updated_at"] = int(time.time())
            self._data[chat_id] = entry
            self._save_locked()

    def clear(self, chat_id: str) -> bool:
        with self._lock:
            entry = self._data.get(chat_id)
            if not isinstance(entry, dict) or "session_id" not in entry:
                return False
            del entry["session_id"]
            entry["updated_at"] = int(time.time())
            if not entry:
                self._data.pop(chat_id, None)
            self._save_locked()
            return True

    def get_model(self, chat_id: str) -> str | None:
        with self._lock:
            entry = self._data.get(chat_id)
            if isinstance(entry, dict):
                model = entry.get("model")
                if isinstance(model, str) and model:
                    return model
        return None

    def set_model(self, chat_id: str, model: str | None) -> None:
        if not chat_id:
            return
        with self._lock:
            entry = self._data.get(chat_id)
            if not isinstance(entry, dict):
                entry = {}
            if model:
                entry["model"] = model
            else:
                entry.pop("model", None)
            entry["updated_at"] = int(time.time())
            if entry:
                self._data[chat_id] = entry
            else:
                self._data.pop(chat_id, None)
            self._save_locked()

    def _save_locked(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(
            f"{self._path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
        )
        try:
            tmp.write_text(
                json.dumps(self._data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.chmod(0o600)
            os.replace(tmp, self._path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass


class ChatLocks:
    """同一个飞书会话串行执行，避免 WORKERS>1 时会话竞争。"""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    def get(self, chat_id: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(chat_id)
            if lock is None:
                lock = threading.Lock()
                self._locks[chat_id] = lock
            return lock


@dataclass(frozen=True)
class ChatBinding:
    workdir: Path
    add_dirs: tuple[Path, ...] = ()
    read_dirs: tuple[Path, ...] = ()
    allow_bash: bool = True


@dataclass(frozen=True)
class ChatWorkspace:
    workdir: Path
    add_dirs: tuple[Path, ...]
    read_dirs: tuple[Path, ...]
    allow_bash: bool
    source: str
    bound: bool


def _validate_binding_dir(path: Path, label: str,
                          allow_projects: bool = False) -> Path:
    if not path.is_absolute():
        raise ValueError(f"{label} 必须是绝对路径：{path}")
    try:
        path = path.expanduser().resolve()
    except OSError as exc:
        raise ValueError(f"{label} 无法解析：{path}（{exc}）") from exc
    if not path.exists():
        raise ValueError(f"{label} 不存在：{path}")
    if not path.is_dir():
        raise ValueError(f"{label} 不是目录：{path}")
    if path == BASE_DIR or path.is_relative_to(BASE_DIR):
        raise ValueError(f"{label} 不能位于机器人自身目录内：{path}")
    if allow_projects and path.is_relative_to(CLAUDE_PROJECTS_DIR):
        return path
    if not path.is_relative_to(ALLOWED_ROOT):
        raise ValueError(f"{label} 必须位于 {ALLOWED_ROOT} 内：{path}")
    if path == ALLOWED_ROOT:
        raise ValueError(f"{label} 不能直接使用 {ALLOWED_ROOT}，请指定具体项目子目录")
    return path


def _parse_binding(raw, label: str) -> ChatBinding:
    if isinstance(raw, str):
        data = {"workdir": raw}
    elif isinstance(raw, dict):
        data = raw
    else:
        raise ValueError(f"{label} 必须是路径字符串或对象")

    workdir_raw = data.get("workdir")
    if not isinstance(workdir_raw, str) or not workdir_raw.strip():
        raise ValueError(f"{label}.workdir 未填写")
    workdir = _validate_binding_dir(Path(workdir_raw), f"{label}.workdir")

    add_dirs: list[Path] = []
    raw_add = data.get("add_dirs") or []
    if not isinstance(raw_add, list):
        raise ValueError(f"{label}.add_dirs 必须是数组")
    for index, item in enumerate(raw_add):
        if not isinstance(item, str):
            raise ValueError(f"{label}.add_dirs[{index}] 必须是字符串路径")
        path = _validate_binding_dir(Path(item), f"{label}.add_dirs[{index}]")
        if path != workdir and path not in add_dirs:
            add_dirs.append(path)

    read_dirs: list[Path] = []
    raw_read = data.get("read_dirs") or []
    if not isinstance(raw_read, list):
        raise ValueError(f"{label}.read_dirs 必须是数组")
    for index, item in enumerate(raw_read):
        if not isinstance(item, str):
            raise ValueError(f"{label}.read_dirs[{index}] 必须是字符串路径")
        path = _validate_binding_dir(
            Path(item), f"{label}.read_dirs[{index}]", allow_projects=True
        )
        if path not in read_dirs:
            read_dirs.append(path)

    allow_bash = data.get("allow_bash", True)
    if not isinstance(allow_bash, bool):
        raise ValueError(f"{label}.allow_bash 必须是 true/false")

    return ChatBinding(
        workdir=workdir,
        add_dirs=tuple(add_dirs),
        read_dirs=tuple(read_dirs),
        allow_bash=allow_bash,
    )


class BindingStore:
    """chat_id -> 工作目录绑定；static 优先且锁定，dynamic 可修改。"""

    def __init__(self, static_path: Path, dynamic_path: Path) -> None:
        self._static_path = static_path
        self._dynamic_path = dynamic_path
        self._lock = threading.Lock()
        self._static: dict[str, ChatBinding] = {}
        self._dynamic: dict[str, ChatBinding] = {}
        self.errors: list[str] = []
        self._load_static()
        self._load_dynamic()

    def _read_file(self, path: Path) -> dict:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except Exception as exc:
            self.errors.append(f"{path}: 读取失败：{exc}")
            return {}
        if not isinstance(raw, dict):
            self.errors.append(f"{path}: 顶层必须是对象")
            return {}
        return raw

    def _load_static(self) -> None:
        raw = self._read_file(self._static_path)
        loaded: dict[str, ChatBinding] = {}
        for chat_id, item in raw.items():
            try:
                loaded[str(chat_id)] = _parse_binding(
                    item, f"{self._static_path.name}[{chat_id}]"
                )
            except ValueError as exc:
                self.errors.append(str(exc))
        with self._lock:
            self._static = loaded

    def _load_dynamic(self) -> None:
        raw = self._read_file(self._dynamic_path)
        loaded: dict[str, ChatBinding] = {}
        for chat_id, item in raw.items():
            try:
                loaded[str(chat_id)] = _parse_binding(
                    item, f"{self._dynamic_path.name}[{chat_id}]"
                )
            except ValueError as exc:
                self.errors.append(str(exc))
        with self._lock:
            self._dynamic = loaded

    def get(self, chat_id: str) -> tuple[ChatBinding, str] | None:
        with self._lock:
            if chat_id in self._static:
                return self._static[chat_id], "static"
            if chat_id in self._dynamic:
                return self._dynamic[chat_id], "dynamic"
        return None

    def is_static(self, chat_id: str) -> bool:
        with self._lock:
            return chat_id in self._static

    def set_dynamic(self, chat_id: str, binding: ChatBinding) -> None:
        with self._lock:
            self._dynamic[chat_id] = binding
            self._save_dynamic_locked()

    def remove_dynamic(self, chat_id: str) -> bool:
        with self._lock:
            if chat_id not in self._dynamic:
                return False
            del self._dynamic[chat_id]
            self._save_dynamic_locked()
            return True

    def _save_dynamic_locked(self) -> None:
        self._dynamic_path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            chat_id: {
                "workdir": str(binding.workdir),
                "add_dirs": [str(p) for p in binding.add_dirs],
                "read_dirs": [str(p) for p in binding.read_dirs],
                "allow_bash": binding.allow_bash,
            }
            for chat_id, binding in self._dynamic.items()
        }
        tmp = self._dynamic_path.with_name(
            f"{self._dynamic_path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
        )
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            tmp.chmod(0o600)
            os.replace(tmp, self._dynamic_path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def counts(self) -> tuple[int, int]:
        with self._lock:
            return len(self._static), len(self._dynamic)


def resolve_workspace(cfg: Config, bindings: BindingStore,
                      chat_id: str) -> ChatWorkspace | None:
    entry = bindings.get(chat_id)
    if entry is not None:
        binding, source = entry
        read_dirs = tuple(dict.fromkeys((*cfg.read_dirs, *binding.read_dirs)))
        return ChatWorkspace(
            workdir=binding.workdir,
            add_dirs=binding.add_dirs,
            read_dirs=read_dirs,
            allow_bash=binding.allow_bash,
            source=source,
            bound=True,
        )
    if cfg.require_chat_binding:
        return None
    return ChatWorkspace(
        workdir=cfg.workdir,
        add_dirs=cfg.add_dirs,
        read_dirs=cfg.read_dirs,
        allow_bash=True,
        source="default",
        bound=False,
    )


def read_memory(cfg: Config) -> str:
    if not cfg.memory_enabled or not cfg.memory_file.exists():
        return ""
    try:
        text = cfg.memory_file.read_text(encoding="utf-8").strip()
    except OSError:
        LOG.exception("读取长期记忆失败")
        return ""
    if not text:
        return ""
    if len(text) > cfg.memory_max_chars:
        text = "（记忆过长，仅保留最近部分）\n" + text[-cfg.memory_max_chars:]
    return text


def append_memory(cfg: Config, content: str) -> None:
    content = (content or "").strip()
    if not content:
        raise ValueError("内容为空")
    with _MEMORY_LOCK:
        existing = ""
        if cfg.memory_file.exists():
            existing = cfg.memory_file.read_text(encoding="utf-8")
        if not existing.strip():
            existing = MEMORY_HEADER
        entry = f"\n## {time.strftime('%Y-%m-%d %H:%M')}\n{content}\n"
        if len(existing.rstrip()) + len(entry) > cfg.memory_max_chars:
            raise ValueError(
                f"记忆文件超过 {cfg.memory_max_chars} 字符上限，请先清理 {cfg.memory_file}"
            )
        cfg.memory_file.parent.mkdir(parents=True, exist_ok=True)
        cfg.memory_file.write_text(
            existing.rstrip() + "\n" + entry,
            encoding="utf-8",
        )
        cfg.memory_file.chmod(0o600)


def compose_prompt(cfg: Config, user_prompt: str,
                   session_memory: str = "") -> str:
    if not session_memory:
        return user_prompt
    return (
        "以下是当前飞书会话的专用记忆/用途（仅本会话，用户维护）：\n\n"
        f"{session_memory}\n\n---\n\n当前请求：\n{user_prompt}"
    )


# ---------------------------------------------------------------------------
# 会话级记忆（按 chat_id 隔离，用户 /remember 维护）
# ---------------------------------------------------------------------------

_SESSION_MEMORY_LOCK = threading.Lock()
SESSION_MEMORY_HEADER = "# 当前会话记忆\n"


def _safe_chat_id(chat_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", chat_id)[:120] or "unknown"


def session_memory_path(chat_id: str) -> Path:
    return SESSION_MEMORY_DIR / f"{_safe_chat_id(chat_id)}.md"


def read_session_memory(cfg: Config, chat_id: str) -> str:
    if not cfg.memory_enabled:
        return ""
    path = session_memory_path(chat_id)
    try:
        text = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""
    except OSError:
        LOG.exception("读取会话记忆失败：%s", path)
        return ""
    if not text:
        return ""
    if len(text) > cfg.memory_max_chars:
        text = "（会话记忆过长，仅保留最近部分）\n" + text[-cfg.memory_max_chars:]
    return text


def append_session_memory(cfg: Config, chat_id: str, content: str) -> None:
    content = (content or "").strip()
    if not content:
        raise ValueError("内容为空")
    path = session_memory_path(chat_id)
    with _SESSION_MEMORY_LOCK:
        existing = ""
        if path.exists():
            existing = path.read_text(encoding="utf-8")
        if not existing.strip():
            existing = SESSION_MEMORY_HEADER
        entry = f"\n## {time.strftime('%Y-%m-%d %H:%M')}\n{content}\n"
        if len(existing.rstrip()) + len(entry) > cfg.memory_max_chars:
            raise ValueError(
                f"当前会话记忆超过 {cfg.memory_max_chars} 字符上限，请先清理 {path}"
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(existing.rstrip() + "\n" + entry, encoding="utf-8")
        path.chmod(0o600)


# ---------------------------------------------------------------------------
# 飞书发送
# ---------------------------------------------------------------------------

def split_text(text: str, limit: int, max_chunks: int) -> list[str]:
    text = (text or "").strip()
    if not text:
        return ["(无输出)"]

    chunks: list[str] = []
    rest = text
    while rest and len(chunks) < max_chunks:
        if len(rest) <= limit:
            chunks.append(rest)
            rest = ""
            break
        cut = rest.rfind("\n", 0, limit + 1)
        if cut < limit // 3:
            cut = limit
        chunks.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()

    if rest:
        chunks[-1] += "\n\n……（输出过长，已截断）"
    return chunks


def _format_duration(seconds: float) -> str:
    total = int(max(0, seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _card_text(content: str) -> dict:
    return {"tag": "div", "text": {"tag": "lark_md", "content": content}}


def build_status_card(status: str, template: str, elapsed: float,
                      current: str = "", recent: tuple[str, ...] = (),
                      detail: str = "") -> dict:
    elements = [
        _card_text(f"**{status}**\n已耗时：{_format_duration(elapsed)}")
    ]
    if current:
        elements.append(_card_text("**当前步骤**\n" + current[:200]))
    if recent:
        elements.append(_card_text(
            "**最近轨迹**\n" + "\n".join(f"- {step[:160]}" for step in recent[-4:])
        ))
    if detail:
        elements.append(_card_text("**说明**\n" + detail[:600]))
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "title": {"tag": "plain_text", "content": "claude-bot"},
            "template": template,
        },
        "elements": elements,
    }


def summarize_tool_use(name: str, data) -> str:
    if not isinstance(data, dict):
        return str(name)
    if name == "Bash":
        desc = data.get("description") or data.get("command") or ""
    else:
        desc = ""
        for key in ("file_path", "path", "pattern", "query", "url"):
            value = data.get(key)
            if value:
                desc = str(value)
                break
        if not desc:
            desc = json.dumps(data, ensure_ascii=False)
    desc = " ".join(str(desc).split())
    return f"{name}: {desc[:120]}" if desc else str(name)


class FeishuSender:
    def __init__(self, api: lark.Client, chunk_limit: int, max_chunks: int) -> None:
        self._api = api
        self._limit = chunk_limit
        self._max_chunks = max_chunks
        self._lock = threading.Lock()

    def send(self, chat_id: str, text: str) -> bool:
        ok = True
        with self._lock:
            for chunk in split_text(text, self._limit, self._max_chunks):
                body = (
                    CreateMessageRequestBody.builder()
                    .receive_id(chat_id)
                    .msg_type("text")
                    .content(json.dumps({"text": chunk}, ensure_ascii=False))
                    .build()
                )
                req = (
                    CreateMessageRequest.builder()
                    .receive_id_type("chat_id")
                    .request_body(body)
                    .build()
                )
                try:
                    resp = self._api.im.v1.message.create(req)
                except Exception:
                    LOG.exception("发送消息异常 chat=%s", chat_id)
                    return False
                if not resp.success():
                    LOG.error("发送消息失败 code=%s msg=%s chat=%s",
                              resp.code, resp.msg, chat_id)
                    ok = False
        return ok

    def create_card(self, chat_id: str, card: dict) -> str | None:
        with self._lock:
            body = (
                CreateMessageRequestBody.builder()
                .receive_id(chat_id)
                .msg_type("interactive")
                .content(json.dumps(card, ensure_ascii=False))
                .build()
            )
            req = (
                CreateMessageRequest.builder()
                .receive_id_type("chat_id")
                .request_body(body)
                .build()
            )
            try:
                resp = self._api.im.v1.message.create(req)
            except Exception:
                LOG.exception("发送卡片异常 chat=%s", chat_id)
                return None
            if not resp.success():
                LOG.error("发送卡片失败 code=%s msg=%s chat=%s",
                          resp.code, resp.msg, chat_id)
                return None
            data = resp.data
            message_id = getattr(data, "message_id", None) if data else None
            return str(message_id) if message_id else None

    def patch_card(self, message_id: str, card: dict) -> bool:
        with self._lock:
            body = (
                PatchMessageRequestBody.builder()
                .content(json.dumps(card, ensure_ascii=False))
                .build()
            )
            req = (
                PatchMessageRequest.builder()
                .message_id(message_id)
                .request_body(body)
                .build()
            )
            try:
                resp = self._api.im.v1.message.patch(req)
            except Exception:
                LOG.exception("更新卡片异常 message_id=%s", message_id)
                return False
            if not resp.success():
                LOG.error("更新卡片失败 code=%s msg=%s message_id=%s",
                          resp.code, resp.msg, message_id)
                return False
            return True


class ProgressReporter:
    """把 stream-json 事件汇总成飞书卡片，并按间隔节流 patch。"""

    def __init__(self, sender: FeishuSender, card_message_id: str | None,
                 interval: float = 2.5) -> None:
        self._sender = sender
        self._card_id = card_message_id
        self._interval = interval
        self._started = time.monotonic()
        self._last_update = 0.0
        self._current = ""
        self._recent: list[str] = []
        self._steps = 0
        self._disabled = not card_message_id
        self._finished = False

    @property
    def step_count(self) -> int:
        return self._steps

    def start(self) -> None:
        self._patch("⏳ 正在处理中…", "blue", force=True)

    def on_event(self, event: dict) -> None:
        if self._disabled or self._finished or event.get("type") != "assistant":
            return
        message = event.get("message") or {}
        content = message.get("content")
        if not isinstance(content, list):
            return
        changed = False
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            name = str(block.get("name") or "tool")
            summary = summarize_tool_use(name, block.get("input"))
            self._steps += 1
            self._current = summary
            self._recent.append(summary)
            self._recent = self._recent[-4:]
            changed = True
        if changed:
            self._patch("⏳ 正在处理中…", "blue")

    def soft_timeout(self, seconds: int) -> None:
        if self._disabled or self._finished:
            return
        minutes = max(1, seconds // 60)
        self._patch(
            f"⏱️ 仍在运行（已超 {minutes} 分钟），发送 /stop 可中断",
            "orange", force=True,
        )

    def finish(self, status: str, detail: str = "") -> None:
        self._finished = True
        template = "green" if status == "success" else (
            "orange" if status == "stopped" else "red"
        )
        label = {
            "success": "✅ 已完成",
            "timeout": "⏱️ 已达最大运行时间",
            "error": "❌ 执行失败",
            "stopped": "⏹️ 已停止",
        }.get(status, status)
        if self._steps:
            label += f" · {self._steps} 步"
        self._patch(label, template, force=True, detail=detail)

    def _patch(self, status: str, template: str, force: bool = False,
               detail: str = "") -> None:
        if self._disabled:
            return
        now = time.monotonic()
        if not force and now - self._last_update < self._interval:
            return
        card = build_status_card(
            status, template, now - self._started,
            current=self._current, recent=tuple(self._recent), detail=detail,
        )
        if self._sender.patch_card(self._card_id, card):
            self._last_update = now


class RunControl:
    """单个 chat 当前任务的停止控制。"""

    def __init__(self, chat_id: str) -> None:
        self.chat_id = chat_id
        self.stop_event = threading.Event()
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None

    @property
    def stopped(self) -> bool:
        return self.stop_event.is_set()

    def attach(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._proc = proc
            if self.stop_event.is_set():
                self._kill_locked(proc)

    def detach(self) -> None:
        with self._lock:
            self._proc = None

    def stop(self) -> None:
        self.stop_event.set()
        with self._lock:
            if self._proc is not None:
                self._kill_locked(self._proc)

    @staticmethod
    def _kill_locked(proc: subprocess.Popen) -> None:
        if proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            return

        def force() -> None:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass

        timer = threading.Timer(10, force)
        timer.daemon = True
        timer.start()


class RunRegistry:
    """chat_id -> 当前 RunControl。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._runs: dict[str, RunControl] = {}

    def register(self, control: RunControl) -> None:
        with self._lock:
            self._runs[control.chat_id] = control

    def unregister(self, control: RunControl) -> None:
        with self._lock:
            if self._runs.get(control.chat_id) is control:
                self._runs.pop(control.chat_id, None)

    def stop(self, chat_id: str) -> bool:
        with self._lock:
            control = self._runs.get(chat_id)
        if control is None:
            return False
        control.stop()
        return True

    def is_running(self, chat_id: str) -> bool:
        with self._lock:
            return chat_id in self._runs


# ---------------------------------------------------------------------------
# Claude 子进程
# ---------------------------------------------------------------------------

def build_claude_cmd(cfg: Config,
                     resume_session_id: str | None = None,
                     model: str | None = None,
                     workspace: ChatWorkspace | None = None) -> list[str]:
    if cfg.stream_progress:
        output_format = "stream-json"
    elif cfg.session_memory:
        output_format = "json"
    else:
        output_format = "text"
    cmd = [cfg.claude_bin, "-p", "--output-format", output_format]
    if cfg.stream_progress:
        cmd += ["--verbose"]

    tools = cfg.tools
    if workspace is not None and not workspace.allow_bash:
        tools = ",".join(
            part for part in tools.split(",")
            if part.strip() and part.strip() != "Bash"
        )
    add_dirs = workspace.add_dirs if workspace is not None else cfg.add_dirs
    read_dirs = workspace.read_dirs if workspace is not None else cfg.read_dirs

    if cfg.restricted:
        restricted_args = [
            "--restricted",              # 文件工具限制在 cwd + --add-dir 内
            "--permission-prompts", "none",
            "--strict-mcp-config",       # 不加载任何 MCP
            "--disable-slash-commands",
            "--disallowedTools", "WebSearch,WebFetch",
        ]
        if not cfg.session_memory:
            restricted_args.append("--no-session-persistence")
        cmd += restricted_args
        if cfg.permission_mode:
            cmd += ["--permission-mode", cfg.permission_mode]
        if tools:
            cmd += ["--tools", tools]

    if tools and not cfg.restricted:
        cmd += ["--tools", tools]

    deny = []
    if cfg.protect_self:
        # 机器人自身目录（.env/日志/代码）对文件工具不可读写；Bash 路径由 guard 拦截。
        deny += [
            f"Read(/{BASE_DIR}/**)",
            f"Edit(/{BASE_DIR}/**)",
        ]
    for directory in read_dirs:
        # Claude Code 记忆目录等只读目录：允许 Read/Grep，禁止 Edit/Write。
        deny.append(f"Edit(/{directory}/**)")

    permissions = {"deny": deny}
    if cfg.permission_mode != "auto":
        # auto 模式由 Claude Code 自行评估 Bash；其他模式需要显式允许，
        # 否则 --permission-prompts none 会直接拒绝 Bash。
        permissions["allow"] = ["Bash"]

    settings = {
        "permissions": permissions,
        "hooks": {
            "PreToolUse": [{
                "matcher": "Bash",
                "hooks": [{
                    "type": "command",
                    "command": f"{sys.executable} {BASE_DIR / 'guard_bash.py'}",
                }],
            }],
        },
    }
    cmd += ["--settings", json.dumps(settings, ensure_ascii=False)]

    if cfg.memory_enabled and cfg.memory_file.exists():
        # 全局运行规则作为 system prompt 注入；会话记忆仍动态拼入用户 prompt。
        cmd += ["--append-system-prompt-file", str(cfg.memory_file)]

    if model:
        cmd += ["--model", model]

    if resume_session_id:
        cmd += ["--resume", resume_session_id]

    for directory in (*add_dirs, *read_dirs):
        cmd += ["--add-dir", str(directory)]

    cmd += list(cfg.extra_args)
    return cmd


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("HOME", str(Path.home()))
    env["NO_COLOR"] = "1"
    # 关闭遥测/自动更新/插件市场同步等非必要流量，避免任务启动时被 GitHub clone 拖慢。
    env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    # 避免从另一个 Claude Code 会话里手动启动时继承嵌套会话标记。
    # 注意保留 ANTHROPIC_BASE_URL / ANTHROPIC_AUTH_TOKEN / ANTHROPIC_MODEL 等认证与模型变量。
    for key in (
        "CLAUDECODE",
        "CLAUDE_CODE_ENTRYPOINT",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_CODE_CHILD_SESSION",
        "CLAUDE_CODE_MESSAGING_SOCKET",
        "CLAUDE_CODE_MESSAGING_TOKEN",
        "CLAUDE_CODE_SESSION_ATTENDED",
        "CLAUDE_CODE_CHILD_NOTES_DIR",
        "CLAUDE_CODE_EXECPATH",
        "CLAUDE_PID",
    ):
        env.pop(key, None)
    return env


def build_polish_cmd(cfg: Config, model: str | None = None) -> list[str]:
    cmd = [
        cfg.claude_bin, "-p", "--output-format", "text",
        "--restricted", "--permission-prompts", "none",
        "--strict-mcp-config", "--no-session-persistence",
        "--disable-slash-commands",
        "--tools", "",
        "--disallowedTools", "WebSearch,WebFetch",
    ]
    if model:
        cmd += ["--model", model]
    return cmd


POLISH_PROMPT = """你是一个记忆整理助手。用户要往“当前飞书会话的专用记忆”里追加一条内容。
请把下面的原始内容润色成简洁、明确、忠于原意的中文记忆（1-3 句）。
保留关键路径、模型名、参数和约束；不要编造事实，不要添加解释。
只输出润色后的正文，不要标题、引号或代码块。

原始内容：
{raw}
"""


def _clean_polished(text: str) -> str:
    text = (text or "").strip()
    if text.startswith("```") and text.endswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3:
            text = "\n".join(lines[1:-1]).strip()
    for prefix in ("润色后：", "润色结果：", "记忆："):
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
    return text


def polish_memory(cfg: Config, raw: str,
                  model: str | None = None) -> tuple[str, bool]:
    """调用一次轻量 Claude 调用润色记忆；失败时返回原文。"""
    raw = (raw or "").strip()
    if not raw:
        return "", False
    cmd = build_polish_cmd(cfg, model)
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cfg.workdir),
            input=POLISH_PROMPT.format(raw=raw[:4000]),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=90,
            env=_child_env(),
        )
    except Exception:
        LOG.exception("记忆润色调用失败")
        return raw, False

    text = _clean_polished(proc.stdout or "")
    if proc.returncode != 0 or not text:
        LOG.warning("记忆润色失败 rc=%s stderr=%s",
                    proc.returncode, (proc.stderr or "").strip()[:300])
        return raw, False
    return text[:4000], True


def _make_safe_dispatch(original):
    """包装 SDK 的事件分发：忽略应用订阅了但本机器人未注册的事件。

    lark-oapi 对未注册事件会抛 EventException("processor not found")，SDK 随后
    回 500，飞书可能反复重投。这里直接按成功 ACK，避免日志噪音和重投。
    """
    def dispatch(payload: bytes):
        try:
            return original(payload)
        except EventException as exc:
            if "processor not found" in str(exc):
                LOG.debug("忽略未注册事件：%s", exc)
                return None
            raise

    return dispatch


def probe_claude_auth(cfg: Config) -> str:
    """用 claude auth status 探测登录状态，返回一行摘要。"""
    try:
        proc = subprocess.run(
            [cfg.claude_bin, "auth", "status"],
            cwd=str(cfg.workdir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            env=_child_env(),
        )
    except Exception as exc:  # noqa: BLE001 - 探测失败不应影响主流程
        return f"检查失败：{exc}"

    raw = (proc.stdout or "").strip() or (proc.stderr or "").strip()
    try:
        data = json.loads(raw)
        return f"loggedIn={data.get('loggedIn')} authMethod={data.get('authMethod')}"
    except (ValueError, TypeError):
        return raw.replace("\n", " ")[:200]


def _terminate_and_collect(proc: subprocess.Popen) -> tuple[str, str]:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        return proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        return proc.communicate()


@dataclass
class RunResult:
    output: str
    session_id: str | None
    timed_out: bool
    elapsed: float
    returncode: int | None
    resume_fallback: bool = False
    stopped: bool = False


def _parse_claude_json(stdout: str) -> tuple[str, str | None]:
    raw = (stdout or "").strip()
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return raw, None
    if not isinstance(data, dict):
        return raw, None
    result = data.get("result")
    session_id = data.get("session_id")
    text = result if isinstance(result, str) else ""
    if not text:
        text = raw
    return text, session_id if isinstance(session_id, str) and session_id else None


def _is_missing_session(text: str) -> bool:
    lowered = (text or "").lower()
    return "no conversation found" in lowered or (
        "session" in lowered and "not found" in lowered
    )


def _run_claude_stream(cfg: Config, prompt: str,
                       resume_session_id: str | None = None,
                       model: str | None = None,
                       session_memory: str = "",
                       workspace: ChatWorkspace | None = None,
                       progress: ProgressReporter | None = None,
                       control: RunControl | None = None) -> RunResult:
    if control is not None and control.stopped:
        return RunResult("已停止当前任务。", None, False, 0.0, None, stopped=True)
    cmd = build_claude_cmd(cfg, resume_session_id, model, workspace)
    effective_prompt = compose_prompt(cfg, prompt, session_memory)
    child_env = _child_env()
    if workspace is not None:
        child_env["CLAUDE_BOT_ALLOWED_DIRS"] = os.pathsep.join(
            str(p) for p in (workspace.workdir, *workspace.add_dirs)
        )
        child_env["CLAUDE_BOT_READ_DIRS"] = os.pathsep.join(
            str(p) for p in workspace.read_dirs
        )
    started = time.monotonic()
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(workspace.workdir if workspace is not None else cfg.workdir),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
            env=child_env,
        )
    except FileNotFoundError:
        return RunResult(
            f"找不到 claude 可执行文件：{cfg.claude_bin}", None, False, 0.0, None
        )

    if control is not None:
        control.attach(proc)

    stderr_lines: deque[str] = deque(maxlen=200)

    def drain_stderr() -> None:
        try:
            for line in proc.stderr:
                stderr_lines.append(line)
        except Exception:
            pass

    stderr_thread = threading.Thread(
        target=drain_stderr, name="claude-stderr", daemon=True
    )
    stderr_thread.start()

    timed_out = threading.Event()

    def kill_group(sig: int) -> None:
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    def on_timeout() -> None:
        timed_out.set()
        kill_group(signal.SIGTERM)

        def force_kill() -> None:
            if proc.poll() is None:
                kill_group(signal.SIGKILL)

        timer = threading.Timer(10, force_kill)
        timer.daemon = True
        timer.start()

    watchdog = None
    if cfg.claude_timeout > 0:
        watchdog = threading.Timer(cfg.claude_timeout, on_timeout)
        watchdog.daemon = True
        watchdog.start()

    soft_timer = None
    if (cfg.soft_timeout and (cfg.claude_timeout == 0
                              or cfg.soft_timeout < cfg.claude_timeout)):
        def on_soft_timeout() -> None:
            if timed_out.is_set():
                return
            if control is not None and control.stopped:
                return
            if progress is not None:
                progress.soft_timeout(cfg.soft_timeout)
            else:
                LOG.info("claude 已运行超过软超时 %ss（未中断）", cfg.soft_timeout)

        soft_timer = threading.Timer(cfg.soft_timeout, on_soft_timeout)
        soft_timer.daemon = True
        soft_timer.start()

    try:
        if proc.stdin is not None:
            try:
                proc.stdin.write(effective_prompt)
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass
    except Exception:
        LOG.exception("写入 claude stdin 失败")

    assistant_texts: list[str] = []
    result_text = ""
    session_id: str | None = None
    try:
        if proc.stdout is not None:
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if not isinstance(event, dict):
                    continue
                if progress is not None:
                    progress.on_event(event)
                etype = event.get("type")
                if etype == "system" and event.get("subtype") == "init":
                    sid = event.get("session_id")
                    if isinstance(sid, str) and sid:
                        session_id = sid
                elif etype == "assistant":
                    message = event.get("message") or {}
                    content = message.get("content")
                    if isinstance(content, list):
                        for block in content:
                            if (isinstance(block, dict)
                                    and block.get("type") == "text"):
                                text = block.get("text") or ""
                                if isinstance(text, str) and text.strip():
                                    assistant_texts.append(text)
                elif etype == "result":
                    text = event.get("result")
                    if isinstance(text, str):
                        result_text = text
                    sid = event.get("session_id")
                    if isinstance(sid, str) and sid:
                        session_id = sid
    except Exception:
        LOG.exception("读取 claude stream-json 失败")
    finally:
        if watchdog is not None:
            watchdog.cancel()
        if soft_timer is not None:
            soft_timer.cancel()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            kill_group(signal.SIGKILL)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        if control is not None:
            control.detach()
        stderr_thread.join(timeout=5)

    elapsed = time.monotonic() - started
    err = "".join(stderr_lines).strip()
    out = result_text.strip() if result_text else ""
    if not out and assistant_texts:
        out = assistant_texts[-1].strip()

    if control is not None and control.stopped:
        return RunResult(
            "已停止当前任务。由它启动的后台训练/容器可能仍在运行，"
            "请用日志、nvidia-smi 或 docker ps 确认。",
            None, False, elapsed, proc.returncode, stopped=True,
        )

    if timed_out.is_set():
        message = (
            f"⏱️ Claude 编排已达到最大运行时间（{cfg.claude_timeout}s），"
            "已停止等待。\n"
            "由它启动的后台训练/容器可能仍在运行，请用日志、nvidia-smi 或 docker ps 确认。"
        )
        if out:
            message += "\n\n超时前输出：\n" + out[-2000:]
        return RunResult(message, None, True, elapsed, proc.returncode)

    if (resume_session_id and proc.returncode != 0
            and _is_missing_session(err + "\n" + out)):
        LOG.warning("会话不存在，自动新开会话：%s", resume_session_id)
        fallback = run_claude(
            cfg, prompt, None, model=model,
            session_memory=session_memory, workspace=workspace,
            progress=progress, control=control,
        )
        fallback.resume_fallback = True
        return fallback

    if not out:
        out = err or "(无输出)"
    if proc.returncode != 0:
        if err:
            out += "\n\n[stderr]\n" + err[-2000:]
        out += f"\n\n（退出码 {proc.returncode}）"

    return RunResult(out, session_id, False, elapsed, proc.returncode)


def run_claude(cfg: Config, prompt: str,
               resume_session_id: str | None = None,
               model: str | None = None,
               session_memory: str = "",
               workspace: ChatWorkspace | None = None,
               progress: ProgressReporter | None = None,
               control: RunControl | None = None) -> RunResult:
    if cfg.stream_progress:
        return _run_claude_stream(
            cfg, prompt, resume_session_id, model,
            session_memory, workspace, progress, control,
        )
    if control is not None and control.stopped:
        return RunResult("已停止当前任务。", None, False, 0.0, None, stopped=True)
    cmd = build_claude_cmd(cfg, resume_session_id, model, workspace)
    effective_prompt = compose_prompt(cfg, prompt, session_memory)
    child_env = _child_env()
    if workspace is not None:
        child_env["CLAUDE_BOT_ALLOWED_DIRS"] = os.pathsep.join(
            str(p) for p in (workspace.workdir, *workspace.add_dirs)
        )
        child_env["CLAUDE_BOT_READ_DIRS"] = os.pathsep.join(
            str(p) for p in workspace.read_dirs
        )
    started = time.monotonic()
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(workspace.workdir if workspace is not None else cfg.workdir),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
            env=child_env,
        )
    except FileNotFoundError:
        return RunResult(
            f"找不到 claude 可执行文件：{cfg.claude_bin}", None, False, 0.0, None
        )

    if control is not None:
        control.attach(proc)

    soft_timer = None
    if (cfg.soft_timeout and (cfg.claude_timeout == 0
                              or cfg.soft_timeout < cfg.claude_timeout)):
        def on_soft_timeout() -> None:
            if control is not None and control.stopped:
                return
            if progress is not None:
                progress.soft_timeout(cfg.soft_timeout)
            else:
                LOG.info("claude 已运行超过软超时 %ss（未中断）", cfg.soft_timeout)

        soft_timer = threading.Timer(cfg.soft_timeout, on_soft_timeout)
        soft_timer.daemon = True
        soft_timer.start()

    try:
        stdout, stderr = proc.communicate(
            input=effective_prompt,
            timeout=cfg.claude_timeout if cfg.claude_timeout > 0 else None,
        )
        timed_out = False
    except subprocess.TimeoutExpired:
        stdout, stderr = _terminate_and_collect(proc)
        timed_out = True
    finally:
        if soft_timer is not None:
            soft_timer.cancel()
        if control is not None:
            control.detach()

    elapsed = time.monotonic() - started
    out = (stdout or "").strip()
    err = (stderr or "").strip()

    if control is not None and control.stopped:
        return RunResult(
            "已停止当前任务。由它启动的后台训练/容器可能仍在运行，"
            "请用日志、nvidia-smi 或 docker ps 确认。",
            None, False, elapsed, proc.returncode, stopped=True,
        )

    if timed_out:
        message = (
            f"⏱️ Claude 编排已达到最大运行时间（{cfg.claude_timeout}s），"
            "已停止等待。\n"
            "由它启动的后台训练/容器可能仍在运行，请用日志、nvidia-smi 或 docker ps 确认。"
        )
        if out:
            message += "\n\n超时前输出：\n" + out[-2000:]
        return RunResult(message, None, True, elapsed, proc.returncode)

    if (resume_session_id and proc.returncode != 0
            and _is_missing_session(err + "\n" + out)):
        LOG.warning("会话不存在，自动新开会话：%s", resume_session_id)
        fallback = run_claude(
            cfg, prompt, None, model=model,
            session_memory=session_memory, workspace=workspace,
            progress=progress, control=control,
        )
        fallback.resume_fallback = True
        return fallback

    if cfg.session_memory:
        output, session_id = _parse_claude_json(out)
    else:
        output, session_id = out, None

    if not output:
        output = err or "(无输出)"
    if proc.returncode != 0:
        if err:
            output += "\n\n[stderr]\n" + err[-2000:]
        output += f"\n\n（退出码 {proc.returncode}）"

    return RunResult(output, session_id, False, elapsed, proc.returncode)


def _unbound_message(chat_id: str) -> str:
    return (
        "当前会话还没有绑定工作目录。\n"
        "需要管理员先指定工作目录：/dir <路径>\n"
        f"你的 chat_id：{chat_id}\n"
        "管理员可发 /help 查看命令。"
    )


def _handle_task(cfg: Config, task: Task, sender: FeishuSender,
                 sessions: SessionStore, chat_locks: ChatLocks,
                 bindings: BindingStore, runs: RunRegistry) -> None:
    with chat_locks.get(task.chat_id):
        reporter = None
        if cfg.card_progress and task.card_message_id:
            reporter = ProgressReporter(sender, task.card_message_id)
            reporter.start()

        workspace = resolve_workspace(cfg, bindings, task.chat_id)
        if workspace is None:
            message = _unbound_message(task.chat_id)
            if reporter is not None:
                reporter.finish("error", message)
            sender.send(task.chat_id, message)
            return
        resume_id = sessions.get(task.chat_id) if cfg.session_memory else None
        model = sessions.get_model(task.chat_id)
        session_memory = read_session_memory(cfg, task.chat_id)
        LOG.info("claude 开始 msg=%s sender=%s chat=%s workdir=%s source=%s "
                 "resume=%s model=%s session_memory_len=%d prompt_len=%d preview=%r",
                 task.message_id, task.sender_id, task.chat_id,
                 workspace.workdir, workspace.source, resume_id or "-",
                 model or "-", len(session_memory), len(task.prompt), task.prompt[:80])

        control = RunControl(task.chat_id)
        runs.register(control)
        try:
            result = run_claude(
                cfg, task.prompt, resume_id,
                model=model, session_memory=session_memory, workspace=workspace,
                progress=reporter, control=control,
            )

            if result.resume_fallback:
                sessions.clear(task.chat_id)
            if cfg.session_memory and result.session_id and not result.timed_out:
                sessions.set(task.chat_id, result.session_id)

            LOG.info("claude 结束 msg=%s elapsed=%.1fs timeout=%s stopped=%s rc=%s session=%s fallback=%s out_len=%d",
                     task.message_id, result.elapsed, result.timed_out, result.stopped,
                     result.returncode, result.session_id or "-",
                     result.resume_fallback, len(result.output))

            if result.stopped:
                status = "stopped"
            elif result.timed_out:
                status = "timeout"
            elif result.returncode not in (0, None):
                status = "error"
            else:
                status = "success"

            if reporter is not None:
                detail = {
                    "success": "",
                    "stopped": "任务已停止；后台训练/容器可能仍在运行，详见下方消息。",
                    "timeout": "已达到最大运行时间；后台任务可能仍在运行，详见下方消息。",
                    "error": "任务未正常完成，详见下方消息。",
                }[status]
                reporter.finish(status, detail)

            output = result.output
            if result.resume_fallback:
                output = "（原会话已失效，已自动开始新会话）\n\n" + output
            sender.send(task.chat_id, output)
        except Exception:
            if reporter is not None:
                reporter.finish("error", "处理任务时发生内部错误")
            raise
        finally:
            runs.unregister(control)
            control.detach()


def worker_loop(cfg: Config, tasks: ChatTaskQueue, sender: FeishuSender,
                stop: threading.Event, sessions: SessionStore,
                chat_locks: ChatLocks, bindings: BindingStore,
                runs: RunRegistry) -> None:
    while not stop.is_set():
        task = tasks.get(timeout=0.5, stop=stop)
        if task is None:
            continue
        try:
            _handle_task(cfg, task, sender, sessions, chat_locks, bindings, runs)
        except Exception:
            LOG.exception("处理任务异常 msg=%s", task.message_id)
            sender.send(task.chat_id, "处理时发生内部错误，已记录日志。")
        finally:
            tasks.task_done(task.chat_id)


# ---------------------------------------------------------------------------
# 机器人与事件回调
# ---------------------------------------------------------------------------

class Bot:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.dedup = Dedup(cfg.dedup_ttl)
        self.tasks = ChatTaskQueue(max_per_chat=cfg.max_queue)
        self.stop = threading.Event()
        self.sessions = SessionStore(cfg.session_file)
        self.chat_locks = ChatLocks()
        self.memory_locks = ChatLocks()
        self.runs = RunRegistry()
        self.bindings = BindingStore(
            cfg.static_bindings_file, cfg.dynamic_bindings_file
        )
        for error in self.bindings.errors:
            LOG.warning("工作目录绑定配置错误：%s", error)

        api = (
            lark.Client.builder()
            .app_id(cfg.app_id)
            .app_secret(cfg.app_secret)
            .domain(cfg.domain)
            .log_level(cfg.lark_log_level)
            .build()
        )
        self.sender = FeishuSender(api, cfg.max_reply_chars, cfg.max_reply_chunks)
        self.workers = [
            threading.Thread(
                target=worker_loop,
                args=(cfg, self.tasks, self.sender, self.stop,
                      self.sessions, self.chat_locks, self.bindings, self.runs),
                name=f"claude-worker-{i + 1}",
                daemon=True,
            )
            for i in range(cfg.workers)
        ]
        self._ws: lark.ws.Client | None = None

    # -- 事件回调（必须快速返回） ------------------------------------------
    def on_message(self, data: lark.im.v1.P2ImMessageReceiveV1) -> None:
        try:
            self._on_message(data)
        except Exception:
            LOG.exception("事件处理异常")

    def _on_message(self, data: lark.im.v1.P2ImMessageReceiveV1) -> None:
        event = data.event
        msg = event.message if event else None
        if msg is None:
            return

        sender_type = getattr(event.sender, "sender_type", "") if event.sender else ""
        if sender_type and sender_type != "user":
            return

        sender_id = ""
        if event.sender and event.sender.sender_id:
            sender_id = event.sender.sender_id.open_id or ""

        message_id = msg.message_id or (data.header.event_id if data.header else "")
        if self.dedup.seen(message_id):
            LOG.info("重复事件已忽略 msg=%s", message_id)
            return

        # 群聊只处理带 @ 的消息（权限只开“群内@机器人”时本来也只有这类事件）
        if msg.chat_type != "p2p" and not msg.mentions:
            return

        if msg.message_type == "text":
            try:
                payload = json.loads(msg.content or "{}")
                if not isinstance(payload, dict):
                    raise ValueError("content is not an object")
                text = str(payload.get("text") or "")
            except (ValueError, TypeError):
                self.sender.send(msg.chat_id, "消息内容解析失败，请重发。")
                return
        elif msg.message_type == "post":
            text = extract_post_text(msg.content or "")
            if not text:
                self.sender.send(msg.chat_id, "富文本内容解析失败或为空，请重发。")
                return
        else:
            LOG.info("不支持的消息类型 msg=%s type=%s content_preview=%r",
                     message_id, msg.message_type, (msg.content or "")[:200])
            self.sender.send(
                msg.chat_id,
                f"目前只支持文本/富文本消息（当前类型：{msg.message_type}），"
                "图片/文件暂不支持。",
            )
            return

        text = MENTION_RE.sub("", text).strip()
        if not text:
            self.sender.send(msg.chat_id, "请发送文本指令。")
            return

        if text.lower() in {"/whoami", "/id"}:
            self.sender.send(
                msg.chat_id,
                f"你的 open_id：{sender_id}\n当前 chat_id：{msg.chat_id}",
            )
            return

        is_admin = sender_id in self.cfg.admin_open_ids
        if (self.cfg.p2p_admin_only
                and msg.chat_type == "p2p"
                and not is_admin):
            self.sender.send(
                msg.chat_id,
                "私聊仅管理员可用。\n"
                "你只能发送 /whoami 获取 open_id 和 chat_id。",
            )
            return
        if (self.cfg.allowed_open_ids
                and sender_id not in self.cfg.allowed_open_ids
                and not is_admin):
            LOG.warning("拒绝未授权用户 open_id=%s chat=%s", sender_id, msg.chat_id)
            self.sender.send(
                msg.chat_id,
                f"你没有使用权限。\n你的 open_id：{sender_id}\n"
                "请让管理员把它加入 ALLOWED_OPEN_IDS。",
            )
            return

        parts = text.split(maxsplit=1)
        command = parts[0].lower() if parts else ""
        argument = parts[1].strip() if len(parts) > 1 else ""
        if command.startswith("/"):
            LOG.info("命令 %s chat=%s sender=%s", command, msg.chat_id, sender_id)

        if command == "/help":
            self.sender.send(msg.chat_id, HELP_TEXT)
            return

        if command == "/stop":
            if self.runs.stop(msg.chat_id):
                self.sender.send(msg.chat_id, "正在停止当前任务…")
            else:
                self.sender.send(msg.chat_id, "当前没有进行中的对话。")
            return

        if command == "/dir":
            if not argument or argument.lower() in {"show", "status"}:
                entry = self.bindings.get(msg.chat_id)
                if entry is None:
                    reply = (
                        f"当前 chat_id：{msg.chat_id}\n"
                        "工作目录：未绑定\n"
                        "需要管理员使用 /dir <路径> 绑定后才能执行任务。"
                    )
                else:
                    binding, source = entry
                    read_dirs = tuple(dict.fromkeys(
                        (*self.cfg.read_dirs, *binding.read_dirs)
                    ))
                    reply = (
                        f"当前 chat_id：{msg.chat_id}\n"
                        f"绑定来源：{source}\n"
                        f"工作目录：{binding.workdir}\n"
                        f"额外目录：{', '.join(map(str, binding.add_dirs)) or '(无)'}\n"
                        f"只读目录：{', '.join(map(str, read_dirs)) or '(无)'}\n"
                        f"Bash：{'允许' if binding.allow_bash else '禁止'}"
                    )
                    if source == "static":
                        reply += "\n（服务端静态配置，已锁定）"
                self.sender.send(msg.chat_id, reply)
                return

            if not is_admin:
                self.sender.send(
                    msg.chat_id,
                    "需要管理员权限：只有 ADMIN_OPEN_IDS 可以修改工作目录。",
                )
                return
            if self.bindings.is_static(msg.chat_id):
                self.sender.send(
                    msg.chat_id,
                    "当前 chat 已由服务端 chat-dirs.json 静态锁定，不能用 /dir 修改。",
                )
                return

            lock = self.chat_locks.get(msg.chat_id)
            if not lock.acquire(blocking=False):
                self.sender.send(msg.chat_id, "当前有任务正在运行，请稍后再修改工作目录。")
                return
            try:
                if argument.lower() in {"reset", "clear", "unbind"}:
                    self.bindings.remove_dynamic(msg.chat_id)
                    self.sessions.clear(msg.chat_id)
                    self.sender.send(
                        msg.chat_id,
                        "已解绑工作目录。"
                        + ("下一条任务会被拒绝，需重新绑定。" if self.cfg.require_chat_binding else ""),
                    )
                    return
                try:
                    binding = _parse_binding(argument, "workdir")
                except ValueError as exc:
                    self.sender.send(msg.chat_id, f"绑定失败：{exc}")
                    return
                self.bindings.set_dynamic(msg.chat_id, binding)
                self.sessions.clear(msg.chat_id)
                self.sender.send(
                    msg.chat_id,
                    f"已绑定工作目录：{binding.workdir}\n"
                    "旧会话已重置，下一条消息生效。",
                )
            finally:
                lock.release()
            return

        if command == "/new":
            if not self.cfg.session_memory:
                self.sender.send(msg.chat_id, "对话记忆未启用（CLAUDE_SESSION_MEMORY=false）。")
                return
            cleared = self.sessions.clear(msg.chat_id)
            self.sender.send(
                msg.chat_id,
                "已重置，下一条消息会开始新会话。" if cleared
                else "当前没有保存的会话；下一条消息会新建一个。",
            )
            return

        if command == "/session":
            if not self.cfg.session_memory:
                self.sender.send(msg.chat_id, "对话记忆未启用（CLAUDE_SESSION_MEMORY=false）。")
                return
            session_id = self.sessions.get(msg.chat_id)
            workspace = resolve_workspace(self.cfg, self.bindings, msg.chat_id)
            workdir = workspace.workdir if workspace is not None else None
            if session_id:
                if workdir is not None:
                    resume_hint = f"cd {workdir} && claude --resume {session_id}"
                else:
                    resume_hint = "当前未绑定工作目录，请先让管理员 /dir 绑定"
                self.sender.send(
                    msg.chat_id,
                    f"当前会话 ID：{session_id}\n"
                    f"手动恢复：{resume_hint}",
                )
            else:
                self.sender.send(msg.chat_id, "当前还没有保存的会话；下一条消息会新建一个。")
            return

        if command == "/remember":
            if not self.cfg.memory_enabled:
                self.sender.send(msg.chat_id, "会话记忆未启用（CLAUDE_MEMORY=false）。")
                return
            if not argument:
                self.sender.send(
                    msg.chat_id,
                    "用法：/remember <当前会话的用途/记忆>\n"
                    "会先调用 AI 润色，再写入本会话的专用记忆（仅本 chat 生效）。",
                )
                return
            if len(argument) > 4000:
                self.sender.send(msg.chat_id, "内容太长（最多 4000 字），请精简后再发。")
                return
            lock = self.memory_locks.get(msg.chat_id)
            if not lock.acquire(blocking=False):
                self.sender.send(msg.chat_id, "上一条会话记忆还在润色，请稍后再试。")
                return
            self.sender.send(msg.chat_id, "正在润色并写入当前会话记忆…")
            threading.Thread(
                target=self._handle_remember,
                args=(msg.chat_id, argument, lock),
                name="remember-worker",
                daemon=True,
            ).start()
            return

        if command == "/memory":
            if not self.cfg.memory_enabled:
                self.sender.send(msg.chat_id, "会话记忆未启用（CLAUDE_MEMORY=false）。")
                return
            lock = self.memory_locks.get(msg.chat_id)
            if not lock.acquire(blocking=False):
                self.sender.send(msg.chat_id, "正在润色上一条会话记忆，请稍后再用 /memory 查看。")
                return
            try:
                memory = read_session_memory(self.cfg, msg.chat_id)
                if not memory:
                    self.sender.send(
                        msg.chat_id,
                        "当前会话暂无记忆。用 /remember <用途/记忆> 添加（会自动 AI 润色）。",
                    )
                else:
                    self.sender.send(msg.chat_id, "当前会话记忆：\n\n" + memory)
            finally:
                lock.release()
            return

        if command == "/model":
            default_model = os.environ.get("ANTHROPIC_MODEL") or "(claude 默认)"
            if not argument:
                override = self.sessions.get_model(msg.chat_id)
                if override:
                    self.sender.send(
                        msg.chat_id,
                        f"当前会话模型：{override}（本 chat 覆盖；默认 {default_model}）\n"
                        "用法：/model <name> 或 /model reset",
                    )
                else:
                    self.sender.send(
                        msg.chat_id,
                        f"当前会话模型：{default_model}（全局默认）\n"
                        "用法：/model <name> 或 /model reset",
                    )
                return
            name = argument.strip()
            if name.lower() in {"default", "reset", "clear"}:
                self.sessions.set_model(msg.chat_id, None)
                self.sender.send(msg.chat_id, f"已恢复默认模型：{default_model}")
                return
            if name.startswith("-") or len(name) > 100 or any(ch.isspace() for ch in name):
                self.sender.send(msg.chat_id, "模型名不合法（不能含空白、不能以 - 开头，长度 ≤100）。")
                return
            self.sessions.set_model(msg.chat_id, name)
            self.sender.send(
                msg.chat_id,
                f"已切换当前会话模型：{name}\n下一条消息生效；网关需支持该模型。",
            )
            return

        if resolve_workspace(self.cfg, self.bindings, msg.chat_id) is None:
            self.sender.send(msg.chat_id, _unbound_message(msg.chat_id))
            return

        if self.tasks.is_full(msg.chat_id):
            self.sender.send(msg.chat_id, "当前会话任务队列已满，请稍后再试。")
            return

        ahead_in_chat, running_total = self.tasks.chat_backlog(msg.chat_id)
        card_message_id = None
        if self.cfg.card_progress:
            if ahead_in_chat > 0:
                init_status = f"⏳ 已收到，本会话排队中（前方 {ahead_in_chat} 个任务）…"
            elif running_total >= self.cfg.workers:
                init_status = (
                    f"⏳ 已收到，等待空闲 worker（当前 {running_total} 个会话并行中）…"
                )
            else:
                init_status = "⏳ 已收到，准备处理…"
            queue_card = build_status_card(init_status, "blue", 0.0)
            card_message_id = self.sender.create_card(msg.chat_id, queue_card)

        task = Task(
            chat_id=msg.chat_id,
            message_id=message_id,
            sender_id=sender_id,
            prompt=text,
            created_at=time.time(),
            card_message_id=card_message_id,
        )
        try:
            ahead_in_chat = self.tasks.put_nowait(task)
        except ChatQueueFull:
            if card_message_id:
                self.sender.patch_card(
                    card_message_id,
                    build_status_card("❌ 本会话队列已满", "red", 0.0,
                                      detail="请稍后再试"),
                )
            else:
                self.sender.send(msg.chat_id, "当前会话任务队列已满，请稍后再试。")
            return

        LOG.info("收到消息 msg=%s sender=%s chat=%s chat_type=%s ahead=%d len=%d preview=%r",
                 message_id, sender_id, msg.chat_id, msg.chat_type,
                 ahead_in_chat, len(text), text[:80])
        if card_message_id is None:
            if ahead_in_chat > 0:
                self.sender.send(
                    msg.chat_id,
                    f"{self.cfg.ack_text}（本会话前方还有 {ahead_in_chat} 个任务排队）",
                )
            else:
                self.sender.send(msg.chat_id, self.cfg.ack_text)

    # -- /remember 异步润色 ------------------------------------------------
    def _handle_remember(self, chat_id: str, raw: str, lock: threading.Lock) -> None:
        try:
            model = self.sessions.get_model(chat_id)
            polished, used_ai = polish_memory(self.cfg, raw, model)
            try:
                append_session_memory(self.cfg, chat_id, polished)
            except ValueError as exc:
                self.sender.send(chat_id, f"未保存：{exc}")
                return
            except OSError:
                LOG.exception("写入会话记忆失败")
                self.sender.send(chat_id, "写入会话记忆失败，已记录日志。")
                return
            prefix = ("已写入当前会话记忆（AI 润色）："
                      if used_ai else "AI 润色失败，已写入原文：")
            self.sender.send(chat_id, prefix + "\n\n" + polished)
        except Exception:
            LOG.exception("处理 /remember 失败")
            self.sender.send(chat_id, "处理记忆时发生错误，已记录日志。")
        finally:
            lock.release()

    # -- 启动 --------------------------------------------------------------
    def start(self) -> None:
        for thread in self.workers:
            thread.start()

        handler = (
            lark.EventDispatcherHandler.builder("", "", self.cfg.lark_log_level)
            .register_p2_im_message_receive_v1(self.on_message)
            .build()
        )
        handler._do_without_validation = _make_safe_dispatch(
            handler._do_without_validation
        )
        self._ws = lark.ws.Client(
            self.cfg.app_id,
            self.cfg.app_secret,
            log_level=self.cfg.lark_log_level,
            event_handler=handler,
            domain=self.cfg.domain,
            auto_reconnect=True,
        )
        LOG.info("正在连接飞书长连接网关…")
        self._ws.start()


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def _mask(value: str) -> str:
    if len(value) <= 8:
        return "***"
    return value[:6] + "..." + value[-2:]


def setup_logging(level: int, log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    try:
        log_dir.chmod(0o700)
    except OSError:
        pass

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s [%(threadName)s] %(message)s"
    )
    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()

    file_handler = logging.handlers.RotatingFileHandler(
        log_dir / "bot.log",
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)

    root.addHandler(file_handler)
    root.addHandler(console_handler)


def print_check(cfg: Config) -> None:
    allowed = len(cfg.allowed_open_ids)
    allow_desc = f"{allowed} 个" + ("（为空=允许所有能给机器人发消息的人）" if not allowed else "")
    print("配置检查通过：")
    print(f"  App ID          : {_mask(cfg.app_id)}")
    print(f"  域名            : {cfg.domain}")
    print(f"  claude          : {cfg.claude_bin}")
    print(f"  工作目录        : {cfg.workdir}")
    print(f"  额外可访问目录  : {[str(p) for p in cfg.add_dirs] or '(无，仅工作目录)'}")
    print(f"  只读记忆目录    : {[str(p) for p in cfg.read_dirs] or '(无)'}")
    print(f"  受限模式        : {cfg.restricted}")
    print(f"  保护自身目录    : {cfg.protect_self}"
          + (f"（deny Read/Edit: {BASE_DIR}）" if cfg.protect_self else ""))
    print(f"  对话记忆        : {cfg.session_memory}（{cfg.session_file}）")
    print(f"  全局规则记忆    : {cfg.memory_enabled}"
          f"（{cfg.memory_file}，上限 {cfg.memory_max_chars} 字符）")
    print(f"  会话记忆目录    : {SESSION_MEMORY_DIR}")
    print(f"  权限模式        : {cfg.permission_mode or '(默认)'}")
    print(f"  工具            : {cfg.tools or '(默认)'}")
    print(f"  硬超时          : {cfg.claude_timeout}s" +
          ("（0=不杀，只靠 /stop）" if cfg.claude_timeout == 0 else ""))
    print(f"  软超时提醒      : {cfg.soft_timeout}s" +
          ("（0=关闭）" if cfg.soft_timeout == 0 else "（只提醒，不杀）"))
    print(f"  并发 worker     : {cfg.workers}（不同 chat 并行上限）")
    print(f"  单会话队列上限  : {cfg.max_queue}")
    print(f"  用户白名单      : {allow_desc}")
    print(f"  管理员白名单    : {len(cfg.admin_open_ids)} 个")
    print(f"  私聊仅管理员    : {cfg.p2p_admin_only}")
    print(f"  流式进度        : {cfg.stream_progress}")
    print(f"  飞书状态卡片    : {cfg.card_progress}")
    print(f"  允许根目录      : {ALLOWED_ROOT}")
    print(f"  必须绑定目录    : {cfg.require_chat_binding}")
    bindings = BindingStore(cfg.static_bindings_file, cfg.dynamic_bindings_file)
    static_count, dynamic_count = bindings.counts()
    print(f"  静态绑定        : {static_count} 个（{cfg.static_bindings_file}）")
    print(f"  动态绑定        : {dynamic_count} 个（{cfg.dynamic_bindings_file}）")
    for error in bindings.errors:
        print(f"  绑定配置错误    : {error}")
    auth_keys = ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN",
                 "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")
    auth_desc = ", ".join(
        f"{key}={'set' if os.environ.get(key) else 'missing'}" for key in auth_keys
    )
    print(f"  Claude 认证env  : {auth_desc}")
    print(f"  Claude 模型env  : {os.environ.get('ANTHROPIC_MODEL') or '(未设置，使用 claude 自身配置)'}")
    print(f"  claude 登录状态 : {probe_claude_auth(cfg)}")
    print("  claude 命令     : "
          + " ".join(shlex.quote(part) for part in build_claude_cmd(cfg))
          + "  # prompt 通过 stdin 传入")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="飞书长连接 Claude 机器人")
    parser.add_argument("--check", action="store_true",
                        help="只检查配置并打印生效参数，不连接飞书")
    args = parser.parse_args(argv)

    try:
        load_env(ENV_FILE)
        cfg = Config.from_env()
        cfg.prepare_paths()
    except ConfigError as exc:
        print("配置错误：", file=sys.stderr)
        for line in str(exc).splitlines():
            print(f"  - {line}", file=sys.stderr)
        print(f"\n请编辑 {ENV_FILE}（参考 .env.example）", file=sys.stderr)
        return 2

    os.umask(0o077)
    setup_logging(cfg.log_level, cfg.log_dir)

    if args.check:
        print_check(cfg)
        return 0

    LOG.info(
        "启动：domain=%s workdir=%s add_dirs=%s restricted=%s tools=%s workers=%d "
        "max_queue=%d allowlist=%d session_memory=%s long_memory=%s permission_mode=%s "
        "require_binding=%s admins=%d",
        cfg.domain, cfg.workdir, [str(p) for p in cfg.add_dirs],
        cfg.restricted, cfg.tools, cfg.workers, cfg.max_queue,
        len(cfg.allowed_open_ids), cfg.session_memory, cfg.memory_enabled,
        cfg.permission_mode, cfg.require_chat_binding, len(cfg.admin_open_ids),
    )
    if cfg.workers == 1:
        LOG.warning("WORKERS=1：所有会话最多同时运行 1 个任务；如需多群并行请调大 WORKERS")
    if not cfg.allowed_open_ids:
        LOG.warning("ALLOWED_OPEN_IDS 为空：任何能给机器人发消息的人都能触发 claude")
    if not cfg.restricted:
        LOG.warning("CLAUDE_RESTRICTED=false：目录隔离已关闭，请自行承担风险")
    if cfg.protect_self and not cfg.restricted:
        LOG.warning("CLAUDE_PROTECT_SELF 仅在受限模式下生效；当前未启用")

    auth_status = probe_claude_auth(cfg)
    LOG.info("claude 登录状态：%s", auth_status)
    if "loggedIn=False" in auth_status:
        LOG.warning(
            "claude 显示未登录：请在有认证变量的 shell 里执行 ./capture-claude-env.sh，"
            "或执行 claude auth login / claude setup-token，否则任务会失败"
        )

    bot = Bot(cfg)

    def _on_signal(signum, _frame):
        LOG.info("收到信号 %s，退出", signum)
        bot.stop.set()
        bot.tasks.notify_all()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    try:
        bot.start()
    except SystemExit:
        raise
    except Exception:
        LOG.exception("机器人启动失败")
        LOG.error(
            "请检查：1) App ID/Secret 是否正确；"
            "2) 开发者后台“事件与回调”是否选择“使用长连接接收事件”；"
            "3) 应用版本是否已发布。"
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

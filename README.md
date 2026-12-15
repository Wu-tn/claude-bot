# claude-bot（飞书 Claude 机器人，长连接模式）

飞书自建应用通过 WebSocket 长连接接收消息 → 在本机以**受限模式**运行 `claude -p` → 把结果发回飞书。

- 不需要公网 IP、不需要任何入站端口；只需能出网访问 `open.feishu.cn` 和 `msg-frontier.feishu.cn` 的 443。
- 机器人代码/日志在 `/data/tenan/claude-bot`；agent 的工作目录由当前飞书 chat 绑定，可在 `/data` 下的项目目录。
- agent 的文件工具限制在绑定目录 + 显式添加的目录内；Bash/Docker 已启用，由 `guard_bash.py` 拦截删除/格式化类命令。

## 目录结构

```
/data/tenan/claude-bot/
├── bot.py                  # 主程序
├── guard_bash.py           # PreToolUse hook：拦截删除/格式化类 Bash 命令
├── .env                    # 你的配置（600，含 App Secret，勿提交）
├── .env.example            # 配置模板
├── requirements.txt
├── run.sh                  # 前台运行 / 带参数
├── start.sh / stop.sh / status.sh   # nohup 后台启停
├── capture-claude-env.sh   # 把当前 shell 的 Claude 认证变量写入 .env
├── deploy/claude-bot.service # 可选 systemd 模板
├── logs/                   # bot.log + stdout.log（700）
├── run/                    # pid、sessions.json、MEMORY.md、session-memory/、chat-*.json（700，agent 不可读）
└── （agent 工作区在 /data/tenan/agent-workspace，700）
```

Python venv：`/data/tenan/venvs/feishu-bot`（Python 3.14，lark-oapi 1.9.0）。

## 1. 飞书后台配置

1. 飞书开放平台 → 创建**企业自建应用**。
2. 凭证与基础信息 → 记下 **App ID / App Secret**。
3. 事件与回调 → 事件配置 → 订阅方式选择 **“使用长连接接收事件”**。
4. 添加事件：**接收消息 `im.message.receive_v1`**。
5. 权限管理，至少开通：
   - `im:message.p2p_msg:readonly` —— 读取用户发给机器人的单聊消息
   - `im:message.group_at_msg:readonly` —— 接收群聊中 @机器人 的消息
   - `im:message:send_as_bot` —— 以应用身份发消息
   - 不要开 `im:message.group_msg`（群内所有消息），否则机器人会收到群里全部消息。
6. 版本管理与发布 → 创建版本 → 申请发布（需企业管理员审核）。
7. 把机器人加进群；群里 **@机器人** 才会触发。单聊直接发。

## 2. 安装

venv 已创建并装好 lark-oapi；重装/更新时：

```bash
/data/tenan/venvs/feishu-bot/bin/pip install -r /data/tenan/claude-bot/requirements.txt
```

## 3. 配置

编辑 `/data/tenan/claude-bot/.env`，至少填：

```dotenv
FEISHU_APP_ID=cli_xxxxxxxxxxxx
FEISHU_APP_SECRET=xxxxxxxxxxxxxxxxxxxxxxxx
```

其余保持默认即可。文件权限已设为 600；不要提交到 git。

### 管理员与目录绑定

严格绑定模式（`CLAUDE_REQUIRE_CHAT_BINDING=true`）下，未绑定的 chat **不能执行任务**。至少设置：

```dotenv
ALLOWED_OPEN_IDS=ou_xxx
ADMIN_OPEN_IDS=ou_xxx
CLAUDE_P2P_ADMIN_ONLY=true
CLAUDE_STREAM_PROGRESS=true
CLAUDE_CARD_PROGRESS=true
CLAUDE_ADD_DIRS=
```

- `ADMIN_OPEN_IDS` 里的人可以用 `/dir` 给当前 chat 绑定/解绑工作目录；白名单里其他人只能查看。
- `CLAUDE_P2P_ADMIN_ONLY=true`：**私聊只允许管理员使用**；非管理员私聊只能发 `/whoami`（`/id` 同义），其他消息会被拒绝。群聊不受影响。
- `CLAUDE_STREAM_PROGRESS=true`：claude 使用 `--output-format stream-json --verbose`，bot 实时解析工具调用进度。
- `CLAUDE_CARD_PROGRESS=true`：用飞书交互卡片原位显示进度；创建失败会回退文本回执。
- 工作目录必须在 `/data` 下，且不能是 `/data` 根目录或 `claude-bot` 自身目录。
- 静态/动态绑定方式见 5.1。

### Claude 认证（本机必读）

本机在**没有** `ANTHROPIC_*` 变量的普通 shell 里，`claude auth status` 显示 `loggedIn: false`，
**没有持久登录**；当前能跑是因为环境里有
`ANTHROPIC_BASE_URL` / `ANTHROPIC_AUTH_TOKEN`，且网关只启用了 `ANTHROPIC_MODEL=deepseek-flash[1m]`
（改成 sonnet 会 `403 模型未启用`）。换 shell、重启或改用 systemd 后这些变量会丢，所以需要写进 `.env`：

```bash
# 在“claude 能正常跑”的那个 shell 里执行（只报告变量名，不回显值）
cd /data/tenan/claude-bot
./capture-claude-env.sh
```

它会写入 `ANTHROPIC_BASE_URL` / `ANTHROPIC_AUTH_TOKEN` / `ANTHROPIC_MODEL` 等，并保持 `.env` 为 600。
也可以手动配置，或执行 `claude auth login` / `claude setup-token` 建立更持久的认证。
注意：启动 bot 的 shell 里已有的同名环境变量会覆盖 `.env`（真实环境变量优先）。

检查配置（不连接飞书）：

```bash
cd /data/tenan/claude-bot
./run.sh --check
```

输出会列出生效的 claude 命令、工作目录、白名单数量、Claude 登录状态等。

## 4. 启动 / 停止

```bash
./start.sh      # nohup 后台启动，pid 写入 run/bot.pid
./status.sh
./stop.sh
tail -f logs/bot.log
```

首次启动后，在飞书给机器人发一条消息：

- 如果白名单为空（默认），任何能给机器人发消息的人都能触发，日志会打印 WARNING；机器人也会先把收到的任务跑起来。
- 建议先不加白名单发一条，机器人会回复你的 `open_id`（或在日志里看到 `拒绝未授权用户 open_id=...`），把它填进 `ALLOWED_OPEN_IDS`（逗号分隔），执行 `./stop.sh && ./start.sh`。
- 也可以直接给机器人发 `/whoami`，它会回复你的 open_id。

## 5. 目录隔离（重要）

`claude` 以 `--restricted` 运行，具体限制：

- 文件工具（Read / Edit / Write / Glob / Grep）只能访问 **当前 chat 绑定的 workdir** 和它自己的 `--add-dir`；
- WebFetch / WebSearch 禁用；`--strict-mcp-config` 不加载 MCP；`--disable-slash-commands` 禁用技能/命令；
- 拒绝 `bypassPermissions`；
- 关闭对话记忆（`CLAUDE_SESSION_MEMORY=false`）时才加 `--no-session-persistence`；开启时用 JSON 输出 + `--resume` 续聊；
- 绑定目录必须在 `/data` 下；`CLAUDE_READ_DIRS` 允许 `/data` 或 `~/.claude/projects` 下的目录；不能绑定 `/data` 根或 `claude-bot` 自身目录。

### 5.1 按 chat 绑定工作目录

严格模式（默认）下，未绑定的 chat 发普通任务会收到：

```text
当前会话还没有绑定工作目录。
需要管理员先指定工作目录：/dir <路径>
你的 chat_id：oc_xxxxxxxx
管理员可发 /help 查看命令。
```

**静态绑定**：`run/chat-dirs.json`（服务端配置，默认锁定）：

```json
{
  "oc_xxxxxxxxxxxxxxxx": {
    "workdir": "/data/tenan/FastVitHD-Qwen3",
    "add_dirs": ["/data/tenan/shared"],
    "read_dirs": [],
    "allow_bash": true
  }
}
```

- key 是飞书 `chat_id`；`workdir` 必须是存在的绝对路径，在 `/data` 下，不能是 `/data` 根或 `claude-bot` 内
- `add_dirs` 是额外可写目录，`read_dirs` 是额外只读目录
- 静态条目 `/dir` 不能改；修改文件后重启 bot 生效

**动态绑定**（管理员飞书命令）：

```text
/dir                             查看当前绑定
/dir /data/tenan/FastVitHD-Qwen3 绑定当前 chat
/dir reset                       解绑（严格模式下会拒绝后续任务）
```

- 只有 `ADMIN_OPEN_IDS` 能 set/reset；所有白名单用户都能 `/dir` 查看
- 绑定/解绑会清空当前 chat 的 `session_id`，下一条开新会话；会话记忆和 `/model` 保留
- 任务运行中不允许改目录
- 动态绑定存 `run/chat-bindings.json`（600）

**获取 chat_id**：`/whoami` 现在返回 `open_id` 和当前 `chat_id`，不用翻日志。

当前配置：

- 全局 `CLAUDE_ADD_DIRS` 在严格绑定模式下不使用，建议留空；绑定 chat 只使用绑定里的目录
- `CLAUDE_PROTECT_SELF=true`：通过 `--settings` 对 `/data/tenan/claude-bot/**` 加 Read/Edit deny
- `CLAUDE_READ_DIRS=/home/ubuntu/.claude/projects/-data-tenan/memory`：Claude Code 项目记忆**只读**挂载
- `CLAUDE_PERMISSION_MODE=acceptEdits`：自动允许文件编辑；Bash/Docker 由 `--settings` 显式 allow 放行。auto 模式需要 Claude Code 服务端安全分类器，本机网关不支持，不要使用。

### Bash / Docker（非破坏性守卫）

- **Bash 已启用**：可以直接运行命令；docker 可用（ubuntu 在 docker 组，不需要 sudo）。
- `guard_bash.py` 通过 PreToolUse hook 拦截：`rm/rmdir/unlink/shred/truncate/dd/mkfs`、`find -delete`、`find -exec rm`、`docker rm/rmi`、`docker * prune`、`docker compose down -v`、`git clean/reset --hard/checkout --/restore`、`sudo`、关机/重启，以及 Bash 访问 `claude-bot` 或 `.claude` 的路径。拦截记录在 `logs/guard.log`（600）。
- `docker run --rm` 是允许的；`docker rm/rmi/prune` 不允许。
- **这不是 OS 级沙箱**：guard 只做启发式拦截；训练脚本、任意 `python`、`mv`/`cp`/重定向仍可能覆盖或删除文件。不要把 bot 开放给不可信用户。
- 训练建议：用 `nohup`/`setsid` 或 `docker -d` 启动，日志写到文件；不要把几小时的任务放在前台阻塞等待。

注意：

- 不要关闭 `CLAUDE_PROTECT_SELF`（设为 false 会扩大 `.env` 暴露面），除非你清楚后果。Bash 访问机器人目录会被 guard 拦截，但 guard 不是强隔离。
- 这是 Claude Code **工具层**的隔离；Bash 一旦启用，文件工具的限制不能约束任意程序。安全边界主要靠 `ALLOWED_OPEN_IDS` + guard + 信任训练脚本。
- 机器人进程本身以 ubuntu 身份运行，需要读 `~/.claude` 的登录凭证；Bash 对 `.claude` 的访问被 guard 拦截，项目记忆通过只读目录给 agent。
- lark-oapi 1.9.0 的 WS 连接显式设置 `proxy=None`，**不读取 `HTTPS_PROXY`**。本机已实测可直连 `open.feishu.cn` / `msg-frontier.feishu.cn`；如果哪天出口改成只允许正向代理，需要改 SDK 或加 NAT 直出。

## 6. 行为说明

- 收到消息先创建状态卡片（按会话空闲/排队状态显示“准备处理”或“本会话排队中”）；创建失败回退文本回执。worker 跑完 `claude` 后更新卡片并发送最终文本。
- **按会话独立排队 + 多群并行**：每个 `chat_id` 拥有独立的等待队列（容量 `MAX_QUEUE`，默认 8），同一会话内严格串行以保持 Claude 上下文顺序，不同会话互不阻塞、默认最多 `WORKERS=4` 个会话并行执行（可在 `.env` 调整 `1~32`）。某个会话队列满只影响该会话本身。
- 按 `message_id` 去重；飞书长连接**没有离线补发**，机器人重启/断网期间的消息会丢。
- 群聊只处理带 @ 的消息；单聊直接处理。
- 支持文本和飞书富文本 `post`（含公式/LaTeX 文本）；图片/文件暂不支持。
- 公式输入：用飞书公式编辑器/富文本发送，bot 会提取 `post` 里的 `text`、`a`、`at`、`code_block`、`md` 等元素，把 LaTeX 原样交给 Claude。bot 的回复是纯文本，飞书不会渲染 LaTeX；需要渲染要另做富文本/卡片。
- 长输出按 `MAX_REPLY_CHARS` 分段，最多 `MAX_REPLY_CHUNKS` 条，超出截断。
- 软超时 `CLAUDE_SOFT_TIMEOUT`（默认 1800s）只更新卡片提醒“仍在运行，可 /stop”，**不杀任务**；硬超时 `CLAUDE_TIMEOUT`（默认 7200s）才终止 Claude 编排进程。硬超时或手动 `/stop` 后，Claude 启动的后台训练/容器可能仍在运行，请用日志、`nvidia-smi`、`docker ps` 确认。
- **工作目录按 chat 绑定**：严格模式下未绑定的 chat 发普通任务会被拒绝，回复“需要管理员先指定工作目录”+ `chat_id`；群聊共享一个绑定，单聊每人独立。`/dir`、`/help`、`/whoami` 仍然可用。
- **私聊仅管理员**：`CLAUDE_P2P_ADMIN_ONLY=true` 时，非管理员在单聊里只能发 `/whoami`（`/id`），其他消息（包括 `/help`、`/dir`、普通任务）都会被拒绝；群聊不受影响。

### 常用命令

- `/help`：查看全部 bot 命令
- `/stop`：打断当前 chat 正在执行的 Claude 任务；没有进行中的任务时提示“当前没有进行中的对话。”
- `/whoami`：查看 `open_id` 和当前 `chat_id`
- `/dir`：查看当前工作目录绑定；管理员用 `/dir <路径>` 绑定，`/dir reset` 解绑
- `/new`：重置当前 Claude 会话（保留目录、会话记忆、模型）
- `/session`：查看 session ID 和手动恢复命令
- `/remember <内容>`：添加当前会话记忆（AI 润色）
- `/memory`：查看当前会话记忆
- `/model [name|reset]`：查看/切换当前会话模型

### 流式进度与状态卡片

- `CLAUDE_STREAM_PROGRESS=true` 时，claude 使用 `--output-format stream-json --verbose`；bot 逐行解析 `assistant/tool_use` 和最终 `result` 事件。
- `CLAUDE_CARD_PROGRESS=true` 时，收到任务先发一张 interactive 卡片，执行中每 2.5 秒最多 PATCH 一次，显示耗时、当前工具和最近轨迹；完成/超时/失败会更新颜色和状态。
- 卡片只放状态/耗时/步数/工具轨迹，**不放最终结果预览**；完整结果用文本消息发送，避免重复。工具参数会截断，避免把长命令/敏感内容放进群卡片。
- 卡片创建失败会回退到文本回执；PATCH 失败只写日志，最终文本仍会发送。PATCH 复用机器人自己发出的消息，通常只需要 `im:message:send_as_bot`；若实际返回 403，补权限或把 `CLAUDE_CARD_PROGRESS=false` 回退到文本。
- 流式卡片只解决“进度可见”；30 分钟是软提醒（不杀），硬上限默认 2 小时。长任务建议后台化，或按需调整 `CLAUDE_SOFT_TIMEOUT` / `CLAUDE_TIMEOUT`（设为 0 可关闭对应限制）。`/stop` 只打断 Claude 编排，不会自动停止已经 detached 的训练/容器。
- `CLAUDE_STREAM_PROGRESS=false` 时恢复普通 JSON/text 输出，卡片只显示开始和最终状态。

### 记忆与续聊

- **对话记忆**：按飞书 `chat_id` 保存 Claude `session_id`，后续消息自动 `--resume`，能记住这个会话之前聊过的内容。状态在 `run/sessions.json`（600，agent 不可读）。群聊共享一个会话；`WORKERS>1` 时同一个 chat 也会串行执行。
- `/new`：清空当前飞书会话的 Claude session，下一条重新开始。
- `/session`：显示当前 session ID，并给出手动恢复命令（`cd <当前 chat 绑定的 workdir> && claude --resume <id>`）。
- **会话记忆**：每个 chat 一份。`/remember <当前会话的用途/记忆>` 会先调用一次 AI 润色，再写入 `run/session-memory/<chat_id>.md`（600，agent 不可读）；每条任务动态拼入该 chat 的用户 prompt，保证 `/remember` 更新立即生效。群聊成员共享。`/memory` 查看当前会话记忆。
- **全局运行规则**：`run/MEMORY.md` 通过 `--append-system-prompt-file` 作为 **system prompt** 注入（静态规则，利于缓存）；不通过 `/remember`/`/memory` 暴露，也不能用命令修改。管理员可直接编辑该文件；已有 session 因 system prompt 快照机制，改动可能要用 `/new` 才生效。
- 注意：在 `--restricted` 下 Claude Code **不会自动加载 CLAUDE.md**（实测），所以没有把 `/remember` 写成 CLAUDE.md；全局规则用 `--append-system-prompt-file`，会话记忆用动态注入。
- `/model`：查看/切换当前 chat 的模型。`/model <name>` 设置，`/model reset` 恢复全局默认（`ANTHROPIC_MODEL`）；下一条消息生效，网关需支持该模型。
- 续聊会重发历史上下文，token 消耗随会话变长而增加（Claude Code 会自动压缩）；`/new` 可重新开始。
- 失效的 session 会自动回退为新会话，回复开头会提示“原会话已失效”。
- 开关：`CLAUDE_SESSION_MEMORY` / `CLAUDE_MEMORY`（默认都开启）。
- **Claude Code 项目记忆**：`CLAUDE_READ_DIRS` 指向 `~/.claude/projects/-data-tenan/memory`，只读；需要项目背景时 agent 会先读它的 `MEMORY.md`。Bash 访问 `.claude` 被 guard 拦截，必须用 Read。

## 7. 故障排查

| 现象 | 排查 |
|---|---|
| `--check` 报配置错误 | 按提示补 `.env`；`CLAUDE_ADD_DIRS` 必须在 `/data` 内且存在 |
| 启动即退出，日志有 `connect failed` / auth | App ID/Secret 错误、应用未发布、事件订阅方式不是“长连接” |
| 连上了但收不到消息 | 没订阅 `im.message.receive_v1`、权限没开、版本没发布、群里没 @、机器人没进群 |
| 回复“你没有使用权限” | 把回复里的 open_id 加入 `ALLOWED_OPEN_IDS` 后重启 |
| 回复“需要管理员先指定工作目录” | 严格绑定模式下该 chat 未绑定；管理员发 `/dir /data/...`；`/whoami` 可看 chat_id |
| 私聊回复“私聊仅管理员可用” | `CLAUDE_P2P_ADMIN_ONLY=true` 下非管理员单聊只能 `/whoami`；用群聊或让管理员操作 |
| `/dir` 绑定失败 | 路径必须是已存在的绝对路径、在 `/data` 下，不能是 `/data` 根或 `claude-bot` 目录 |
| `/dir` 提示 static 锁定 | 该 chat 在 `run/chat-dirs.json` 里静态配置；改文件后重启 bot |
| `/dir` 提示任务运行中 | 等当前任务结束再切换目录 |
| 卡在“处理中…”很久 | 看 `logs/bot.log` 的 `claude 开始/结束`；30 分钟只是软提醒，发 `/stop` 可中断；硬上限 `CLAUDE_TIMEOUT` 默认 2h |
| `/stop` 回复“当前没有进行中的对话” | 当前 chat 没有正在跑的 Claude 任务；排队中的任务不会因此取消 |
| 硬超时提示“后台可能仍在运行” | 这是预期：bot 只停止 Claude 编排；用 `docker ps` / `nvidia-smi` / 日志确认训练或容器 |
| 软超时卡片一直显示“仍在运行” | 正常，未杀进程；任务完成或 `/stop` 后会更新 |
| 状态卡片一直停在“排队中/处理中” | 看 `logs/bot.log` 是否有 `更新卡片失败`；确认 PATCH 权限；可把 `CLAUDE_CARD_PROGRESS=false` 回退文本 |
| 流式输出异常/没有最终结果 | 检查 claude 版本是否支持 `--output-format stream-json --verbose`；可临时 `CLAUDE_STREAM_PROGRESS=false` |
| 机器人记不住前文 | 确认 `CLAUDE_SESSION_MEMORY=true`；是否发过 `/new`；日志里看 `resume=<id>` 是否出现 |
| `/remember` 报“超过上限” | 清理 `run/session-memory/<chat_id>.md` 或调大 `CLAUDE_MEMORY_MAX_CHARS` |
| `/model` 切换后任务报错 | 网关未启用该模型；用 `/model reset` 恢复默认 |
| 回复开头提示“原会话已失效” | 原 session 文件被清理/不存在，已自动新开；可忽略，或 `/new` 主动重置 |
| 命令被 `Blocked by non-destructive guard` | 删除/格式化命令被拦截；看 `logs/guard.log`；让用户手动删除，或改用创建/追加的命令 |
| 命令被 guard 提示“路径不在当前会话允许的目录内” | 该路径不在当前 chat 绑定的 workdir/add-dir 里；让管理员 `/dir` 绑定或改静态配置 |
| `docker` 报 permission denied | 确认 ubuntu 在 docker 组（`id | grep docker`）；不要用 sudo |
| `CLAUDE_READ_DIRS` 报配置错误 | 目录必须存在，且在 `/data` 或 `~/.claude/projects` 下 |
| `Failed to authenticate` / `403 模型未启用` | 没有持久登录或模型不对：执行 `./capture-claude-env.sh` 写入认证变量，保留网关启用的 `ANTHROPIC_MODEL` |
| 发消息报错 | 检查 `im:message:send_as_bot` 权限；日志里有飞书返回的 code/msg |
| 出网问题 | `curl -I https://open.feishu.cn/`、`curl -I https://msg-frontier.feishu.cn/`，TLS 握手成功即通（404 正常） |

## 8. 安全建议

- 务必配置 `ALLOWED_OPEN_IDS`，否则任何能给机器人发消息的人都能在服务器上驱动 claude / docker。
- `ADMIN_OPEN_IDS` 只放可信用户：他们能用 `/dir` 改变当前 chat 的可访问目录。
- 绑定目录必须在 `/data` 下；不要把 `/data` 根目录或 `claude-bot` 自身目录绑定给普通用户。
- `.env` 同时含飞书 App Secret 和（如果执行了采集脚本）Anthropic 认证 token，权限保持 600，定期轮换。
- `/remember` 的会话记忆只注入当前 chat，并可能出现在回复里；不要记密码/token。全局运行规则 `run/MEMORY.md` 不通过命令暴露，管理员可直接编辑。
- Bash/Docker 已启用：guard 只拦截明显的删除/格式化命令，训练脚本或任意程序仍可能删除文件；务必只让可信用户使用。
- 不要使用 `--dangerously-skip-permissions`；不要把 `.env`/密钥挂进容器，不要让 agent 挂载宿主 `/`。
- 需要更强隔离时，把训练任务放进只挂载必要目录的容器，并限制容器能力。

## 9. 开机自启（可选）

默认用 nohup，不写系统目录。若需要 systemd（会往 `/etc` 写文件，超出自限定目录）：

```bash
sudo cp /data/tenan/claude-bot/deploy/claude-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now claude-bot
sudo journalctl -u claude-bot -f
```

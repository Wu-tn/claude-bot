# claude-bot（飞书 Claude 机器人，长连接模式）

飞书自建应用通过 WebSocket 长连接接收消息 → 在本机以**受限模式**运行 `claude -p` → 把结果发回飞书。

- 不需要公网 IP、不需要任何入站端口；只需能出网访问 `open.feishu.cn` 和 `msg-frontier.feishu.cn` 的 443。
- 所有文件都在 `/data/tenan` 下；不安装系统包、不写系统目录。
- agent 的文件工具限制在工作目录 + 显式添加的目录内；Bash/Docker 已启用，由 `guard_bash.py` 拦截删除/格式化类命令。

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
├── run/                    # pid、sessions.json、MEMORY.md、session-memory/（700，agent 不可读）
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

- 文件工具（Read / Edit / Write / Glob / Grep）只能访问 **工作目录** 和 `CLAUDE_ADD_DIRS` 列出的目录；
- WebFetch / WebSearch 禁用；`--strict-mcp-config` 不加载 MCP；`--disable-slash-commands` 禁用技能/命令；
- 拒绝 `bypassPermissions`；
- 关闭对话记忆（`CLAUDE_SESSION_MEMORY=false`）时才加 `--no-session-persistence`；开启时用 JSON 输出 + `--resume` 续聊；
- 代码强制 `CLAUDE_WORKDIR`、`CLAUDE_ADD_DIRS` 都位于 `/data/tenan` 内；`CLAUDE_READ_DIRS` 只允许 `/data/tenan` 或 `~/.claude/projects` 下的目录。

当前配置：

- 工作目录：`/data/tenan/agent-workspace`
- `CLAUDE_ADD_DIRS=/data/tenan`：**整个 `/data/tenan` 可操作**
- `CLAUDE_PROTECT_SELF=true`：通过 `--settings` 对 `/data/tenan/claude-bot/**` 加 Read/Edit deny，机器人自己的 `.env`、日志、代码对文件工具不可读写。
- `CLAUDE_READ_DIRS=/home/ubuntu/.claude/projects/-data-tenan/memory`：Claude Code 项目记忆**只读**挂载，Read/Grep 可用，Edit/Write 被 deny。
- `CLAUDE_PERMISSION_MODE=acceptEdits`：自动允许文件编辑；Bash/Docker 由 `--settings` 显式 allow 放行。auto 模式需要 Claude Code 服务端安全分类器，本机网关（aiapi.gxatek.com）不支持，会报 "Auto mode can't check actions"，不要使用。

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

- 收到消息立即回执“收到，处理中…”，任务入队；worker 跑完 `claude -p` 后发送结果。
- 默认串行（`WORKERS=1`），避免多个 claude 同时消耗额度；队列满时回复“排队已满”。
- 按 `message_id` 去重；飞书长连接**没有离线补发**，机器人重启/断网期间的消息会丢。
- 群聊只处理带 @ 的消息；单聊直接处理。
- 只支持文本；图片/文件会提示不支持。
- 长输出按 `MAX_REPLY_CHARS` 分段，最多 `MAX_REPLY_CHUNKS` 条，超出截断。
- `CLAUDE_TIMEOUT` 超时会终止整个进程组（SIGTERM，10 秒后 SIGKILL）。

### 记忆与续聊

- **对话记忆**：按飞书 `chat_id` 保存 Claude `session_id`，后续消息自动 `--resume`，能记住这个会话之前聊过的内容。状态在 `run/sessions.json`（600，agent 不可读）。群聊共享一个会话；`WORKERS>1` 时同一个 chat 也会串行执行。
- `/new`：清空当前飞书会话的 Claude session，下一条重新开始。
- `/session`：显示当前 session ID，并给出手动恢复命令（`cd /data/tenan/agent-workspace && claude --resume <id>`）。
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
| `--check` 报配置错误 | 按提示补 `.env`；`CLAUDE_ADD_DIRS` 必须在 `/data/tenan` 内且存在 |
| 启动即退出，日志有 `connect failed` / auth | App ID/Secret 错误、应用未发布、事件订阅方式不是“长连接” |
| 连上了但收不到消息 | 没订阅 `im.message.receive_v1`、权限没开、版本没发布、群里没 @、机器人没进群 |
| 回复“你没有使用权限” | 把回复里的 open_id 加入 `ALLOWED_OPEN_IDS` 后重启 |
| 卡在“处理中…”很久 | 看 `logs/bot.log` 的 `claude 开始/结束`；调大 `CLAUDE_TIMEOUT`；检查 claude 登录状态 |
| 机器人记不住前文 | 确认 `CLAUDE_SESSION_MEMORY=true`；是否发过 `/new`；日志里看 `resume=<id>` 是否出现 |
| `/remember` 报“超过上限” | 清理 `run/session-memory/<chat_id>.md` 或调大 `CLAUDE_MEMORY_MAX_CHARS` |
| `/model` 切换后任务报错 | 网关未启用该模型；用 `/model reset` 恢复默认 |
| 回复开头提示“原会话已失效” | 原 session 文件被清理/不存在，已自动新开；可忽略，或 `/new` 主动重置 |
| 命令被 `Blocked by non-destructive guard` | 删除/格式化命令被拦截；看 `logs/guard.log`；让用户手动删除，或改用创建/追加的命令 |
| `docker` 报 permission denied | 确认 ubuntu 在 docker 组（`id | grep docker`）；不要用 sudo |
| `CLAUDE_READ_DIRS` 报配置错误 | 目录必须存在，且在 `/data/tenan` 或 `~/.claude/projects` 下 |
| `Failed to authenticate` / `403 模型未启用` | 没有持久登录或模型不对：执行 `./capture-claude-env.sh` 写入认证变量，保留网关启用的 `ANTHROPIC_MODEL` |
| 发消息报错 | 检查 `im:message:send_as_bot` 权限；日志里有飞书返回的 code/msg |
| 出网问题 | `curl -I https://open.feishu.cn/`、`curl -I https://msg-frontier.feishu.cn/`，TLS 握手成功即通（404 正常） |

## 8. 安全建议

- 务必配置 `ALLOWED_OPEN_IDS`，否则任何能给机器人发消息的人都能在服务器上驱动 claude / docker。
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

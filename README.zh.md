<div align="center">

# CC Bridge

将 KiraAI 连接到本地 Codex 和 Claude Code。

[English](README.md) | 简体中文

</div>

CC Bridge 1.1 提供复用宿主鉴权的任务面板，保留 `run_codex(task)` / `run_claude_code(task)` 异步提交与完成通知，不修改 KiraAI，不增加运行时依赖。

## 环境与兼容性

- Python 3.10+，支持 Windows、Linux 和 macOS。插件不要求安装 Git。
- KiraAI 需要提供 `register.page`、`register.api`、`PluginPage`、`PageMenu` 和 `ctx.get_plugin_data_dir()`；接口按 KiraAI v3.4.0 源码核对，缺少接口的旧版不支持。
- 本机已经安装并登录 Codex / Claude Code。Codex 需支持 `exec --json`、`exec resume <UUID>` 和 `thread.started` 事件；Claude Code 需支持 `-p --output-format stream-json --verbose`、`--resume <UUID>`、`--tools` 和 `session_id` 事件。
- 测试使用模拟 CLI 子进程及命令契约检查，**没有调用真实模型，也没有完成运行中的 KiraAI 浏览器联调**。CLI 版本存在差异，开启写权限前先验证无害任务及其续接。

参考 [Codex 非交互文档](https://developers.openai.com/codex/noninteractive) 和 [Claude Code CLI 文档](https://code.claude.com/docs/en/cli-reference)。

## 配置与 1.0 迁移

在 **插件 → CC Bridge** 配置：

| 配置 | 说明 |
| --- | --- |
| `allowed_sessions` | 可信聊天 ID，格式 `<adapter>:<gm/dm>:<session_id>`；默认空列表拒绝所有会话。`*` 仅用于完全可信环境。WebUI 同样检查白名单。 |
| `allow_custom_workspace` | 默认开启，允许可信聊天和面板指定目录。关闭后仅使用 KiraAI 当前会话目录。 |
| `timeout_seconds` | 单任务总时限，不含排队时间；默认 300，最高 3600 秒。 |
| `max_turns` | Claude Code 工具轮次上限；默认 8，最高 50。 |
| `max_output_chars` | 完成通知和状态查询的结果字数上限，默认 12000，最高 50000。超限时附截断提示。 |

Codex 默认 `read-only`，只接受 `read-only` / `workspace-write`；Claude Code 默认 `plan`，只接受 `plan` / `acceptEdits`。Claude 默认工具与预批准工具均为 `Read,Glob,Grep`；配置的 `allowed_tools` 现在也限制 `--tools`，空列表禁用工具。只为可信会话开放编辑或 Shell 工具。本地 CLI 配置、凭据、hooks、MCP 集成仍由管理员管理，需要可信。

**持久化变化：**移除了 ephemeral / no-session-persistence，以支持按明确 UUID 续接。CLI 原生会话记录由 CLI 自行存储和保留，位于插件状态之外，可能包含原始提示和秘密。按聊天、解析后的工作目录、代理和对应 CLI 可执行文件区分对话。修改超时、白名单或其他代理配置不会重置对话。

## 工作目录与并发

工具和面板共用 KiraAI 的目录规则。省略 `workspace` 或留空使用 `data/workspaces/` 下的当前会话目录。`backend` 相对于该目录，`data/projects/demo` 相对于 KiraAI 数据目录，绝对路径直接指定项目。执行时自动创建缺失目录，禁止文件系统根目录。只向可信聊天开放自定义目录，CLI 权限决定可访问的文件范围。

同一聊天和目录内按提交顺序运行。不同聊天或不同目录可以并行。不同聊天选择相同目录时可能同时写入文件，请避免冲突。工具示例为 `run_codex(task="检查接口", workspace="backend")`，后续调用请指定同一目录。

## 使用面板

打开 KiraAI 侧栏的 **CC 任务面板**。页面与全部 API 使用宿主默认 JWT / 会话 Cookie 鉴权，没有额外插件口令、URL 凭据或公开流。面板面向**管理员/操作员**，宿主管理员可查看白名单内的所有聊天，并不提供多租户用户隔离授权。

1. 选择或输入允许使用的 KiraAI 会话 ID，选择 Codex 或 Claude Code。
2. 点击**新会话**开始独立对话，首次发送时生成持久化的对话 ID。
3. 点击任意历史对话，恢复对应的执行器、工作目录和草稿。重启后仍可续接该对话上次成功建立的 CLI 线程。首轮失败可在原对话重试。更换执行器或目录时请点击**新会话**。
4. **主动中断并清空队列**会终止 CLI 进程树并取消该聊天在此目录的待执行指令。失败、超时也会清空队列。取消不回滚已产生的文件修改，请审阅后再明确提交。

点击历史对话上的垃圾桶按钮，可删除该对话在 CC Bridge 中的消息及会话关联。运行中或排队中的对话不能删除。勾选可选项后，还会通过 `codex delete --force` 永久删除关联的 Codex 本地会话，或删除 Claude Code 在 `projects` 下的聊天正文文件，包括已记录的失败尝试。CLI 删除可能部分成功，失败时 CC Bridge 会保留该对话。备份、日志和远端历史不在删除范围内。

面板通过 WebSocket `/ws/plugin/kira-ai-plugin-cc-bridge/tasks` 校验宿主会话 Cookie。连接或重连时接收一次任务摘要（每条指令最多 160 个字符），之后只推送变更和移除的任务。选中任务后接收完整指令和保留的消息，后续按序号推送新增消息。`first_seq` 表示最早保留的消息序号，`final_seq` 标识最终答复，无需重发正文。反向代理需支持 WebSocket 升级。插件不比较 Origin 和 Host。增量粒度为 CLI 助手消息事件，不是逐 token；不展示工具参数、推理事件或原始 stderr。CLI 没有输出时仍可能正在运行。没有交互终端、审批弹窗、自动提交或自动回滚。

新增 LLM 原生工具：`coding_task_status()` 仅查询当前聊天；`append_coding_task(agent, instruction, workspace="")` 明确排队/续接；`cancel_coding_task(workspace="")` 仅中断当前聊天在指定目录的任务。原提交工具仍拒绝相同聊天与目录内第二个运行任务，不会悄悄排队。完成、失败、超时及运行中取消的任务向原聊天发送限量通知；执行前取消的排队任务不分别发通知。通知最多等待 5 秒，失败不重放，重启也不补发。

调度器只保留排队和运行中的任务，历史按需从 SQLite 读取。WebSocket 首次发送 snapshot，后续通过 task、messages 和 removed 事件更新任务、追加消息和移除历史。选中任务后返回 detail，任务不存在或不可见时返回 missing。

## API 与安全边界

面板显示失败类别和可用的退出码。KiraAI 日志会记录 CLI 诊断、CLI 错误事件及异常详情，可能包含凭据和私有路径。请限制日志访问权限，并在分享前检查内容。

排队时间不计入超时。失败或中断只清空当前聊天在此目录的队列。

前缀 `/api/plugin/kira-ai-plugin-cc-bridge`，全部要求宿主鉴权：

| 方法与路径 | 行为 |
| --- | --- |
| `POST /conversations/{conversation_id}/delete` | 传入 `sid`、最新任务 ID `last_id` 和可选的 `native`（默认为 `false`）。 |
| `POST /tasks` | `{"sid":"qq:dm:1","agent":"codex","instruction":"...","workspace":"","queue":false,"new_session":false}` 返回任务 ID、`conversation_id`、排队状态和工作目录。传入 `conversation_id` 续接指定对话。省略时默认选择同一聊天、目录、执行器和可执行文件下最近使用的对话。传入 `new_session=true` 可新建对话，不能同时指定对话 ID。 |
| `POST /tasks/{id}/cancel` | 停止对应聊天在此目录的运行任务并清空队列，已结束 ID 返回 409。 |

任务历史和 CLI 会话 ID 保存在插件数据目录的 `conversations.sqlite3` 中。`messages` 表按任务和序号记录可见助手消息，成功时将最后一条标为最终答复。失败和取消原因记录在任务上。历史达到上限后优先移除最早结束的任务。面板不扫描工作目录中的文件。待执行原始提示仅放内存，不由插件持久化；历史中保存经过脱敏的指令、输出和结果。脱敏无法识别所有秘密，请勿提交凭据；工作区和 CLI 原生会话记录不经过脱敏。输出按纯文本渲染，不执行 HTML。

每条指令最多 16000 字符，同一聊天与目录最多 9 个运行或排队任务，全局最多 32 个。历史保留 100 条，淘汰历史不影响 CLI 续接。每个任务在 100000 字符内保留最近 1000 条消息，单条最多 50000 字符。面板会提示历史省略或内容截断。单个 JSONL 事件超过 8 MiB 时任务明确报错。CLI 原生会话记录由管理员另行管理。

取消、超时或卸载插件时，Windows 使用 `taskkill /T /F`，Linux 和 macOS 向进程组发送 SIGTERM，两秒后仍未退出则发送 SIGKILL。脱离进程组、Windows 上 CLI 已先行退出或宿主崩溃时，子进程可能继续运行。重启时未完成的任务标为 interrupted，不会重放。未保存的输出可能丢失，已写入的文件不会回滚。仅授权可信会话，并检查 CLI 权限和工作目录中的敏感文件。

## 开发验证

没有 npm 依赖或新增运行时依赖。前端使用 HTML/CSS、独立 ES 模块及中英双语文案；测试工具使用国内 Python 源：

```bash
python3 -m venv .venv
.venv/bin/pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements-dev.txt
.venv/bin/ruff format --check .
.venv/bin/ruff check .
.venv/bin/pytest -q
node --test tests/web.test.mjs
```

前端测试需要 Node.js 18+。如以后增加 npm 依赖，按 KiraAI 仓库规则使用官方源 `https://registry.npmjs.org/`。

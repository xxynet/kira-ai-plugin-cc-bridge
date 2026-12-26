<div align="center">

# CC Bridge

将 KiraAI 连接到本地 Codex 和 Claude Code。

[English](README.md) | 简体中文

</div>

CC Bridge 1.1 提供复用宿主鉴权的任务面板，保留 `run_codex(task)` / `run_claude_code(task)` 异步提交与完成通知，不修改 KiraAI，不增加运行时依赖。

## 环境与兼容性

- Python 3.10+、Git、POSIX 环境（Linux/macOS）。Windows 会拒绝执行，避免留下无法管理的后代进程。
- KiraAI 需要提供 `register.page`、`register.api`、`PluginPage`、`PageMenu` 和 `ctx.get_plugin_data_dir()`；接口按 KiraAI v3.4.0 源码核对，缺少接口的旧版不支持。
- 本机已经安装并登录 Codex / Claude Code。Codex 需支持 `exec --json`、`exec resume <UUID>` 和 `thread.started` 事件；Claude Code 需支持 `-p --output-format stream-json --verbose`、`--resume <UUID>`、`--tools` 和 `session_id` 事件。
- 测试使用模拟 CLI 子进程及命令契约检查，**没有调用真实模型，也没有完成运行中的 KiraAI 浏览器联调**。CLI 版本存在差异，开启写权限前先验证无害任务及其续接。

参考 [Codex 非交互文档](https://developers.openai.com/codex/noninteractive) 和 [Claude Code CLI 文档](https://code.claude.com/docs/en/cli-reference)。

## 配置与 1.0 迁移

在 **插件 → CC Bridge** 配置：

| 配置 | 说明 |
| --- | --- |
| `allowed_sessions` | 可信聊天 ID，格式 `<adapter>:<gm/dm>:<session_id>`；默认空列表拒绝所有会话。`*` 仅用于完全可信环境。WebUI 同样检查白名单。 |
| `workspace_path` | **行为变更：**现在是本地 Git 仓库种子，不直接在此执行。每个聊天在 `ctx.get_plugin_data_dir()/workspaces/` 独立克隆已提交的 HEAD。不复制未提交/未跟踪文件或子模块内容，不支持普通非 Git 目录，不会自动推送或写回源仓库。 |
| `timeout_seconds` | 单任务总时限，含工作区准备；默认 300，最高 3600 秒。 |
| `max_turns` | Claude Code 工具轮次上限；默认 8，最高 50。 |
| `max_output_chars` | 完成通知字数上限；默认 12000，最高 50000。 |

Codex 默认 `read-only`，只接受 `read-only` / `workspace-write`；Claude Code 默认 `plan`，只接受 `plan` / `acceptEdits`。Claude 默认工具与预批准工具均为 `Read,Glob,Grep`；配置的 `allowed_tools` 现在也限制 `--tools`，空列表禁用工具。只为可信会话开放编辑或 Shell 工具。本地 CLI 配置、凭据、hooks、MCP 集成仍由管理员管理，需要可信。

**持久化变化：**移除了 ephemeral / no-session-persistence，以支持按明确 UUID 续接。CLI 原生会话记录由 CLI 自行存储和保留，位于插件状态之外，可能包含原始提示和秘密。配置变化后使用新的 CLI 对话；种子路径变化后使用新的隔离工作区。已创建的克隆不会自动追踪种子 HEAD。修改需要管理员从隔离克隆中手动审阅和导出。删除插件数据或归档工作区前请停用插件。

## 使用面板

打开 KiraAI 侧栏的 **CC 任务面板**。页面与全部 API 使用宿主默认 JWT / 会话 Cookie 鉴权，没有额外插件口令、URL 凭据或公开流。面板面向**管理员/操作员**，宿主管理员可查看白名单内的所有聊天，并不提供多租户用户隔离授权。

1. 选择或输入白名单内的 KiraAI 会话 ID，并选择代理。使用 `*` 时需要明确输入目标聊天 ID。
2. 提交指令后，在左侧查看任务历史；选择任务，在右侧查看状态、增量助手输出和本任务差异。
3. 运行中追加表示**排队开启下一轮**：仅在当前任务成功后，按同一代理的明确 CLI 会话 UUID 续接，不改变当前轮次，也不向运行中的 stdin 注入。运行或排队时切换代理会被拒绝。空闲提交会续接该聊天对应代理的会话，不使用 `--last` 或全局“继续”。已完成任务没有返回有效会话 ID 时拒绝隐式创建新会话。
4. **主动中断并清空队列**会终止进程组并取消该聊天的待执行指令。失败、超时也会清空队列。取消不回滚已产生的文件修改，请审阅后再明确提交。

界面每秒按字符偏移查询输出，偏移单位为 Python Unicode 码点，支持中文和 emoji。增量粒度为 CLI 助手消息事件，不是逐 token；不展示工具参数、推理事件或原始 stderr。CLI 没有输出时仍可能正在运行。任务停止后，按任务执行前后的文本快照计算差异，失败或取消的任务也保留差异，不混入之前轮次的修改。没有交互终端、审批弹窗、自动提交或自动应用到源仓库。

新增 LLM 原生工具：`coding_task_status()` 仅查询当前聊天；`append_coding_task(agent, instruction)` 明确排队/续接；`cancel_coding_task()` 仅中断当前聊天。原提交工具仍拒绝同会话第二个运行任务，不会悄悄排队。完成、失败、超时及运行中取消的任务向原聊天发送限量通知；执行前取消的排队任务不分别发通知。通知最多等待 5 秒，失败不重放，重启也不补发。

## API 与安全边界

面板显示失败类别和可用的退出码。KiraAI 日志会记录 Git 和 CLI 诊断、CLI 错误事件及异常详情，可能包含凭据和私有路径。请限制日志访问权限，并在分享前检查内容。差异预览超过 10 秒会停止等待，不影响任务结果。

插件使用克隆前会检查 Git 索引是否存在及 HEAD 是否指向有效提交。已有目录无效时会保留现场。请先停用插件并检查本地改动，再归档该目录并重试。

前缀 `/api/plugin/kira-ai-plugin-cc-bridge`，全部要求宿主鉴权：

| 方法与路径 | 行为 |
| --- | --- |
| `GET /tasks` | 有限历史元数据及允许会话，不含输出与差异。 |
| `GET /tasks/{id}?offset=0` | 任务详情与输出后缀；`offset` 是下一次查询游标，`start` 是截断到有效范围后的请求游标。未知或不允许的任务返回 404。 |
| `POST /tasks` | JSON `{sid, agent, instruction, queue: false}`；queue 必须是布尔值，返回任务 ID、排队状态与排队语义。 |
| `POST /tasks/{id}/cancel` | 停止对应聊天的运行任务并清空队列，已结束 ID 返回 409。 |

插件运行数据全部位于 `ctx.get_plugin_data_dir()`。待执行原始提示仅放内存，不由插件持久化；历史中保存经过脱敏的指令、输出、结果和差异。脱敏无法识别所有秘密，请勿提交凭据；工作区和 CLI 原生会话记录不经过脱敏。输出按纯文本渲染，不执行 HTML。

限制：指令 16000 字符；每聊天一个执行任务及最多八个后续排队任务；全局最多 32 个待执行/运行任务；最多 100 个会话和 100 条历史。输出、差异各最多 50000 字符。超过 64 KiB 的 JSONL 行丢弃，异常/未知事件忽略。状态文件最多 32 MB，超限淘汰最早的已结束任务。差异快照最多 200 个 UTF-8 文本文件、每个 128 KB、总计 2 MB，最多扫描 2000 个目录；省略符号链接、凭据类文件名、二进制、`.git`、`node_modules`、`.venv` 和缓存。这是审阅预览，不能作为完整补丁导出。克隆和 CLI 原生会话的磁盘占用需要管理员管理，历史上限不限制工作区大小。

正常关闭会取消任务和进程组。父进程突然退出时，POSIX 守护进程终止 CLI 进程组；下次初始化将原排队/运行状态标记为 `interrupted`，不自动重放提示，不根据旧状态中的 PID 杀进程。突然退出前尚未落盘的输出/差异可能丢失，部分文件修改仍保留在隔离工作区供人工检查。主动创建独立进程会话的后代无法由此进程组守护管理。目录隔离不是操作系统安全边界，仍依赖 CLI 沙箱/权限和可信本地配置。处理不可信代码时使用容器或独立系统身份，并将秘密和其他项目放在种子目录之外。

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

<div align="center">

# CC 桥接

将 KiraAI 连接到本地 Codex 与 Claude Code 代理。

[English](README.md) | 简体中文

</div>

`kira-ai-plugin-cc-bridge` 用于调用本机已安装的 Codex 与 Claude Code CLI。两个代理均以非交互模式运行，并在完成后把最终结果作为通知事件回传给 KiraAI。

## 环境要求

- 已启用此内置插件的 KiraAI。
- 已在本机完成认证的 `codex` CLI，用于执行 Codex 任务。
- 已在本机完成认证的 `claude` CLI，用于执行 Claude Code 任务。
- KiraAI 所需的 Python 3.10 或更高版本。

插件以参数数组调用可执行文件，不会调用 shell，也不会在插件配置中保存 API Key。

## 配置

在 WebUI 的 **插件 → CC Bridge** 中配置以下项目。

| 字段 | 是否必填 | 说明 |
| --- | --- | --- |
| `allowed_sessions` | 是 | 允许启动本地代理任务的会话，格式为 `<adapter>:<gm/dm>:<session_id>`。`*` 会允许所有会话，仅应在完全可信的环境中使用。 |
| `workspace_path` | 是 | 两个代理的工作目录。`data/...` 会解析到 KiraAI 数据目录下；也可以填写绝对项目路径。 |
| `max_turns` | 否 | Claude Code 单次任务允许的最大代理轮次。 |
| `timeout_seconds` | 否 | 单个任务的最长运行时间。 |
| `max_output_chars` | 否 | 完成通知中保留的最终结果最大长度。 |

Codex 默认使用 `read-only` 沙箱。只有在会话和工作目录均可信时，才应改为 `workspace-write`。Claude Code 默认采用 `plan` 模式，且只预先批准 `Read`、`Glob` 与 `Grep`。若要允许修改文件，请选择 `acceptEdits` 并显式添加实际需要的工具。

## 使用方式

当用户明确提出代码任务时，由 KiraAI 的主 LLM 调用插件工具。每次工具调用会立即返回任务 ID。代理在后台运行，不会阻塞 KiraAI 的消息处理循环。每个聊天会话同时只能运行一个任务。

插件还会向 KiraAI 的主 LLM 注册两个工具：

- `run_codex(task)`
- `run_claude_code(task)`

工具调用只会提交后台任务。任务完成、失败或超时后，CC Bridge 会向对应会话发送 `publish_notice` 事件。KiraAI 随后会按正常 LLM 消息流程处理该通知，并将结果回复给用户。

## 执行方式

Codex 的等效命令：

```text
codex exec --json --ephemeral --skip-git-repo-check --sandbox <read-only|workspace-write> <task>
```

Claude Code 的等效命令：

```text
claude -p --output-format stream-json --verbose --no-session-persistence --max-turns <n> --permission-mode <plan|acceptEdits>
```

两个命令都会输出 JSON Lines。CC Bridge 解析最终响应，并按 `max_output_chars` 截断。`--ephemeral` 与 `--no-session-persistence` 可避免聊天任务写入本地代理会话历史。

## 安全注意事项

- 仅授权可信会话。已启用的代码代理可以读取工作目录；在写入模式下还可以修改其中的文件。
- 工作目录应保持尽可能小，不要使用文件系统根目录或包含无关敏感信息的目录。
- 不要对不可信聊天启用写入权限或支持 Shell 的 Claude 工具。
- 插件关闭或重载时，会取消未完成的后台任务并终止其子进程。

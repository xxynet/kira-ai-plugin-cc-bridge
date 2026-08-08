<div align="center">

# CC Bridge

Bridge KiraAI to local Codex and Claude Code agents.

English | [简体中文](README.zh.md)

</div>

`kira-ai-plugin-cc-bridge` connects KiraAI to locally installed Codex and Claude Code CLIs. It runs both agents in non-interactive mode and returns their final output to KiraAI as a notice event.

## Requirements

- KiraAI with this built-in plugin enabled.
- A locally authenticated `codex` CLI for Codex tasks.
- A locally authenticated `claude` CLI for Claude Code tasks.
- Python 3.10 or later, as required by KiraAI.

The plugin invokes the configured executables by argument array. It does not invoke a shell and does not store API keys in the plugin configuration.

## Configuration

Open **Plugins → CC Bridge** in the WebUI and configure the following fields.

| Field | Required | Description |
| --- | --- | --- |
| `allowed_sessions` | Yes | Sessions allowed to start local agent tasks. Use `<adapter>:<gm/dm>:<session_id>`. `*` allows every session and should only be used in a fully trusted environment. |
| `workspace_path` | Yes | The working directory supplied to both agents. `data/...` is resolved below KiraAI's data directory; an absolute project path can also be supplied. |
| `max_turns` | No | Maximum agentic turns for a Claude Code task. |
| `timeout_seconds` | No | Maximum task runtime. |
| `max_output_chars` | No | Maximum final-result length included in the completion notice. |

Codex defaults to a `read-only` sandbox. Change its sandbox to `workspace-write` only when the configured session and workspace are trusted. Claude Code defaults to `plan` mode with only `Read`, `Glob`, and `Grep` pre-approved. To allow editing, select `acceptEdits` and explicitly add only the required tools.

## Usage

When a user explicitly requests a coding task, the primary KiraAI LLM invokes the plugin tools. Each tool call immediately returns a task ID. The agent runs in the background, so it does not block KiraAI's message-processing loop. One task may run per chat session at a time.

The plugin also registers two tools for KiraAI's primary LLM:

- `run_codex(task)`
- `run_claude_code(task)`

Tool calls only submit a background task. When the task finishes, fails, or times out, CC Bridge sends a `publish_notice` event to that session. KiraAI then routes the notice through its normal LLM flow, allowing the assistant to present the result to the user.

## Execution details

Codex runs with a command equivalent to:

```text
codex exec --json --ephemeral --skip-git-repo-check --sandbox <read-only|workspace-write> <task>
```

Claude Code runs with a command equivalent to:

```text
claude -p --output-format stream-json --verbose --no-session-persistence --max-turns <n> --permission-mode <plan|acceptEdits>
```

Both commands emit JSON Lines output. CC Bridge parses their final response and truncates it according to `max_output_chars`. It uses ephemeral/no-session-persistence options so chat tasks are not added to the local agent session history.

## Safety notes

- Allow only trusted sessions. An enabled coding agent can inspect, and when configured, modify the selected workspace.
- Keep the workspace path narrow. Do not use a filesystem root or a directory containing unrelated secrets.
- Do not enable write access or shell-capable Claude tools for untrusted chats.
- The plugin cancels outstanding background tasks during shutdown or plugin reload and terminates their child processes.

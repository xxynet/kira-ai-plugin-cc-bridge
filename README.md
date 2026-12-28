<div align="center">

# CC Bridge

Bridge KiraAI to local Codex and Claude Code agents.

English | [简体中文](README.zh.md)

</div>

CC Bridge 1.1 adds an authenticated task panel while preserving asynchronous `run_codex(task)` / `run_claude_code(task)` submissions and completion notices. No KiraAI changes or additional runtime dependencies are needed.

## Requirements and compatibility

- Python 3.10+ on Windows, Linux or macOS. The plugin does not require Git.
- KiraAI with `register.page`, `register.api`, `PluginPage`, `PageMenu`, and `ctx.get_plugin_data_dir()`. Interfaces were inspected against KiraAI v3.4.0. Older hosts missing those interfaces are unsupported.
- Locally installed and authenticated Codex / Claude Code CLI. Codex must support `exec --json`, `exec resume <UUID>` and `thread.started` events. Claude Code must support `-p --output-format stream-json --verbose`, `--resume <UUID>`, `--tools`, and `session_id` events.
- CLI compatibility is covered with fixture processes and command contract tests. Real provider calls and a complete running KiraAI browser session have **not** been tested. CLI versions vary; verify a harmless task and its follow-up locally before granting write access.

See the official [Codex non-interactive documentation](https://developers.openai.com/codex/noninteractive) and [Claude Code CLI reference](https://code.claude.com/docs/en/cli-reference).

## Configure and migrate from 1.0

In **Plugins → CC Bridge**, configure:

| Field | Meaning |
| --- | --- |
| `allowed_sessions` | Trusted chat IDs (`<adapter>:<gm/dm>:<session_id>`). Default empty denies all. `*` is for fully trusted deployments only. The WebUI also enforces this list. |
| `allow_custom_workspace` | Enabled by default. Turn off to restrict tasks to the default KiraAI chat directory. |
| `timeout_seconds` | Per-task deadline excluding queue time (default 300, cap 3600 seconds). |
| `max_turns` | Claude Code tool-turn cap (default 8, cap 50). |
| `max_output_chars` | Character limit for completion notices and status results (default 12000, maximum 50000). Longer replies include a truncation marker. |

Codex remains `read-only` by default; only `read-only` and `workspace-write` are accepted. Claude Code remains `plan` by default; only `plan` and `acceptEdits` are accepted. Claude's default exposed and pre-approved tools are `Read,Glob,Grep`; configured `allowed_tools` now also restricts `--tools`, and an empty list disables tools. Grant editing/shell capabilities only to trusted chats. CLI configurations, credentials, hooks, and local MCP integrations remain administrator-managed and must be trusted.

**Persistence change:** ephemeral/no-session-persistence flags are removed so explicit CLI-session continuation works. Native CLI transcripts follow each CLI's own storage and retention settings, outside plugin state; they can contain original prompts and secrets. Each chat, resolved directory, agent and configured executable has its own CLI session. Timeout, allowlist and unrelated agent changes preserve it.

## Workspaces and concurrency

Tools and the panel use KiraAI workspace rules. Omit `workspace` or leave it blank for the chat directory under `data/workspaces/`. `backend` is relative to that directory, `data/projects/demo` refers to the KiraAI data directory and absolute paths select projects directly. Missing directories are created on execution. Filesystem roots are rejected. Allow custom paths only for trusted chats. CLI permissions control file access.

Tasks in one chat and directory run in submission order. Different chats or directories can run concurrently. Two chats can write to the same project, so avoid conflicting edits. For example, use `run_codex(task="Check the API", workspace="backend")` and specify the same directory on follow-ups.

## Task panel

Open **CC Tasks** in the KiraAI sidebar. The page and all API endpoints use the host's default JWT/session-cookie authentication. There is no plugin token, credential in a URL, public stream, or additional login. The panel is an **administrator/operator** interface: authenticated host administrators can inspect all allowlisted chats. It does not provide per-user tenant authorization.

1. Select or enter an allowed KiraAI session ID and choose Codex or Claude Code.
2. Choose **New chat** to start a separate conversation. The first submission creates a persistent conversation ID.
3. Select any conversation to restore its agent, directory and draft. Each conversation resumes its own successful CLI thread, even after a restart. If the first attempt failed, retry in the same conversation. Choose **New chat** to change agents or directories.
4. **Interrupt and clear queue** stops the CLI process tree and cancels pending instructions for that chat and workspace. Failure and timeout also cancel its queue. Review partial edits before explicitly submitting again; cancellation does not roll back files.

Use the trash button on a conversation to delete its CC Bridge messages and session mapping. Running or queued conversations cannot be deleted. The optional checkbox also permanently deletes linked local Codex sessions via `codex delete --force` or Claude Code chat transcripts under `projects`. This includes recorded failed attempts. CLI deletion can partially succeed. If it fails, the conversation remains in CC Bridge. This does not erase backups, logs, or remote history.

The WebSocket at `/ws/plugin/kira-ai-plugin-cc-bridge/tasks` validates the host session cookie. It sends one snapshot with 160-character previews on connect or reconnect, then changed tasks and removals. Selecting a task loads its instruction and retained messages. Updates contain only new messages in sequence order. `first_seq` identifies the oldest retained message and `final_seq` marks the final reply without retransmitting it. Reverse proxies must support WebSocket upgrades. The plugin does not compare Origin with Host. Updates follow CLI assistant-message events, not token-level streaming. Tool arguments, reasoning events, and raw stderr are excluded. A silent CLI can remain “running” without output. There is no interactive terminal, approval prompt UI, automatic commit or rollback.

Additional LLM-native tools: `coding_task_status()` queries only the caller's chat; `append_coding_task(agent, instruction, workspace="")` explicitly queues/resumes; `cancel_coding_task(workspace="")` cancels only that chat and workspace. The original submit tools still reject a second task in the same chat and directory rather than silently enqueueing. Completed, failed, timed-out and running-cancelled tasks publish a bounded completion notice to the original chat. Queued tasks cancelled before execution do not publish separate notices. Notice delivery is best effort (5-second limit), without replay after restart.

Task history is read from SQLite on demand. Only queued and running tasks stay in the scheduler. The WebSocket sends a snapshot followed by task, messages and removed events. Selecting a task returns detail or missing.

## API and state

The panel shows failure categories and available exit codes. KiraAI logs include CLI diagnostics, CLI error events and exception details. They can contain credentials and private paths. Restrict log access and review logs before sharing.

Waiting in the queue does not count toward the timeout. Failure or interruption clears only the queue for this chat and workspace.

Under `/api/plugin/kira-ai-plugin-cc-bridge` (host authentication required):

| Method / path | Behavior |
| --- | --- |
| `POST /conversations/{conversation_id}/delete` | Send `sid`, the latest task ID as `last_id`, and optional `native` (default `false`). |
| `POST /tasks` | `{"sid":"qq:dm:1","agent":"codex","instruction":"...","workspace":"","queue":false,"new_session":false}` Returns the task ID, `conversation_id`, queued status and workspace. Pass `conversation_id` to continue a specific conversation. Without it, the most recently used conversation for the chat, directory, agent and executable is selected unless `new_session=true`. Do not combine an ID with `new_session=true`. |
| `POST /tasks/{id}/cancel` | Stops the active task and clears its chat and workspace queue; completed IDs return 409. |

CC Bridge stores task history and CLI session IDs in `conversations.sqlite3` under the plugin data directory. The `messages` table stores each visible assistant message once per task and sequence. On success the last message becomes the final reply. Failure and cancellation reasons stay on the task. When history fills up, the oldest finished task is removed first. The panel does not scan workspace files. Original pending prompts are held in memory, not persisted by the plugin. History contains redacted instructions, output and results; redaction is best effort and cannot detect every possible secret. Do not submit credentials. HTML is rendered as text, never executed. Workspaces and native CLI transcripts are **not** sanitized.

Up to 16000 instruction characters, nine running or queued tasks per chat and directory, 32 globally and 100 history records. CLI sessions are independent of history eviction. Each task retains the most recent 1000 messages within 100000 characters. Individual messages are capped at 50000 characters. The panel indicates omitted history or clipped text. A JSONL event larger than 8 MiB fails the task explicitly. Native CLI transcripts are managed separately.

On cancellation, timeout or plugin shutdown, Windows uses `taskkill /T /F`. Linux and macOS send SIGTERM to the process group and escalate to SIGKILL after two seconds. Detached processes, descendants of an already exited Windows CLI or processes left by a host crash may survive. Restart marks unfinished tasks interrupted without replay. Unsaved output may be lost and edits remain on disk. Only allow trusted chats and review CLI permissions and sensitive files in the workspace.

## Development and checks

No npm packages or new runtime packages are required. Frontend assets are plain HTML/CSS and separate ES modules with Chinese/English translations. Optional test tooling uses a domestic Python index:

```bash
python3 -m venv .venv
.venv/bin/pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements-dev.txt
.venv/bin/ruff format --check .
.venv/bin/ruff check .
.venv/bin/pytest -q
node --test tests/web.test.mjs
```

Node.js 18+ is needed only for frontend tests. If npm dependencies are added later, use the official `https://registry.npmjs.org/` as required by KiraAI repository policy.

<div align="center">

# CC Bridge

Bridge KiraAI to local Codex and Claude Code agents.

English | [简体中文](README.zh.md)

</div>

CC Bridge 1.1 adds an authenticated task panel while preserving asynchronous `run_codex(task)` / `run_claude_code(task)` submissions and completion notices. No KiraAI changes or additional runtime dependencies are needed.

## Requirements and compatibility

- Python 3.10+; POSIX (Linux/macOS) execution environment with Git. Windows execution is rejected rather than leaving unmanaged descendants.
- KiraAI with `register.page`, `register.api`, `PluginPage`, `PageMenu`, and `ctx.get_plugin_data_dir()`. Interfaces were inspected against KiraAI v3.4.0. Older hosts missing those interfaces are unsupported.
- Locally installed and authenticated Codex / Claude Code CLI. Codex must support `exec --json`, `exec resume <UUID>` and `thread.started` events. Claude Code must support `-p --output-format stream-json --verbose`, `--resume <UUID>`, `--tools`, and `session_id` events.
- CLI compatibility is covered with fixture processes and command contract tests. Real provider calls and a complete running KiraAI browser session have **not** been tested. CLI versions vary; verify a harmless task and its follow-up locally before granting write access.

See the official [Codex non-interactive documentation](https://developers.openai.com/codex/noninteractive) and [Claude Code CLI reference](https://code.claude.com/docs/en/cli-reference).

## Configure and migrate from 1.0

In **Plugins → CC Bridge**, configure:

| Field | Meaning |
| --- | --- |
| `allowed_sessions` | Trusted chat IDs (`<adapter>:<gm/dm>:<session_id>`). Default empty denies all. `*` is for fully trusted deployments only. The WebUI also enforces this list. |
| `workspace_path` | **Migration:** now a local Git repository seed, rather than the execution directory. Each chat gets an independent clone of committed HEAD inside `ctx.get_plugin_data_dir()/workspaces/`. Uncommitted/untracked files and submodule contents are not copied. Non-Git directories are no longer supported. Nothing is pushed or copied back. |
| `timeout_seconds` | Per-task deadline including workspace preparation (default 300, cap 3600 seconds). |
| `max_turns` | Claude Code tool-turn cap (default 8, cap 50). |
| `max_output_chars` | Completion notice text cap (default 12000, cap 50000). |

Codex remains `read-only` by default; only `read-only` and `workspace-write` are accepted. Claude Code remains `plan` by default; only `plan` and `acceptEdits` are accepted. Claude's default exposed and pre-approved tools are `Read,Glob,Grep`; configured `allowed_tools` now also restricts `--tools`, and an empty list disables tools. Grant editing/shell capabilities only to trusted chats. CLI configurations, credentials, hooks, and local MCP integrations remain administrator-managed and must be trusted.

**Persistence change:** ephemeral/no-session-persistence flags are removed so explicit CLI-session continuation works. Native CLI transcripts follow each CLI's own storage and retention settings, outside plugin state; they can contain original prompts and secrets. Configuration changes start a new CLI conversation; a changed seed path also selects a new isolated workspace. Existing clones do not automatically follow seed HEAD updates. Review/export changes from the isolated clone manually. Stop the plugin before deleting its data or archiving workspaces.

## Task panel

Open **CC Tasks** in the KiraAI sidebar. The page and all API endpoints use the host's default JWT/session-cookie authentication. There is no plugin token, credential in a URL, public stream, or additional login. The panel is an **administrator/operator** interface: authenticated host administrators can inspect all allowlisted chats. It does not provide per-user tenant authorization.

1. Select/type an allowlisted KiraAI session ID and choose Codex or Claude Code. With `*`, type the intended chat ID explicitly.
2. Submit an instruction. History appears on the left; select a task to inspect its state, incremental assistant output, and task-specific changes on the right.
3. Submit another instruction while running to **queue a new turn**. It executes only after the active task succeeds, with the same agent and explicit CLI session UUID. It does not alter or inject stdin into the active CLI turn. Switching agents while a task/queue exists is rejected. Idle submissions resume that agent's stored conversation for the selected chat; neither CLI ever uses `--last`/global “continue”. If a completed task provided no usable session ID, continuation fails closed.
4. **Interrupt and clear queue** terminates the process group and cancels pending instructions for that chat. Failure and timeout also cancel its queue. Review partial edits before explicitly submitting again; cancellation does not roll back files.

Output is polled every second using character offsets (Python Unicode code points, including emoji). Updates follow CLI assistant-message events, not token-level streaming. Tool arguments, reasoning events, and raw stderr are excluded. A silent CLI can remain “running” without output. Changes are calculated from before/after text snapshots, including failed/cancelled tasks, after the process has stopped; they do not accumulate unrelated earlier turns. There is no interactive terminal, approval prompt UI, automatic commit, or automatic application to the seed.

Additional LLM-native tools: `coding_task_status()` queries only the caller's chat; `append_coding_task(agent, instruction)` explicitly queues/resumes; `cancel_coding_task()` cancels only that chat. The original submit tools still reject a second running task rather than silently enqueueing. Completed, failed, timed-out and running-cancelled tasks publish a bounded completion notice to the original chat. Queued tasks cancelled before execution do not publish separate notices. Notice delivery is best effort (5-second limit), without replay after restart.

## API and state

The panel shows failure categories and available exit codes. KiraAI logs include Git and CLI diagnostics, CLI error events and exception details. They can contain credentials and private paths. Restrict log access and review logs before sharing. A diff preview times out after 10 seconds without changing the task result.

The plugin checks the Git index and committed HEAD before using a clone. An invalid existing directory is left untouched. Stop the plugin and inspect the directory for local edits before archiving it and retrying.

Under `/api/plugin/kira-ai-plugin-cc-bridge` (host authentication required):

| Method / path | Behavior |
| --- | --- |
| `GET /tasks` | Bounded history metadata and allowed session IDs; excludes output/diffs. |
| `GET /tasks/{id}?offset=0` | Detail and output suffix; `offset` is the next cursor, `start` is the clamped request cursor. Unknown/denied tasks return 404. |
| `POST /tasks` | JSON `{sid, agent, instruction, queue: false}`; queue must explicitly be boolean. Returns ID, queued state and queue semantics. |
| `POST /tasks/{id}/cancel` | Stops the active task and clears its session queue; completed IDs return 409. |

Plugin runtime state lives only under `ctx.get_plugin_data_dir()`. Original pending prompts are held in memory, not persisted by the plugin. History contains redacted instructions, output, results and diffs; redaction is best effort and cannot detect every possible secret. Do not submit credentials. HTML is rendered as text, never executed. Workspaces and native CLI transcripts are **not** sanitized.

Limits: 16000 instruction characters; one executing task per chat, eight queued follow-ups; 32 pending/executing tasks globally; 100 sessions and 100 history records. Output and diffs each stop at 50000 characters. JSONL lines over 64 KiB are dropped; malformed/unknown events are ignored. State is capped at 32 MB by evicting oldest terminal records. Snapshot previews cover at most 200 UTF-8 text files, 128 KB/file and 2 MB total, scanning at most 2000 directories. Symlinks, credential-like filenames, binaries, `.git`, `node_modules`, `.venv` and caches are excluded. This is a review preview, not a complete patch/export. Disk usage of clones and native CLI transcripts is administrator-managed and is not capped by the history limit.

Shutdown cancels workers and process groups. On an abrupt parent exit, a POSIX watchdog terminates the CLI process group; persisted queued/running records become `interrupted` at the next initialization. No prompt is automatically replayed and no PID from an old state file is killed. Output/diffs not yet saved at an abrupt exit can be lost; partial files remain in the isolated workspace for manual review. Detached descendants that deliberately create their own sessions cannot be controlled by a process-group watchdog. Directory separation is not an OS security boundary; CLI sandboxing/permissions and trusted local configuration still matter. Use containers or separate OS identities for untrusted code, and keep secrets/unrelated projects outside the selected seed.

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

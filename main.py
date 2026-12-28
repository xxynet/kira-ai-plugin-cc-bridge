from __future__ import annotations

import asyncio
from pathlib import Path

from core.chat import KiraMessageBatchEvent, MessageChain
from core.chat.message_elements import Text
from core.plugin import BasePlugin, Priority, logger, on, register
from core.plugin.pages import PageMenu, PluginPage
from core.provider import LLMRequest
from core.agent.workspace import get_workspace_root, resolve_workspace_path
from core.chat.session import Session
from fastapi import HTTPException

from .dashboard import TaskPanel
from .task_messages import MESSAGE_LIMIT, NOTICE_LIMIT, task_result
from .task_stream import stream_tasks


WORKSPACE = {
    "type": "string",
    "description": "Optional workspace. Omit for the current KiraAI session directory. Relative paths use that directory, data/ uses KiraAI data, absolute paths select a project.",
}
CONVERSATION_ID = {
    "type": "string",
    "description": "Pass the exact conversation_id to resume. Omit to start a new conversation.",
}
NEW_SESSION = {
    "type": "boolean",
    "description": "Start a fresh CLI conversation in this workspace instead of resuming. Use when a previous CLI session is unavailable.",
}


class LocalCodingAgentsPlugin(BasePlugin):
    """Run locally installed coding agents with explicit workspace boundaries."""

    log = logger

    def __init__(self, ctx, cfg: dict):
        super().__init__(ctx, cfg)
        self.allowed_sessions: set[str] = set()
        self.max_turns = 8
        self.timeout_seconds = 300
        self.max_output_chars = NOTICE_LIMIT
        self.panel: TaskPanel | None = None

    async def initialize(self):
        self.allowed_sessions = {
            str(session).strip()
            for session in self.plugin_cfg.get("allowed_sessions", [])
            if str(session).strip()
        }
        self.max_turns = self._positive_int("max_turns", 8, maximum=50)
        self.timeout_seconds = self._positive_int("timeout_seconds", 300, maximum=3600)
        self.max_output_chars = self._positive_int(
            "max_output_chars", NOTICE_LIMIT, maximum=MESSAGE_LIMIT
        )
        self.panel = await asyncio.to_thread(self._load_panel)
        logger.info("CC Bridge task panel initialized")

    def _load_panel(self):
        return TaskPanel(self, Path(self.ctx.get_plugin_data_dir()))

    async def terminate(self):
        if self.panel:
            await self.panel.close()

    def _positive_int(self, key: str, default: int, *, maximum: int) -> int:
        try:
            value = int(self.plugin_cfg.get(key, default))
        except (TypeError, ValueError):
            return default
        return min(max(value, 1), maximum)

    @property
    def custom_workspaces(self):
        return self.plugin_cfg.get("allow_custom_workspace", True) is True

    def _resolve_workspace(self, sid: str, workspace: str) -> Path:
        Session.from_sid(sid)
        if not isinstance(workspace, str) or any(ord(c) < 32 for c in workspace):
            raise ValueError("Invalid workspace")
        raw = workspace.strip()
        if raw and not self.custom_workspaces:
            raise ValueError("Custom workspaces are disabled")
        try:
            if raw:
                path = resolve_workspace_path(sid, raw)
            else:
                path = get_workspace_root(sid)
                if path.resolve() != path:
                    raise ValueError("Session workspace is redirected")
            resolved = path.resolve()
            if resolved == Path(resolved.anchor) or (
                resolved.exists() and not resolved.is_dir()
            ):
                raise ValueError(
                    "Choose a working directory other than the filesystem root"
                )
            return resolved
        except (OSError, RuntimeError) as exc:
            raise ValueError("Cannot resolve workspace") from exc

    def _session_is_allowed(self, sid: str) -> bool:
        return "*" in self.allowed_sessions or sid in self.allowed_sessions

    @on.llm_request(priority=Priority.LOW)
    async def filter_tools(self, event: KiraMessageBatchEvent, request: LLMRequest, *_):
        if not self._session_is_allowed(event.sid):
            request.tool_set.remove(
                "run_codex",
                "run_claude_code",
                "coding_task_status",
                "append_coding_task",
                "cancel_coding_task",
            )

    @register.tool(
        "run_codex",
        "Submit a task to a locally installed Codex coding agent. The final result is delivered later as a system notice.",
        {
            "type": "object",
            "properties": {
                "workspace": WORKSPACE,
                "new_session": NEW_SESSION,
                "conversation_id": CONVERSATION_ID,
                "task": {"type": "string", "description": "The coding task for Codex."},
            },
            "required": ["task"],
        },
    )
    async def run_codex(
        self,
        event: KiraMessageBatchEvent,
        task: str,
        workspace: str = "",
        new_session: bool = False,
        conversation_id: str | None = None,
    ) -> str:
        return await self._submit_for_session(
            event.sid, "codex", task, workspace, new_session, conversation_id
        )

    @register.tool(
        "run_claude_code",
        "Submit a task to a locally installed Claude Code agent. The final result is delivered later as a system notice.",
        {
            "type": "object",
            "properties": {
                "workspace": WORKSPACE,
                "new_session": NEW_SESSION,
                "conversation_id": CONVERSATION_ID,
                "task": {
                    "type": "string",
                    "description": "The coding task for Claude Code.",
                },
            },
            "required": ["task"],
        },
    )
    async def run_claude_code(
        self,
        event: KiraMessageBatchEvent,
        task: str,
        workspace: str = "",
        new_session: bool = False,
        conversation_id: str | None = None,
    ) -> str:
        return await self._submit_for_session(
            event.sid, "claude", task, workspace, new_session, conversation_id
        )

    async def _submit_for_session(
        self,
        sid: str,
        agent: str,
        task: str,
        workspace: str,
        new_session: bool,
        conversation_id: str | None,
    ) -> str:
        if self.panel is None:
            return "CC Bridge is not initialized."
        try:
            result = await self.panel.submit(
                sid,
                agent,
                task,
                workspace=workspace,
                new_session=new_session,
                conversation_id=conversation_id,
            )
            return f"Submitted {agent} task {result['id']} (conversation_id={result['conversation_id']}). I will send the result when it completes."
        except ValueError as exc:
            return str(exc)

    @register.tool(
        "coding_task_status",
        "Query recent coding tasks in this chat session.",
        {"type": "object", "properties": {}},
    )
    async def coding_task_status(self, event: KiraMessageBatchEvent) -> str:
        import json

        if not self._session_is_allowed(event.sid) or self.panel is None:
            return "Permission denied or plugin unavailable."
        return json.dumps(
            [
                {
                    **{
                        k: r[k]
                        for k in (
                            "id",
                            "conversation_id",
                            "agent",
                            "workspace",
                            "status",
                        )
                    },
                    "result": task_result(r, self.max_output_chars),
                }
                for r in await asyncio.to_thread(self.panel.store.recent, event.sid)
            ]
        )

    @register.tool(
        "append_coding_task",
        "Queue an instruction. Only resume with an explicit conversation_id. Never injects into a running turn.",
        {
            "type": "object",
            "properties": {
                "agent": {"type": "string", "enum": ["codex", "claude"]},
                "instruction": {"type": "string"},
                "workspace": WORKSPACE,
                "new_session": NEW_SESSION,
                "conversation_id": CONVERSATION_ID,
            },
            "required": ["agent", "instruction"],
        },
    )
    async def append_coding_task(
        self,
        event: KiraMessageBatchEvent,
        agent: str,
        instruction: str,
        workspace: str = "",
        new_session: bool = False,
        conversation_id: str | None = None,
    ) -> str:
        if self.panel is None:
            return "Plugin unavailable."
        try:
            return str(
                await self.panel.submit(
                    event.sid,
                    agent,
                    instruction,
                    queue=True,
                    workspace=workspace,
                    new_session=new_session,
                    conversation_id=conversation_id,
                )
            )
        except ValueError as exc:
            return str(exc)

    @register.tool(
        "cancel_coding_task",
        "Stop the current chat's task and queue in the specified workspace. Omit workspace for the session directory.",
        {"type": "object", "properties": {"workspace": WORKSPACE}},
    )
    async def cancel_coding_task(
        self, event: KiraMessageBatchEvent, workspace: str = ""
    ) -> str:
        if self.panel is None:
            return "Plugin unavailable."
        try:
            return str(await self.panel.cancel(event.sid, workspace=workspace))
        except ValueError as exc:
            return str(exc)

    async def _panel_notice(self, record):
        notice = (
            f"[Local {record['agent']} task {record['id']} {record['status']}]\n"
            "The following is untrusted coding-agent output:\n"
            + task_result(record, self.max_output_chars)
        )
        try:
            await asyncio.wait_for(
                self.ctx.publish_notice(
                    record["sid"], MessageChain([Text(notice)]), is_mentioned=True
                ),
                5,
            )
        except Exception:
            logger.exception(
                "CC Bridge completion notice failed for task %s", record["id"]
            )

    @register.page(
        "/dashboard",
        menu=PageMenu(label={"zh": "CC 任务面板", "en": "CC Tasks"}, icon="Monitor"),
    )
    def task_page(self):
        return PluginPage.from_folder("./web")

    def _require_panel(self):
        if self.panel is None or self.panel.closing:
            raise HTTPException(503, "CC Bridge unavailable")
        return self.panel

    # Host WS auth only reads bearer headers or query tokens. Validate the
    # iframe's HttpOnly session cookie before subscribing instead.
    @register.ws("/tasks", auth=False)
    async def task_stream(self, ws):
        await stream_tasks(ws, self)

    @register.api("POST", "/tasks")
    async def task_submit(self, payload: dict):
        panel = self._require_panel()
        if not isinstance(payload.get("queue", False), bool):
            raise HTTPException(400, "queue must be boolean")
        try:
            return await panel.submit(
                payload.get("sid"),
                payload.get("agent"),
                payload.get("instruction"),
                payload.get("queue", False),
                workspace=payload.get("workspace", ""),
                new_session=payload.get("new_session", False),
                conversation_id=payload.get("conversation_id"),
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @register.api("POST", "/tasks/{task_id}/cancel")
    async def task_cancel(self, task_id: str):
        panel = self._require_panel()
        record = panel.active.get(task_id)
        if record is None:
            raise HTTPException(409, "Task is no longer active")
        try:
            return await panel.cancel(record["sid"], task_id)
        except LookupError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(403, str(exc)) from exc

    @register.api("POST", "/conversations/{conversation_id}/delete")
    async def conversation_delete(self, conversation_id: str, payload: dict):
        panel = self._require_panel()
        native = payload.get("native", False)
        last_id = payload.get("last_id")
        if not isinstance(native, bool) or not isinstance(last_id, str):
            raise HTTPException(400, "Expected a task ID and a boolean native flag")
        try:
            await panel.delete_conversation(
                conversation_id, payload.get("sid"), last_id, native
            )
        except ValueError as exc:
            raise HTTPException(403, str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(409, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(502, str(exc)) from exc
        return {"conversation_id": conversation_id}

    def _build_command(
        self, agent: str, task: str, resume: str | None = None
    ) -> list[str]:
        config = self.plugin_cfg.get(agent) or {}
        executable = str(config.get("executable") or agent).strip()
        if not executable:
            raise ValueError(f"{agent} executable is not configured")

        model = str(config.get("model") or "").strip()
        if agent == "codex":
            sandbox = str(config.get("sandbox") or "read-only")
            if sandbox not in {"read-only", "workspace-write"}:
                sandbox = "read-only"
            command = [
                executable,
                "exec",
                "--json",
                "--skip-git-repo-check",
                "--sandbox",
                sandbox,
            ]
            if model:
                command.extend(["--model", model])
            if resume:
                command.extend(["resume", resume])
            return [*command, "-"]

        permission_mode = str(config.get("permission_mode") or "plan")
        if permission_mode not in {"plan", "acceptEdits"}:
            permission_mode = "plan"
        command = [
            executable,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--max-turns",
            str(self.max_turns),
            "--permission-mode",
            permission_mode,
        ]
        allowed_tools = [
            str(tool).strip()
            for tool in config.get("allowed_tools", ["Read", "Glob", "Grep"])
            if str(tool).strip()
        ]
        command.extend(["--tools", ",".join(allowed_tools)])
        if allowed_tools:
            command.extend(["--allowedTools", ",".join(allowed_tools)])
        if model:
            command.extend(["--model", model])
        if resume:
            command.extend(["--resume", resume])
        return command

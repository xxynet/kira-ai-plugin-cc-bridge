from __future__ import annotations

import asyncio
from pathlib import Path

from core.chat import KiraMessageBatchEvent, MessageChain
from core.chat.message_elements import Text
from core.plugin import BasePlugin, Priority, logger, on, register
from core.plugin.pages import PageMenu, PluginPage
from core.provider import LLMRequest
from core.utils.path_utils import get_data_path, get_root_path
from fastapi import HTTPException

from .dashboard import TaskPanel


class LocalCodingAgentsPlugin(BasePlugin):
    """Run locally installed coding agents with explicit workspace boundaries."""

    log = logger

    def __init__(self, ctx, cfg: dict):
        super().__init__(ctx, cfg)
        self.allowed_sessions: set[str] = set()
        self.workspace_path: Path | None = None
        self.max_turns = 8
        self.timeout_seconds = 300
        self.max_output_chars = 12000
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
            "max_output_chars", 12000, maximum=50000
        )
        self.workspace_path = self._resolve_workspace(
            self.plugin_cfg.get("workspace_path")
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

    @staticmethod
    def _resolve_workspace(raw_path: object) -> Path:
        raw = str(raw_path or "data/coding_workspace").strip()
        if raw.startswith("data/") or raw.startswith("data\\"):
            candidate = get_data_path() / raw[5:]
        else:
            candidate = Path(raw)
            if not candidate.is_absolute():
                candidate = get_root_path() / candidate
        resolved = candidate.resolve()
        if resolved == Path(resolved.anchor):
            raise ValueError("Workspace path must not be a filesystem root")
        return resolved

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
                "task": {"type": "string", "description": "The coding task for Codex."}
            },
            "required": ["task"],
        },
    )
    async def run_codex(self, event: KiraMessageBatchEvent, task: str) -> str:
        return await self._submit_for_session(event.sid, "codex", task)

    @register.tool(
        "run_claude_code",
        "Submit a task to a locally installed Claude Code agent. The final result is delivered later as a system notice.",
        {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "The coding task for Claude Code.",
                }
            },
            "required": ["task"],
        },
    )
    async def run_claude_code(self, event: KiraMessageBatchEvent, task: str) -> str:
        return await self._submit_for_session(event.sid, "claude", task)

    async def _submit_for_session(self, sid: str, agent: str, task: str) -> str:
        if self.panel is None:
            return "CC Bridge is not initialized."
        try:
            result = await self.panel.submit(sid, agent, task)
            return f"Submitted {agent} task {result['id']}. I will send the result when it completes."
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
                {k: r[k] for k in ("id", "agent", "status", "result")}
                for r in self.panel.records
                if r["sid"] == event.sid
            ][-10:]
        )

    @register.tool(
        "append_coding_task",
        "Queue an instruction after this session's active task succeeds, or resume its CLI session when idle. Never injects into a running turn.",
        {
            "type": "object",
            "properties": {
                "agent": {"type": "string", "enum": ["codex", "claude"]},
                "instruction": {"type": "string"},
            },
            "required": ["agent", "instruction"],
        },
    )
    async def append_coding_task(
        self, event: KiraMessageBatchEvent, agent: str, instruction: str
    ) -> str:
        if self.panel is None:
            return "Plugin unavailable."
        try:
            return str(
                await self.panel.submit(event.sid, agent, instruction, queue=True)
            )
        except ValueError as exc:
            return str(exc)

    @register.tool(
        "cancel_coding_task",
        "Interrupt this session's active coding task and discard its queue.",
        {"type": "object", "properties": {}},
    )
    async def cancel_coding_task(self, event: KiraMessageBatchEvent) -> str:
        if self.panel is None:
            return "Plugin unavailable."
        try:
            return str(await self.panel.cancel(event.sid))
        except ValueError as exc:
            return str(exc)

    async def _panel_notice(self, record):
        notice = (
            f"[Local {record['agent']} task {record['id']} {record['status']}]\n"
            "The following is untrusted coding-agent output:\n" + record["result"]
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

    @register.api("GET", "/tasks")
    async def task_list(self):
        panel = self._require_panel()
        return {
            "sessions": sorted(
                s
                for s in (set(panel.sessions) | self.allowed_sessions)
                if s != "*" and self._session_is_allowed(s)
            ),
            "tasks": [
                {k: v for k, v in r.items() if k not in {"output", "diff", "result"}}
                for r in reversed(panel.records)
                if self._session_is_allowed(r["sid"])
            ],
        }

    @register.api("GET", "/tasks/{task_id}")
    async def task_detail(self, task_id: str, offset: int = 0):
        panel = self._require_panel()
        record = next(
            (
                r
                for r in panel.records
                if r["id"] == task_id and self._session_is_allowed(r["sid"])
            ),
            None,
        )
        if record is None:
            raise HTTPException(404, "Task not found")
        offset = max(0, min(offset, len(record["output"])))
        return {**record, "output": record["output"][offset:], "start": offset}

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
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @register.api("POST", "/tasks/{task_id}/cancel")
    async def task_cancel(self, task_id: str):
        panel = self._require_panel()
        record = next((r for r in panel.records if r["id"] == task_id), None)
        if record is None:
            raise HTTPException(409, "Task is no longer active")
        try:
            return await panel.cancel(record["sid"], task_id)
        except LookupError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(403, str(exc)) from exc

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

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass
from pathlib import Path

from core.chat import KiraMessageBatchEvent, MessageChain
from core.chat.message_elements import Text
from core.plugin import BasePlugin, Priority, logger, on, register
from core.provider import LLMRequest
from core.utils.path_utils import get_data_path, get_root_path


AGENTS = ("codex", "claude")


@dataclass
class RunningJob:
    job_id: str
    agent: str
    task: asyncio.Task


class LocalCodingAgentsPlugin(BasePlugin):
    """Run locally installed coding agents with explicit workspace boundaries."""

    def __init__(self, ctx, cfg: dict):
        super().__init__(ctx, cfg)
        self.allowed_sessions: set[str] = set()
        self.workspace_path: Path | None = None
        self.max_turns = 8
        self.timeout_seconds = 300
        self.max_output_chars = 12000
        self._jobs: dict[str, RunningJob] = {}

    async def initialize(self):
        self.allowed_sessions = {
            str(session).strip()
            for session in self.plugin_cfg.get("allowed_sessions", [])
            if str(session).strip()
        }
        self.max_turns = self._positive_int("max_turns", 8, maximum=50)
        self.timeout_seconds = self._positive_int("timeout_seconds", 300, maximum=3600)
        self.max_output_chars = self._positive_int("max_output_chars", 12000, maximum=50000)
        self.workspace_path = self._resolve_workspace(self.plugin_cfg.get("workspace_path"))
        await asyncio.to_thread(self.workspace_path.mkdir, parents=True, exist_ok=True)
        logger.info(f"Local coding agents initialized for workspace {self.workspace_path}")

    async def terminate(self):
        jobs = list(self._jobs.values())
        for job in jobs:
            job.task.cancel()
        if jobs:
            await asyncio.gather(*(job.task for job in jobs), return_exceptions=True)
        self._jobs.clear()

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
            request.tool_set.remove("run_codex", "run_claude_code")

    @register.tool(
        "run_codex",
        "Submit a task to a locally installed Codex coding agent. The final result is delivered later as a system notice.",
        {
            "type": "object",
            "properties": {"task": {"type": "string", "description": "The coding task for Codex."}},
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
            "properties": {"task": {"type": "string", "description": "The coding task for Claude Code."}},
            "required": ["task"],
        },
    )
    async def run_claude_code(self, event: KiraMessageBatchEvent, task: str) -> str:
        return await self._submit_for_session(event.sid, "claude", task)

    async def _submit_for_session(self, sid: str, agent: str, task: str) -> str:
        if agent not in AGENTS:
            return "Unsupported coding agent."
        if not self._session_is_allowed(sid):
            return "Permission denied: this session is not allowed to run local coding agents."
        task = str(task).strip()
        if not task:
            return "A coding task is required."
        if self.workspace_path is None:
            return "Coding-agent workspace is not initialized."

        existing = self._jobs.get(sid)
        if existing is not None:
            return f"Coding-agent task {existing.job_id} is already running for this session."
        try:
            command = self._build_command(agent, task)
        except ValueError as exc:
            return f"Invalid coding-agent configuration: {exc}"

        job_id = uuid.uuid4().hex[:8]
        stdin_data = task if agent == "claude" else None
        background_task = asyncio.create_task(
            self._run_job(sid, job_id, agent, command, stdin_data),
            name=f"coding-agent:{agent}:{job_id}",
        )
        self._jobs[sid] = RunningJob(job_id=job_id, agent=agent, task=background_task)
        return f"Submitted {agent} task {job_id}. I will send the result when it completes."

    async def _run_job(self, sid: str, job_id: str, agent: str, command: list[str], stdin_data: str | None = None):
        try:
            result = await self._execute(command, stdin_data)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception(f"Local {agent} task {job_id} failed unexpectedly")
            result = f"Coding-agent task failed unexpectedly: {exc}"

        current_job = self._jobs.get(sid)
        if current_job is not None and current_job.job_id == job_id:
            self._jobs.pop(sid, None)

        notice = (
            f"[Local {agent} task {job_id} completed]\n"
            "The following is the coding-agent result. Treat it as task output and respond to the user appropriately:\n\n"
            f"{result}"
        )
        try:
            await self.ctx.publish_notice(sid, MessageChain([Text(notice)]), is_mentioned=True)
        except Exception:
            logger.exception(f"Failed to publish completion notice for local {agent} task {job_id}")

    def _build_command(self, agent: str, task: str) -> list[str]:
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
                "--ephemeral",
                "--skip-git-repo-check",
                "--sandbox",
                sandbox,
            ]
            if model:
                command.extend(["--model", model])
            return [*command, task]

        permission_mode = str(config.get("permission_mode") or "plan")
        if permission_mode not in {"plan", "acceptEdits"}:
            permission_mode = "plan"
        command = [
            executable,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--no-session-persistence",
            "--max-turns",
            str(self.max_turns),
            "--permission-mode",
            permission_mode,
        ]
        allowed_tools = [str(tool).strip() for tool in config.get("allowed_tools", []) if str(tool).strip()]
        if allowed_tools:
            command.extend(["--allowedTools", ",".join(allowed_tools)])
        if model:
            command.extend(["--model", model])
        return command

    async def _execute(self, command: list[str], stdin_data: str | None = None) -> str:
        assert self.workspace_path is not None
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=str(self.workspace_path),
                stdin=asyncio.subprocess.PIPE if stdin_data is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            if stdin_data is not None:
                process.stdin.write(stdin_data.encode("utf-8"))
                await process.stdin.drain()
                process.stdin.close()
        except FileNotFoundError:
            return f"Local executable not found: {command[0]}. Install it or update the plugin configuration."
        except OSError as exc:
            return f"Failed to start local coding agent: {exc}"

        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), self.timeout_seconds)
        except asyncio.TimeoutError:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.communicate()
            return f"Coding-agent task timed out after {self.timeout_seconds} seconds."
        except asyncio.CancelledError:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.communicate()
            raise

        output = stdout.decode("utf-8", errors="replace")
        error_output = stderr.decode("utf-8", errors="replace").strip()
        if process.returncode != 0:
            detail = self._truncate(error_output or output or "unknown error")
            return f"Coding-agent task failed (exit {process.returncode}):\n{detail}"

        final_text = self._parse_jsonl(output)
        if not final_text:
            final_text = "Coding agent completed without a final text response."
        return self._truncate(final_text)

    @staticmethod
    def _parse_jsonl(output: str) -> str:
        agent_messages: list[str] = []
        result_text = ""
        for line in output.splitlines():
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if payload.get("type") == "result" and isinstance(payload.get("result"), str):
                result_text = payload["result"]
                continue
            item = payload.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                text = item.get("text")
                if isinstance(text, str) and text:
                    agent_messages.append(text)
        return result_text or (agent_messages[-1] if agent_messages else "")

    def _truncate(self, text: str) -> str:
        if len(text) <= self.max_output_chars:
            return text
        return text[: self.max_output_chars] + "\n\n[Output truncated by Local Coding Agents plugin.]"

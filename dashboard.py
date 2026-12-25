"""Bounded task execution and operator state; independent of KiraAI imports."""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import json
import os
import re
import signal
import sys
import time
import uuid
from pathlib import Path

LIMIT = 50000
ACTIVE = {"queued", "running"}


def redact(text: str) -> str:
    text = re.sub(
        r"-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|$)",
        "[REDACTED KEY]",
        text,
        flags=re.DOTALL,
    )
    text = re.sub(
        r"(?i)(authorization\s*[:=]\s*(?:bearer\s+)?|(?:api[_-]?key|token|password|secret)\s*[\"']?\s*[:=]\s*[\"']?)[^\s\"',}]+",
        r"\1[REDACTED]",
        text,
    )
    return re.sub(
        r"(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+|sk-[A-Za-z0-9_-]+)",
        "[REDACTED]",
        text,
    )


def snapshot(root: Path) -> dict[str, str]:
    """Never follow symlinks; omit credentials, binaries and oversized files."""
    result = {}
    total = 0
    visited = 0
    for directory, dirs, files in os.walk(root, followlinks=False):
        visited += 1
        if visited > 2000:
            break
        dirs[:] = sorted(
            d
            for d in dirs
            if d not in {".git", "node_modules", ".venv", "__pycache__"}
            and not (Path(directory) / d).is_symlink()
        )
        for name in sorted(files):
            path = Path(directory) / name
            if path.is_symlink() or re.search(
                r"(?i)(^\.env|secret|credential|token|\.pem$|\.key$)", name
            ):
                continue
            try:
                size = path.stat().st_size
                if size > 128000 or total + size > 2000000 or len(result) >= 200:
                    continue
                data = path.read_bytes()
                if b"\0" in data:
                    continue
                result[str(path.relative_to(root))] = data.decode("utf-8")
                total += size
            except (OSError, UnicodeError):
                continue
    return result


def changes(before: dict, after: dict) -> str:
    parts = []
    size = 0
    for name in sorted(before.keys() | after.keys()):
        if before.get(name) == after.get(name):
            continue
        diff = "".join(
            difflib.unified_diff(
                before.get(name, "").splitlines(True),
                after.get(name, "").splitlines(True),
                fromfile="a/" + name,
                tofile="b/" + name,
            )
        )
        parts.append(diff[: LIMIT - size])
        size += len(diff)
        if size >= LIMIT:
            break
    return redact("".join(parts))[:LIMIT]


class TaskPanel:
    def __init__(self, plugin, data: Path):
        self.plugin = plugin
        self.data = data.resolve()
        data = self.data
        data.mkdir(parents=True, exist_ok=True, mode=0o700)
        data.chmod(0o700)
        self.records: list[dict] = []
        self.sessions: dict[str, dict] = {}
        self.workers: dict[str, asyncio.Task] = {}
        self.closing = False
        self.lock = asyncio.Lock()
        self.state = data / "tasks.json"
        if self.state.exists():
            if self.state.stat().st_size > 32000000:
                raise ValueError("CC Bridge state exceeds size limit")
            stored = json.loads(self.state.read_text())
            self.records = stored.get("tasks", [])[-100:]
            self.sessions = stored.get("sessions", {})
            for record in self.records:
                if record["status"] in ACTIVE:
                    record["status"] = "interrupted"
                    record["ended"] = time.time()
        self.save()

    def save(self):
        while True:
            encoded = json.dumps(
                {"tasks": self.records, "sessions": self.sessions}, ensure_ascii=False
            ).encode("utf-8")
            if len(encoded) <= 32000000:
                break
            old = next((r for r in self.records if r["status"] not in ACTIVE), None)
            if old is None:
                raise ValueError("CC Bridge active state exceeds size limit")
            self.records.remove(old)
        temporary = self.data / "tasks.tmp"
        with temporary.open("wb") as stream:
            temporary.chmod(0o600)
            stream.write(encoded)
        temporary.replace(self.state)

    def allowed(self, sid):
        if (
            not isinstance(sid, str)
            or not sid
            or len(sid) > 512
            or not self.plugin._session_is_allowed(sid)
        ):
            raise ValueError("Session is not allowed")

    def workspace(self, sid):
        key = hashlib.sha256(
            (sid + "\0" + str(self.plugin.workspace_path)).encode()
        ).hexdigest()
        root = self.data / "workspaces" / key
        if root.is_symlink() or root.resolve() != root.absolute():
            raise ValueError("Invalid workspace")
        return root

    async def submit(self, sid, agent, prompt, queue=False):
        self.allowed(sid)
        if (
            not isinstance(agent, str)
            or agent not in {"codex", "claude"}
            or not isinstance(prompt, str)
            or not prompt.strip()
            or len(prompt) > 16000
        ):
            raise ValueError("Invalid agent or instruction (1–16000 characters)")
        try:
            prompt.encode("utf-8")
            sid.encode("utf-8")
        except UnicodeError as exc:
            raise ValueError("Instruction and session must be valid Unicode") from exc
        async with self.lock:
            if self.closing:
                raise ValueError("Plugin is shutting down")
            pending = [
                r for r in self.records if r["sid"] == sid and r["status"] in ACTIVE
            ]
            if pending and (not queue or pending[0]["agent"] != agent):
                raise ValueError(
                    "Session already has a task; append to the same agent explicitly"
                )
            if (
                len(pending) >= 9
                or sum(r["status"] in ACTIVE for r in self.records) >= 32
            ):
                raise ValueError("Task queue is full")
            if len(self.sessions) >= 100 and sid not in self.sessions:
                raise ValueError("Session limit reached")
            config = hashlib.sha256(
                json.dumps(self.plugin.plugin_cfg, sort_keys=True).encode()
            ).hexdigest()
            session = self.sessions.setdefault(sid, {"agents": {}, "config": config})
            if session["config"] != config:
                session.update(agents={}, config=config, generation=uuid.uuid4().hex)
            record = dict(
                id=uuid.uuid4().hex,
                generation=session.get("generation", config),
                sid=sid,
                agent=agent,
                instruction=redact(prompt),
                status="queued",
                created=time.time(),
                output="",
                offset=0,
                diff="",
                result="",
                truncated=False,
            )
            self.records.append(record)
            while len(self.records) > 100:
                old = next((r for r in self.records if r["status"] not in ACTIVE), None)
                if old is None:
                    raise ValueError("History is full")
                self.records.remove(old)
            # Pending prompts live only in memory and are never replayed after restart.
            record_id = record["id"]
            self._prompts[record_id] = prompt
            self.save()
            if sid not in self.workers:
                self.workers[sid] = asyncio.create_task(self.run(sid))
            return {
                "id": record_id,
                "status": "queued",
                "semantics": "Runs after current task succeeds; never injected into a running CLI",
            }

    @property
    def _prompts(self):
        if not hasattr(self, "_pending_prompts"):
            self._pending_prompts = {}
        return self._pending_prompts

    async def prepare(self, sid):
        root = self.workspace(sid)
        if not root.exists():
            root.parent.mkdir(parents=True, exist_ok=True)
            source = self.plugin.workspace_path
            # Independent Git objects and worktree; never mutate the configured source.
            process = await asyncio.create_subprocess_exec(
                "git",
                "clone",
                "--no-local",
                "--",
                str(source),
                str(root),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                code = await asyncio.wait_for(process.wait(), 60)
            except BaseException:
                process.kill()
                await process.wait()
                raise
            if code:
                raise ValueError(
                    "Workspace seed must be a readable local Git repository"
                )
        return root

    async def run(self, sid):
        current = None
        try:
            while not self.closing:
                current = next(
                    (
                        r
                        for r in self.records
                        if r["sid"] == sid and r["status"] == "queued"
                    ),
                    None,
                )
                if current is None:
                    break
                self.allowed(sid)
                current.update(status="running", started=time.time())
                self.save()
                root = None
                before = None

                async def execute_task(record=current):
                    nonlocal root, before
                    root = await self.prepare(sid)
                    before = await asyncio.to_thread(snapshot, root)
                    await self.execute(record, root)

                try:
                    await asyncio.wait_for(execute_task(), self.plugin.timeout_seconds)
                except asyncio.TimeoutError:
                    current.update(status="timed_out", result="Task timed out")
                except asyncio.CancelledError:
                    current.update(status="cancelled", result="Task cancelled")
                except Exception:
                    current.update(
                        status="failed",
                        result="Task failed; check CLI installation and workspace configuration",
                    )
                finally:
                    if root is not None and before is not None:
                        after = await asyncio.to_thread(snapshot, root)
                        current["diff"] = await asyncio.to_thread(
                            changes, before, after
                        )
                    current["ended"] = time.time()
                    self._prompts.pop(current["id"], None)
                    self.save()
                await self.plugin._panel_notice(current)
                if current["status"] != "completed":
                    break
        finally:
            for r in self.records:
                if r["sid"] == sid and r["status"] in ACTIVE:
                    r.update(
                        status="cancelled",
                        ended=time.time(),
                        result="Queue stopped; submit explicitly to continue",
                    )
                    self._prompts.pop(r["id"], None)
            self.workers.pop(sid, None)
            self.save()

    async def execute(self, record, root):
        agent = record["agent"]
        sessions = self.sessions[record["sid"]]["agents"]
        resume = sessions.get(agent)
        if resume is None and any(
            r is not record
            and r["sid"] == record["sid"]
            and r["agent"] == agent
            and r["status"] == "completed"
            and r.get("generation") == record.get("generation")
            for r in self.records
        ):
            raise ValueError(
                "Previous CLI session ID is unavailable; refusing an implicit new session"
            )
        command = self.plugin._build_command(agent, "", resume)
        if os.name != "posix":
            raise ValueError("CC Bridge task execution requires POSIX process groups")
        command = [
            sys.executable,
            str(Path(__file__).with_name("process_guard.py")),
            str(os.getpid()),
            *command,
        ]
        launch = asyncio.create_task(
            asyncio.create_subprocess_exec(
                *command,
                cwd=root,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        )
        try:
            process = await asyncio.shield(launch)
        except asyncio.CancelledError:
            process = await launch
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.wait()
            raise

        async def read(stream, parse):
            buffer = b""
            dropping = False
            while True:
                chunk = await stream.read(4096)
                if not chunk:
                    break
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    if not dropping and len(line) <= 65536:
                        self.consume(record, line, parse, sessions, agent)
                    else:
                        record["truncated"] = True
                    dropping = False
                if len(buffer) > 65536:
                    buffer = b""
                    dropping = True
                    record["truncated"] = True
            if buffer and not dropping:
                self.consume(record, buffer, parse, sessions, agent)

        async def write():
            process.stdin.write(self._prompts[record["id"]].encode())
            try:
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                process.stdin.close()

        readers = [
            asyncio.create_task(read(process.stdout, True)),
            asyncio.create_task(read(process.stderr, False)),
            asyncio.create_task(write()),
        ]
        try:
            await process.wait()
            await asyncio.gather(*readers)
            record["status"] = (
                "completed"
                if process.returncode == 0 and not record.get("cli_error")
                else "failed"
            )
            if not record["result"]:
                record["result"] = (
                    record["output"][-self.plugin.max_output_chars :]
                    or "CLI ended without text output"
                )
        finally:
            # Kill the group even when the leader exited, to close inherited pipes.
            try:
                if os.name == "posix":
                    os.killpg(process.pid, signal.SIGKILL)
                elif process.returncode is None:
                    process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
            for reader in readers:
                reader.cancel()
            await asyncio.gather(*readers, return_exceptions=True)

    def consume(self, record, line, parse, sessions, agent):
        text = line.decode("utf-8", "replace")
        if parse:
            try:
                payload = json.loads(text)
                if not isinstance(payload, dict):
                    return
            except ValueError:
                return
            kind = payload.get("type")
            session_id = (
                payload.get("thread_id")
                if kind == "thread.started"
                else payload.get("session_id")
            )
            if isinstance(session_id, str):
                try:
                    sessions[agent] = str(uuid.UUID(session_id))
                except ValueError:
                    pass
            if kind in {"error", "turn.failed"} or payload.get("is_error"):
                record["cli_error"] = True
            # Only expose assistant text, never raw tool arguments or reasoning.
            item = payload.get("item", {})
            text = ""
            if (
                isinstance(item, dict)
                and item.get("type") == "agent_message"
                and kind == "item.completed"
            ):
                text = item.get("text", "")
                record["result"] = redact(str(text))[: self.plugin.max_output_chars]
            if kind == "assistant":
                message = payload.get("message", {})
                if isinstance(message, dict):
                    text = "\n".join(
                        str(c.get("text", ""))
                        for c in message.get("content", [])
                        if isinstance(c, dict) and c.get("type") == "text"
                    )
            if kind == "result" and isinstance(payload.get("result"), str):
                text = payload["result"]
                record["result"] = redact(text)[: self.plugin.max_output_chars]
        else:
            # stderr can contain credentials and partial secrets: show no raw diagnostics.
            text = "[CLI diagnostic omitted]" if text else ""
        if not text:
            return
        text = redact(str(text)) + "\n"
        if parse and kind == "result" and record["output"].endswith(text):
            return
        available = LIMIT - len(record["output"])
        record["output"] += text[:available]
        record["offset"] = len(record["output"])
        record["truncated"] |= len(text) > available

    async def cancel(self, sid):
        self.allowed(sid)
        worker = self.workers.get(sid)
        if worker:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        for record in self.records:
            if record["sid"] == sid and record["status"] in ACTIVE:
                record.update(
                    status="cancelled", ended=time.time(), result="Queue cancelled"
                )
                self._prompts.pop(record["id"], None)
        self.workers.pop(sid, None)
        self.save()
        return {"status": "cancelled"}

    async def close(self):
        self.closing = True
        workers = list(self.workers.values())
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        for record in self.records:
            if record["status"] in ACTIVE:
                record.update(
                    status="cancelled", ended=time.time(), result="Plugin shut down"
                )
        self._prompts.clear()
        self.workers.clear()
        self.save()

"""Bounded task execution and operator state; independent of KiraAI imports."""

from __future__ import annotations

import asyncio
import codecs
import copy
import difflib
import hashlib
import json
import os
import re
import signal
import stat
import sys
import tempfile
import time
import uuid
from pathlib import Path

LIMIT = 50000
ACTIVE = {"queued", "running"}
DIFF_TIMEOUT = 10


class TaskError(Exception):
    """A task failure with a message suitable for a chat notice."""

    def __init__(self, code, message, exit_code=None):
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code


def _kill_group(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


async def _launch(*command, **options):
    launch = asyncio.create_task(
        asyncio.create_subprocess_exec(*command, start_new_session=True, **options)
    )
    try:
        return await asyncio.shield(launch)
    except asyncio.CancelledError:
        process = await launch
        _kill_group(process)
        await process.communicate()
        raise


def redact(text: str) -> str:
    # JSON escapes and POSIX filenames may contain isolated surrogates.
    text = text.encode("utf-8", "backslashreplace").decode("utf-8")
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
                if len(result) >= 200:
                    return result
                info = path.lstat()
                budget = min(128000, 2000000 - total)
                if not stat.S_ISREG(info.st_mode) or info.st_size > budget:
                    continue
                # A file can be replaced between lstat and open.
                flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
                with os.fdopen(os.open(path, flags), "rb") as stream:
                    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                        continue
                    data = stream.read(budget + 1)
                if len(data) > budget or b"\0" in data:
                    continue
                result[str(path.relative_to(root))] = data.decode("utf-8")
                total += len(data)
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


def _workspace_diff(before, root):
    return changes(before, snapshot(root))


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
        self.stopping: set[str] = set()
        self.closing = False
        self.lock = asyncio.Lock()
        self._save_lock = asyncio.Lock()
        self.state = data / "tasks.json"
        if self.state.exists():
            if self.state.stat().st_size > 32000000:
                raise ValueError("CC Bridge state exceeds size limit")
            stored = json.loads(self.state.read_text(encoding="utf-8"))
            self.records = stored.get("tasks", [])[-100:]
            self.sessions = stored.get("sessions", {})
            for record in self.records:
                if record["status"] in ACTIVE:
                    record["status"] = "interrupted"
                    record["ended"] = time.time()
                # Older task files recorded a missing UUID only in completed history.
                session = self.sessions.get(record["sid"])
                if (
                    session
                    and record["status"] == "completed"
                    and record.get("generation")
                    == session.get("generation", session["config"])
                ):
                    session["agents"].setdefault(record["agent"], None)
        self._write_state(self.records, self.sessions)

    def _write_state(self, records, sessions):
        evicted = set()
        while True:
            encoded = json.dumps(
                {"tasks": records, "sessions": sessions}, ensure_ascii=False
            ).encode("utf-8")
            if len(encoded) <= 32000000:
                break
            old = next((r for r in records if r["status"] not in ACTIVE), None)
            if old is None:
                raise ValueError("CC Bridge active state exceeds size limit")
            evicted.add(old["id"])
            records.remove(old)
        temporary = self.data / "tasks.tmp"
        with temporary.open("wb") as stream:
            temporary.chmod(0o600)
            stream.write(encoded)
        temporary.replace(self.state)
        return evicted

    async def save(self):
        async with self._save_lock:
            # Records have scalar fields. Agent maps must also be copied.
            records = [r.copy() for r in self.records]
            sessions = copy.deepcopy(self.sessions)
            write = asyncio.create_task(
                asyncio.to_thread(self._write_state, records, sessions)
            )
            try:
                evicted = await asyncio.shield(write)
            except asyncio.CancelledError:
                # A cancelled await does not stop a filesystem write in a thread.
                await write
                raise
            if evicted:
                self.records[:] = [r for r in self.records if r["id"] not in evicted]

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
            if sid in self.stopping:
                raise ValueError("Session is being cancelled")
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
            try:
                await self.save()
            except BaseException:
                self._prompts.pop(record_id, None)
                self.records.remove(record)
                raise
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

    async def _git(self, action, *args):
        try:
            process = await _launch(
                "git",
                *args,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise TaskError("gitMissing", "Git executable not found") from exc
        try:
            _, stderr = await asyncio.wait_for(process.communicate(), 60)
        except BaseException:
            _kill_group(process)
            await process.communicate()
            raise
        if process.returncode:
            self.plugin.log.error(
                "Git %s failed: %s", action, stderr.decode("utf-8", "replace")
            )
            raise TaskError(
                "cloneFailed" if action == "clone" else "invalidWorkspace",
                f"Workspace {action} failed (Git exit {process.returncode})",
                process.returncode,
            )

    async def _validate_workspace(self, root):
        metadata = root / ".git"
        if metadata.is_symlink() or not (metadata / "index").is_file():
            raise TaskError(
                "invalidWorkspace",
                "Incomplete Git workspace. Check the isolated clone.",
            )
        await self._git(
            "validation",
            "--git-dir",
            str(metadata),
            "rev-parse",
            "--verify",
            "HEAD^{commit}",
        )

    async def prepare(self, sid):
        if os.name != "posix":
            raise TaskError(
                "posixRequired",
                "CC Bridge task execution requires POSIX process groups",
            )
        root = self.workspace(sid)
        if root.exists():
            await self._validate_workspace(root)
            return root
        root.parent.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=root.parent, prefix=".clone-")
        try:
            checkout = Path(temporary.name) / "checkout"
            await self._git(
                "clone",
                "clone",
                "--no-local",
                "--",
                str(self.plugin.workspace_path),
                str(checkout),
            )
            await self._validate_workspace(checkout)
            checkout.rename(root)
        finally:
            await asyncio.to_thread(temporary.cleanup)
        return root

    def _discard_pending(self, sid, reason):
        changed = False
        for record in self.records:
            if record["sid"] == sid and record["status"] in ACTIVE:
                record.update(status="cancelled", ended=time.time(), result=reason)
                self._prompts.pop(record["id"], None)
                changed = True
        return changed

    async def run(self, sid):
        current = None
        try:
            while not self.closing:
                async with self.lock:
                    current = next(
                        (
                            r
                            for r in self.records
                            if r["sid"] == sid and r["status"] == "queued"
                        ),
                        None,
                    )
                    if current is None or self.closing or sid in self.stopping:
                        break
                    self.allowed(sid)
                    current.update(status="running", started=time.time())
                await self.save()
                root = None
                before = None

                async def execute_task(record=current):
                    nonlocal root, before
                    root = await self.prepare(sid)
                    before = await asyncio.to_thread(snapshot, root)
                    return await self.execute(record, root)

                try:
                    current["status"] = await asyncio.wait_for(
                        execute_task(), self.plugin.timeout_seconds
                    )
                    if current["status"] == "completed":
                        self.sessions[sid]["agents"].setdefault(current["agent"], None)
                except asyncio.TimeoutError:
                    current.update(status="timed_out", result="Task timed out")
                except asyncio.CancelledError:
                    current.update(status="cancelled", result="Task cancelled")
                except Exception as exc:
                    self.plugin.log.exception("CC Bridge task %s failed", current["id"])
                    current.update(
                        status="failed",
                        failure=exc.code
                        if isinstance(exc, TaskError)
                        else "executionFailed",
                        exit_code=exc.exit_code if isinstance(exc, TaskError) else None,
                        result=str(exc)
                        if isinstance(exc, TaskError)
                        else f"Task failed ({type(exc).__name__}). Check KiraAI logs.",
                    )
                finally:
                    # Retire the old queue before exposing the terminal state to submit().
                    if current["status"] != "completed":
                        self._discard_pending(
                            sid, "Queue stopped; submit explicitly to continue"
                        )
                    current["ended"] = time.time()
                    self._prompts.pop(current["id"], None)
                    if root is not None and before is not None:
                        try:
                            current["diff"] = await asyncio.wait_for(
                                asyncio.to_thread(_workspace_diff, before, root),
                                DIFF_TIMEOUT,
                            )
                        except Exception:
                            self.plugin.log.exception(
                                "Diff unavailable for task %s", current["id"]
                            )
                            current["diff_unavailable"] = True
                    await self.save()
                await self.plugin._panel_notice(current)
        finally:
            changed = self._discard_pending(
                sid, "Queue stopped; submit explicitly to continue"
            )
            self.workers.pop(sid, None)
            if changed:
                await self.save()

    async def execute(self, record, root):
        agent = record["agent"]
        sessions = self.sessions[record["sid"]]["agents"]
        resume = sessions.get(agent)
        if agent in sessions and resume is None:
            raise TaskError(
                "missingSession",
                "Previous CLI session ID is unavailable; refusing an implicit new session",
            )
        command = self.plugin._build_command(agent, "", resume)
        command = [
            sys.executable,
            str(Path(__file__).with_name("process_guard.py")),
            str(os.getpid()),
            *command,
        ]
        process = await _launch(
            *command,
            cwd=root,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        async def read_stderr():
            decoder = codecs.getincrementaldecoder("utf-8")("backslashreplace")
            while True:
                chunk = await process.stderr.read(16384)
                text = decoder.decode(chunk, final=not chunk)
                if text:
                    await asyncio.to_thread(
                        self.plugin.log.warning,
                        "CC Bridge %s stderr: %s",
                        record["id"],
                        text,
                    )
                if not chunk:
                    return

        async def read(stream):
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
                        self.consume(record, line, sessions, agent)
                    else:
                        record["truncated"] = True
                    dropping = False
                if len(buffer) > 65536:
                    buffer = b""
                    dropping = True
                    record["truncated"] = True
            if buffer and not dropping:
                self.consume(record, buffer, sessions, agent)

        async def write():
            process.stdin.write(self._prompts[record["id"]].encode())
            try:
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                process.stdin.close()

        readers = [
            asyncio.create_task(read(process.stdout)),
            asyncio.create_task(read_stderr()),
            asyncio.create_task(write()),
        ]
        try:
            await process.wait()
            await asyncio.gather(*readers)
            if process.returncode or record.get("cli_error"):
                record["failure"] = "cliFailed"
                record["exit_code"] = process.returncode
                reason = (
                    f"exit {process.returncode}"
                    if process.returncode
                    else "error event"
                )
                record["result"] = f"{agent} failed ({reason}). Check KiraAI logs."
                self.plugin.log.error(
                    "CC Bridge task %s: %s", record["id"], record["result"]
                )
                return "failed"
            if not record["result"]:
                record["result"] = (
                    record["output"][-self.plugin.max_output_chars :]
                    or "CLI ended without text output"
                )
            return "completed"
        finally:
            # Kill the group even when the leader exited, to close inherited pipes.
            _kill_group(process)
            await process.wait()
            for reader in readers:
                reader.cancel()
            await asyncio.gather(*readers, return_exceptions=True)

    def consume(self, record, line, sessions, agent):
        text = line.decode("utf-8", "replace")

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
            self.plugin.log.error("CC Bridge task %s: %s", record["id"], text)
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
        if not text:
            return
        text = redact(str(text)) + "\n"
        if kind == "result" and record["output"].endswith(text):
            return
        available = LIMIT - len(record["output"])
        record["output"] += text[:available]
        record["offset"] = len(record["output"])
        record["truncated"] |= len(text) > available

    async def cancel(self, sid, task_id=None):
        self.allowed(sid)
        async with self.lock:
            if task_id is not None and not any(
                r["sid"] == sid and r["id"] == task_id and r["status"] in ACTIVE
                for r in self.records
            ):
                raise LookupError("Task is no longer active")
            if sid in self.stopping or self.closing:
                raise ValueError("Session is already stopping")
            # A terminal task may still be computing its diff or publishing its notice.
            if not any(
                r["sid"] == sid and r["status"] == "running" for r in self.records
            ):
                if self._discard_pending(sid, "Queue cancelled"):
                    await self.save()
                return {"status": "cancelled"}
            self.stopping.add(sid)
            worker = self.workers.get(sid)
            if worker:
                worker.cancel()
        try:
            if worker:
                await asyncio.gather(worker, return_exceptions=True)
            self._discard_pending(sid, "Queue cancelled")
            self.workers.pop(sid, None)
            await self.save()
        finally:
            self.stopping.discard(sid)
        return {"status": "cancelled"}

    async def close(self):
        async with self.lock:
            self.closing = True
            workers = list(self.workers.values())
            for sid, worker in self.workers.items():
                if sid not in self.stopping:
                    worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        for record in self.records:
            if record["status"] in ACTIVE:
                record.update(
                    status="cancelled", ended=time.time(), result="Plugin shut down"
                )
        self._prompts.clear()
        self.workers.clear()
        await self.save()

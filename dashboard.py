"""Bounded task execution and operator state; independent of KiraAI imports."""

from __future__ import annotations

import asyncio
import codecs
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import time
import uuid
from contextlib import closing, suppress
from pathlib import Path

LIMIT = 50000
ACTIVE = {"queued", "running"}


class TaskError(Exception):
    """A task failure with a message suitable for a chat notice."""

    def __init__(self, code, message, exit_code=None):
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code


class _CLIStreams(asyncio.subprocess.SubprocessStreamProtocol):
    """Watch the CLI exit independently of pipes inherited by descendants."""

    def __init__(self):
        super().__init__(limit=65536, loop=asyncio.get_running_loop())
        self.exited = asyncio.Event()

    def process_exited(self):
        super().process_exited()
        self.exited.set()


async def _stop_cli(transport, streams, log):
    pid = transport.get_pid()
    try:
        if os.name == "nt":
            if transport.get_returncode() is not None:
                return
            taskkill = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
            try:
                await asyncio.to_thread(
                    subprocess.run,
                    [str(taskkill), "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    check=True,
                    timeout=3,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                if transport.get_returncode() is None:
                    log.exception(
                        "CC Bridge taskkill failed: %s", getattr(exc, "stderr", None)
                    )
                    transport.kill()
        else:
            os.killpg(pid, signal.SIGTERM)
            deadline = asyncio.get_running_loop().time() + 2
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(streams.exited.wait(), 2)
            # The leader can exit before other members of the process group.
            os.killpg(pid, 0)
            await asyncio.sleep(max(0, deadline - asyncio.get_running_loop().time()))
            os.killpg(pid, signal.SIGKILL)
        if transport.get_returncode() is None:
            await asyncio.wait_for(streams.exited.wait(), 1)
    except ProcessLookupError:
        pass
    except asyncio.TimeoutError:
        log.warning("CC Bridge CLI %s did not exit after termination", pid)
    finally:
        transport.close()


async def _run_cli(command, root, prompt, stdout, stderr, log):
    loop = asyncio.get_running_loop()
    launch = asyncio.create_task(
        loop.subprocess_exec(
            _CLIStreams,
            *command,
            cwd=root,
            start_new_session=os.name == "posix",
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
    )
    try:
        transport, streams = await asyncio.shield(launch)
    except asyncio.CancelledError:
        # The OS may still be creating the process when cancellation arrives.
        transport, streams = await launch
        await _stop_cli(transport, streams, log)
        raise

    async def write():
        try:
            streams.stdin.write(prompt.encode())
            await streams.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            streams.stdin.close()

    async def wait_for_exit():
        await streams.exited.wait()
        # Allow buffered output to drain, then release inherited pipes.
        _, pending = await asyncio.wait(tasks, timeout=1)
        if pending:
            transport.close()

    tasks = [
        asyncio.create_task(stdout(streams.stdout)),
        asyncio.create_task(stderr(streams.stderr)),
        asyncio.create_task(write()),
    ]
    watcher = asyncio.create_task(wait_for_exit())
    try:
        await asyncio.gather(*tasks, watcher)
        return transport.get_returncode()
    finally:
        for task in (*tasks, watcher):
            task.cancel()
        await asyncio.gather(*tasks, watcher, return_exceptions=True)
        cleanup = asyncio.create_task(_stop_cli(transport, streams, log))
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await cleanup
            raise


def redact(text: str) -> str:
    # JSON escapes may contain isolated surrogates.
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


class TaskStore:
    """Run SQLite operations on worker threads, with one writer per panel."""

    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("""CREATE TABLE IF NOT EXISTS tasks (
                seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL,
                sid TEXT NOT NULL, agent TEXT NOT NULL, instruction TEXT NOT NULL,
                workspace TEXT NOT NULL, requested_workspace TEXT NOT NULL, new_session INTEGER NOT NULL,
                created REAL NOT NULL, started REAL, ended REAL, status TEXT NOT NULL,
                output TEXT NOT NULL, result TEXT NOT NULL, truncated INTEGER NOT NULL,
                failure TEXT, exit_code INTEGER, cli_error INTEGER
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS sessions (
                sid TEXT NOT NULL, workspace TEXT NOT NULL, agent TEXT NOT NULL,
                executable TEXT NOT NULL, session_id TEXT,
                PRIMARY KEY(sid, workspace, agent, executable)
            )""")
            db.execute(
                """UPDATE tasks SET status='interrupted', ended=?
                          WHERE status IN ('queued', 'running')""",
                (time.time(),),
            )
            self.records = []
            for row in db.execute("SELECT * FROM tasks ORDER BY seq"):
                record = {
                    k: row[k] for k in row.keys() if k != "seq" and row[k] is not None
                }
                record["offset"] = len(record["output"])
                record["truncated"] = bool(record["truncated"])
                if "cli_error" in record:
                    record["cli_error"] = bool(record["cli_error"])
                record["new_session"] = bool(record["new_session"])
                self.records.append(record)

    def resume(self, identity):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                """SELECT session_id FROM sessions
                WHERE sid=? AND workspace=? AND agent=? AND executable=?""",
                identity,
            ).fetchone()
        if row and row[0] is None:
            raise TaskError(
                "missingSession",
                "Previous CLI session ID is unavailable. Start a new conversation with new_session=true.",
            )
        return row[0] if row else None

    def write(self, records, session=None, removed=None):
        with closing(sqlite3.connect(self.path)) as db, db:
            if removed is not None:
                db.execute("DELETE FROM tasks WHERE id=?", (removed,))
            db.executemany(
                """INSERT INTO tasks
                (id,sid,agent,instruction,workspace,requested_workspace,new_session,created,started,ended,status,output,result,truncated,failure,exit_code,cli_error)
                VALUES (:id,:sid,:agent,:instruction,:workspace,:requested_workspace,:new_session,:created,:started,:ended,:status,:output,:result,:truncated,:failure,:exit_code,:cli_error)
                ON CONFLICT(id) DO UPDATE SET
                    started=excluded.started, ended=excluded.ended, status=excluded.status,
                    output=excluded.output, result=excluded.result, truncated=excluded.truncated,
                    failure=excluded.failure, exit_code=excluded.exit_code, cli_error=excluded.cli_error""",
                (
                    dict.fromkeys(
                        ("started", "ended", "failure", "exit_code", "cli_error")
                    )
                    | r
                    for r in records
                ),
            )
            if session is not None:
                db.execute(
                    """INSERT INTO sessions (sid,workspace,agent,executable,session_id)
                    VALUES (?,?,?,?,?) ON CONFLICT(sid,workspace,agent,executable)
                    DO UPDATE SET session_id=excluded.session_id""",
                    session,
                )


def queue_key(record):
    return record["sid"], os.path.normcase(record["workspace"])


class TaskPanel:
    def __init__(self, plugin, data: Path):
        self.plugin = plugin
        self.data = data.resolve()
        self.data.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.data.chmod(0o700)
        self.store = TaskStore(self.data / "tasks.sqlite3")
        self.records = self.store.records
        self.workers: dict[tuple[str, str], asyncio.Task] = {}
        self.stopping = set()
        self._prompts = {}
        self.closing = False
        self.lock = asyncio.Lock()
        self._save_lock = asyncio.Lock()
        self.listeners = set()

    def notify(self, task_id=None):
        for listener in self.listeners:
            listener(task_id)

    async def save(self, *records, session=None, removed=None):
        if not records:
            return
        async with self._save_lock:
            write = asyncio.create_task(
                asyncio.to_thread(
                    self.store.write, [r.copy() for r in records], session, removed
                )
            )
            try:
                await asyncio.shield(write)
            except asyncio.CancelledError:
                await write
                raise
            finally:
                self.notify()

    def identity(self, record):
        agent = record["agent"]
        cfg = self.plugin.plugin_cfg.get(agent) or {}
        return (*queue_key(record), agent, str(cfg.get("executable") or agent).strip())

    def allowed(self, sid):
        if (
            not isinstance(sid, str)
            or not sid
            or len(sid) > 512
            or not self.plugin._session_is_allowed(sid)
        ):
            raise ValueError("Session is not allowed")

    async def submit(
        self, sid, agent, prompt, queue=False, *, workspace="", new_session=False
    ):
        self.allowed(sid)
        if (
            not isinstance(new_session, bool)
            or not isinstance(agent, str)
            or agent not in {"codex", "claude"}
            or not isinstance(prompt, str)
            or not prompt.strip()
            or len(prompt) > 16000
        ):
            raise ValueError("Invalid agent or instruction (1–16000 characters)")
        try:
            prompt.encode("utf-8")
            sid.encode("utf-8")
            if isinstance(workspace, str):
                workspace.encode("utf-8")
        except UnicodeError as exc:
            raise ValueError("Instruction and session must be valid Unicode") from exc
        root = await asyncio.to_thread(self.plugin._resolve_workspace, sid, workspace)
        key = (sid, os.path.normcase(str(root)))
        async with self.lock:
            if self.closing:
                raise ValueError("Plugin is shutting down")
            if key in self.stopping:
                raise ValueError("Session is being cancelled")
            pending = [
                r for r in self.records if queue_key(r) == key and r["status"] in ACTIVE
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
            record = dict(
                id=uuid.uuid4().hex,
                sid=sid,
                workspace=str(root),
                requested_workspace=workspace.strip(),
                new_session=new_session,
                agent=agent,
                instruction=redact(prompt),
                status="queued",
                created=time.time(),
                output="",
                offset=0,
                result="",
                truncated=False,
            )
            old = (
                next((r for r in self.records if r["status"] not in ACTIVE), None)
                if len(self.records) >= 100
                else None
            )
            self.records.append(record)
            self._prompts[record["id"]] = prompt
            try:
                await self.save(record, removed=old["id"] if old else None)
            except asyncio.CancelledError:
                record.update(
                    status="cancelled", ended=time.time(), result="Submission cancelled"
                )
                self._prompts.pop(record["id"], None)
                await self.save(record, removed=old["id"] if old else None)
                if old:
                    self.records.remove(old)
                raise
            except Exception:
                self._prompts.pop(record["id"], None)
                self.records.remove(record)
                self.notify()
                raise
            if old:
                self.records.remove(old)
            if key not in self.workers:
                self.workers[key] = asyncio.create_task(self.run(key))
            return {"id": record["id"], "status": "queued", "workspace": str(root)}

    def _discard_pending(self, key, reason):
        changed = []
        for r in self.records:
            if queue_key(r) == key and r["status"] in ACTIVE:
                r.update(status="cancelled", ended=time.time(), result=reason)
                self._prompts.pop(r["id"], None)
                changed.append(r)
        return changed

    async def run(self, key):
        try:
            while not self.closing:
                async with self.lock:
                    current = next(
                        (
                            r
                            for r in self.records
                            if r["status"] == "queued" and queue_key(r) == key
                        ),
                        None,
                    )
                    if not current or self.closing or key in self.stopping:
                        break
                    self.allowed(current["sid"])
                    current.update(status="running", started=time.time())
                session = None
                try:
                    await self.save(current)
                    status, session_id = await asyncio.wait_for(
                        self.execute(current), self.plugin.timeout_seconds
                    )
                    current["status"] = status
                    if status == "completed":
                        session = (*self.identity(current), session_id)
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
                        result=str(exc)
                        if isinstance(exc, TaskError)
                        else f"Task failed ({type(exc).__name__}). Check KiraAI logs.",
                    )
                current["ended"] = time.time()
                self._prompts.pop(current["id"], None)
                discarded = (
                    []
                    if current["status"] == "completed"
                    else self._discard_pending(
                        key, "Queue stopped; submit explicitly to continue"
                    )
                )
                await self.save(current, *discarded, session=session)
                await self.plugin._panel_notice(current)
        finally:
            self.workers.pop(key, None)
            await self.save(*self._discard_pending(key, "Queue stopped"))

    async def execute(self, record):
        agent = record["agent"]
        resume = (
            None
            if record["new_session"]
            else await asyncio.to_thread(self.store.resume, self.identity(record))
        )
        sessions = {agent: resume}
        root = Path(record["workspace"])

        def prepare():
            if root.resolve() != root:
                raise ValueError("Workspace has been redirected")
            root.mkdir(parents=True, exist_ok=True)

        await asyncio.to_thread(prepare)
        command = self.plugin._build_command(agent, "", resume)
        if os.name == "nt":
            # Resolve npm .cmd shims before changing directories.
            executable = await asyncio.to_thread(shutil.which, command[0])
            if not executable:
                raise FileNotFoundError(command[0])
            command[0] = os.path.abspath(executable)

        async def read_stderr(stream):
            decoder = codecs.getincrementaldecoder("utf-8")("backslashreplace")
            while True:
                chunk = await stream.read(16384)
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
            buffer = bytearray()
            while chunk := await stream.read(65536):
                pieces = chunk.split(b"\n")
                for index, part in enumerate(pieces):
                    buffer.extend(part)
                    if len(buffer) > 8 * 1024 * 1024:
                        raise TaskError("eventTooLarge", "CLI event exceeds 8 MiB")
                    if index < len(pieces) - 1:
                        self.consume(record, buffer, sessions, agent)
                        buffer.clear()
            if buffer:
                self.consume(record, buffer, sessions, agent)

        exit_code = await _run_cli(
            command,
            root,
            self._prompts[record["id"]],
            read,
            read_stderr,
            self.plugin.log,
        )
        if exit_code or record.get("cli_error"):
            record["failure"] = "cliFailed"
            record["exit_code"] = exit_code
            reason = f"exit {exit_code}" if exit_code else "error event"
            record["result"] = f"{agent} failed ({reason}). Check KiraAI logs."
            self.plugin.log.error(
                "CC Bridge task %s: %s", record["id"], record["result"]
            )
            return "failed", None
        if not record["result"]:
            record["result"] = (
                record["output"][-self.plugin.max_output_chars :]
                or "CLI ended without text output"
            )
        return "completed", sessions[agent]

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
        if record["truncated"]:
            return
        available = LIMIT - len(record["output"])
        record["output"] += text[:available]
        record["offset"] = len(record["output"])
        record["truncated"] |= len(text) > available
        self.notify(record.get("id"))

    async def cancel(self, sid, task_id=None, *, workspace=""):
        self.allowed(sid)
        if task_id is None:
            root = await asyncio.to_thread(
                self.plugin._resolve_workspace, sid, workspace
            )
            key = (sid, os.path.normcase(str(root)))
        async with self.lock:
            if task_id is not None:
                target = next(
                    (
                        r
                        for r in self.records
                        if r["sid"] == sid
                        and r["id"] == task_id
                        and r["status"] in ACTIVE
                    ),
                    None,
                )
                if not target:
                    raise LookupError("Task is no longer active")
                key = queue_key(target)
            if self.closing or key in self.stopping:
                raise ValueError("Queue is already stopping")
            if not any(
                queue_key(r) == key and r["status"] == "running" for r in self.records
            ):
                await self.save(*self._discard_pending(key, "Queue cancelled"))
                return {"status": "cancelled"}
            self.stopping.add(key)
            worker = self.workers[key]
            worker.cancel()
        try:
            await asyncio.shield(worker)
        finally:
            self.stopping.discard(key)
        return {"status": "cancelled"}

    async def close(self):
        async with self.lock:
            self.closing = True
            self.notify()
            workers = list(self.workers.values())
            for key, worker in self.workers.items():
                if key not in self.stopping:
                    worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        remaining = [r for r in self.records if r["status"] in ACTIVE]
        for record in remaining:
            record.update(
                status="cancelled", ended=time.time(), result="Plugin shut down"
            )
        self._prompts.clear()
        self.workers.clear()
        await self.save(*remaining)

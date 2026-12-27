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

MESSAGE_LIMIT = 50000
HISTORY_LIMIT = 100000
MESSAGE_COUNT = 1000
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


def assistant_text(payload):
    """Extract visible CLI messages without tool arguments or reasoning."""
    kind = payload.get("type")
    if kind == "item.completed":
        item = payload.get("item")
        if isinstance(item, dict) and item.get("type") == "agent_message":
            return item.get("text")
    elif kind == "assistant":
        message = payload.get("message")
        if isinstance(message, dict):
            return "\n".join(
                c["text"]
                for c in message.get("content", [])
                if isinstance(c, dict)
                and c.get("type") == "text"
                and isinstance(c.get("text"), str)
            )
    elif kind == "result" and isinstance(payload.get("result"), str):
        return payload["result"]
    return None


def append_message(record, text, *, created=None, clipped=False):
    messages = record["messages"]
    messages.append(
        dict(
            seq=messages[-1]["seq"] + 1 if messages else 1,
            type="assistant",
            content=text[:MESSAGE_LIMIT],
            created=time.time() if created is None else created,
            clipped=clipped or len(text) > MESSAGE_LIMIT,
        )
    )
    size = sum(len(m["content"]) for m in messages)
    while size > HISTORY_LIMIT or len(messages) > MESSAGE_COUNT:
        size -= len(messages.pop(0)["content"])


def task_result(record, limit):
    if record.get("reason"):
        text, clipped = record["reason"], False
    elif record["status"] != "completed":
        return ""
    elif record["messages"]:
        last = record["messages"][-1]
        text, clipped = last["content"], last["clipped"]
    else:
        return "CLI ended without text output"
    if clipped or len(text) > limit:
        marker = "\n[truncated]"
        return text[: max(0, limit - len(marker))] + marker[:limit]
    return text


class TaskStore:
    """Run SQLite operations on worker threads, with one writer per panel."""

    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            legacy = any(
                row["name"] == "output"
                for row in db.execute("PRAGMA table_info(tasks)")
            )
            if legacy:
                db.execute("ALTER TABLE tasks RENAME TO old_tasks")
            db.execute("""CREATE TABLE IF NOT EXISTS tasks (
                seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL,
                sid TEXT NOT NULL, agent TEXT NOT NULL, instruction TEXT NOT NULL,
                workspace TEXT NOT NULL, requested_workspace TEXT NOT NULL, new_session INTEGER NOT NULL,
                created REAL NOT NULL, started REAL, ended REAL, status TEXT NOT NULL,
                reason TEXT,
                failure TEXT, exit_code INTEGER, cli_error INTEGER
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS messages (
                task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                seq INTEGER NOT NULL, type TEXT NOT NULL, content TEXT NOT NULL,
                created REAL NOT NULL, clipped INTEGER NOT NULL,
                PRIMARY KEY(task_id,seq)
            )""")
            if legacy:
                self._migrate(db)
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
                record["messages"] = [
                    dict(m, clipped=bool(m["clipped"]))
                    for m in db.execute(
                        "SELECT seq,type,content,created,clipped FROM messages WHERE task_id=? ORDER BY seq",
                        (record["id"],),
                    )
                ]
                if "cli_error" in record:
                    record["cli_error"] = bool(record["cli_error"])
                record["new_session"] = bool(record["new_session"])
                self.records.append(record)

    @classmethod
    def _migrate(cls, db):
        # The previous flat transcript did not preserve message boundaries.
        for row in db.execute("SELECT * FROM old_tasks ORDER BY seq"):
            r = dict(row, messages=[])
            output = r.pop("output").removesuffix("\n")
            result = r.pop("result")
            if r["status"] == "completed" and result:
                if output == result or output.endswith("\n" + result):
                    output = output[: -len(result)].removesuffix("\n")
            else:
                r["reason"] = result or None
                result = ""
            if output:
                append_message(
                    r, output, created=r["created"], clipped=bool(r["truncated"])
                )
            if result:
                append_message(r, result, created=r["ended"] or r["created"])
                r["messages"][-1]["type"] = "final"
            cls._write_tasks(db, [r])
        db.execute("DROP TABLE old_tasks")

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

    def append(self, record):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            self._write_messages(db, record)

    def write(self, records, session=None, removed=None):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            if removed is not None:
                db.execute("DELETE FROM tasks WHERE id=?", (removed,))
            self._write_tasks(db, records)
            if session is not None:
                db.execute(
                    """INSERT INTO sessions (sid,workspace,agent,executable,session_id)
                    VALUES (?,?,?,?,?) ON CONFLICT(sid,workspace,agent,executable)
                    DO UPDATE SET session_id=excluded.session_id""",
                    session,
                )

    @staticmethod
    def _write_tasks(db, records):
        db.executemany(
            """INSERT INTO tasks
            (id,sid,agent,instruction,workspace,requested_workspace,new_session,created,started,ended,status,reason,failure,exit_code,cli_error)
            VALUES (:id,:sid,:agent,:instruction,:workspace,:requested_workspace,:new_session,:created,:started,:ended,:status,:reason,:failure,:exit_code,:cli_error)
            ON CONFLICT(id) DO UPDATE SET
                started=excluded.started, ended=excluded.ended, status=excluded.status,
                reason=excluded.reason,
                failure=excluded.failure, exit_code=excluded.exit_code, cli_error=excluded.cli_error""",
            (
                dict.fromkeys(
                    ("started", "ended", "reason", "failure", "exit_code", "cli_error")
                )
                | r
                for r in records
            ),
        )
        for r in records:
            TaskStore._write_messages(db, r)

    @staticmethod
    def _write_messages(db, r):
        messages = r["messages"]
        if not messages:
            return
        key = r["id"]
        first = messages[0]["seq"]
        if first > 1:
            db.execute("DELETE FROM messages WHERE task_id=? AND seq<?", (key, first))
        last = (
            db.execute(
                "SELECT max(seq) FROM messages WHERE task_id=?", (key,)
            ).fetchone()[0]
            or 0
        )
        db.executemany(
            "INSERT INTO messages(task_id,seq,type,content,created,clipped) VALUES (?,?,?,?,?,?)",
            (
                (key, m["seq"], m["type"], m["content"], m["created"], m["clipped"])
                for m in messages[max(0, last - first + 1) :]
            ),
        )
        if messages[-1]["type"] == "final" and last == messages[-1]["seq"]:
            db.execute(
                "UPDATE messages SET type='final' WHERE task_id=? AND seq=? AND type!='final'",
                (key, last),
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

    async def save(self, *records, session=None, removed=None, incremental=False):
        if not records:
            return
        async with self._save_lock:
            rows = [dict(r, messages=r["messages"].copy()) for r in records]
            operation = (
                asyncio.to_thread(self.store.append, rows[0])
                if incremental
                else asyncio.to_thread(self.store.write, rows, session, removed)
            )
            write = asyncio.create_task(operation)
            try:
                await asyncio.shield(write)
            except asyncio.CancelledError:
                await write
                raise
            finally:
                self.notify(records[0]["id"] if incremental else None)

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
                messages=[],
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
                    status="cancelled", ended=time.time(), reason="Submission cancelled"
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
                r.update(status="cancelled", ended=time.time(), reason=reason)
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
                        if current["messages"]:
                            current["messages"][-1] = dict(
                                current["messages"][-1], type="final"
                            )
                        session = (*self.identity(current), session_id)
                except asyncio.TimeoutError:
                    current.update(status="timed_out", reason="Task timed out")
                except asyncio.CancelledError:
                    current.update(status="cancelled", reason="Task cancelled")
                except Exception as exc:
                    self.plugin.log.exception("CC Bridge task %s failed", current["id"])
                    current.update(
                        status="failed",
                        failure=exc.code
                        if isinstance(exc, TaskError)
                        else "executionFailed",
                        reason=str(exc)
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
                messages = record["messages"]
                previous = messages[-1] if messages else None
                pieces = chunk.split(b"\n")
                for index, part in enumerate(pieces):
                    buffer.extend(part)
                    if len(buffer) > 8 * 1024 * 1024:
                        raise TaskError("eventTooLarge", "CLI event exceeds 8 MiB")
                    if index < len(pieces) - 1:
                        self.consume(record, buffer, sessions, agent)
                        buffer.clear()
                if messages and messages[-1] is not previous:
                    await self.save(record, incremental=True)
            if buffer:
                self.consume(record, buffer, sessions, agent)
                await self.save(record, incremental=True)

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
            record["reason"] = f"{agent} failed ({reason}). Check KiraAI logs."
            self.plugin.log.error(
                "CC Bridge task %s: %s", record["id"], record["reason"]
            )
            return "failed", None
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
        text = assistant_text(payload)
        if not text:
            return
        text = redact(str(text))
        messages = record["messages"]
        if (
            kind == "result"
            and messages
            and messages[-1]["clipped"] == (len(text) > MESSAGE_LIMIT)
            and messages[-1]["content"] == text[:MESSAGE_LIMIT]
        ):
            return
        append_message(record, text)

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
                status="cancelled", ended=time.time(), reason="Plugin shut down"
            )
        self._prompts.clear()
        self.workers.clear()
        await self.save(*remaining)

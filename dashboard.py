"""Per-workspace task queues and their lifecycle."""

import asyncio
import os
import time
import uuid
from collections import deque
from pathlib import Path

from . import cli
from .task_messages import ACTIVE, TaskError, redact
from .task_store import TaskStore
from .native_sessions import delete_native


def queue_key(record):
    return record["sid"], os.path.normcase(record["workspace"])


class TaskPanel:
    def __init__(self, plugin, data: Path):
        self.plugin = plugin
        self.data = data.resolve()
        self.data.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.data.chmod(0o700)
        self.store = TaskStore(self.data / "conversations.sqlite3")
        self.active = {}
        self.workers: dict[tuple[str, str], asyncio.Task] = {}
        self.stopping = set()
        self.deleting = {}
        self._prompts = {}
        self.closing = False
        self.lock = asyncio.Lock()
        # Serialize snapshots with commits so subscriptions never miss a delta.
        self.store_lock = asyncio.Lock()
        self.listeners = set()

    def notify(self, kind, data=None):
        for listener in self.listeners:
            listener(kind, data)

    @staticmethod
    def _changes(record):
        messages = record["messages"]
        added = []
        for message in reversed(messages):
            if message["seq"] <= record.get("saved_seq", 0):
                break
            added.append(message)
        added.reverse()
        return dict(
            record,
            messages=added,
            first_seq=messages[0]["seq"] if messages else 1,
            final_seq=messages[-1]["seq"]
            if messages and messages[-1]["type"] == "final"
            else None,
        )

    async def save(self, *records, session=None, incremental=False):
        if not records:
            return
        async with self.store_lock:
            rows = [
                dict(
                    self._changes(r),
                    normalized_workspace=queue_key(r)[1],
                    executable=self.scope(r)[3],
                )
                for r in records
            ]
            operation = (
                asyncio.to_thread(self.store.append, rows[0])
                if incremental
                else asyncio.to_thread(self.store.write, rows, session)
            )
            write = asyncio.create_task(operation)
            try:
                removed = await asyncio.shield(write)
            except asyncio.CancelledError:
                removed = await write
                self._committed(records, rows, incremental, removed)
                raise
            self._committed(records, rows, incremental, removed)

    def _committed(self, records, rows, incremental, removed):
        for record, row in zip(records, rows, strict=True):
            if row["messages"]:
                record["saved_seq"] = row["messages"][-1]["seq"]
            if row["status"] not in ACTIVE:
                self.active.pop(row["id"], None)
            self.notify("messages" if incremental else "task", row)
        for key, sid in removed or ():
            self.notify("removed", {"id": key, "sid": sid})

    def scope(self, record):
        agent = record["agent"]
        cfg = self.plugin.plugin_cfg.get(agent) or {}
        return (*queue_key(record), agent, str(cfg.get("executable") or agent).strip())

    def identity(self, record):
        return (*self.scope(record), record["conversation_id"])

    def allowed(self, sid):
        if (
            not isinstance(sid, str)
            or not sid
            or len(sid) > 512
            or not self.plugin._session_is_allowed(sid)
        ):
            raise ValueError("Session is not allowed")

    async def submit(
        self,
        sid,
        agent,
        prompt,
        queue=False,
        *,
        workspace="",
        new_session=False,
        conversation_id=None,
    ):
        self.allowed(sid)
        if conversation_id is not None and (
            new_session
            or not isinstance(conversation_id, str)
            or len(conversation_id) != 32
        ):
            raise ValueError("Invalid conversation ID")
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
                r
                for r in self.active.values()
                if queue_key(r) == key and r["status"] in ACTIVE
            ]
            if pending and (not queue or pending[0]["agent"] != agent):
                raise ValueError(
                    "Session already has a task; append to the same agent explicitly"
                )
            if len(pending) >= 9 or len(self.active) >= 32:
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
                messages=deque(),
            )
            if not new_session:
                conversation_id = await asyncio.to_thread(
                    self.store.conversation, self.scope(record), conversation_id
                )
            if conversation_id in self.deleting:
                raise ValueError("Conversation is being deleted")
            record["conversation_id"] = conversation_id or uuid.uuid4().hex
            self.active[record["id"]] = record
            self._prompts[record["id"]] = prompt
            try:
                await self.save(record)
            except asyncio.CancelledError:
                record.update(
                    status="cancelled", ended=time.time(), reason="Submission cancelled"
                )
                self._prompts.pop(record["id"], None)
                await self.save(record)
                raise
            except Exception:
                self._prompts.pop(record["id"], None)
                self.active.pop(record["id"], None)
                raise
            if key not in self.workers:
                self.workers[key] = asyncio.create_task(self.run(key))
            return {
                "id": record["id"],
                "conversation_id": record["conversation_id"],
                "status": "queued",
                "workspace": str(root),
            }

    def _discard_pending(self, key, reason):
        changed = []
        for r in self.active.values():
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
                            for r in self.active.values()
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
        resume = await asyncio.to_thread(self.store.resume, self.identity(record))
        return await cli.execute(
            self.plugin, record, resume, self._prompts[record["id"]], self.save
        )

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
                        for r in self.active.values()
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
                queue_key(r) == key and r["status"] == "running"
                for r in self.active.values()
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

    async def delete_conversation(self, conversation_id, sid, last_id, native):
        self.allowed(sid)
        async with self.lock:
            if (
                self.closing
                or conversation_id in self.deleting
                or any(
                    r["conversation_id"] == conversation_id
                    for r in self.active.values()
                )
            ):
                raise LookupError("Conversation is busy")
            operation = asyncio.create_task(
                self._delete(conversation_id, sid, last_id, native)
            )
            self.deleting[conversation_id] = operation
            operation.add_done_callback(
                lambda _: self.deleting.pop(conversation_id, None)
            )
        await asyncio.shield(operation)

    async def _delete(self, conversation_id, sid, last_id, native):
        row, ids = await asyncio.to_thread(
            self.store.deletion_target, conversation_id, sid, last_id, native
        )
        if native:
            executable = self.scope(row)[3]
            if executable != row["executable"]:
                raise LookupError("Configured CLI executable has changed")
            try:
                await asyncio.to_thread(
                    delete_native, row["agent"], executable, row["workspace"], ids
                )
            except Exception as exc:
                self.plugin.log.exception(
                    "Native deletion failed for conversation %s", conversation_id
                )
                raise RuntimeError("Native deletion failed") from exc
        async with self.store_lock:
            await asyncio.to_thread(
                self.store.delete_conversation, conversation_id, sid
            )
            self.notify("deleted", {"sid": sid, "conversation_id": conversation_id})

    async def close(self):
        async with self.lock:
            self.closing = True
            self.notify("closing")
            workers = [*self.workers.values(), *self.deleting.values()]
            for key, worker in self.workers.items():
                if key not in self.stopping:
                    worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        remaining = [r for r in self.active.values() if r["status"] in ACTIVE]
        for record in remaining:
            record.update(
                status="cancelled", ended=time.time(), reason="Plugin shut down"
            )
        self._prompts.clear()
        self.workers.clear()
        await self.save(*remaining)

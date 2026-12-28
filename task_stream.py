"""Authenticated task updates for a single dashboard connection."""

import asyncio
from contextlib import suppress

from fastapi import HTTPException, WebSocketDisconnect

from .task_messages import PREVIEW_LIMIT


async def dashboard_sessions(plugin):
    allowed = plugin.allowed_sessions
    if "*" not in allowed:
        return sorted(allowed)

    ids = allowed - {"*"}
    try:
        records = await plugin.ctx.session_mgr.get_sessions(include_content=False)
        ids.update(row.sid for row in records if len(row.sid.split(":", 2)) == 3)
    except Exception:
        plugin.log.exception("Failed to list KiraAI sessions")
    try:
        history = await plugin.ctx.message_history.list_sessions()
        ids.update(
            row.session_id for row in history if len(row.session_id.split(":", 2)) == 3
        )
    except Exception:
        plugin.log.exception("Failed to list KiraAI message history sessions")
    return sorted(sid for sid in ids if plugin._session_is_allowed(sid))


def task_data(record, *, detail=False):
    return {
        **{
            k: record[k]
            for k in (
                "id",
                "conversation_id",
                "sid",
                "agent",
                "workspace",
                "requested_workspace",
                "created",
                "status",
            )
        },
        "new_session": bool(record.get("new_session")),
        **{k: record[k] for k in ("failure", "exit_code") if k in record},
        "instruction": record["instruction"]
        if detail
        else record["instruction"][:PREVIEW_LIMIT],
    }


def output(record):
    return {k: record[k] for k in ("id", "first_seq", "final_seq", "messages")}


async def stream_tasks(ws, plugin):
    from webui.utils import verify_session_token

    token = ws.cookies.get("kira_token")
    # Browsers cannot read a close code when the handshake is rejected.
    await ws.accept()
    try:
        verify_session_token(token or "", ws.app.state)
    except HTTPException:
        await ws.close(code=4003)
        return
    try:
        panel = plugin._require_panel()
    except HTTPException:
        await ws.close(code=1012)
        return
    events = asyncio.Queue(maxsize=64)
    selected = None
    overflow = False

    def enqueue(event):
        nonlocal overflow
        if events.full():
            overflow = True
        else:
            events.put_nowait(event)

    def notify(kind, record):
        if kind == "closing":
            enqueue(None)
            return
        if not plugin._session_is_allowed(record["sid"]):
            return
        if kind == "deleted":
            enqueue({"type": "deleted", "conversation_id": record["conversation_id"]})
            return
        key = record["id"]
        if kind == "removed":
            enqueue({"type": "removed", "id": key})
        elif kind == "task":
            enqueue({"type": "task", "task": task_data(record)})
        if (
            key == selected
            and kind != "removed"
            and (record["messages"] or record["final_seq"])
        ):
            enqueue({"type": "messages", **output(record)})

    async def receive():
        nonlocal selected
        try:
            while True:
                key = await ws.receive_text()
                verify_session_token(token, ws.app.state)
                async with panel.store_lock:
                    selected = key or None
                    if not selected:
                        continue
                    record = await asyncio.to_thread(panel.store.detail, key)
                    if not record or not plugin._session_is_allowed(record["sid"]):
                        enqueue({"type": "missing", "id": key})
                        selected = None
                        continue
                    detail = task_data(record, detail=True)
                    detail["turns"] = await asyncio.to_thread(
                        panel.store.previous_turns, record
                    )
                    messages = detail["messages"] = record["messages"]
                    detail["first_seq"] = messages[0]["seq"] if messages else 1
                    enqueue({"type": "detail", "detail": detail})
        finally:
            enqueue(None)

    reader = None
    try:
        sessions = await dashboard_sessions(plugin)
        async with panel.store_lock:
            tasks = await asyncio.to_thread(panel.store.summaries)
            enqueue(
                {
                    "type": "snapshot",
                    "tasks": [r for r in tasks if plugin._session_is_allowed(r["sid"])],
                    "sessions": sessions,
                    "allow_custom_workspace": plugin.custom_workspaces,
                }
            )
            panel.listeners.add(notify)
        reader = asyncio.create_task(receive())
        while True:
            event = await events.get()
            if panel.closing:
                await ws.close(code=1012)
                return
            if reader.done():
                await reader
                return
            if overflow:
                await ws.close(code=1013)
                return
            verify_session_token(token, ws.app.state)
            await asyncio.wait_for(ws.send_json(event), 10)
    except HTTPException:
        await ws.close(code=4003)
    except asyncio.TimeoutError:
        await ws.close(code=1013)
    except WebSocketDisconnect:
        pass
    finally:
        panel.listeners.discard(notify)
        if reader:
            reader.cancel()
            with suppress(asyncio.CancelledError, WebSocketDisconnect, HTTPException):
                await reader

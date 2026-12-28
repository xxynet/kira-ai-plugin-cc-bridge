"""Authenticated task updates for a single dashboard connection."""

import asyncio
from contextlib import suppress

from fastapi import HTTPException, WebSocketDisconnect

from .task_messages import PREVIEW_LIMIT


def task_data(record, *, detail=False):
    return {
        **{
            k: record[k]
            for k in (
                "id",
                "sid",
                "agent",
                "workspace",
                "requested_workspace",
                "created",
                "status",
            )
        },
        **{k: record[k] for k in ("failure", "exit_code") if k in record},
        "instruction": record["instruction"]
        if detail
        else record["instruction"][:PREVIEW_LIMIT],
    }


def output(record):
    return {k: record[k] for k in ("id", "first_seq", "final_seq", "messages")}


async def stream_tasks(ws, plugin):
    from webui.utils import verify_session_token

    origin = ws.headers.get("origin")
    token = ws.cookies.get("kira_token")
    scheme = "https" if ws.url.scheme == "wss" else "http"
    if origin != f"{scheme}://{ws.url.netloc}":
        await ws.close(code=1008)
        return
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
                    messages = detail["messages"] = record["messages"]
                    detail["first_seq"] = messages[0]["seq"] if messages else 1
                    enqueue({"type": "detail", "detail": detail})
        finally:
            enqueue(None)

    reader = None
    try:
        async with panel.store_lock:
            tasks = await asyncio.to_thread(panel.store.summaries)
            enqueue(
                {
                    "type": "snapshot",
                    "tasks": [r for r in tasks if plugin._session_is_allowed(r["sid"])],
                    "sessions": sorted(
                        s
                        for s in plugin.allowed_sessions
                        if s != "*" and plugin._session_is_allowed(s)
                    ),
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

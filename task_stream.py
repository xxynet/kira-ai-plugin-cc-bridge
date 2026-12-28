"""Authenticated task updates for a single dashboard connection."""

import asyncio
from contextlib import suppress

from fastapi import HTTPException, WebSocketDisconnect


def summary(record):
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
        "instruction": record["instruction"][:160],
    }


def message_delta(record, after):
    messages = record["messages"]
    first = messages[0]["seq"] if messages else 1
    return {
        "first_seq": first,
        "final_seq": messages[-1]["seq"]
        if messages and messages[-1]["type"] == "final"
        else None,
        "messages": messages[max(0, after - first + 1) :],
    }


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
    changed = asyncio.Event()
    selected = None
    reset = True
    refresh = True

    def notify(task_id=None):
        nonlocal refresh
        if task_id is None:
            refresh = True
        if task_id is None or task_id == selected:
            changed.set()

    async def receive():
        nonlocal selected, reset
        try:
            while True:
                value = await ws.receive_text()
                selected = value or None
                reset = True
                changed.set()
        finally:
            changed.set()

    panel.listeners.add(notify)
    reader = asyncio.create_task(receive())
    previous = {}
    records = {}
    cursor = 0
    sessions = None
    changed.set()
    try:
        while True:
            await changed.wait()
            changed.clear()
            if reader.done():
                await reader
                return
            if panel.closing:
                await ws.close(code=1012)
                return
            verify_session_token(token, ws.app.state)
            message = {}
            if refresh:
                refresh = False
                records = {
                    r["id"]: r
                    for r in reversed(panel.records)
                    if plugin._session_is_allowed(r["sid"])
                }
                current = {key: summary(r) for key, r in records.items()}
                if sessions is None:
                    message.update(
                        snapshot=True, allow_custom_workspace=plugin.custom_workspaces
                    )
                if message or current != previous:
                    message["tasks"] = [
                        r for key, r in current.items() if previous.get(key) != r
                    ]
                    message["removed"] = list(previous.keys() - current.keys())
                    allowed = sorted(
                        s
                        for s in (
                            {r["sid"] for r in records.values()}
                            | plugin.allowed_sessions
                        )
                        if s != "*" and plugin._session_is_allowed(s)
                    )
                    if allowed != sessions:
                        sessions = message["sessions"] = allowed
                previous = current
            first, reset = reset, False
            if first:
                cursor = 0
            if selected:
                r = records.get(selected)
                if not r:
                    message["missing"] = selected
                elif (
                    first
                    or any(task["id"] == selected for task in message.get("tasks", []))
                    or (r["messages"] and cursor < r["messages"][-1]["seq"])
                ):
                    detail = {
                        key: r[key]
                        for key in ("id", "status", "failure", "exit_code")
                        if key in r
                    }
                    if first:
                        detail.update(summary(r), instruction=r["instruction"])
                    detail.update(message_delta(r, cursor), reset=first)
                    if detail["messages"]:
                        cursor = detail["messages"][-1]["seq"]
                    message["detail"] = detail
            if message:
                await asyncio.wait_for(ws.send_json(message), 10)
    except HTTPException:
        await ws.close(code=4003)
    except asyncio.TimeoutError:
        await ws.close(code=1013)
    except WebSocketDisconnect:
        pass
    finally:
        panel.listeners.discard(notify)
        reader.cancel()
        with suppress(asyncio.CancelledError, WebSocketDisconnect):
            await reader

"""Plugin contract tests using a minimal KiraAI interface fixture, not a live host."""

import asyncio
import importlib.util
import json
from pathlib import Path
import sys
import types
from types import SimpleNamespace

from fastapi import HTTPException
import pytest


@pytest.fixture
def plugin_module(monkeypatch):
    class BasePlugin:
        def __init__(self, ctx, cfg):
            self.ctx, self.plugin_cfg = ctx, cfg

    class Decorators:
        def __getattr__(self, name):
            def decorator(*args, **kwargs):
                def apply(func):
                    func.registration = (name, args, kwargs)
                    return func

                return apply

            return decorator

    def validate(sid):
        parts = sid.split(":", 2)
        if len(parts) != 3 or not all(parts):
            raise ValueError("Invalid session routing key")

    modules = {
        "core": {},
        "core.agent.workspace": {
            "get_workspace_root": lambda sid: (
                Path.cwd() / "workspaces" / sid.replace(":", "_")
            ),
            "resolve_workspace_path": lambda sid, path: (
                Path.cwd() / "workspaces" / sid.replace(":", "_") / path
            ),
        },
        "core.chat.session": {
            "Session": SimpleNamespace(from_sid=lambda sid: validate(sid))
        },
        "core.chat": {"KiraMessageBatchEvent": object, "MessageChain": list},
        "core.chat.message_elements": {"Text": str},
        "core.plugin": {
            "BasePlugin": BasePlugin,
            "Priority": SimpleNamespace(LOW=1),
            "logger": SimpleNamespace(info=lambda *a: None, warning=lambda *a: None),
            "on": Decorators(),
            "register": Decorators(),
        },
        "core.plugin.pages": {
            "PageMenu": lambda **k: k,
            "PluginPage": SimpleNamespace(from_folder=lambda p: p),
        },
        "core.provider": {"LLMRequest": object},
        "core.utils": {},
        "core.utils.path_utils": {
            "get_data_path": lambda: Path("/tmp/data"),
            "get_root_path": lambda: Path("/tmp"),
        },
    }
    for name, attributes in modules.items():
        module = types.ModuleType(name)
        module.__dict__.update(attributes)
        monkeypatch.setitem(sys.modules, name, module)
    root = Path(__file__).parents[1]
    package = types.ModuleType("cc_bridge_test")
    package.__path__ = [str(root)]
    monkeypatch.setitem(sys.modules, "cc_bridge_test", package)
    spec = importlib.util.spec_from_file_location(
        "cc_bridge_test.main", root / "main.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cli_permission_and_explicit_resume(plugin_module):
    plugin = plugin_module.LocalCodingAgentsPlugin(None, {})
    first = plugin._build_command("codex", "ignored")
    assert first[-1] == "-" and first[first.index("--sandbox") + 1] == "read-only"
    assert "--ephemeral" not in first and "--last" not in first
    resumed = plugin._build_command("codex", "ignored", "session-id")
    assert resumed[-3:] == ["resume", "session-id", "-"]
    claude = plugin._build_command("claude", "ignored", "session-id")
    assert claude[-2:] == ["--resume", "session-id"]
    assert claude[claude.index("--permission-mode") + 1] == "plan"
    assert claude[claude.index("--tools") + 1] == "Read,Glob,Grep"
    assert "--no-session-persistence" not in claude
    plugin.plugin_cfg = {
        "codex": {"sandbox": "danger-full-access"},
        "claude": {"permission_mode": "bypassPermissions"},
    }
    assert "danger-full-access" not in plugin._build_command("codex", "")
    assert "bypassPermissions" not in plugin._build_command("claude", "")


def test_all_routes_reuse_default_host_auth(plugin_module):
    methods = [
        getattr(plugin_module.LocalCodingAgentsPlugin, name)
        for name in (
            "task_page",
            "task_submit",
            "task_cancel",
            "conversation_delete",
        )
    ]
    assert all(method.registration[2].get("auth", True) for method in methods)


@pytest.mark.asyncio
async def test_tool_scope(plugin_module, tmp_path):
    plugin = plugin_module.LocalCodingAgentsPlugin(None, {})
    plugin.allowed_sessions = {"chat:1"}
    plugin.panel = plugin_module.TaskPanel(plugin, tmp_path / "state")
    assert not hasattr(plugin, "task_list") and not hasattr(plugin, "task_detail")
    for sid, text in (("chat:1", "done"), ("chat:2", "hidden")):
        await plugin.panel.save(
            dict(
                id=sid,
                conversation_id=sid,
                sid=sid,
                workspace="/project",
                agent="codex",
                instruction="x",
                requested_workspace="",
                created=1,
                new_session=False,
                status="completed",
                messages=[
                    dict(seq=1, type="final", content=text, clipped=False, created=1)
                ],
            )
        )
    assert (
        json.loads(await plugin.coding_task_status(SimpleNamespace(sid="chat:1")))[0][
            "result"
        ]
        == "done"
    )
    assert "hidden" not in await plugin.coding_task_status(
        SimpleNamespace(sid="chat:2")
    )
    with pytest.raises(HTTPException):
        await plugin.task_submit({"queue": "yes"})


@pytest.mark.asyncio
async def test_workspace_and_routing(plugin_module, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    plugin = plugin_module.LocalCodingAgentsPlugin(None, {"allowed_sessions": ["*"]})
    plugin.allowed_sessions = {"*"}
    plugin.panel = plugin_module.TaskPanel(plugin, tmp_path / "state")
    assert (
        plugin._resolve_workspace("qq:dm:1", "") == tmp_path / "workspaces" / "qq_dm_1"
    )
    assert (
        plugin._resolve_workspace("qq:dm:1", "api")
        == tmp_path / "workspaces" / "qq_dm_1" / "api"
    )
    assert plugin._resolve_workspace("qq:dm:1", str(tmp_path)) == tmp_path
    with pytest.raises(HTTPException) as failed:
        await plugin.task_submit(
            {"sid": "qq:dm", "agent": "codex", "instruction": "bad"}
        )
    assert failed.value.status_code == 400 and not plugin.panel.active
    with pytest.raises(ValueError):
        plugin._resolve_workspace("qq:dm:1", tmp_path.anchor)
    plugin.plugin_cfg["allow_custom_workspace"] = False
    with pytest.raises(ValueError):
        plugin._resolve_workspace("qq:dm:1", "api")
    for tool in (plugin.run_codex, plugin.run_claude_code, plugin.append_coding_task):
        assert {"workspace", "new_session"} <= tool.registration[1][2][
            "properties"
        ].keys()


@pytest.mark.asyncio
async def test_websocket_stream(plugin_module, tmp_path, monkeypatch):
    from fastapi import WebSocketDisconnect

    plugin = plugin_module.LocalCodingAgentsPlugin(None, {})
    plugin.allowed_sessions = {"qq:dm:1"}
    panel = plugin.panel = plugin_module.TaskPanel(plugin, tmp_path / "stream")
    record = dict(
        id="abc",
        conversation_id="abc",
        sid="qq:dm:1",
        agent="codex",
        created=1,
        status="running",
        workspace="/work",
        requested_workspace="",
        new_session=False,
        instruction="x" * 1000,
        messages=[
            dict(seq=1, type="assistant", content="你好", created=1, clipped=False)
        ],
    )
    await panel.save(
        record, dict(record, id="other", conversation_id="other", sid="qq:dm:2")
    )

    def verify(token, state):
        if token != state.valid:
            raise HTTPException(401)

    monkeypatch.setitem(
        sys.modules, "webui.utils", SimpleNamespace(verify_session_token=verify)
    )

    class Socket:
        headers = {"origin": "http://localhost:3000"}
        url = SimpleNamespace(scheme="ws", netloc="localhost:5267")
        cookies = {"kira_token": "bad"}
        app = SimpleNamespace(state=SimpleNamespace(valid="good"))
        accepted = False
        incoming = asyncio.Queue()
        outgoing = asyncio.Queue()

        async def accept(self):
            self.accepted = True

        async def close(self, code):
            self.code = code

        async def receive_text(self):
            value = await self.incoming.get()
            if value is None:
                raise WebSocketDisconnect()
            return value

        async def send_json(self, data):
            self.outgoing.put_nowait(data)

        async def read(self):
            return await asyncio.wait_for(self.outgoing.get(), 1)

    for cookies in ({}, {"kira_token": "bad"}):
        ws = Socket()
        ws.cookies = cookies
        await plugin.task_stream(ws)
        assert ws.accepted and ws.code == 4003
        assert ws.outgoing.empty() and not panel.listeners
    ws = Socket()
    ws.cookies["kira_token"] = "good"
    worker = asyncio.create_task(plugin.task_stream(ws))
    await ws.read()
    ws.app.state.valid = "rotated"
    ws.incoming.put_nowait("abc")
    await asyncio.wait_for(worker, 1)
    assert ws.code == 4003 and not panel.listeners and ws.outgoing.empty()
    ws.app.state.valid = "good"
    ws.headers = {}
    worker = asyncio.create_task(plugin.task_stream(ws))
    initial = await ws.read()
    assert initial["type"] == "snapshot" and len(initial["tasks"]) == 1
    assert initial["tasks"][0]["instruction"] == "x" * 160
    assert "你好" not in str(initial) and "messages" not in str(initial)
    ws.incoming.put_nowait("other")
    assert await ws.read() == {"type": "missing", "id": "other"}
    ws.incoming.put_nowait("abc")
    first = (await ws.read())["detail"]
    assert (
        first["messages"][0]["content"] == "你好"
        and first["instruction"] == record["instruction"]
    )
    record["messages"].append(
        dict(seq=2, type="assistant", content="🌧", created=2, clipped=False)
    )
    await panel.save(record, incremental=True)
    delta = await ws.read()
    assert delta["type"] == "messages" and delta["messages"] == record["messages"][1:]
    assert "instruction" not in delta and "result" not in delta
    record["status"] = "completed"
    record["messages"][-1]["type"] = "final"
    await panel.save(record)
    end = await ws.read()
    assert end["type"] == "task" and end["task"]["status"] == "completed"
    final = await ws.read()
    assert final["messages"] == [] and final["final_seq"] == 2
    store_module = sys.modules[type(panel.store).__module__]
    monkeypatch.setattr(store_module, "TASK_LIMIT", 2)
    await panel.save(dict(record, id="new", status="queued", messages=[], saved_seq=0))
    created = await ws.read()
    assert created["type"] == "task" and created["task"]["id"] == "new"
    assert panel.store.detail("abc") is None
    assert await ws.read() == {"type": "removed", "id": "abc"}
    ws.incoming.put_nowait(None)
    await asyncio.wait_for(worker, 1)
    assert not panel.listeners
    worker = asyncio.create_task(plugin.task_stream(ws))
    await ws.read()
    await panel.close()
    await asyncio.wait_for(worker, 1)
    assert ws.code == 1012 and not panel.listeners


@pytest.mark.asyncio
async def test_chat_and_status_share_final_message_cap(plugin_module, tmp_path):
    notices = []

    async def publish(sid, chain, is_mentioned):
        notices.append(chain[0])

    plugin = plugin_module.LocalCodingAgentsPlugin(
        SimpleNamespace(publish_notice=publish), {}
    )
    plugin.allowed_sessions = {"qq:dm:1"}
    plugin.max_output_chars = 1000
    record = dict(
        id="one",
        conversation_id="one",
        agent="codex",
        sid="qq:dm:1",
        workspace="/work",
        status="completed",
        messages=[
            dict(seq=1, type="assistant", content="progress", clipped=False),
            dict(seq=2, type="final", content="🌧" * 1200, clipped=False),
        ],
    )
    record.update(instruction="x", requested_workspace="", created=1, new_session=False)
    for m in record["messages"]:
        m["created"] = 1
    plugin.panel = plugin_module.TaskPanel(plugin, tmp_path / "state")
    await plugin.panel.save(record)
    await plugin._panel_notice(record)
    status = json.loads(
        await plugin.coding_task_status(SimpleNamespace(sid=record["sid"]))
    )
    text = status[0]["result"]
    assert len(text) == 1000 and text.endswith("[truncated]")
    assert notices[0].endswith(text) and "progress" not in notices[0]
    assert plugin.panel.store.detail("one")["messages"][-1]["content"] == "🌧" * 1200


@pytest.mark.asyncio
async def test_dashboard_sessions(plugin_module):
    from unittest.mock import AsyncMock
    from types import SimpleNamespace
    from importlib import import_module

    stream = import_module(".task_stream", plugin_module.__package__)
    ctx = SimpleNamespace(
        session_mgr=SimpleNamespace(
            get_sessions=AsyncMock(
                return_value=[
                    SimpleNamespace(sid="qq:dm:1"),
                    SimpleNamespace(sid="invalid"),
                ]
            )
        ),
        message_history=SimpleNamespace(
            list_sessions=AsyncMock(
                return_value=[
                    SimpleNamespace(session_id="qq:dm:1"),
                    SimpleNamespace(session_id="qq:gm:2"),
                ]
            )
        ),
    )
    plugin = plugin_module.LocalCodingAgentsPlugin(ctx, {})
    plugin.allowed_sessions = {"*", "qq:dm:3"}
    assert await stream.dashboard_sessions(plugin) == ["qq:dm:1", "qq:dm:3", "qq:gm:2"]
    ctx.session_mgr.get_sessions.assert_awaited_once_with(include_content=False)
    plugin.allowed_sessions = {"qq:dm:1"}
    assert await stream.dashboard_sessions(plugin) == ["qq:dm:1"]
    plugin.allowed_sessions.clear()
    assert await stream.dashboard_sessions(plugin) == []

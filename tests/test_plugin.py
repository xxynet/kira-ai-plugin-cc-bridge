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
            "task_list",
            "task_detail",
            "task_submit",
            "task_cancel",
        )
    ]
    assert all(method.registration[2].get("auth", True) for method in methods)


@pytest.mark.asyncio
async def test_api_incremental_output_whitelist_and_tool_scope(plugin_module):
    plugin = plugin_module.LocalCodingAgentsPlugin(None, {})
    plugin.allowed_sessions = {"chat:1"}
    plugin.panel = SimpleNamespace(
        closing=False,
        sessions={},
        records=[
            dict(
                id="one",
                workspace="/project",
                sid="chat:1",
                agent="codex",
                status="completed",
                output="你好🌧abc",
                offset=6,
                result="done",
                instruction="x",
            ),
            dict(
                id="two",
                sid="chat:2",
                agent="codex",
                status="completed",
                output="hidden",
                result="hidden",
            ),
        ],
    )
    listed = await plugin.task_list()
    assert [r["id"] for r in listed["tasks"]] == ["one"]
    assert "output" not in listed["tasks"][0]
    assert (await plugin.task_detail("one", 3))["output"] == "abc"
    with pytest.raises(HTTPException) as error:
        await plugin.task_detail("two")
    assert error.value.status_code == 404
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
    assert failed.value.status_code == 400 and not plugin.panel.records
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
        sid="qq:dm:1",
        agent="codex",
        created=1,
        status="running",
        workspace="/work",
        requested_workspace="",
        new_session=False,
        instruction="x" * 1000,
        output="你好",
        offset=2,
        result="private",
        truncated=False,
    )
    panel.records.extend([record, dict(record, id="other", sid="qq:dm:2")])

    def verify(token, state):
        if token != state.valid:
            raise HTTPException(401)

    monkeypatch.setitem(
        sys.modules, "webui.utils", SimpleNamespace(verify_session_token=verify)
    )

    class Socket:
        headers = {"origin": "https://host"}
        url = SimpleNamespace(scheme="wss", netloc="host")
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

    ws = Socket()
    await plugin.task_stream(ws)
    assert not ws.accepted and ws.code == 1008
    ws.cookies["kira_token"] = "good"
    ws.headers["origin"] = "https://foreign"
    await plugin.task_stream(ws)
    assert not ws.accepted
    ws.headers["origin"] = "https://host"
    worker = asyncio.create_task(plugin.task_stream(ws))
    initial = await ws.read()
    assert initial["snapshot"] and len(initial["tasks"]) == 1
    assert initial["tasks"][0]["instruction"] == "x" * 160
    assert "private" not in str(initial) and "output" not in str(initial)
    ws.incoming.put_nowait("other")
    assert await ws.read() == {"missing": "other"}
    ws.incoming.put_nowait("abc")
    first = (await ws.read())["detail"]
    assert first["output"] == "你好" and first["instruction"] == record["instruction"]
    record.update(output="你好🌧", offset=3)
    panel.notify("abc")
    delta = await ws.read()
    assert list(delta) == ["detail"] and delta["detail"]["output"] == "🌧"
    assert "instruction" not in delta["detail"] and "result" not in delta["detail"]
    record["status"] = "completed"
    await panel.save(record)
    assert (await ws.read())["tasks"][0]["status"] == "completed"
    panel.records.remove(record)
    panel.notify()
    assert (await ws.read())["removed"] == ["abc"]
    ws.incoming.put_nowait(None)
    await asyncio.wait_for(worker, 1)
    assert not panel.listeners
    worker = asyncio.create_task(plugin.task_stream(ws))
    await ws.read()
    await panel.close()
    await asyncio.wait_for(worker, 1)
    assert ws.code == 1012 and not panel.listeners

"""Plugin contract tests using a minimal KiraAI interface fixture, not a live host."""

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

    modules = {
        "core": {},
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
                sid="chat:1",
                agent="codex",
                status="completed",
                output="你好🌧abc",
                offset=6,
                result="done",
                diff="",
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

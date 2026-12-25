import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "dashboard", Path(__file__).parents[1] / "dashboard.py"
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
TaskPanel, redact, snapshot, changes = (
    module.TaskPanel,
    module.redact,
    module.snapshot,
    module.changes,
)


class Plugin:
    plugin_cfg = {}
    timeout_seconds = 2
    max_output_chars = 1000

    def __init__(self, seed):
        self.workspace_path = seed
        self.notices = []
        self.commands = []
        self.script = """import json,sys,uuid
print(json.dumps({'type':'thread.started','thread_id':str(uuid.uuid4())}),flush=True)
print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':sys.stdin.read()}}),flush=True)
"""

    def _session_is_allowed(self, sid):
        return sid in {"chat:1", "chat:2"}

    def _build_command(self, agent, task, resume=None):
        self.commands.append((agent, resume))
        return [sys.executable, "-c", self.script]

    async def _panel_notice(self, record):
        self.notices.append(record.copy())


@pytest.fixture
def setup(tmp_path):
    seed = tmp_path / "seed"
    seed.mkdir()
    subprocess.run(["git", "init", "-q", str(seed)], check=True)
    (seed / "example.txt").write_text("original\n")
    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(seed),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-qm",
            "seed",
        ],
        check=True,
    )
    plugin = Plugin(seed)
    return plugin, TaskPanel(plugin, tmp_path / "data")


async def finished(panel):
    await asyncio.gather(*list(panel.workers.values()))


@pytest.mark.asyncio
async def test_queue_resume_isolation_and_restart(setup):
    plugin, panel = setup
    await panel.submit("chat:1", "codex", "one")
    with pytest.raises(ValueError):
        await panel.submit("chat:1", "codex", "duplicate")
    with pytest.raises(ValueError):
        await panel.submit("chat:1", "claude", "wrong", queue=True)
    await panel.submit("chat:1", "codex", "two", queue=True)
    await panel.submit("chat:2", "codex", "other")
    await finished(panel)
    first_id = panel.sessions["chat:1"]["agents"]["codex"]
    assert len(plugin.notices) == 3
    assert all(r["status"] == "completed" for r in panel.records)
    assert any(resume is not None for _, resume in plugin.commands)
    assert panel.workspace("chat:1") != panel.workspace("chat:2")
    (panel.workspace("chat:1") / "example.txt").write_text("isolated")
    assert (plugin.workspace_path / "example.txt").read_text() == "original\n"
    assert (panel.workspace("chat:2") / "example.txt").read_text() == "original\n"
    reloaded = TaskPanel(plugin, panel.data)
    await reloaded.submit("chat:1", "codex", "after restart")
    await finished(reloaded)
    assert plugin.commands[-1] == ("codex", first_id)


@pytest.mark.asyncio
async def test_allowlist_and_input_limits(setup):
    _, panel = setup
    for sid, agent, prompt in [
        ("bad", "codex", "x"),
        ("chat:1", "shell", "x"),
        ("chat:1", "codex", ""),
        ("chat:1", "codex", "x" * 16001),
        (None, "codex", "x"),
    ]:
        with pytest.raises(ValueError):
            await panel.submit(sid, agent, prompt)
    assert not panel.records


@pytest.mark.asyncio
async def test_cancel_before_worker_starts(setup):
    _, panel = setup
    await panel.submit("chat:1", "codex", "one")
    await panel.submit("chat:1", "codex", "two", queue=True)
    await panel.cancel("chat:1")
    assert all(r["status"] == "cancelled" for r in panel.records)
    assert not panel._prompts
    assert not panel.workers


@pytest.mark.asyncio
async def test_timeout_stops_queue_and_captures_diff(setup):
    plugin, panel = setup
    plugin.timeout_seconds = 1
    plugin.script = "from pathlib import Path; import time; Path('example.txt').write_text('changed\\n'); time.sleep(10)"
    await panel.submit("chat:1", "codex", "one")
    await panel.submit("chat:1", "codex", "two", queue=True)
    await finished(panel)
    assert [r["status"] for r in panel.records] == ["timed_out", "cancelled"]
    assert "+changed" in panel.records[0]["diff"]
    assert len(plugin.notices) == 1


@pytest.mark.asyncio
async def test_running_cancel_kills_process_group(setup):
    plugin, panel = setup
    if os.name != "posix":
        pytest.skip("POSIX process groups")
    plugin.script = "import subprocess,sys,time; from pathlib import Path; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); Path('child.pid').write_text(str(p.pid)); time.sleep(30)"
    await panel.submit("chat:1", "codex", "one")
    for _ in range(100):
        if (panel.workspace("chat:1") / "child.pid").exists():
            break
        await asyncio.sleep(0.01)
    child = int((panel.workspace("chat:1") / "child.pid").read_text())
    await panel.cancel("chat:1")
    assert panel.records[0]["status"] == "cancelled"
    proc = Path(f"/proc/{child}/stat")
    for _ in range(100):
        if not proc.exists() or proc.read_text().split()[2] == "Z":
            break
        await asyncio.sleep(0.01)
    assert not proc.exists() or proc.read_text().split()[2] == "Z"


@pytest.mark.asyncio
async def test_restart_marks_pending_and_never_replays(setup):
    plugin, panel = setup
    await panel.submit("chat:1", "codex", "secret instruction")
    await panel.cancel("chat:1")
    panel.records[0]["status"] = "running"
    panel.save()
    reloaded = TaskPanel(plugin, panel.data)
    assert reloaded.records[0]["status"] == "interrupted"
    assert not reloaded.workers and not reloaded._prompts


def test_redaction_limits_and_symlinks(setup, tmp_path):
    _, panel = setup
    r = dict(output="", result="", offset=0, truncated=False)
    payload = {
        "type": "item.completed",
        "item": {
            "type": "agent_message",
            "text": "api_key=secret ghp_abcdef " + "x" * 60000,
        },
    }
    panel.consume(r, json.dumps(payload).encode(), True, {}, "codex")
    assert "secret" not in r["output"] and "ghp_abcdef" not in r["output"]
    assert len(r["output"]) == 50000 and r["truncated"]
    (tmp_path / ".env").write_text("secret")
    (tmp_path / "file.txt").write_text("safe\n")
    (tmp_path / "link").symlink_to(tmp_path / ".env")
    assert ".env" not in snapshot(tmp_path) and "link" not in snapshot(tmp_path)
    assert "+safe" in changes({}, {"file.txt": "safe\n"})
    assert "private" not in redact(
        "-----BEGIN PRIVATE KEY-----private-----END PRIVATE KEY-----"
    )


@pytest.mark.asyncio
async def test_failure_and_close_stop_queue(setup):
    plugin, panel = setup
    plugin.script = "import sys; sys.exit(3)"
    await panel.submit("chat:1", "codex", "one")
    await panel.submit("chat:1", "codex", "two", queue=True)
    await finished(panel)
    assert [r["status"] for r in panel.records] == ["failed", "cancelled"]
    await panel.close()
    with pytest.raises(ValueError):
        await panel.submit("chat:1", "codex", "closed")


@pytest.mark.asyncio
async def test_guard_kills_group_when_parent_dies(tmp_path):
    if os.name != "posix":
        pytest.skip("POSIX watchdog")
    guard = Path(__file__).parents[1] / "process_guard.py"
    pidfile = tmp_path / "agent.pid"
    child_code = f"import os,time; from pathlib import Path; Path({str(pidfile)!r}).write_text(str(os.getpid())); time.sleep(30)"
    launcher = "import subprocess,sys,os,time; subprocess.Popen([sys.executable,sys.argv[1],str(os.getpid()),sys.executable,'-c',sys.argv[2]],start_new_session=True); time.sleep(30)"
    parent = await asyncio.create_subprocess_exec(
        sys.executable, "-c", launcher, str(guard), child_code
    )
    try:
        for _ in range(200):
            if pidfile.exists():
                break
            await asyncio.sleep(0.01)
        child = int(pidfile.read_text())
        parent.kill()
        await parent.wait()
        proc = Path(f"/proc/{child}/stat")
        for _ in range(200):
            if not proc.exists() or proc.read_text().split()[2] == "Z":
                break
            await asyncio.sleep(0.01)
        assert not proc.exists() or proc.read_text().split()[2] == "Z"
    finally:
        if parent.returncode is None:
            parent.kill()
            await parent.wait()


@pytest.mark.asyncio
async def test_queue_limit_and_symlink_workspace(setup, tmp_path):
    _, panel = setup
    for _ in range(9):
        await panel.submit("chat:1", "codex", "next", queue=True)
    with pytest.raises(ValueError):
        await panel.submit("chat:1", "codex", "overflow", queue=True)
    await panel.cancel("chat:1")
    root = panel.workspace("chat:1")
    root.parent.mkdir(exist_ok=True)
    root.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        panel.workspace("chat:1")


@pytest.mark.asyncio
async def test_live_output_and_missing_id_fail_closed(setup):
    plugin, panel = setup
    plugin.script = "import json,time,sys; sys.stdin.read(); print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'你好🌧'}}),flush=True); time.sleep(.25)"
    await panel.submit("chat:1", "codex", "first")
    for _ in range(100):
        if panel.records[0]["output"]:
            break
        await asyncio.sleep(0.01)
    assert panel.records[0]["status"] == "running"
    assert panel.records[0]["output"] == "你好🌧\n"
    await finished(panel)
    await panel.submit("chat:1", "codex", "follow up")
    await finished(panel)
    assert panel.records[-1]["status"] == "failed"
    assert len(plugin.commands) == 1
    plugin.plugin_cfg = {"changed": True}
    await panel.submit("chat:1", "codex", "new configuration")
    await finished(panel)
    assert panel.records[-1]["status"] == "completed"
    assert len(plugin.commands) == 2


def test_claude_events_and_stderr_are_sanitized(setup):
    _, panel = setup
    session = str(uuid.uuid4())
    sessions = {}
    record = {"output": "", "result": "", "offset": 0, "truncated": False}
    events = [
        {"type": "system", "session_id": session},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "thinking", "thinking": "hidden reasoning"},
                    {"type": "tool_use", "input": {"secret": "hidden tool"}},
                    {"type": "text", "text": "token=private"},
                ]
            },
        },
        {"type": "result", "result": "token=private"},
    ]
    for event in events:
        panel.consume(record, json.dumps(event).encode(), True, sessions, "claude")
    panel.consume(record, b"Authorization: Bearer sensitive", False, sessions, "claude")
    assert sessions == {"claude": session}
    assert (
        "private" not in record["output"]
        and "hidden" not in record["output"]
        and "sensitive" not in record["output"]
    )
    assert record["output"].count("[REDACTED]") == 1


@pytest.mark.asyncio
async def test_close_before_worker_starts_and_non_string_agent(setup):
    _, panel = setup
    with pytest.raises(ValueError):
        await panel.submit("chat:1", {}, "task")
    await panel.submit("chat:1", "codex", "task")
    await panel.close()
    assert panel.records[0]["status"] == "cancelled"
    assert not panel.workers and not panel._prompts

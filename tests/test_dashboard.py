import asyncio
import importlib.util
import json
import logging
import os
import subprocess
import sys
import threading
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


def assert_windows_exit(pid):
    import ctypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    handle = kernel.OpenProcess(0x00100000, False, pid)
    if not handle:
        assert ctypes.get_last_error() == 87
        return
    try:
        assert kernel.WaitForSingleObject(ctypes.c_void_p(handle), 3000) == 0
    finally:
        kernel.CloseHandle(ctypes.c_void_p(handle))


class Plugin:
    log = logging.getLogger(__name__)
    plugin_cfg = {}
    timeout_seconds = 2
    max_output_chars = 1000

    def __init__(self, workspace):
        self.workspace_path = workspace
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
    plugin = Plugin(tmp_path / "new directory" / "workspace")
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
    assert [r["result"] for r in plugin.notices] == ["one", "two", "other"]
    assert plugin.commands[-1] == ("codex", None)
    assert not (panel.data / "workspaces").exists()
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
    await finished(panel)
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
    plugin.script = "import subprocess,sys,time; from pathlib import Path; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); Path('child.pid').write_text(str(p.pid)); time.sleep(30)"
    await panel.submit("chat:1", "codex", "one")
    for _ in range(100):
        if (plugin.workspace_path / "child.pid").exists():
            break
        await asyncio.sleep(0.01)
    child = int((plugin.workspace_path / "child.pid").read_text())
    await panel.cancel("chat:1")
    assert panel.records[0]["status"] == "cancelled"
    if os.name == "nt":
        assert_windows_exit(child)
        return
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
    await panel.save()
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
    panel.consume(r, json.dumps(payload).encode(), {}, "codex")
    assert "secret" not in r["output"] and "ghp_abcdef" not in r["output"]
    assert len(r["output"]) == 50000 and r["truncated"]
    (tmp_path / ".env").write_text("secret")
    (tmp_path / "file.txt").write_text("safe\n")
    if os.name != "nt":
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
    guard = Path(__file__).parents[1] / "process_guard.py"
    pidfile = tmp_path / "agent.pid"
    child_code = f"import os,time; from pathlib import Path; Path({str(pidfile)!r}).write_text(str(os.getpid())); time.sleep(30)"
    launcher = "import subprocess,sys,os,time; subprocess.Popen([sys.executable,sys.argv[1],str(os.getpid()),sys.executable,'-c',sys.argv[2]],start_new_session=os.name=='posix'); time.sleep(30)"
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
        if os.name == "nt":
            assert_windows_exit(child)
            return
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
async def test_queue_limit(setup):
    _, panel = setup
    for _ in range(9):
        await panel.submit("chat:1", "codex", "next", queue=True)
    with pytest.raises(ValueError):
        await panel.submit("chat:1", "codex", "overflow", queue=True)
    await panel.cancel("chat:1")
    await finished(panel)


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


def test_claude_events_are_sanitized(setup):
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
        panel.consume(record, json.dumps(event).encode(), sessions, "claude")
    assert sessions == {"claude": session}
    assert "private" not in record["output"] and "hidden" not in record["output"]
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


@pytest.mark.asyncio
async def test_shared_directory_fifo_and_diff(setup):
    plugin, panel = setup
    file = plugin.workspace_path / "existing.txt"
    file.write_text("uncommitted", encoding="utf8")
    plugin.script = """from pathlib import Path
import sys, json, uuid
path = Path('existing.txt')
text = path.read_text() + ' ' + sys.stdin.read()
path.write_text(text)
print(json.dumps(dict(type='result',result=text,session_id=str(uuid.uuid4()))))
"""
    await panel.submit("chat:1", "codex", "A")
    await panel.submit("chat:2", "claude", "B")
    await panel.submit("chat:1", "codex", "C", queue=True)
    await finished(panel)
    assert file.read_text() == "uncommitted A B C"
    assert "-uncommitted A" in panel.records[1]["diff"]
    assert "+uncommitted A B" in panel.records[1]["diff"]
    assert not (plugin.workspace_path / ".git").exists()


@pytest.mark.asyncio
async def test_cancel_waiting_chat_leaves_owner_running(setup, monkeypatch):
    _, panel = setup
    started, release = asyncio.Event(), asyncio.Event()

    async def execute(record, root):
        started.set()
        await release.wait()
        return "completed"

    monkeypatch.setattr(panel, "execute", execute)
    await panel.submit("chat:1", "codex", "first")
    await asyncio.wait_for(started.wait(), 2)
    await panel.submit("chat:2", "claude", "waiting")
    await asyncio.sleep(0.01)
    assert [r["status"] for r in panel.records] == ["running", "queued"]
    await panel.cancel("chat:2")
    release.set()
    await asyncio.wait_for(finished(panel), 3)
    assert [r["status"] for r in panel.records] == ["completed", "cancelled"]


@pytest.mark.asyncio
async def test_new_submission_during_failed_notice_survives(setup, monkeypatch):
    plugin, panel = setup
    notifying = asyncio.Event()
    release = asyncio.Event()

    async def notice(record):
        if record["status"] == "failed":
            notifying.set()
            await release.wait()

    monkeypatch.setattr(plugin, "_panel_notice", notice)
    success = plugin.script
    plugin.script = "import sys; sys.exit(7)"
    await panel.submit("chat:1", "codex", "fail")
    await panel.submit("chat:1", "codex", "discard", queue=True)
    await asyncio.wait_for(notifying.wait(), 3)
    try:
        assert panel.records[1]["status"] == "cancelled"
        plugin.script = success
        await panel.submit("chat:1", "claude", "fresh")
    finally:
        release.set()
    await finished(panel)
    assert [r["status"] for r in panel.records] == ["failed", "cancelled", "completed"]
    assert panel.records[-1]["result"] == "fresh"
    assert not panel._prompts


@pytest.mark.skipif(os.name != "posix", reason="POSIX FIFO")
def test_snapshot_skips_fifo(tmp_path):
    os.mkfifo(tmp_path / "pipe")
    (tmp_path / "regular").write_text("ok")
    # Bound the test even if a future regression blocks in open().
    check = """from dashboard import snapshot
from pathlib import Path
import sys
assert snapshot(Path(sys.argv[1])) == {"regular": "ok"}
"""
    subprocess.run(
        [sys.executable, "-c", check, str(tmp_path)],
        cwd=Path(__file__).parents[1],
        check=True,
        timeout=5,
    )


@pytest.mark.asyncio
async def test_diff_timeout_preserves_result_and_delivers_notice(setup, monkeypatch):
    plugin, panel = setup
    release = threading.Event()
    monkeypatch.setattr(module, "DIFF_TIMEOUT", 0.05)
    monkeypatch.setattr(module, "_workspace_diff", lambda *_: release.wait(2))
    try:
        await panel.submit("chat:1", "codex", "work")
        await finished(panel)
        assert plugin.notices[0]["status"] == "completed"
        assert plugin.notices[0]["diff_unavailable"]
    finally:
        release.set()


@pytest.mark.asyncio
async def test_missing_uuid_survives_old_state_and_history_eviction(setup):
    plugin, panel = setup
    plugin.script = "import sys; sys.stdin.read()"
    await panel.submit("chat:1", "codex", "first")
    await finished(panel)
    assert panel.sessions["chat:1"]["agents"] == {"codex": None}
    panel.sessions["chat:1"]["agents"].clear()
    await panel.save()
    migrated = TaskPanel(plugin, panel.data)
    migrated.records.clear()
    await migrated.save()
    reloaded = TaskPanel(plugin, panel.data)
    await reloaded.submit("chat:1", "codex", "second")
    await finished(reloaded)
    assert len(plugin.commands) == 1
    assert "session ID is unavailable" in plugin.notices[-1]["result"]


@pytest.mark.asyncio
async def test_cancelled_write_finishes_before_next_snapshot(setup, monkeypatch):
    _, panel = setup
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    write = panel._write_state
    snapshots = []

    def slow_write(records, sessions):
        assert threading.current_thread() is not threading.main_thread()
        snapshots.append(sessions)
        loop.call_soon_threadsafe(started.set)
        assert release.wait(3)
        return write(records, sessions)

    monkeypatch.setattr(panel, "_write_state", slow_write)
    panel.sessions["chat:1"] = {"agents": {}, "config": "cfg"}
    first = asyncio.create_task(panel.save())
    await asyncio.wait_for(started.wait(), 2)
    first.cancel()
    panel.sessions["chat:1"]["agents"]["codex"] = None
    second = asyncio.create_task(panel.save())
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    await second
    assert snapshots[0]["chat:1"]["agents"] == {}
    assert (
        json.loads(panel.state.read_text(encoding="utf8"))["sessions"] == panel.sessions
    )


@pytest.mark.asyncio
async def test_cli_errors_logged_without_copying_stderr_to_chat(setup, caplog):
    plugin, panel = setup
    plugin.script = """import json,sys
print("diagnostic detail", file=sys.stderr)
print(json.dumps({"type":"error","message":"model unavailable"}))
sys.exit(19)
"""
    await panel.submit("chat:1", "codex", "check logs")
    await finished(panel)
    assert "diagnostic detail" in caplog.text and "model unavailable" in caplog.text
    assert "exit 19" in plugin.notices[0]["result"]
    assert plugin.notices[0]["failure"] == "cliFailed"
    assert plugin.notices[0]["exit_code"] == 19
    assert "diagnostic detail" not in panel.state.read_text(encoding="utf8")


@pytest.mark.asyncio
async def test_stale_cancellation_cannot_stop_new_worker(setup):
    _, panel = setup
    first = await panel.submit("chat:1", "codex", "first")
    await finished(panel)
    await panel.submit("chat:1", "codex", "second")
    with pytest.raises(LookupError):
        await panel.cancel("chat:1", first["id"])
    await finished(panel)
    assert panel.records[-1]["status"] == "completed"


@pytest.mark.asyncio
async def test_surrogates_cannot_break_other_sessions(setup):
    plugin, panel = setup
    plugin.script = r"""import json, sys
sys.stdin.read()
if sys.platform != 'win32': open(b'bad-\xff.txt','w').write('changed\n')
print(json.dumps({'type':'result','result':'ok\ud800🌧'}))
"""
    await panel.submit("chat:1", "claude", "first")
    await finished(panel)
    first = panel.records[0]
    assert first["result"] == "ok\\ud800🌧"
    if os.name != "nt":
        assert "bad-\\udcff.txt" in first["diff"]
    await panel.submit("chat:2", "codex", "next")
    await finished(panel)
    assert all(r["status"] == "completed" for r in panel.records)
    assert json.loads(panel.state.read_text(encoding="utf8"))["tasks"] == panel.records


@pytest.mark.asyncio
async def test_cancel_queue_during_notice_preserves_completed_task(setup, monkeypatch):
    plugin, panel = setup
    started, release = asyncio.Event(), asyncio.Event()
    original = plugin._panel_notice

    async def delayed(record):
        started.set()
        await release.wait()
        await original(record)

    monkeypatch.setattr(plugin, "_panel_notice", delayed)
    await panel.submit("chat:1", "codex", "first")
    queued = await panel.submit("chat:1", "codex", "next", queue=True)
    await asyncio.wait_for(started.wait(), 3)
    try:
        await asyncio.wait_for(panel.cancel("chat:1", queued["id"]), 2)
    finally:
        release.set()
    await finished(panel)
    assert [r["status"] for r in panel.records] == ["completed", "cancelled"]
    assert [r["result"] for r in plugin.notices] == ["first"]


@pytest.mark.asyncio
async def test_stderr_logged_in_order_off_loop(setup, monkeypatch):
    plugin, panel = setup
    expected = ("日志🌧" + os.linesep) * 10000
    plugin.script = "import sys; sys.stdin.read(); sys.stderr.write('日志🌧\\n'*10000)"
    loop_thread = threading.get_ident()
    chunks = []

    def diagnostic(fmt, task_id, text):
        assert threading.get_ident() != loop_thread
        chunks.append(text)

    monkeypatch.setattr(plugin.log, "warning", diagnostic)
    await panel.submit("chat:1", "codex", "diagnostics")
    await finished(panel)
    assert "".join(chunks) == expected
    assert "日志" not in panel.state.read_text(encoding="utf8")
    assert panel.records[0]["status"] == "completed"


@pytest.mark.asyncio
async def test_previous_clone_session_is_not_resumed(setup):
    import hashlib

    plugin, panel = setup
    old_config = hashlib.sha256(
        json.dumps(plugin.plugin_cfg, sort_keys=True).encode()
    ).hexdigest()
    panel.sessions["chat:1"] = {
        "agents": {"codex": str(uuid.uuid4())},
        "config": old_config,
    }
    await panel.save()
    reloaded = TaskPanel(plugin, panel.data)
    await reloaded.submit("chat:1", "codex", "direct")
    await finished(reloaded)
    assert plugin.commands == [("codex", None)]

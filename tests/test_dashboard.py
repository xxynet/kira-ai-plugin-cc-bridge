import asyncio
import importlib.util
import json
import logging
import os
import sqlite3
import sys
import threading
import uuid
from collections import deque
from contextlib import closing
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "bridge_dashboard_test", Path(__file__).parents[1] / "__init__.py"
)
package = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = package
module = importlib.import_module(".task_messages", spec.name)
cli = importlib.import_module(".cli", spec.name)
TaskPanel = importlib.import_module(".dashboard", spec.name).TaskPanel
redact = module.redact


def history(panel):
    return [panel.store.detail(row["id"]) for row in reversed(panel.store.summaries())]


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
        self.root = workspace
        self.root.mkdir(parents=True)

        self.notices = []
        self.commands = []
        self.script = """import json,sys,uuid
print(json.dumps({'type':'thread.started','thread_id':str(uuid.uuid4())}),flush=True)
print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':sys.stdin.read()}}),flush=True)
"""

    def _resolve_workspace(self, sid, workspace):
        return (self.root / workspace).resolve()

    def _session_is_allowed(self, sid):
        return sid in {"chat:1", "chat:2"}

    def _build_command(self, agent, task, resume=None):
        self.commands.append((agent, resume))
        return [sys.executable, "-c", self.script]

    async def _panel_notice(self, record):
        self.notices.append(
            dict(record, result=module.task_result(record, self.max_output_chars))
        )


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
    await panel.submit(
        "chat:1",
        "codex",
        "two",
        queue=True,
        conversation_id=history(panel)[0]["conversation_id"],
    )
    await panel.submit("chat:2", "codex", "other")
    await finished(panel)
    first_id = panel.store.resume(panel.identity(history(panel)[0]))
    assert len(plugin.notices) == 3
    assert all(r["status"] == "completed" for r in history(panel))
    assert any(resume is not None for _, resume in plugin.commands)
    assert [r["result"] for r in plugin.notices if r["sid"] == "chat:1"] == [
        "one",
        "two",
    ]
    assert plugin.commands.count(("codex", None)) == 2
    assert not (panel.data / "workspaces").exists()
    reloaded = TaskPanel(plugin, panel.data)
    await reloaded.submit(
        "chat:1",
        "codex",
        "after restart",
        conversation_id=history(panel)[0]["conversation_id"],
    )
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
    assert not history(panel)


@pytest.mark.asyncio
async def test_cancel_before_worker_starts(setup, monkeypatch):
    plugin, panel = setup
    ready = asyncio.Event()
    run = panel.run

    async def delayed_run(key):
        await ready.wait()
        await run(key)

    monkeypatch.setattr(panel, "run", delayed_run)
    await panel.submit("chat:1", "codex", "one")
    await panel.submit("chat:1", "codex", "two", queue=True)
    await panel.cancel("chat:1")
    assert all(r["status"] == "cancelled" for r in history(panel))
    assert not panel._prompts
    ready.set()
    await finished(panel)
    assert not panel.workers and not plugin.commands


@pytest.mark.asyncio
async def test_cancel_during_launch(setup, monkeypatch):
    plugin, panel = setup
    plugin.script = "import time; time.sleep(10)"
    loop = asyncio.get_running_loop()
    launch = loop.subprocess_exec
    started = asyncio.Event()
    release = asyncio.Event()
    transports = []

    async def delayed_launch(*args, **kwargs):
        transport, protocol = await launch(*args, **kwargs)
        transports.append(transport)
        started.set()
        await release.wait()
        return transport, protocol

    monkeypatch.setattr(loop, "subprocess_exec", delayed_launch)
    await panel.submit("chat:1", "codex", "one")
    await asyncio.wait_for(started.wait(), 3)
    cancel = asyncio.create_task(panel.cancel("chat:1", history(panel)[0]["id"]))
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait_for(cancel, 6)
    assert transports[0].get_returncode() is not None
    assert history(panel)[0]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_timeout_stops_queue_and_leaves_edits(setup):
    plugin, panel = setup
    plugin.timeout_seconds = 1
    plugin.script = "from pathlib import Path; import time; Path('example.txt').write_text('changed\\n'); time.sleep(10)"
    await panel.submit("chat:1", "codex", "one")
    await panel.submit("chat:1", "codex", "two", queue=True)
    await finished(panel)
    assert [r["status"] for r in history(panel)] == ["timed_out", "cancelled"]
    assert (plugin.root / "example.txt").read_text() == "changed\n"
    assert len(plugin.notices) == 1


@pytest.mark.asyncio
async def test_running_cancel_kills_process_group(setup):
    plugin, panel = setup
    plugin.script = "import subprocess,sys,time; from pathlib import Path; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); Path('child.pid').write_text(str(p.pid)); time.sleep(30)"
    await panel.submit("chat:1", "codex", "one")
    for _ in range(100):
        if (plugin.root / "child.pid").exists():
            break
        await asyncio.sleep(0.01)
    child = int((plugin.root / "child.pid").read_text())
    await panel.cancel("chat:1")
    assert history(panel)[0]["status"] == "cancelled"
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
    record = history(panel)[0]
    record["status"] = "running"
    await panel.save(record)
    reloaded = TaskPanel(plugin, panel.data)
    assert history(reloaded)[0]["status"] == "interrupted"
    assert not reloaded.workers and not reloaded._prompts


def test_redaction_limits(setup):
    _, panel = setup
    r = dict(messages=[])
    payload = {
        "type": "item.completed",
        "item": {
            "type": "agent_message",
            "text": "api_key=secret ghp_abcdef " + "x" * 60000,
        },
    }
    cli.consume(panel.plugin, r, json.dumps(payload).encode(), {}, "codex")
    message = r["messages"][0]
    assert "secret" not in message["content"] and "ghp_abcdef" not in message["content"]
    assert len(message["content"]) == 50000 and message["clipped"]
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
    assert [r["status"] for r in history(panel)] == ["failed", "cancelled"]
    await panel.close()
    with pytest.raises(ValueError):
        await panel.submit("chat:1", "codex", "closed")


@pytest.mark.skipif(os.name != "posix", reason="POSIX signal escalation")
@pytest.mark.asyncio
async def test_cancel_escalates_when_cli_ignores_term(setup):
    plugin, panel = setup
    plugin.timeout_seconds = 10
    plugin.script = """import signal,time
from pathlib import Path
signal.signal(signal.SIGTERM, lambda *_: Path("term").touch())
Path("ready").touch()
time.sleep(10)
"""
    await panel.submit("chat:1", "codex", "one")
    for _ in range(200):
        if (plugin.root / "ready").exists():
            break
        await asyncio.sleep(0.01)
    await asyncio.wait_for(panel.cancel("chat:1"), 5)
    assert (plugin.root / "term").exists()
    assert history(panel)[0]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_queue_limit(setup, monkeypatch):
    _, panel = setup

    async def wait_for_cancel(record):
        await asyncio.Event().wait()

    monkeypatch.setattr(panel, "execute", wait_for_cancel)
    changed = []
    panel.listeners.add(lambda kind, row: changed.append((kind, row["status"])))
    for _ in range(9):
        await panel.submit("chat:1", "codex", "next", queue=True)
    with pytest.raises(ValueError):
        await panel.submit("chat:1", "codex", "overflow", queue=True)
    changed.clear()
    await panel.cancel("chat:1")
    await finished(panel)
    assert changed == [("task", "cancelled")] * 9
    assert all(r["status"] == "cancelled" for r in history(panel))


@pytest.mark.asyncio
async def test_live_output_and_missing_id_fail_closed(setup):
    plugin, panel = setup
    plugin.script = "import json,time,sys; sys.stdin.read(); print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'你好🌧'}}),flush=True); time.sleep(.25)"
    await panel.submit("chat:1", "codex", "first")
    for _ in range(100):
        if history(panel)[0]["messages"]:
            break
        await asyncio.sleep(0.01)
    assert history(panel)[0]["status"] == "running"
    assert history(panel)[0]["messages"][0]["content"] == "你好🌧"
    await finished(panel)
    await panel.submit(
        "chat:1",
        "codex",
        "follow up",
        conversation_id=history(panel)[0]["conversation_id"],
    )
    await finished(panel)
    assert history(panel)[-1]["status"] == "failed"
    assert len(plugin.commands) == 1
    plugin.plugin_cfg = {"changed": True}
    await panel.submit(
        "chat:1",
        "codex",
        "new configuration",
        conversation_id=history(panel)[0]["conversation_id"],
    )
    await finished(panel)
    assert history(panel)[-1]["failure"] == "missingSession"
    await panel.submit("chat:1", "codex", "reset", new_session=True)
    await finished(panel)
    assert history(panel)[-1]["status"] == "completed"
    assert len(plugin.commands) == 2


def test_claude_events_are_sanitized(setup):
    _, panel = setup
    session = str(uuid.uuid4())
    sessions = {}
    record = {"messages": []}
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
        cli.consume(
            panel.plugin, record, json.dumps(event).encode(), sessions, "claude"
        )
    assert sessions == {"claude": session}
    assert len(record["messages"]) == 1
    assert record["messages"][0]["content"] == "token=[REDACTED]"


@pytest.mark.asyncio
async def test_close_before_worker_starts_and_non_string_agent(setup):
    _, panel = setup
    with pytest.raises(ValueError):
        await panel.submit("chat:1", {}, "task")
    await panel.submit("chat:1", "codex", "task")
    await panel.close()
    assert history(panel)[0]["status"] == "cancelled"
    assert not panel.workers and not panel._prompts


@pytest.mark.asyncio
async def test_shared_directory_fifo(setup):
    plugin, panel = setup
    file = plugin.root / "existing.txt"
    file.write_text("uncommitted", encoding="utf8")
    plugin.script = """from pathlib import Path
import sys, json, uuid
path = Path('existing.txt')
text = path.read_text() + ' ' + sys.stdin.read()
path.write_text(text)
print(json.dumps(dict(type='result',result=text,session_id=str(uuid.uuid4()))))
"""
    await panel.submit("chat:1", "codex", "A")
    await panel.submit("chat:1", "codex", "B", queue=True)
    await panel.submit("chat:1", "codex", "C", queue=True)
    await finished(panel)
    assert file.read_text() == "uncommitted A B C"
    assert not (plugin.root / ".git").exists()


@pytest.mark.asyncio
async def test_parallel_chats_and_projects_cancel_independently(setup, monkeypatch):
    _, panel = setup
    started, release = asyncio.Event(), asyncio.Event()
    live = []

    async def execute(record):
        live.append(record["instruction"])
        if len(live) == 3:
            started.set()
        await release.wait()
        return "completed", str(uuid.uuid4())

    monkeypatch.setattr(panel, "execute", execute)
    await panel.submit("chat:1", "codex", "A")
    await panel.submit("chat:2", "claude", "B")
    await panel.submit("chat:1", "codex", "C", workspace="other")
    await panel.submit("chat:1", "codex", "D", workspace="./other", queue=True)
    await asyncio.wait_for(started.wait(), 2)
    assert set(live) == {"A", "B", "C"}
    await panel.cancel("chat:1", workspace="other")
    release.set()
    await finished(panel)
    assert [r["status"] for r in history(panel)] == [
        "completed",
        "completed",
        "cancelled",
        "cancelled",
    ]


@pytest.mark.asyncio
async def test_project_resume_and_reset(setup):
    plugin, panel = setup
    for project in ("a", "b"):
        await panel.submit("chat:1", "codex", "first", workspace=project)
        await finished(panel)
    first = panel.store.resume(panel.identity(history(panel)[0]))
    plugin.plugin_cfg = {"timeout_seconds": 18, "claude": {"model": "unrelated"}}
    await panel.submit(
        "chat:1",
        "codex",
        "continue",
        workspace="./a",
        conversation_id=history(panel)[0]["conversation_id"],
    )
    await finished(panel)
    assert plugin.commands == [("codex", None), ("codex", None), ("codex", first)]
    await panel.submit("chat:1", "codex", "reset", workspace="a", new_session=True)
    await finished(panel)
    assert plugin.commands[-1] == ("codex", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("detached", [False, True] if os.name == "posix" else [False])
async def test_large_result_and_inherited_pipes(setup, detached):
    plugin, panel = setup
    # Allow the POSIX group to finish its two-second termination grace period.
    if os.name == "posix" and not detached:
        plugin.timeout_seconds = 5
    plugin.script = f"""import json,sys,subprocess
sys.stdin.read()
subprocess.Popen([sys.executable,'-c','import time;time.sleep({plugin.timeout_seconds + 1})'],start_new_session={detached})
print(json.dumps(dict(type='result',result='中'*30000),ensure_ascii=False))
"""
    await panel.submit("chat:1", "codex", "large")
    await finished(panel)
    assert history(panel)[0]["status"] == "completed"
    assert history(panel)[0]["messages"][0]["content"] == "中" * 30000
    assert len(plugin.notices[0]["result"]) == 1000
    assert plugin.notices[0]["result"].endswith("[truncated]")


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
        assert history(panel)[1]["status"] == "cancelled"
        plugin.script = success
        await panel.submit("chat:1", "claude", "fresh")
    finally:
        release.set()
    await finished(panel)
    assert [r["status"] for r in history(panel)] == ["failed", "cancelled", "completed"]
    assert history(panel)[-1]["messages"][-1]["content"] == "fresh"
    assert not panel._prompts


@pytest.mark.asyncio
async def test_sqlite_only_updates_changed_rows(setup):
    plugin, panel = setup
    await panel.submit("chat:1", "codex", "first")
    await finished(panel)
    with closing(sqlite3.connect(panel.store.path)) as db:
        db.executescript("""
            CREATE TRIGGER keep_first BEFORE UPDATE ON tasks
            WHEN OLD.instruction='first' BEGIN SELECT RAISE(ABORT, 'rewrote first task'); END;
            CREATE TRIGGER keep_session BEFORE UPDATE ON sessions
            WHEN OLD.sid='chat:1' BEGIN SELECT RAISE(ABORT, 'rewrote first session'); END;
        """)
    await panel.submit("chat:2", "claude", "next")
    await finished(panel)
    reloaded = TaskPanel(plugin, panel.data)
    assert not panel.active and not reloaded.active
    assert reloaded.store.resume(panel.identity(history(panel)[0]))
    assert [r["messages"][-1]["content"] for r in history(reloaded)] == [
        "first",
        "next",
    ]


@pytest.mark.asyncio
async def test_sqlite_transaction_rollback_and_retry(setup):
    plugin, panel = setup
    await panel.submit("chat:1", "codex", "first")
    await finished(panel)
    record = history(panel)[0]
    record.update(reason="updated", saved_seq=1)
    identity = panel.identity(history(panel)[0])
    replacement = str(uuid.uuid4())
    with closing(sqlite3.connect(panel.store.path)) as db:
        db.execute("""CREATE TRIGGER reject_session BEFORE UPDATE ON sessions
                      BEGIN SELECT RAISE(ABORT, 'blocked'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="blocked"):
            await panel.save(record, session=(*identity, replacement))
        assert db.execute("SELECT reason FROM tasks").fetchone() == (None,)
        db.execute("DROP TRIGGER reject_session")
    await panel.save(record, session=(*identity, replacement))
    reloaded = TaskPanel(plugin, panel.data)
    assert not panel.active and not reloaded.active
    assert reloaded.store.resume(identity) == replacement
    assert history(reloaded)[0]["reason"] == "updated"


@pytest.mark.asyncio
async def test_history_over_100_persists_in_order(setup):
    plugin, panel = setup
    await panel.submit("chat:1", "codex", "first")
    await finished(panel)
    first = history(panel)[0]
    await panel.save(*(dict(first, id=str(i)) for i in range(99)))
    await panel.submit("chat:2", "codex", "newest")
    await finished(panel)
    reloaded = TaskPanel(plugin, panel.data)
    with closing(sqlite3.connect(panel.store.path)) as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT count(*) FROM messages").fetchone() == (101,)
    assert len(history(reloaded)) == 101
    assert history(reloaded)[0]["id"] == first["id"]
    assert history(reloaded)[-1]["messages"][0]["content"] == "newest"
    assert not panel.active and not reloaded.active


@pytest.mark.asyncio
async def test_missing_uuid_survives_restart(setup):
    plugin, panel = setup
    plugin.script = "import sys; sys.stdin.read()"
    await panel.submit("chat:1", "codex", "first")
    await finished(panel)
    cid = history(panel)[0]["conversation_id"]
    reloaded = TaskPanel(plugin, panel.data)
    await reloaded.submit("chat:1", "codex", "second", conversation_id=cid)
    await finished(reloaded)
    assert len(plugin.commands) == 1
    assert "session ID is unavailable" in plugin.notices[-1]["result"]


@pytest.mark.asyncio
async def test_cancelled_write_finishes_before_next_transaction(setup, monkeypatch):
    _, panel = setup
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    write = panel.store.write
    writes = []

    def slow_write(records, session):
        assert threading.current_thread() is not threading.main_thread()
        writes.append(records[0].get("reason"))
        loop.call_soon_threadsafe(started.set)
        assert release.wait(3)
        return write(records, session)

    await panel.submit("chat:1", "codex", "first")
    await finished(panel)
    monkeypatch.setattr(panel.store, "write", slow_write)
    record = history(panel)[0]
    record["saved_seq"] = 1
    first = asyncio.create_task(panel.save(record))
    await asyncio.wait_for(started.wait(), 2)
    first.cancel()
    record["reason"] = "second"
    second = asyncio.create_task(panel.save(record))
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    await second
    assert writes == [None, "second"]
    assert history(TaskPanel(panel.plugin, panel.data))[0]["reason"] == "second"


@pytest.mark.asyncio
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
    assert "diagnostic detail" not in str(history(TaskPanel(plugin, panel.data)))


@pytest.mark.asyncio
async def test_stale_cancellation_cannot_stop_new_worker(setup):
    _, panel = setup
    first = await panel.submit("chat:1", "codex", "first")
    await finished(panel)
    await panel.submit("chat:1", "codex", "second")
    with pytest.raises(LookupError):
        await panel.cancel("chat:1", first["id"])
    await finished(panel)
    assert history(panel)[-1]["status"] == "completed"


@pytest.mark.asyncio
async def test_surrogates_cannot_break_other_sessions(setup):
    plugin, panel = setup
    plugin.script = r"""import json, sys
sys.stdin.read()
print(json.dumps({'type':'result','result':'ok\ud800🌧'}))
"""
    await panel.submit("chat:1", "claude", "first")
    await finished(panel)
    first = history(panel)[0]
    assert first["messages"][-1]["content"] == "ok\\ud800🌧"
    await panel.submit("chat:2", "codex", "next")
    await finished(panel)
    assert all(r["status"] == "completed" for r in history(panel))
    assert not panel.active and not TaskPanel(plugin, panel.data).active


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
    assert [r["status"] for r in history(panel)] == ["completed", "cancelled"]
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
    assert "日志" not in str(history(TaskPanel(plugin, panel.data)))
    assert history(panel)[0]["status"] == "completed"


@pytest.mark.asyncio
async def test_over_100_chats_keep_independent_sessions(setup, monkeypatch):
    plugin, panel = setup
    monkeypatch.setattr(plugin, "_session_is_allowed", lambda sid: True)

    async def execute(record):
        return "completed", str(uuid.uuid4())

    monkeypatch.setattr(panel, "execute", execute)
    for i in range(101):
        await panel.submit(f"qq:dm:{i}", "codex", "run")
        await finished(panel)
    assert len(history(panel)) == 101
    assert history(panel)[-1]["status"] == "completed"
    with closing(sqlite3.connect(panel.store.path)) as db:
        assert db.execute("SELECT count(*) FROM sessions").fetchone() == (101,)
    oldest = history(panel)[0]
    await panel.delete_conversation(
        oldest["conversation_id"], oldest["sid"], oldest["id"], False
    )
    assert panel.store.detail(oldest["id"]) is None


@pytest.mark.asyncio
async def test_failure_while_saving_followup(setup, monkeypatch):
    plugin, panel = setup
    start, release = asyncio.Event(), asyncio.Event()

    async def execute(record):
        start.set()
        await release.wait()
        return "failed", None

    monkeypatch.setattr(panel, "execute", execute)
    await panel.submit("chat:1", "codex", "run")
    await asyncio.wait_for(start.wait(), 2)
    save = panel.save

    async def delayed_save(*records, **kwargs):
        if (
            records
            and records[0]["instruction"] == "follow"
            and records[0]["status"] == "queued"
        ):
            release.set()
        await save(*records, **kwargs)

    monkeypatch.setattr(panel, "save", delayed_save)
    await panel.submit("chat:1", "codex", "follow", queue=True)
    await finished(panel)
    assert [r["status"] for r in history(TaskPanel(plugin, panel.data))] == [
        "failed",
        "cancelled",
    ]


@pytest.mark.asyncio
async def test_oversized_event_fails_instead_of_reporting_stale_result(setup):
    plugin, panel = setup
    plugin.timeout_seconds = 6
    plugin.script = """import sys,json
sys.stdin.read()
print(json.dumps(dict(type="result",result="progress")))
print("x"*(8*1024*1024+1))
"""
    await panel.submit("chat:1", "codex", "large")
    await finished(panel)
    assert history(panel)[0]["failure"] == "eventTooLarge"
    assert history(panel)[0]["status"] == "failed"


@pytest.mark.asyncio
async def test_message_window_keeps_final_without_rewriting_prior_text(
    setup, monkeypatch
):
    plugin, panel = setup
    monkeypatch.setattr(module, "HISTORY_LIMIT", 12)
    plugin.script = """import json
for text in ['first','second','answer']:
    print(json.dumps({'type':'assistant','message':{'content':[{'type':'text','text':text}]}}))
print(json.dumps({'type':'result','result':'answer'}))
"""
    await panel.submit("chat:1", "claude", "test")
    await finished(panel)
    record = history(panel)[0]
    assert [(m["seq"], m["type"], m["content"]) for m in record["messages"]] == [
        (2, "assistant", "second"),
        (3, "final", "answer"),
    ]
    assert plugin.notices[0]["result"] == "answer"
    assert not panel.active and not TaskPanel(plugin, panel.data).active


@pytest.mark.asyncio
async def test_incremental_messages_survive_interruption(setup):
    plugin, panel = setup
    await panel.submit("chat:1", "codex", "first")
    await finished(panel)
    record = history(panel)[0]
    record["status"] = "running"
    record["messages"] = []
    record["id"] = "in-progress"
    await panel.save(record)
    module.append_message(record, "visible")
    await panel.save(record, incremental=True)
    with closing(sqlite3.connect(panel.store.path)) as db, db:
        db.executescript("""
            CREATE TRIGGER immutable BEFORE UPDATE OF content ON messages
            BEGIN SELECT RAISE(ABORT,'message overwritten'); END;
            CREATE TRIGGER unchanged BEFORE UPDATE ON tasks
            BEGIN SELECT RAISE(ABORT,'task rewritten'); END;
        """)
    module.append_message(record, "next")
    await panel.save(record, incremental=True)
    with closing(sqlite3.connect(panel.store.path)) as db, db:
        db.execute("DROP TRIGGER unchanged")
    recovered = history(TaskPanel(plugin, panel.data))[-1]
    assert recovered["status"] == "interrupted"
    assert recovered["messages"] == record["messages"]
    assert module.task_result(recovered, 1000) == ""


def test_message_limits_do_not_scan_previous_output(monkeypatch):
    class Window(deque):
        def __iter__(self):
            raise AssertionError("append must not walk the window")

    monkeypatch.setattr(module, "MESSAGE_COUNT", 2)
    monkeypatch.setattr(module, "HISTORY_LIMIT", 7)
    record = dict(messages=Window())
    for text in ("one", "two", "ok"):
        module.append_message(record, text)
    assert record["message_chars"] == 5
    assert record["messages"][0]["seq"] == 2
    module.append_message(record, "abcdef")
    assert record["message_chars"] == 6
    assert record["messages"][0]["seq"] == 4


@pytest.mark.asyncio
async def test_restart_and_previews_skip_message_history(setup, monkeypatch):
    plugin, panel = setup
    await panel.submit("chat:1", "codex", "x" * 400)
    await finished(panel)
    assert not panel.active
    statements = []
    connect = sqlite3.connect

    def trace(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(sqlite3, "connect", trace)
    reloaded = TaskPanel(plugin, panel.data)
    assert not reloaded.active
    assert not any("SELECT" in sql.upper() for sql in statements)
    (preview,) = reloaded.store.summaries()
    assert preview["instruction"] == "x" * 160
    assert not any("FROM MESSAGES" in sql.upper() for sql in statements)
    assert reloaded.store.detail(preview["id"])["messages"][0]["content"] == "x" * 400


@pytest.mark.asyncio
async def test_conversation_history_boundaries(setup):
    _, panel = setup
    ids = {}
    for prompt, project, fresh in [
        ("hello", "a", False),
        ("other", "b", False),
        ("directory", "a", False),
        ("111", "a", False),
        ("fresh", "a", True),
        ("more", "a", False),
    ]:
        result = await panel.submit(
            "chat:1",
            "codex",
            prompt,
            workspace=project,
            new_session=fresh,
            conversation_id=None if fresh else ids.get(project),
        )
        ids[project] = result["conversation_id"]
        await finished(panel)
    records = history(panel)
    prior = panel.store.previous_turns(records[3])
    assert [row["instruction"] for row in prior] == ["hello", "directory"]
    assert prior[0]["reply"].strip() == "hello"
    assert panel.store.previous_turns(records[4]) == []
    assert [r["instruction"] for r in panel.store.previous_turns(records[5])] == [
        "fresh"
    ]
    assert panel.store.summaries()[1]["new_session"]


@pytest.mark.asyncio
async def test_retry_failed_reset_keeps_error_and_isolates_old_thread(setup):
    plugin, panel = setup
    success = plugin.script
    await panel.submit("chat:1", "codex", "old")
    await finished(panel)
    plugin.script = "import sys; sys.stdin.read(); sys.exit(1)"
    for prompt in ("reset", "retry"):
        await panel.submit(
            "chat:1",
            "codex",
            prompt,
            conversation_id=None
            if prompt == "reset"
            else history(panel)[-1]["conversation_id"],
        )
        await finished(panel)
    plugin.script = success
    panel = TaskPanel(plugin, panel.data)
    await panel.submit(
        "chat:1",
        "codex",
        "try again",
        conversation_id=history(panel)[-1]["conversation_id"],
    )
    await finished(panel)
    assert all(resume is None for _, resume in plugin.commands)
    last = history(panel)[-1]
    turns = panel.store.previous_turns(last)
    assert [r["instruction"] for r in turns] == ["reset", "retry"]
    assert all(r["failure"] == "cliFailed" and r["exit_code"] == 1 for r in turns)
    current = panel.store.resume(panel.identity(last))
    assert current
    plugin.script = "import sys; sys.stdin.read(); sys.exit(1)"
    await panel.submit(
        "chat:1",
        "codex",
        "ordinary failure",
        conversation_id=history(panel)[-1]["conversation_id"],
    )
    await finished(panel)
    plugin.script = success
    await panel.submit(
        "chat:1",
        "codex",
        "continue",
        conversation_id=history(panel)[-1]["conversation_id"],
    )
    await finished(panel)
    assert plugin.commands[-1] == ("codex", current)


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", ["codex", "claude"])
async def test_resume_interleaved_conversations_after_restart(setup, agent):
    plugin, panel = setup

    async def send(text, **kwargs):
        result = await panel.submit("chat:1", agent, text, **kwargs)
        await finished(panel)
        row = history(panel)[-1]
        assert result["conversation_id"] == row["conversation_id"]
        return result["conversation_id"], panel.store.resume(panel.identity(row))

    a, first = await send("A")
    b, second = await send("B")
    assert plugin.commands[-1] == (agent, None)
    assert a != b and first and second and first != second
    panel = TaskPanel(plugin, panel.data)
    await send("A2", conversation_id=a)
    assert plugin.commands[-1] == (agent, first)
    assert [
        r["instruction"] for r in panel.store.previous_turns(history(panel)[-1])
    ] == ["A"]
    await send("B2", conversation_id=b)
    assert plugin.commands[-1] == (agent, second)
    assert [
        r["instruction"] for r in panel.store.previous_turns(history(panel)[-1])
    ] == ["B"]
    for sid, target, workspace in [
        ("chat:2", agent, ""),
        ("chat:1", agent, "other"),
        ("chat:1", "claude" if agent == "codex" else "codex", ""),
    ]:
        with pytest.raises(ValueError):
            await panel.submit(
                sid, target, "wrong", workspace=workspace, conversation_id=a
            )
    with pytest.raises(ValueError):
        await send("bad", conversation_id=a, new_session=True)


@pytest.mark.asyncio
async def test_delete_only_selected_conversation(setup, monkeypatch):
    plugin, panel = setup
    calls = []
    monkeypatch.setattr(
        sys.modules[TaskPanel.__module__],
        "delete_native",
        lambda *args: calls.append(args),
    )
    first = await panel.submit("chat:1", "codex", "first")
    await finished(panel)
    last = await panel.submit(
        "chat:1", "codex", "next", conversation_id=history(panel)[-1]["conversation_id"]
    )
    await finished(panel)
    other = await panel.submit("chat:1", "codex", "keep", new_session=True)
    await finished(panel)
    cid = first["conversation_id"]
    events = []
    panel.listeners.add(lambda *event: events.append(event))
    with pytest.raises(LookupError):
        await panel.delete_conversation(cid, "chat:1", first["id"], True)
    with pytest.raises(LookupError):
        await panel.delete_conversation(cid, "chat:2", last["id"], True)
    with pytest.raises(ValueError):
        await panel.delete_conversation(cid, "denied", last["id"], True)
    await panel.delete_conversation(cid, "chat:1", last["id"], False)
    assert not calls and events == [
        ("deleted", {"sid": "chat:1", "conversation_id": cid})
    ]
    assert [r["id"] for r in history(panel)] == [other["id"]]
    with closing(sqlite3.connect(panel.store.path)) as db:
        assert db.execute("SELECT task_id FROM messages").fetchall() == [(other["id"],)]
        assert db.execute("SELECT conversation_id FROM sessions").fetchall() == [
            (other["conversation_id"],)
        ]
    assert (plugin.root).is_dir()
    with pytest.raises(ValueError):
        await panel.submit("chat:1", "codex", "stale", conversation_id=cid)


@pytest.mark.asyncio
async def test_native_delete_busy_and_failure(setup, monkeypatch):
    _, panel = setup
    target = await panel.submit("chat:1", "codex", "first")
    args = target["conversation_id"], "chat:1", target["id"], True
    with pytest.raises(LookupError):
        await panel.delete_conversation(*args)
    await finished(panel)
    sid = history(panel)[0]["cli_session_id"]
    native = importlib.import_module(".native_sessions", spec.name)
    from unittest.mock import Mock

    command = Mock()
    command.return_value.returncode = 1
    monkeypatch.setattr(native.subprocess, "run", command)
    with pytest.raises(RuntimeError):
        await panel.delete_conversation(*args)
    assert history(panel)[0]["id"] == target["id"]
    assert command.call_args.args[0] == ["codex", "delete", "--force", sid]
    command.return_value.returncode = 0
    await panel.delete_conversation(*args)
    assert history(panel) == []


def test_claude_transcript_deletion(tmp_path, monkeypatch):
    native = importlib.import_module(".native_sessions", spec.name)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    project = tmp_path / "projects" / "example"
    project.mkdir(parents=True)
    sid = str(uuid.uuid4())
    target = project / (sid + ".jsonl")
    keep = project / "other.jsonl"
    keep.write_text("untouched")
    target.write_text(json.dumps({"sessionId": sid, "cwd": str(tmp_path)}))
    with pytest.raises(LookupError):
        native.delete_native("claude", "claude", "mismatch", [sid])
    assert target.exists()
    native.delete_native("claude", "claude", os.path.normcase(str(tmp_path)), [sid])
    assert not target.exists() and keep.read_text() == "untouched"

"""CLI execution and JSONL event parsing."""

import asyncio
import codecs
import json
import os
import shutil
import signal
import subprocess
import uuid
from contextlib import suppress
from pathlib import Path

from .task_messages import MESSAGE_LIMIT, TaskError, append_message, redact


class _CLIStreams(asyncio.subprocess.SubprocessStreamProtocol):
    """Watch the CLI exit independently of pipes inherited by descendants."""

    def __init__(self):
        super().__init__(limit=65536, loop=asyncio.get_running_loop())
        self.exited = asyncio.Event()

    def process_exited(self):
        super().process_exited()
        self.exited.set()


async def _stop_cli(transport, streams, log):
    pid = transport.get_pid()
    try:
        if os.name == "nt":
            if transport.get_returncode() is not None:
                return
            taskkill = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
            try:
                await asyncio.to_thread(
                    subprocess.run,
                    [str(taskkill), "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    check=True,
                    timeout=3,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                if transport.get_returncode() is None:
                    log.exception(
                        "CC Bridge taskkill failed: %s", getattr(exc, "stderr", None)
                    )
                    transport.kill()
        else:
            os.killpg(pid, signal.SIGTERM)
            deadline = asyncio.get_running_loop().time() + 2
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(streams.exited.wait(), 2)
            # The leader can exit before other members of the process group.
            os.killpg(pid, 0)
            await asyncio.sleep(max(0, deadline - asyncio.get_running_loop().time()))
            os.killpg(pid, signal.SIGKILL)
        if transport.get_returncode() is None:
            await asyncio.wait_for(streams.exited.wait(), 1)
    except ProcessLookupError:
        pass
    except asyncio.TimeoutError:
        log.warning("CC Bridge CLI %s did not exit after termination", pid)
    finally:
        transport.close()


async def _run_cli(command, root, prompt, stdout, stderr, log):
    loop = asyncio.get_running_loop()
    launch = asyncio.create_task(
        loop.subprocess_exec(
            _CLIStreams,
            *command,
            cwd=root,
            start_new_session=os.name == "posix",
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
    )
    try:
        transport, streams = await asyncio.shield(launch)
    except asyncio.CancelledError:
        # The OS may still be creating the process when cancellation arrives.
        transport, streams = await launch
        await _stop_cli(transport, streams, log)
        raise

    async def write():
        try:
            streams.stdin.write(prompt.encode())
            await streams.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            streams.stdin.close()

    async def wait_for_exit():
        await streams.exited.wait()
        # Allow buffered output to drain, then release inherited pipes.
        _, pending = await asyncio.wait(tasks, timeout=1)
        if pending:
            transport.close()

    tasks = [
        asyncio.create_task(stdout(streams.stdout)),
        asyncio.create_task(stderr(streams.stderr)),
        asyncio.create_task(write()),
    ]
    watcher = asyncio.create_task(wait_for_exit())
    try:
        await asyncio.gather(*tasks, watcher)
        return transport.get_returncode()
    finally:
        for task in (*tasks, watcher):
            task.cancel()
        await asyncio.gather(*tasks, watcher, return_exceptions=True)
        cleanup = asyncio.create_task(_stop_cli(transport, streams, log))
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await cleanup
            raise


def assistant_text(payload):
    """Extract visible CLI messages without tool arguments or reasoning."""
    kind = payload.get("type")
    if kind == "item.completed":
        item = payload.get("item")
        if isinstance(item, dict) and item.get("type") == "agent_message":
            return item.get("text")
    elif kind == "assistant":
        message = payload.get("message")
        if isinstance(message, dict):
            return "\n".join(
                c["text"]
                for c in message.get("content", [])
                if isinstance(c, dict)
                and c.get("type") == "text"
                and isinstance(c.get("text"), str)
            )
    elif kind == "result" and isinstance(payload.get("result"), str):
        return payload["result"]
    return None


async def execute(plugin, record, resume, prompt, save):
    agent = record["agent"]
    sessions = {agent: resume}
    root = Path(record["workspace"])

    def prepare():
        if root.resolve() != root:
            raise ValueError("Workspace has been redirected")
        root.mkdir(parents=True, exist_ok=True)

    await asyncio.to_thread(prepare)
    command = plugin._build_command(agent, "", resume)
    if os.name == "nt":
        # Resolve npm .cmd shims before changing directories.
        executable = await asyncio.to_thread(shutil.which, command[0])
        if not executable:
            raise FileNotFoundError(command[0])
        command[0] = os.path.abspath(executable)

    async def read_stderr(stream):
        decoder = codecs.getincrementaldecoder("utf-8")("backslashreplace")
        while True:
            chunk = await stream.read(16384)
            text = decoder.decode(chunk, final=not chunk)
            if text:
                await asyncio.to_thread(
                    plugin.log.warning,
                    "CC Bridge %s stderr: %s",
                    record["id"],
                    text,
                )
            if not chunk:
                return

    async def read(stream):
        buffer = bytearray()
        while chunk := await stream.read(65536):
            messages = record["messages"]
            previous = messages[-1] if messages else None
            pieces = chunk.split(b"\n")
            for index, part in enumerate(pieces):
                buffer.extend(part)
                if len(buffer) > 8 * 1024 * 1024:
                    raise TaskError("eventTooLarge", "CLI event exceeds 8 MiB")
                if index < len(pieces) - 1:
                    consume(plugin, record, buffer, sessions, agent)
                    buffer.clear()
            if messages and messages[-1] is not previous:
                await save(record, incremental=True)
        if buffer:
            consume(plugin, record, buffer, sessions, agent)
            await save(record, incremental=True)

    exit_code = await _run_cli(
        command,
        root,
        prompt,
        read,
        read_stderr,
        plugin.log,
    )
    if exit_code or record.get("cli_error"):
        record["failure"] = "cliFailed"
        record["exit_code"] = exit_code
        reason = f"exit {exit_code}" if exit_code else "error event"
        record["reason"] = f"{agent} failed ({reason}). Check KiraAI logs."
        plugin.log.error("CC Bridge task %s: %s", record["id"], record["reason"])
        return "failed", None
    return "completed", sessions[agent]


def consume(plugin, record, line, sessions, agent):
    text = line.decode("utf-8", "replace")

    try:
        payload = json.loads(text)
        if not isinstance(payload, dict):
            return
    except ValueError:
        return
    kind = payload.get("type")
    session_id = (
        payload.get("thread_id")
        if kind == "thread.started"
        else payload.get("session_id")
    )
    if isinstance(session_id, str):
        try:
            record["cli_session_id"] = sessions[agent] = str(uuid.UUID(session_id))
        except ValueError:
            pass
    if kind in {"error", "turn.failed"} or payload.get("is_error"):
        record["cli_error"] = True
        plugin.log.error("CC Bridge task %s: %s", record["id"], text)
    text = assistant_text(payload)
    if not text:
        return
    text = redact(str(text))
    messages = record["messages"]
    if (
        kind == "result"
        and messages
        and messages[-1]["clipped"] == (len(text) > MESSAGE_LIMIT)
        and messages[-1]["content"] == text[:MESSAGE_LIMIT]
    ):
        return
    append_message(record, text)

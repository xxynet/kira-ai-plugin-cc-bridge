"""Delete only local CLI sessions associated with a CC Bridge conversation."""

import json
import os
import subprocess
import uuid
from pathlib import Path


def _claude_transcript(root, session_id, workspace):
    matches = list(root.glob(f"*/{session_id}.jsonl"))
    if len(matches) != 1:
        raise LookupError(f"Expected one Claude Code transcript for {session_id}")
    path = matches[0]
    if path.is_symlink() or path.resolve().parent.parent != root.resolve():
        raise LookupError(f"Unexpected transcript path: {path}")
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            entry = json.loads(line)
            if entry.get("sessionId") and entry.get("cwd"):
                if (
                    entry["sessionId"] == session_id
                    and os.path.normcase(entry["cwd"]) == workspace
                ):
                    return path
                break
    raise LookupError(f"Claude Code session or workspace mismatch: {path}")


def delete_native(agent, executable, workspace, session_ids):
    ids = [str(uuid.UUID(value)) for value in session_ids]
    if not ids:
        raise LookupError("No native CLI session ID was recorded")
    if agent == "codex":
        for session_id in ids:
            result = subprocess.run(
                [executable, "delete", "--force", session_id],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=20,
            )
            if result.returncode:
                raise RuntimeError(
                    f"Codex delete exited {result.returncode}: {result.stdout!r} {result.stderr!r}"
                )
    elif agent == "claude":
        root = (
            Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
            / "projects"
        )
        paths = [_claude_transcript(root, value, workspace) for value in ids]
        for path in paths:
            path.unlink()
    else:
        raise ValueError("Unknown CLI agent")

"""Task output retention and chat formatting."""

import re
import time

NOTICE_LIMIT = 12000
TASK_LIMIT = 100
PREVIEW_LIMIT = 160
MESSAGE_LIMIT = 50000
HISTORY_LIMIT = 100000
MESSAGE_COUNT = 1000
ACTIVE = {"queued", "running"}


class TaskError(Exception):
    """A task failure with a message suitable for a chat notice."""

    def __init__(self, code, message, exit_code=None):
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code


def redact(text: str) -> str:
    # JSON escapes may contain isolated surrogates.
    text = text.encode("utf-8", "backslashreplace").decode("utf-8")
    text = re.sub(
        r"-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|$)",
        "[REDACTED KEY]",
        text,
        flags=re.DOTALL,
    )
    text = re.sub(
        r"(?i)(authorization\s*[:=]\s*(?:bearer\s+)?|(?:api[_-]?key|token|password|secret)\s*[\"']?\s*[:=]\s*[\"']?)[^\s\"',}]+",
        r"\1[REDACTED]",
        text,
    )
    return re.sub(
        r"(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+|sk-[A-Za-z0-9_-]+)",
        "[REDACTED]",
        text,
    )


def append_message(record, text):
    messages = record["messages"]
    messages.append(
        dict(
            seq=messages[-1]["seq"] + 1 if messages else 1,
            type="assistant",
            content=text[:MESSAGE_LIMIT],
            created=time.time(),
            clipped=len(text) > MESSAGE_LIMIT,
        )
    )
    size = record.get("message_chars", 0) + len(messages[-1]["content"])
    while size > HISTORY_LIMIT or len(messages) > MESSAGE_COUNT:
        size -= len(messages.popleft()["content"])
    record["message_chars"] = size


def task_result(record, limit):
    if record.get("reason"):
        text, clipped = record["reason"], False
    elif record["status"] != "completed":
        return ""
    elif record["messages"]:
        last = record["messages"][-1]
        text, clipped = last["content"], last["clipped"]
    else:
        return "CLI ended without text output"
    if clipped or len(text) > limit:
        marker = "\n[truncated]"
        return text[: max(0, limit - len(marker))] + marker[:limit]
    return text

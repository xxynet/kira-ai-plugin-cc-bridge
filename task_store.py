"""SQLite history, task output and CLI session mappings."""

import sqlite3
import time
from contextlib import closing

from .task_messages import TASK_LIMIT, PREVIEW_LIMIT, TaskError


class TaskStore:
    """Run SQLite operations on worker threads, with one writer per panel."""

    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("""CREATE TABLE IF NOT EXISTS sessions (
                conversation_id TEXT PRIMARY KEY NOT NULL, sid TEXT NOT NULL,
                workspace TEXT NOT NULL, agent TEXT NOT NULL, executable TEXT NOT NULL,
                last_used REAL NOT NULL, established INTEGER NOT NULL DEFAULT 0, session_id TEXT
            )""")
            db.execute("""CREATE INDEX IF NOT EXISTS sessions_latest
                ON sessions(sid, workspace, agent, executable, last_used DESC)""")
            db.execute("""CREATE TABLE IF NOT EXISTS tasks (
                seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL,
                conversation_id TEXT NOT NULL REFERENCES sessions(conversation_id), cli_session_id TEXT,
                sid TEXT NOT NULL, agent TEXT NOT NULL, instruction TEXT NOT NULL,
                workspace TEXT NOT NULL, requested_workspace TEXT NOT NULL, new_session INTEGER NOT NULL,
                created REAL NOT NULL, started REAL, ended REAL, status TEXT NOT NULL,
                reason TEXT,
                failure TEXT, exit_code INTEGER, cli_error INTEGER
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS messages (
                task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                seq INTEGER NOT NULL, type TEXT NOT NULL, content TEXT NOT NULL,
                created REAL NOT NULL, clipped INTEGER NOT NULL,
                PRIMARY KEY(task_id,seq)
            )""")
            db.execute(
                "CREATE INDEX IF NOT EXISTS tasks_conversation ON tasks(conversation_id, seq)"
            )
            db.execute(
                """UPDATE tasks SET status='interrupted', ended=?
                          WHERE status IN ('queued', 'running')""",
                (time.time(),),
            )

    def summaries(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return [
                dict(row)
                for row in db.execute(
                    """
                SELECT id,conversation_id,sid,agent,workspace,requested_workspace,created,status,new_session,
                       substr(instruction,1,?) AS instruction
                FROM tasks ORDER BY seq DESC""",
                    (PREVIEW_LIMIT,),
                )
            ]

    def detail(self, task_id):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                return None
            record = {
                k: row[k] for k in row.keys() if k != "seq" and row[k] is not None
            }
            record["messages"] = [
                dict(m, clipped=bool(m["clipped"]))
                for m in db.execute(
                    "SELECT seq,type,content,created,clipped FROM messages WHERE task_id=? ORDER BY seq",
                    (task_id,),
                )
            ]
            return record

    def previous_turns(self, record):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                """
                SELECT instruction,created,status,failure,exit_code,
                    (SELECT content FROM messages WHERE task_id=t.id
                     ORDER BY seq DESC LIMIT 1) AS reply,
                    (SELECT clipped FROM messages WHERE task_id=t.id
                     ORDER BY seq DESC LIMIT 1) AS clipped
                FROM tasks t WHERE conversation_id=?
                    AND seq < (SELECT seq FROM tasks WHERE id=?)
                ORDER BY seq
            """,
                (record["conversation_id"], record["id"]),
            )
            return [dict(row) for row in rows]

    def deletion_target(self, conversation_id, sid, last_id, native):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            row = db.execute(
                "SELECT * FROM sessions WHERE conversation_id=? AND sid=?",
                (conversation_id, sid),
            ).fetchone()
            tasks = db.execute(
                "SELECT id,status,cli_session_id FROM tasks WHERE conversation_id=? ORDER BY seq DESC",
                (conversation_id,),
            ).fetchall()
            if (
                not row
                or not tasks
                or tasks[0]["id"] != last_id
                or any(t["status"] in ("running", "queued") for t in tasks)
            ):
                raise LookupError("Conversation changed or still active")
            ids = {row["session_id"], *(t["cli_session_id"] for t in tasks)} - {None}
            if native:
                for value in ids:
                    if db.execute(
                        """SELECT 1 FROM sessions WHERE conversation_id<>? AND session_id=?
                        UNION ALL SELECT 1 FROM tasks WHERE conversation_id<>? AND cli_session_id=? LIMIT 1""",
                        (conversation_id, value, conversation_id, value),
                    ).fetchone():
                        raise LookupError(
                            "Another conversation references this CLI session"
                        )
            return dict(row), sorted(ids)

    def delete_conversation(self, conversation_id, sid):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute(
                "DELETE FROM tasks WHERE conversation_id=? AND sid=?",
                (conversation_id, sid),
            )
            db.execute(
                "DELETE FROM sessions WHERE conversation_id=? AND sid=?",
                (conversation_id, sid),
            )

    def recent(self, sid):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                """
                SELECT t.id,t.agent,t.workspace,t.status,t.reason,m.content,m.clipped
                FROM tasks t LEFT JOIN messages m ON m.task_id=t.id AND m.type='final'
                WHERE t.sid=? ORDER BY t.seq DESC LIMIT 10""",
                (sid,),
            ).fetchall()
            return [
                dict(row, messages=[row] if row["content"] is not None else [])
                for row in reversed(rows)
            ]

    def conversation(self, scope, requested):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                """SELECT conversation_id FROM sessions
                WHERE sid=? AND workspace=? AND agent=? AND executable=?
                  AND (? IS NULL OR conversation_id=?)
                ORDER BY last_used DESC, rowid DESC LIMIT 1""",
                (*scope, requested, requested),
            ).fetchone()
        if requested is not None and not row:
            raise ValueError(
                "Conversation does not match this session, workspace or agent"
            )
        return row[0] if row else None

    def resume(self, identity):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                """SELECT session_id, established FROM sessions
                WHERE sid=? AND workspace=? AND agent=? AND executable=? AND conversation_id=?""",
                identity,
            ).fetchone()
        if not row or (row[1] and row[0] is None):
            raise TaskError(
                "missingSession",
                "Previous CLI session ID is unavailable. Start a new conversation with new_session=true.",
            )
        return row[0]

    def append(self, record):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            self._write_messages(db, record)

    def write(self, records, session=None):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            self._write_tasks(db, records)
            removed = []
            if any(r["status"] == "queued" for r in records):
                removed = db.execute(
                    """
                    SELECT id,sid FROM tasks WHERE status NOT IN ('queued','running')
                    ORDER BY seq LIMIT (SELECT max(count(*) - ?, 0) FROM tasks)
                """,
                    (TASK_LIMIT,),
                ).fetchall()
                db.executemany(
                    "DELETE FROM tasks WHERE id=?", ((key,) for key, _ in removed)
                )
            if session is not None:
                db.execute(
                    """UPDATE sessions SET session_id=?, established=1
                    WHERE sid=? AND workspace=? AND agent=? AND executable=? AND conversation_id=?""",
                    (session[-1], *session[:-1]),
                )

        return removed

    @staticmethod
    def _write_tasks(db, records):
        db.executemany(
            """INSERT INTO sessions (conversation_id,sid,workspace,agent,executable,last_used)
            VALUES (:conversation_id,:sid,:normalized_workspace,:agent,:executable,:created)
            ON CONFLICT(conversation_id) DO UPDATE SET last_used=excluded.last_used
            WHERE excluded.last_used > sessions.last_used""",
            records,
        )
        db.executemany(
            """INSERT INTO tasks
            (id,conversation_id,cli_session_id,sid,agent,instruction,workspace,requested_workspace,new_session,created,started,ended,status,reason,failure,exit_code,cli_error)
            VALUES (:id,:conversation_id,:cli_session_id,:sid,:agent,:instruction,:workspace,:requested_workspace,:new_session,:created,:started,:ended,:status,:reason,:failure,:exit_code,:cli_error)
            ON CONFLICT(id) DO UPDATE SET
                started=excluded.started, ended=excluded.ended, status=excluded.status,
                reason=excluded.reason,cli_session_id=excluded.cli_session_id,
                failure=excluded.failure, exit_code=excluded.exit_code, cli_error=excluded.cli_error""",
            (
                dict.fromkeys(
                    (
                        "cli_session_id",
                        "started",
                        "ended",
                        "reason",
                        "failure",
                        "exit_code",
                        "cli_error",
                    )
                )
                | r
                for r in records
            ),
        )
        for r in records:
            TaskStore._write_messages(db, r)

    @staticmethod
    def _write_messages(db, r):
        key = r["id"]
        first = r["first_seq"]
        if first > 1:
            db.execute("DELETE FROM messages WHERE task_id=? AND seq<?", (key, first))
        db.executemany(
            "INSERT INTO messages(task_id,seq,type,content,created,clipped) VALUES (?,?,?,?,?,?)",
            (
                (key, m["seq"], m["type"], m["content"], m["created"], m["clipped"])
                for m in r["messages"]
            ),
        )
        if r.get("final_seq"):
            db.execute(
                "UPDATE messages SET type='final' WHERE task_id=? AND seq=?",
                (key, r["final_seq"]),
            )

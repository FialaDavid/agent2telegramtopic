"""SQLite persistence for topic lanes."""

from dataclasses import dataclass
from pathlib import Path
import sqlite3
from threading import RLock
from typing import Literal

from agent2telegramtopic.routing import LaneKey


LaneStatus = Literal["live", "parked", "waiting", "archived"]


@dataclass
class Lane:
    chat_id: int
    thread_id: int
    name: str
    agent: str
    session_id: str
    status: LaneStatus
    busy: bool
    last_activity: float
    last_compact: float | None
    ctx_tokens: int
    last_keepalive: float | None = None
    last_handoff: float | None = None
    handoff_attempt: float | None = None
    handoff_pending: bool = False
    handoff_phase: str | None = None
    user_turn_since_reset: bool = False


class LaneStore:
    def __init__(self, db_path: str | Path):
        self.db_path = ":memory:" if str(db_path) == ":memory:" else str(Path(db_path).expanduser())
        if self.db_path != ":memory:":
            Path(self.db_path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        # One connection is shared deliberately: this also keeps :memory: stores
        # visible to every caller. The lock serializes its use across poller,
        # slot-manager and lane-worker threads.
        self._lock = RLock()
        self._db = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30)
        self._db.execute("PRAGMA busy_timeout = 30000")
        # Called (no arguments) after every change a status monitor would care about.
        self.on_change = None
        self._initialize()

    def _changed(self) -> None:
        if self.on_change is not None:
            self.on_change()

    def _connect(self) -> sqlite3.Connection:
        return self._db

    def _initialize(self) -> None:
        with self._lock, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """CREATE TABLE IF NOT EXISTS lanes (
                    chat_id INTEGER NOT NULL,
                    thread_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    agent TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('live', 'parked', 'waiting', 'archived')),
                    busy INTEGER NOT NULL,
                    last_activity REAL NOT NULL,
                    last_compact REAL,
                    ctx_tokens INTEGER NOT NULL,
                    last_keepalive REAL,
                    last_handoff REAL,
                    handoff_attempt REAL,
                    handoff_pending INTEGER NOT NULL DEFAULT 0,
                    handoff_phase TEXT,
                    user_turn_since_reset INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (chat_id, thread_id)
                )"""
            )
            schema = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='lanes'"
            ).fetchone()[0]
            if "archived" not in schema:
                # SQLite cannot alter a CHECK constraint. Rebuild the table,
                # preserving every lane and its primary key.
                db.execute("ALTER TABLE lanes RENAME TO lanes_old")
                db.execute(
                    """CREATE TABLE lanes (
                        chat_id INTEGER NOT NULL,
                        thread_id INTEGER NOT NULL,
                        name TEXT NOT NULL,
                        agent TEXT NOT NULL,
                        session_id TEXT NOT NULL,
                        status TEXT NOT NULL CHECK (status IN ('live', 'parked', 'waiting', 'archived')),
                        busy INTEGER NOT NULL,
                        last_activity REAL NOT NULL,
                        last_compact REAL,
                        ctx_tokens INTEGER NOT NULL,
                        last_keepalive REAL,
                        last_handoff REAL,
                        handoff_attempt REAL,
                        handoff_pending INTEGER NOT NULL DEFAULT 0,
                        handoff_phase TEXT,
                        user_turn_since_reset INTEGER NOT NULL DEFAULT 1,
                        PRIMARY KEY (chat_id, thread_id)
                    )"""
                )
                db.execute(
                    "INSERT INTO lanes (chat_id, thread_id, name, agent, session_id, status, busy, "
                    "last_activity, last_compact, ctx_tokens) SELECT chat_id, thread_id, name, agent, "
                    "session_id, status, busy, last_activity, last_compact, ctx_tokens FROM lanes_old"
                )
                db.execute("DROP TABLE lanes_old")
            elif db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lanes_old'").fetchone():
                # A prior interrupted migration may have committed the rename. Keep
                # the intact original table rather than silently discarding it.
                raise sqlite3.DatabaseError("stranded lanes_old table requires recovery")
            columns = {row[1] for row in db.execute("PRAGMA table_info(lanes)")}
            for name, declaration in (
                ("last_keepalive", "REAL"), ("last_handoff", "REAL"),
                ("handoff_attempt", "REAL"),
                ("handoff_pending", "INTEGER NOT NULL DEFAULT 0"),
                ("handoff_phase", "TEXT"),
                ("user_turn_since_reset", "INTEGER NOT NULL DEFAULT 1"),
            ):
                if name not in columns:
                    db.execute(f"ALTER TABLE lanes ADD COLUMN {name} {declaration}")
            # Telegram reaction updates carry no message_thread_id: remember which topic each
            # inbound and outbound message belongs to.
            db.execute(
                """CREATE TABLE IF NOT EXISTS message_threads (
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    thread_id INTEGER NOT NULL,
                    PRIMARY KEY (chat_id, message_id)
                )"""
            )
            # Topics whose creation Telegram announced and whose first message has not yet
            # been delivered to the agent with the naming hint.
            db.execute(
                """CREATE TABLE IF NOT EXISTS new_topics (
                    chat_id INTEGER NOT NULL,
                    thread_id INTEGER NOT NULL,
                    PRIMARY KEY (chat_id, thread_id)
                )"""
            )
            # Topic names Telegram announced. Kept apart from lanes: a topic is created before
            # its first message gives it a lane row.
            db.execute(
                """CREATE TABLE IF NOT EXISTS topic_titles (
                    chat_id INTEGER NOT NULL,
                    thread_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    PRIMARY KEY (chat_id, thread_id)
                )"""
            )

    @staticmethod
    def _lane(row: tuple) -> Lane:
        return Lane(*row[:6], bool(row[6]), *row[7:10], *row[10:13], bool(row[13]), row[14], bool(row[15]))

    def get(self, key: LaneKey) -> Lane | None:
        with self._lock, self._connect() as db:
            row = db.execute(
                "SELECT chat_id, thread_id, name, agent, session_id, status, busy, "
                "last_activity, last_compact, ctx_tokens, last_keepalive, last_handoff, "
                "handoff_attempt, handoff_pending, handoff_phase, user_turn_since_reset FROM lanes "
                "WHERE chat_id = ? AND thread_id = ?",
                (key.chat_id, key.thread_id),
            ).fetchone()
        return self._lane(row) if row is not None else None

    def upsert(self, lane: Lane) -> None:
        with self._lock, self._connect() as db:
            db.execute(
                """INSERT INTO lanes
                (chat_id, thread_id, name, agent, session_id, status, busy,
                 last_activity, last_compact, ctx_tokens, last_keepalive, last_handoff,
                 handoff_attempt, handoff_pending, handoff_phase, user_turn_since_reset)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, thread_id) DO UPDATE SET
                    name=excluded.name, agent=excluded.agent,
                    session_id=excluded.session_id, status=excluded.status,
                    busy=excluded.busy, last_activity=excluded.last_activity,
                    last_compact=excluded.last_compact, ctx_tokens=excluded.ctx_tokens,
                    last_keepalive=excluded.last_keepalive, last_handoff=excluded.last_handoff,
                    handoff_attempt=excluded.handoff_attempt, handoff_pending=excluded.handoff_pending,
                    handoff_phase=excluded.handoff_phase,
                    user_turn_since_reset=excluded.user_turn_since_reset""",
                (lane.chat_id, lane.thread_id, lane.name, lane.agent, lane.session_id,
                 lane.status, int(lane.busy), lane.last_activity, lane.last_compact,
                 lane.ctx_tokens, lane.last_keepalive, lane.last_handoff, lane.handoff_attempt,
                 int(lane.handoff_pending), lane.handoff_phase, int(lane.user_turn_since_reset)),
            )
        self._changed()

    def list_live(self) -> list[Lane]:
        with self._lock, self._connect() as db:
            rows = db.execute(
                "SELECT chat_id, thread_id, name, agent, session_id, status, busy, "
                "last_activity, last_compact, ctx_tokens, last_keepalive, last_handoff, handoff_attempt, handoff_pending, handoff_phase, user_turn_since_reset FROM lanes WHERE status = 'live'"
            ).fetchall()
        return [self._lane(row) for row in rows]

    def list_waiting(self) -> list[Lane]:
        with self._lock, self._connect() as db:
            rows = db.execute(
                "SELECT chat_id, thread_id, name, agent, session_id, status, busy, "
                "last_activity, last_compact, ctx_tokens, last_keepalive, last_handoff, handoff_attempt, handoff_pending, handoff_phase, user_turn_since_reset FROM lanes WHERE status = 'waiting' "
                "ORDER BY last_activity"
            ).fetchall()
        return [self._lane(row) for row in rows]

    def list_all(self) -> list[Lane]:
        """Every lane except archived ones (they are closed and no longer shown or counted)."""
        with self._lock, self._connect() as db:
            rows = db.execute(
                "SELECT chat_id, thread_id, name, agent, session_id, status, busy, "
                "last_activity, last_compact, ctx_tokens, last_keepalive, last_handoff, handoff_attempt, handoff_pending, handoff_phase, user_turn_since_reset FROM lanes WHERE status != 'archived' "
                "ORDER BY chat_id, thread_id"
            ).fetchall()
        return [self._lane(row) for row in rows]

    def reconcile(self, live_keys: set[LaneKey]) -> None:
        """Clear stale busy flags and align persisted status with tmux reality."""
        with self._lock, self._connect() as db:
            rows = db.execute("SELECT chat_id, thread_id FROM lanes "
                              "WHERE status != 'archived'").fetchall()
            for chat_id, thread_id in rows:
                key = LaneKey(chat_id, thread_id)
                db.execute("UPDATE lanes SET status = ?, busy = 0 WHERE chat_id = ? AND thread_id = ?",
                           ("live" if key in live_keys else "parked", chat_id, thread_id))
        self._changed()

    def recover_handoffs(self, ts: float) -> list[LaneKey]:
        """Resolve interrupted handoffs before lanes are activated or replayed."""
        with self._lock, self._connect() as db:
            reset_rows = db.execute("SELECT chat_id, thread_id FROM lanes "
                                     "WHERE status != 'archived' AND handoff_phase = 'reset_sent'").fetchall()
            db.execute("UPDATE lanes SET handoff_phase = NULL "
                       "WHERE status != 'archived' AND handoff_phase = 'writing'")
            db.execute("UPDATE lanes SET handoff_pending = 1, last_handoff = ?, handoff_phase = NULL, user_turn_since_reset = 0 "
                       "WHERE status != 'archived' AND handoff_phase = 'reset_sent'", (ts,))
        self._changed()
        return [LaneKey(chat_id, thread_id) for chat_id, thread_id in reset_rows]

    def set_status(self, key: LaneKey, status: LaneStatus) -> None:
        with self._lock, self._connect() as db:
            db.execute("UPDATE lanes SET status = ? WHERE chat_id = ? AND thread_id = ?",
                       (status, key.chat_id, key.thread_id))
        self._changed()

    def touch(self, key: LaneKey, ts: float) -> None:
        with self._lock, self._connect() as db:
            db.execute("UPDATE lanes SET last_activity = ? WHERE chat_id = ? AND thread_id = ?",
                       (ts, key.chat_id, key.thread_id))

    def set_user_turn_since_reset(self, key: LaneKey, value: bool) -> None:
        with self._lock, self._connect() as db:
            db.execute("UPDATE lanes SET user_turn_since_reset = ? WHERE chat_id = ? AND thread_id = ?",
                       (int(value), key.chat_id, key.thread_id))

    def set_ctx_tokens(self, key: LaneKey, ctx_tokens: int) -> None:
        with self._lock, self._connect() as db:
            db.execute("UPDATE lanes SET ctx_tokens = ? WHERE chat_id = ? AND thread_id = ?",
                       (ctx_tokens, key.chat_id, key.thread_id))

    def set_last_keepalive(self, key: LaneKey, ts: float) -> None:
        with self._lock, self._connect() as db:
            db.execute("UPDATE lanes SET last_keepalive = ? WHERE chat_id = ? AND thread_id = ?",
                       (ts, key.chat_id, key.thread_id))
        self._changed()

    def set_handoff_attempt(self, key: LaneKey, ts: float) -> None:
        with self._lock, self._connect() as db:
            db.execute("UPDATE lanes SET handoff_attempt = ? WHERE chat_id = ? AND thread_id = ?",
                       (ts, key.chat_id, key.thread_id))
        self._changed()

    def set_handoff_pending(self, key: LaneKey, pending: bool) -> None:
        with self._lock, self._connect() as db:
            db.execute("UPDATE lanes SET handoff_pending = ? WHERE chat_id = ? AND thread_id = ?",
                       (int(pending), key.chat_id, key.thread_id))
        self._changed()

    def set_handoff_phase(self, key: LaneKey, phase: str | None) -> None:
        with self._lock, self._connect() as db:
            db.execute("UPDATE lanes SET handoff_phase = ? WHERE chat_id = ? AND thread_id = ?",
                       (phase, key.chat_id, key.thread_id))
        self._changed()

    def finish_handoff(self, key: LaneKey, ts: float) -> None:
        with self._lock, self._connect() as db:
            db.execute("UPDATE lanes SET handoff_pending = 1, last_handoff = ?, handoff_phase = NULL, user_turn_since_reset = 0 "
                       "WHERE chat_id = ? AND thread_id = ?", (ts, key.chat_id, key.thread_id))
        self._changed()

    def mark_compacted(self, key: LaneKey, ts: float, ctx_tokens: int) -> None:
        with self._lock, self._connect() as db:
            db.execute("UPDATE lanes SET last_compact = ?, ctx_tokens = ? "
                       "WHERE chat_id = ? AND thread_id = ?",
                       (ts, ctx_tokens, key.chat_id, key.thread_id))
        self._changed()

    def set_busy(self, key: LaneKey, busy: bool) -> None:
        with self._lock, self._connect() as db:
            db.execute("UPDATE lanes SET busy = ? WHERE chat_id = ? AND thread_id = ?",
                       (int(busy), key.chat_id, key.thread_id))
        self._changed()

    def set_topic_title(self, key: LaneKey, title: str) -> None:
        with self._lock, self._connect() as db:
            db.execute("INSERT INTO topic_titles (chat_id, thread_id, title) VALUES (?, ?, ?) "
                       "ON CONFLICT(chat_id, thread_id) DO UPDATE SET title=excluded.title",
                       (key.chat_id, key.thread_id, title))
        self._changed()

    def topic_titles(self) -> dict[LaneKey, str]:
        with self._lock, self._connect() as db:
            rows = db.execute("SELECT chat_id, thread_id, title FROM topic_titles").fetchall()
        return {LaneKey(chat_id, thread_id): title for chat_id, thread_id, title in rows}

    def record_message(self, chat_id: int, message_id: int, thread_id: int) -> None:
        with self._lock, self._connect() as db:
            db.execute("INSERT OR REPLACE INTO message_threads (chat_id, message_id, thread_id) "
                       "VALUES (?, ?, ?)", (chat_id, message_id, thread_id))

    def thread_for_message(self, chat_id: int, message_id: int) -> int | None:
        with self._lock, self._connect() as db:
            row = db.execute("SELECT thread_id FROM message_threads "
                             "WHERE chat_id = ? AND message_id = ?", (chat_id, message_id)).fetchone()
        return row[0] if row is not None else None

    def mark_new_topic(self, key: LaneKey) -> None:
        with self._lock, self._connect() as db:
            db.execute("INSERT OR IGNORE INTO new_topics (chat_id, thread_id) VALUES (?, ?)",
                       (key.chat_id, key.thread_id))

    def is_new_topic(self, key: LaneKey) -> bool:
        with self._lock, self._connect() as db:
            return db.execute("SELECT 1 FROM new_topics WHERE chat_id = ? AND thread_id = ?",
                              (key.chat_id, key.thread_id)).fetchone() is not None

    def clear_new_topic(self, key: LaneKey) -> None:
        with self._lock, self._connect() as db:
            db.execute("DELETE FROM new_topics WHERE chat_id = ? AND thread_id = ?",
                       (key.chat_id, key.thread_id))

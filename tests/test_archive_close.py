"""/close summarises, archives and closes a topic; writing there again resumes the same session."""
import json
import threading
import time
from pathlib import Path

import pytest

from agent2telegramtopic import app as app_module
from agent2telegramtopic import lane as lane_module
from agent2telegramtopic import archive
from agent2telegramtopic.config import Config
from agent2telegramtopic.routing import LaneKey
from agent2telegramtopic.session import BLOCKED_BY_OVERLAY, SessionError
from agent2telegramtopic.state import Lane, LaneStore

KEY = LaneKey(123, 42)
CONFIRMATION = "🗄️ Archived. You can delete this topic; writing here again resumes the session."
SUMMARY = "Went over the boiler.\nOutcome: fixed.\nOpen: order a spare part."


class Client:
    def __init__(self, token=None):
        self.sent = []
        self.deleted = []
        self.delete_error = None

    def send_message(self, key, text, **kwargs):
        self.sent.append((key, text))

    def send_chat_action(self, key, action):
        pass

    def delete_forum_topic(self, chat_id, thread_id):
        if self.delete_error:
            raise self.delete_error
        self.deleted.append((chat_id, thread_id))


class Session:
    """A tmux session that answers the summary prompt the way the real agent logs it."""

    def __init__(self, bridge, agent, answer=SUMMARY):
        self.bridge, self.agent, self.answer = bridge, agent, answer
        self.alive = True
        self.commands = []

    def send_command(self, text):
        self.commands.append(text)
        if self.answer is None:
            return
        stamp = "2026-11-01T10:00:00Z"
        if self.agent == "claude-code":
            records = [{"type": "user", "timestamp": stamp, "message": {"content": text}},
                       {"type": "assistant", "uuid": "s1", "timestamp": stamp,
                        "message": {"content": [{"type": "text", "text": self.answer}]}}]
        else:
            records = [{"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t"}},
                       {"type": "event_msg", "payload": {"type": "user_message", "message": text}},
                       {"type": "event_msg", "payload": {"type": "agent_message", "message": self.answer}},
                       {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t"}}]
        with self.bridge._transcript.open("a") as f:
            for record in records:
                f.write(json.dumps(record) + "\n")
        if self.agent == "claude-code":
            self.bridge._turn_end.touch()

    def inject(self, text, origin_prefix=True):
        self.commands.append(text)

    def dialog_snapshot(self):
        return "", True

    def close(self):
        self.alive = False


@pytest.fixture
def world(monkeypatch, tmp_path):
    client = Client()
    monkeypatch.setattr(app_module, "TelegramClient", lambda token: client)
    monkeypatch.setattr(app_module, "state_db_path", lambda bot: tmp_path / "state" / f"{bot}.db")
    monkeypatch.setattr(app_module, "lane_state_file", lambda bot, chat, thread, kind:
                        tmp_path / "state" / bot / "lanes" / str(chat) / str(thread) / kind)
    monkeypatch.setattr(app_module, "lane_path", lambda root, chat, thread:
                        Path(root) / str(chat) / str(thread))
    monkeypatch.setattr(app_module, "status_file", lambda bot: tmp_path / "state" / f"{bot}.status.json")

    def build(agent, answer=SUMMARY):
        mux = app_module.build_app(Config("bot", agent, frozenset({8})), "token", str(tmp_path / "lanes"))
        bridge = mux.lane_factory(KEY)
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text(json.dumps({"type": "user", "timestamp": "2026-10-30T08:00:00+02:00",
                                          "message": {"content": "boiler?"}}) + "\n")
        bridge._transcript = transcript
        bridge._tpos = transcript.stat().st_size
        bridge._last_resolve = float("inf")
        bridge._session = Session(bridge, agent, answer)
        bridge.session_id = "sess-1"
        mux.lane_store.upsert(Lane(KEY.chat_id, KEY.thread_id, "topic 42", agent, "sess-1", "live",
                                   False, time.time(), None, 0))
        mux.lane_store.set_topic_title(KEY, "Boiler")
        stop = threading.Event()

        def ticker():
            while not stop.is_set():
                bridge.outbound_tick()
                time.sleep(0.02)
        threading.Thread(target=ticker, daemon=True).start()
        world.stops.append(stop)
        return mux, bridge, client

    world.stops = []
    yield build
    for stop in world.stops:
        stop.set()


def close_and_wait(bridge, client, mux):
    bridge._on_close(KEY)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and mux.lane_store.get(KEY).status not in ("archived", "waiting", "parked"):
        time.sleep(0.02)
    mux.status_writer.write()


def records(tmp_path):
    index = tmp_path / "state" / "bot" / "archive" / "index.jsonl"
    return [json.loads(line) for line in index.read_text().splitlines()]


@pytest.mark.parametrize("agent", ["claude-code", "codex"])
def test_close_archives_the_topic_with_the_agents_summary(world, tmp_path, agent):
    mux, bridge, client = world(agent)
    close_and_wait(bridge, client, mux)
    assert client.sent == []
    assert client.deleted == [(KEY.chat_id, KEY.thread_id)]
    status = json.loads((tmp_path / "state" / "bot.status.json").read_text())
    assert status["lanes"] == []
    (record,) = records(tmp_path)
    assert record["summary"] == SUMMARY and record["summary_error"] is None
    assert (record["bot"], record["chat"], record["thread"], record["title"]) == ("bot", 123, 42, "Boiler")
    assert record["agent"] == agent and record["session_id"] == "sess-1"
    assert record["created_at"] == "2026-10-30T06:00:00Z"
    assert record["closed_at"].endswith("Z")
    assert record["transcript"] == str((tmp_path / "transcript.jsonl").resolve())
    assert list(record) == list(archive.FIELDS)
    (markdown,) = (tmp_path / "state" / "bot" / "archive").glob("*-123-42.md")
    assert SUMMARY in markdown.read_text()
    assert mux.lane_store.get(KEY).status == "archived"
    assert not bridge._session.alive
    # The summary question and its answer stayed inside the session; the archived topic was deleted.
    assert len(client.sent) == 0


@pytest.mark.parametrize("write_mode", ["record", "newline"])
def test_close_waits_for_late_claude_summary_record(world, tmp_path, write_mode):
    mux, bridge, client = world("claude-code", answer="Exact agent summary.")
    session = bridge._session

    def delayed_summary(text):
        bridge._turn_end.touch()
        stamp = "2026-11-01T10:00:00Z"
        record = json.dumps({"type": "assistant", "uuid": "late-summary", "timestamp": stamp,
                             "message": {"content": [{"type": "text", "text": "Exact agent summary."}]}})
        def append():
            time.sleep(0.5)
            with bridge._transcript.open("ab") as stream:
                stream.write(record.encode())
                stream.flush()
                if write_mode == "newline":
                    time.sleep(0.5)
                stream.write(b"\n")
        threading.Thread(target=append, daemon=True).start()

    session.send_command = delayed_summary
    bridge._on_close(KEY)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and mux.lane_store.get(KEY).status != "archived":
        time.sleep(0.02)

    (record,) = records(tmp_path)
    assert record["summary"] == "Exact agent summary."
    assert client.sent == []


def test_close_empty_claude_summary_finishes_within_grace(world, tmp_path):
    mux, bridge, client = world("claude-code", answer=None)
    bridge._session.send_command = lambda text: bridge._turn_end.touch()
    start = time.monotonic()
    bridge._on_close(KEY)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and mux.lane_store.get(KEY).status != "archived":
        time.sleep(0.02)
    elapsed = time.monotonic() - start

    (record,) = records(tmp_path)
    assert record["summary"] is None
    assert record["summary_error"] == "the agent returned no summary"
    assert elapsed < 4
    assert client.sent == []


def test_renew_archives_summary_resets_session_and_keeps_lane_live(world, tmp_path):
    mux, bridge, client = world("claude-code")
    bridge._handle_command("/renew", KEY.chat_id)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not client.sent:
        time.sleep(0.02)
    assert len(client.sent) == 1
    assert client.sent[0][1].startswith("🗄️ Previous conversation archived (summary saved).\n🧹 New conversation in topic “Boiler”")
    (record,) = records(tmp_path)
    assert record["summary"] == SUMMARY and record["summary_error"] is None
    assert "/clear" in bridge._session.commands
    assert bridge._session.alive
    assert mux.lane_store.get(KEY).status == "live"
    assert not bridge._stop.is_set()
    assert client.deleted == []


def test_renew_waits_for_a_just_resumed_session_to_show_its_prompt(world, tmp_path):
    mux, bridge, client = world("claude-code")
    session, answer, attempts = bridge._session, bridge._session.send_command, []

    def booting(text):
        attempts.append(text)
        if len(attempts) < 3:
            raise SessionError(f"{BLOCKED_BY_OVERLAY}: no composer yet")
        answer(text)

    session.send_command = booting
    bridge._handle_command("/renew", KEY.chat_id)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not client.sent:
        time.sleep(0.02)
    (record,) = records(tmp_path)
    assert record["summary"] == SUMMARY
    assert "/clear" in session.commands
    assert mux.lane_store.get(KEY).status == "live"


@pytest.mark.parametrize("queued", [False, True])
def test_renew_with_a_dead_session_lets_the_next_message_start_fresh(world, tmp_path, monkeypatch, queued):
    monkeypatch.setattr(lane_module, "INTERNAL_COMMAND_TIMEOUT", 0.3)
    mux, bridge, client = world("claude-code", answer=None)
    mux._lanes[KEY] = bridge
    mux._started_lanes.add(KEY)
    bridge.session_marker.parent.mkdir(parents=True, exist_ok=True)
    bridge.session_marker.write_text(json.dumps({"session_id": "sess-1"}))
    if queued:
        bridge.store_control_text("which car?", 8)
    bridge._on_renew(KEY)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not client.sent:
        time.sleep(0.02)

    assert mux.lane_store.get(KEY).status == ("waiting" if queued else "parked")
    assert KEY not in mux._lanes and KEY not in mux._started_lanes
    assert "next message starts a new one" in client.sent[-1][1]
    following = mux.lane_factory(KEY)
    assert following is not bridge
    assert following.session_id != "sess-1" and following.new_claude_session
    assert len(following._ensure_inbox().pending()) == int(queued)


def test_close_compaction_start_failure_still_archives(world, tmp_path):
    mux, bridge, client = world("claude-code")
    mux.lane_store.set_ctx_tokens(KEY, 40000)
    bridge.compact_internal = lambda: None

    close_and_wait(bridge, client, mux)

    assert client.sent == []
    assert client.deleted == [(KEY.chat_id, KEY.thread_id)]
    assert mux.lane_store.get(KEY).status == "archived"
    assert records(tmp_path)[0]["summary"] == SUMMARY


def test_close_compaction_timeout_still_archives(world, tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "CLOSE_COMPACTION_TIMEOUT", 0.01)
    mux, bridge, client = world("claude-code")
    mux.lane_store.set_ctx_tokens(KEY, 40000)
    bridge.compact_internal = threading.Event

    close_and_wait(bridge, client, mux)

    assert client.sent == []
    assert client.deleted == [(KEY.chat_id, KEY.thread_id)]
    assert mux.lane_store.get(KEY).status == "archived"
    assert records(tmp_path)[0]["summary"] == SUMMARY


def test_summary_that_never_arrives_still_archives_with_null_summary(world, tmp_path, monkeypatch):
    monkeypatch.setattr(lane_module, "INTERNAL_COMMAND_TIMEOUT", 0.3)
    mux, bridge, client = world("claude-code", answer=None)
    close_and_wait(bridge, client, mux)
    assert client.sent == []
    assert client.deleted == [(KEY.chat_id, KEY.thread_id)]
    (record,) = records(tmp_path)
    assert record["summary"] is None and record["summary_error"]
    assert mux.lane_store.get(KEY).status == "archived"


def test_summary_timeout_with_live_session_reports_failure_and_keeps_lane_live(world, tmp_path, monkeypatch):
    monkeypatch.setattr(lane_module, "INTERNAL_COMMAND_TIMEOUT", 0.1)
    mux, bridge, client = world("claude-code", answer=None)
    bridge._session.close = lambda: None
    mux.lane_store.set_ctx_tokens(KEY, 100000)
    close_and_wait(bridge, client, mux)
    assert client.sent == [(KEY, "⚠️ Couldn't close this topic's session. Try again.")]
    assert mux.lane_store.get(KEY).status == "live"
    assert not (tmp_path / "state" / "bot" / "archive" / "index.jsonl").exists()


def test_delete_failure_falls_back_to_notice_and_keeps_lane_archived(world, tmp_path):
    mux, bridge, client = world("claude-code")
    client.delete_error = RuntimeError("Telegram unavailable")

    close_and_wait(bridge, client, mux)

    assert client.sent == [(KEY, CONFIRMATION)]
    assert mux.lane_store.get(KEY).status == "archived"


def test_closing_twice_appends_instead_of_overwriting(world, tmp_path):
    mux, bridge, client = world("claude-code")
    close_and_wait(bridge, client, mux)
    mux, bridge, client = world("claude-code", answer="Second close.")
    close_and_wait(bridge, client, mux)
    assert [r["summary"] for r in records(tmp_path)] == [SUMMARY, "Second close."]
    (markdown,) = (tmp_path / "state" / "bot" / "archive").glob("*-123-42.md")
    text = markdown.read_text()
    assert SUMMARY in text and "Second close." in text and text.count("## Closed") == 2


def test_lane_without_a_live_session_is_archived_without_starting_one(world, tmp_path):
    mux, bridge, client = world("claude-code")
    bridge._session.alive = False
    close_and_wait(bridge, client, mux)
    (record,) = records(tmp_path)
    assert record["summary"] is None and record["summary_error"] is None
    assert bridge._session.commands == []
    assert mux.lane_store.get(KEY).status == "archived"


def test_routed_close_for_parked_lane_archives_without_slot_activation(world, tmp_path, monkeypatch):
    mux, bridge, client = world("claude-code")
    bridge.stop()
    mux.lane_store.set_status(KEY, "parked")
    mux._lanes.clear()
    mux._started_lanes.clear()
    activated = []

    class ShouldNotActivate:
        def __init__(self, *args, **kwargs):
            activated.append(True)
            raise AssertionError("parked /close activated a session")

    monkeypatch.setattr(app_module, "TmuxSession", ShouldNotActivate)
    mux._start_slot_manager()
    mux._handle_update_once({"update_id": 10, "message": {
        "chat": {"id": 123, "type": "private"}, "message_thread_id": 42,
        "from": {"id": 8}, "text": "/close"}}, 0)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not client.deleted:
        time.sleep(0.02)
    mux.stop()
    (record,) = records(tmp_path)
    assert record["summary"] is None and record["summary_error"] is None
    # Close is final: the parked topic is deleted in Telegram too, no archived notice.
    assert client.sent == []
    assert client.deleted == [(KEY.chat_id, KEY.thread_id)]
    assert not activated


def test_control_spool_closes_parked_lane_when_telegram_send_fails(world, tmp_path):
    mux, bridge, client = world("claude-code")
    bridge.stop()
    mux._lanes.clear()
    mux._started_lanes.clear()
    mux.lane_store.set_status(KEY, "parked")
    client.send_message = lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("thread not found"))
    spool = tmp_path / "state" / "bot" / "control"
    spool.mkdir(parents=True)
    request = spool / "close.json"
    request.write_text(json.dumps({"action": "close", "chat": KEY.chat_id,
                                   "thread": KEY.thread_id, "requested_at": time.time()}))
    worker = threading.Thread(target=mux._control_loop, daemon=True)
    worker.start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and mux.lane_store.get(KEY).status != "archived":
        time.sleep(0.02)
    mux.stop()
    worker.join(timeout=1)
    assert mux.lane_store.get(KEY).status == "archived"
    assert records(tmp_path)
    assert bridge._session.commands == []
    assert not request.exists()


def test_control_spool_discards_malformed_file(world, tmp_path):
    mux, bridge, client = world("claude-code")
    spool = tmp_path / "state" / "bot" / "control"
    spool.mkdir(parents=True)
    malformed = spool / "bad.json"
    malformed.write_text("{")
    worker = threading.Thread(target=mux._control_loop, daemon=True)
    worker.start()
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and malformed.exists():
        time.sleep(0.02)
    mux.stop()
    worker.join(timeout=1)
    assert not malformed.exists()
    assert mux.lane_store.get(KEY).status == "live"


def run_control_request(mux, tmp_path, request, timeout=5):
    spool = tmp_path / "state" / "bot" / "control"
    spool.mkdir(parents=True, exist_ok=True)
    path = spool / "send.json"
    path.write_text(json.dumps(request))
    worker = threading.Thread(target=mux._control_loop, daemon=True)
    worker.start()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and path.exists():
        time.sleep(0.02)
    return worker, path


def test_send_control_request_delivers_through_live_inbound_worker_without_posting(world, tmp_path):
    mux, bridge, client = world("claude-code")
    mux._lanes[KEY] = bridge
    mux._started_lanes.add(KEY)
    bridge._start_inbound_worker()
    worker, path = run_control_request(mux, tmp_path, {"action": "send", "chat": KEY.chat_id,
        "thread": KEY.thread_id, "text": "automation prompt", "requested_at": time.time()})
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not bridge._session.commands:
        time.sleep(0.02)
    mux.stop()
    worker.join(timeout=1)
    assert not path.exists()
    assert client.sent == []
    assert bridge._session.commands == ["[TG][AUTO] automation prompt"]


def test_send_control_request_resumes_parked_lane(world, tmp_path):
    mux, bridge, client = world("claude-code")
    mux._lanes[KEY] = bridge
    mux.lane_store.set_status(KEY, "parked")
    mux._start_lane = lambda key: (mux._started_lanes.add(key), bridge._start_inbound_worker(),
                                   bridge._replay_pending_inbound())
    worker, path = run_control_request(mux, tmp_path, {"action": "send", "chat": KEY.chat_id,
        "thread": KEY.thread_id, "text": "resume prompt", "requested_at": time.time()})
    mux._slot_loop = lambda: mux._start_lane(KEY)
    mux._slot_wakeup.set()
    mux.lane_store.set_status(KEY, "waiting")
    slot = threading.Thread(target=mux._slot_loop, daemon=True)
    slot.start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not bridge._session.commands:
        time.sleep(0.02)
    mux.stop()
    worker.join(timeout=1)
    slot.join(timeout=1)
    assert not path.exists()
    assert bridge._session.commands == ["[TG][AUTO] resume prompt"]


def test_notify_control_request_posts_without_delivering_to_live_lane(world, tmp_path):
    mux, bridge, client = world("claude-code")
    mux._lanes[KEY] = bridge
    mux._started_lanes.add(KEY)
    worker, path = run_control_request(mux, tmp_path, {"action": "notify", "chat": KEY.chat_id,
        "thread": KEY.thread_id, "text": "⚙️ Systém · Hotovo", "requested_at": time.time()})
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not client.sent:
        time.sleep(0.02)
    mux.stop()
    worker.join(timeout=1)
    assert not path.exists()
    assert client.sent == [(KEY, "⚙️ Systém · Hotovo")]
    assert bridge._session.commands == []


def test_notify_control_request_keeps_parked_lane_parked(world, tmp_path):
    mux, bridge, client = world("claude-code")
    bridge.stop()
    mux._lanes.clear()
    mux._started_lanes.clear()
    mux.lane_store.set_status(KEY, "parked")
    worker, path = run_control_request(mux, tmp_path, {"action": "notify", "chat": KEY.chat_id,
        "thread": KEY.thread_id, "text": "system notice", "requested_at": time.time()})
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not client.sent:
        time.sleep(0.02)
    mux.stop()
    worker.join(timeout=1)
    assert not path.exists()
    assert mux.lane_store.get(KEY).status == "parked"
    assert client.sent == [(KEY, "system notice")]
    assert bridge._session.commands == []


def test_private_summary_boundary_survives_resume_rewind(tmp_path, monkeypatch):
    from agent2telegramtopic.lane import LaneBridge

    transcript = tmp_path / "resume.jsonl"
    lines = [
        {"type": "user", "message": {"content": "Telegram: /close"}},
        {"type": "user", "message": {"content": "Please summarize this topic."}},
        {"type": "assistant", "uuid": "private-summary", "message": {
            "content": [{"type": "text", "text": SUMMARY}] }},
    ]
    transcript.write_text("".join(json.dumps(row) + "\n" for row in lines))
    bridge = LaneBridge(Client(), KEY, tmp_path / "sent", tmp_path / "queue", agent="claude-code")
    bridge._transcript = transcript
    bridge._sent_keys.add("previous-public-reply")
    bridge._private_boundary.write_text(str(transcript.stat().st_size))
    monkeypatch.setattr(bridge, "_maybe_reresolve", lambda: None)
    monkeypatch.setattr(bridge, "_arm_background", lambda: None)
    monkeypatch.setattr(bridge, "_cleanup_orphan_status", lambda: None)
    monkeypatch.setattr(bridge, "_start_background", lambda: None)
    bridge._prepare_start()
    assert bridge._tpos == transcript.stat().st_size


def test_archived_lane_is_not_listed_nor_counted_as_live(tmp_path):
    store = LaneStore(tmp_path / "x.db")
    store.upsert(Lane(1, 1, "a", "codex", "s-a", "archived", False, 0.0, None, 0))
    store.upsert(Lane(1, 2, "b", "codex", "s-b", "live", False, 0.0, None, 0))
    assert [lane.thread_id for lane in store.list_all()] == [2]
    assert [lane.thread_id for lane in store.list_live()] == [2]
    store.reconcile(set())
    assert store.get(LaneKey(1, 1)).status == "archived"


def test_old_database_is_migrated_and_keeps_its_lanes(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE lanes (chat_id INTEGER NOT NULL, thread_id INTEGER NOT NULL,
        name TEXT NOT NULL, agent TEXT NOT NULL, session_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('live', 'parked', 'waiting')),
        busy INTEGER NOT NULL, last_activity REAL NOT NULL, last_compact REAL,
        ctx_tokens INTEGER NOT NULL, PRIMARY KEY (chat_id, thread_id))""")
    db.execute("INSERT INTO lanes VALUES (1, 2, 'n', 'codex', 'sid', 'parked', 0, 1.0, NULL, 5)")
    db.commit()
    db.close()
    store = LaneStore(path)
    assert store.get(LaneKey(1, 2)).session_id == "sid"
    store.set_status(LaneKey(1, 2), "archived")
    assert store.get(LaneKey(1, 2)).status == "archived"


def test_failed_status_migration_rolls_back_original_rows(tmp_path, monkeypatch):
    import sqlite3
    from agent2telegramtopic import state as state_module

    path = tmp_path / "interrupted.db"
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE lanes (chat_id INTEGER NOT NULL, thread_id INTEGER NOT NULL,
        name TEXT NOT NULL, agent TEXT NOT NULL, session_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('live', 'parked', 'waiting')),
        busy INTEGER NOT NULL, last_activity REAL NOT NULL, last_compact REAL,
        ctx_tokens INTEGER NOT NULL, PRIMARY KEY (chat_id, thread_id))""")
    db.execute("INSERT INTO lanes VALUES (5, 6, 'orig', 'codex', 'sid', 'parked', 0, 1.0, NULL, 7)")
    db.commit()
    db.close()
    real_connect = sqlite3.connect

    def interrupted_connect(*args, **kwargs):
        connection = real_connect(*args, **kwargs)
        connection.set_authorizer(lambda action, arg1, arg2, _db, _source:
            sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_INSERT and arg1 == "lanes" else sqlite3.SQLITE_OK)
        return connection

    with monkeypatch.context() as patcher:
        patcher.setattr(state_module.sqlite3, "connect", interrupted_connect)
        with pytest.raises(sqlite3.DatabaseError):
            LaneStore(path)
    reopened = LaneStore(path)
    assert reopened.get(LaneKey(5, 6)) == Lane(5, 6, "orig", "codex", "sid", "parked", False, 1.0, None, 7,
                                               user_turn_since_reset=True)


def test_message_in_an_archived_topic_resumes_the_same_session(world, tmp_path, monkeypatch):
    mux, bridge, client = world("claude-code")
    marker = tmp_path / "state" / "bot" / "lanes" / "123" / "42" / "session"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"session_id": "sess-1", "transcript_path": str(tmp_path / "transcript.jsonl")}))
    close_and_wait(bridge, client, mux)
    assert mux.lane_store.get(KEY).status == "archived"

    started = []

    class Resumed:
        def __init__(self, argv, **kwargs):
            started.append(argv)
            self.alive = True

        def inject(self, text):
            pass

        def dialog_snapshot(self):
            return "", True

        def close(self):
            self.alive = False
    monkeypatch.setattr(app_module, "TmuxSession", Resumed)
    mux._start_slot_manager()
    mux._handle_update_once({"update_id": 9, "message": {
        "chat": {"id": 123, "type": "private"}, "message_thread_id": 42, "from": {"id": 8},
        "text": "are we back?"}}, 0)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not started:
        time.sleep(0.02)
    mux.stop()
    assert started and "--resume" in started[0] and "sess-1" in started[0]
    assert mux.lane_store.get(KEY).status == "live"
    assert mux.lane_store.get(KEY).session_id == "sess-1"
    assert len(records(tmp_path)) == 1


def test_update_after_close_inbox_snapshot_is_routed_to_replacement(world, tmp_path, monkeypatch):
    mux, bridge, client = world("claude-code")
    real_set_status = mux.lane_store.set_status
    final_transition_locks = []

    def checked_set_status(key, status):
        if key == KEY and status == "archived":
            final_transition_locks.append(mux._lane_lock._is_owned())
        return real_set_status(key, status)

    monkeypatch.setattr(mux.lane_store, "set_status", checked_set_status)
    close_and_wait(bridge, client, mux)
    assert final_transition_locks == [True]


def test_archived_lanes_do_not_consume_live_slots(tmp_path):
    store = LaneStore(tmp_path / "slots.db")
    for thread in range(1, 6):
        store.upsert(Lane(1, thread, "t", "codex", "s", "archived", False, 0.0, None, 0))
    from agent2telegramtopic.multiplexer import Multiplexer
    mux = Multiplexer(Client(), {8}, tmp_path / "bot", lambda key: None, lane_store=store, max_live=1)
    assert mux._live_count() == 0


def test_message_sent_while_closing_is_still_answered(world, tmp_path, monkeypatch):
    mux, bridge, client = world("claude-code")
    inbox = bridge._ensure_inbox()
    monkeypatch.setattr(inbox, "pending", lambda: ["queued while closing"])
    close_and_wait(bridge, client, mux)
    (record,) = records(tmp_path)
    assert record["summary"] == SUMMARY
    assert mux.lane_store.get(KEY).status == "waiting"
    assert client.sent == [(KEY, CONFIRMATION)]
    assert client.deleted == []

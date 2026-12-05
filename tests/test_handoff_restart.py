import json
from types import SimpleNamespace

from agent2telegramtopic.durable import DurableInbox
from agent2telegramtopic.lane import KEEPALIVE_PROMPT, LaneBridge
from agent2telegramtopic.multiplexer import Multiplexer
from agent2telegramtopic.routing import LaneKey
from agent2telegramtopic.state import Lane, LaneStore


class Client:
    def __init__(self):
        self.messages = []

    def send_message(self, *args, **kwargs):
        self.messages.append((args, kwargs))

    def send_chat_action(self, *args):
        pass


class Session:
    alive = True

    def __init__(self):
        self.injected = []
        self.commands = []

    def inject(self, text):
        self.injected.append(text)

    def send_command(self, command):
        self.commands.append(command)


def _update(uid, text):
    return {"update_id": uid, "message": {"chat": {"id": 123, "type": "private"},
            "message_thread_id": 10, "from": {"id": 8}, "text": text}}


def _startup(tmp_path, phase):
    key = LaneKey(123, 10)
    root = tmp_path / "lanes"
    store = LaneStore(tmp_path / "lanes.db")
    store.upsert(Lane(123, 10, "topic", "codex", "session", "live", True,
                      12, None, 0, last_handoff=23, handoff_attempt=24,
                      handoff_pending=False, handoff_phase=phase))
    inbox = DurableInbox(root / "123" / "10" / "queue")
    inbox.reserve(_update(1, "queued at restart"))
    boundary = root / "123" / "10" / "private_turn_boundary"
    if phase == "reset_sent":
        boundary.parent.mkdir(parents=True, exist_ok=True)
        boundary.write_text("999999", "utf-8")
    client = Client()
    sessions = {}

    def factory(lane_key):
        session = Session()
        sessions[lane_key] = session
        lane = LaneBridge(client, lane_key, root / "123" / "10" / "attach_sent.txt",
                          root / "123" / "10" / "queue", lane_cwd=tmp_path / "topic",
                          session=session, lane_store=store, agent="codex")
        lane._start_outbound = lambda: None
        lane._typing_loop = lambda: None
        return lane

    mux = Multiplexer(client, {8}, tmp_path / "bot", factory, lane_store=store,
                      lane_states_root=root)
    mux._replay_startup_lanes()
    lane = mux._lanes[key]
    lane._inbound_queue.join()
    return key, store, mux, lane, sessions[key]


def test_restart_recovery_clears_writing_without_reset_or_prefix_and_leaves_null_row(tmp_path):
    key, store, mux, lane, session = _startup(tmp_path, "writing")

    row = store.get(key)
    assert row.handoff_phase is None
    assert row.handoff_pending is False
    assert row.last_handoff == 23
    assert row.handoff_attempt == 24
    assert session.commands == []
    assert session.injected == ["queued at restart"]

    lane._submit_inbound_update(_update(2, "next message"))
    lane._inbound_queue.join()
    assert session.injected == ["queued at restart", "next message"]
    assert store.get(key).handoff_pending is False
    mux.stop()


def test_restart_recovery_marks_reset_sent_before_replaying_inbox_once(tmp_path):
    key, store, mux, lane, session = _startup(tmp_path, "reset_sent")

    row = store.get(key)
    assert row.handoff_phase is None
    # Startup recovery set the flag before replay; successful injection consumed it.
    assert row.handoff_pending is False
    assert row.last_handoff > 23
    assert session.commands == []
    assert lane._private_boundary == tmp_path / "lanes" / "123" / "10" / "private_turn_boundary"
    assert not lane._private_boundary.exists()
    assert len(session.injected) == 1
    assert session.injected[0].startswith("[TG][AUTO] This topic continues after a context reset:")
    assert session.injected[0].endswith("queued at restart")
    assert store.get(key).handoff_pending is False

    lane._submit_inbound_update(_update(2, "next message"))
    lane._inbound_queue.join()
    assert session.injected[1] == "next message"
    assert not session.injected[1].startswith("[TG][AUTO]")
    mux.stop()


def test_restart_recovery_leaves_null_phase_row_unchanged(tmp_path):
    key, store, mux, lane, session = _startup(tmp_path, None)
    row = store.get(key)
    assert row.handoff_phase is None
    assert row.handoff_pending is False
    assert row.last_handoff == 23
    assert row.handoff_attempt == 24
    assert session.injected == ["queued at restart"]
    mux.stop()


def test_resume_position_does_not_deliver_private_turn_output(tmp_path):
    for index, (text, expected) in enumerate((
        (KEEPALIVE_PROMPT, []),
        ("[TG][AUTO] Context handoff. Write HANDOFF.md", []),
        ("[TG] ordinary user request", ["ordinary answer"]),
    )):
        client = Client()
        lane = LaneBridge(client, LaneKey(1, 2 + index), tmp_path / f"sent-{index}",
                          tmp_path / f"queue-{index}", agent="codex")
        transcript = tmp_path / f"transcript-{index}.jsonl"
        transcript.write_text(json.dumps({"type": "event_msg", "payload": {
            "type": "user_message", "message": text}}) + "\n")
        lane._transcript = transcript
        lane._tpos = transcript.stat().st_size
        lane._resume_position()

        # Replay the assistant response after restart and complete the recovered turn.
        lane._owner_chat = lane.key.chat_id
        lane._turn_active.set()
        lane._turn_text_sent = False
        lane._turn_end_backstop_enabled = False
        lane._send_final = lambda answer, **_kwargs: client.messages.append(((lane.key, answer), {}))
        lane._handle_event(SimpleNamespace(kind="text", text="ordinary answer", key="answer",
                                           final=True))
        lane._finish_turn()
        assert [message[0][1] for message in client.messages] == expected

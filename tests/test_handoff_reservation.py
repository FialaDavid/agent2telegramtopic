import json
import threading
import time

from agent2telegramtopic.lane import LaneBridge
from agent2telegramtopic.multiplexer import Multiplexer
from agent2telegramtopic.routing import LaneKey
from agent2telegramtopic.state import Lane, LaneStore


class Client:
    def __init__(self):
        self.sent = []

    def send_message(self, *args, **kwargs):
        self.sent.append(args)


def wait_for(predicate):
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(.01)
    return False


def control_fixture(tmp_path, action):
    key = LaneKey(1, 2)
    client = Client()
    store = LaneStore(tmp_path / "state.db")
    store.upsert(Lane(1, 2, "topic", "codex", "s", "live", True, 1, None, 0))
    lane = LaneBridge(client, key, tmp_path / "sent", tmp_path / "queue", lane_store=store)
    lane._handoff_released.clear()
    lane.closed = []
    lane._on_close = lambda k: lane.closed.append(k)
    lane.restart_session = lambda: lane.closed.append("restart") or True
    mux = Multiplexer(client, {8}, tmp_path / "bot", lambda _key: lane,
                      lane_states_root=tmp_path / "bot" / "lanes", lane_store=store)
    root = tmp_path / "bot" / "control"
    root.mkdir(parents=True)
    (root / f"{action}.json").write_text(json.dumps({
        "action": action, "chat": 1, "thread": 2, "requested_at": 1,
    }))
    return key, client, store, lane, mux


def run_control(mux):
    thread = threading.Thread(target=mux._control_loop)
    thread.start()
    return thread


def test_control_close_waits_for_handoff_release(tmp_path):
    key, _client, store, lane, mux = control_fixture(tmp_path, "close")
    thread = run_control(mux)
    assert wait_for(lambda: not (tmp_path / "bot" / "control" / "close.json").exists())
    time.sleep(.05)
    assert lane.closed == []
    lane._handoff_released.set()
    assert wait_for(lambda: lane.closed == [key])
    mux._stop.set(); thread.join(2); store._db.close()


def test_control_restart_waits_before_notice_and_restart(tmp_path):
    _key, client, store, lane, mux = control_fixture(tmp_path, "restart")
    thread = run_control(mux)
    assert wait_for(lambda: not (tmp_path / "bot" / "control" / "restart.json").exists())
    time.sleep(.05)
    assert lane.closed == [] and client.sent == []
    lane._handoff_released.set()
    assert wait_for(lambda: lane.closed == ["restart"])
    assert client.sent[0][1].startswith("🔄 Session restarted")
    mux._stop.set(); thread.join(2); store._db.close()


def test_stopped_handoff_releases_reservation_without_reset_or_notice(tmp_path, monkeypatch):
    from test_lane_handoff_routine import setup

    lane, tg, session, store, _transcript, _path = setup(tmp_path)
    store.set_handoff_phase(lane.key, "writing")
    done = threading.Event(); done.set()
    lane.handoff_internal = lambda: done
    lane._stop.set()
    compact_calls = []
    monkeypatch.setattr(lane, "_handoff_compact_fallback", lambda _minimum: compact_calls.append(True))
    lane._handoff_routine(1)
    assert session.commands == []
    assert tg.messages == []
    assert compact_calls == []
    assert lane._handoff_released.is_set()
    assert store.get(lane.key).handoff_phase is None


def test_stopped_compact_fallback_and_internal_turn_do_nothing(tmp_path, monkeypatch):
    from test_lane_handoff_routine import setup

    lane, _tg, session, _store, _transcript, _path = setup(tmp_path)
    compact_calls = []
    monkeypatch.setattr(lane, "compact_internal", lambda: compact_calls.append(True))
    lane._stop.set()
    lane._handoff_compact_fallback(0)
    assert compact_calls == []
    assert lane._begin_internal_turn("keepalive", "prompt") is None
    assert not session.submitted.is_set()

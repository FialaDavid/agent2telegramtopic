import json
import threading
import time
import pytest

from agent2telegramtopic.routing import LaneKey
from agent2telegramtopic.state import Lane, LaneStore
from agent2telegramtopic.watcher import IdleWatcher


class FakeBridge:
    def __init__(self, ctx=40000):
        self.ctx = ctx
        self.compacts = 0
        self.done = threading.Event()
        self.internal = False
        self._internal_turn = False
        self._internal_lock = threading.RLock()

    def _internal_context_tokens(self):
        return self.ctx

    def compact_internal(self):
        self.compacts += 1
        self.internal = True
        self._internal_turn = True
        return self.done


def make_lane(*, thread_id=7, last_activity=1000, busy=False, ctx_tokens=40000,
              last_compact=None, status="live", user_turn_since_reset=True):
    return Lane(123, thread_id, f"Topic {thread_id}", "codex", f"session-{thread_id}",
                status, busy, last_activity, last_compact, ctx_tokens,
                user_turn_since_reset=user_turn_since_reset)


def test_reset_empty_lane_does_not_keepalive_or_auto_handoff():
    lane = make_lane(user_turn_since_reset=False)
    key = LaneKey(123, 7)
    bridge = FakeBridge()
    now = [1000 + 7 * 3600]
    watcher, _ = make_watcher([lane], {key: bridge}, now)
    watcher.keepalive_minutes = 55
    watcher.handoff_idle_hours = 6
    watcher.enabled = False

    assert watcher.tick() == []
    assert bridge.compacts == 0


def make_watcher(lanes, bridges, now):
    store = LaneStore(":memory:")
    for lane in lanes:
        store.upsert(lane)
    watcher = IdleWatcher(store, lambda key: bridges.get(key),
                          lambda bridge: bridge._internal_context_tokens(),
                          idle_minutes=45, min_tokens=30000, clock=lambda: now[0])
    return watcher, store


def test_46_minutes_and_40k_enqueues_once_without_waiting_or_telegram():
    lane = make_lane()
    key = LaneKey(123, 7)
    bridge = FakeBridge()
    now = [1000 + 46 * 60]
    watcher, store = make_watcher([lane], {key: bridge}, now)

    started = time.monotonic()
    assert watcher.tick() == [key]
    assert time.monotonic() - started < 0.1
    assert bridge.compacts == 1
    assert not bridge.done.is_set()
    # A completed user turn makes the lane eligible again.
    completed_at = 1000 + 46 * 60
    assert watcher.tick() == []
    assert bridge.compacts == 1
    bridge._internal_turn = False
    store.touch(key, completed_at + 1)
    now[0] += 47 * 60
    assert watcher.tick() == [key]


def test_failed_compact_start_does_not_mark_idle_period_complete():
    lane = make_lane()
    key = LaneKey(123, 7)
    bridge = FakeBridge()
    bridge.compact_internal = lambda: None
    watcher, store = make_watcher([lane], {key: bridge}, [1000 + 46 * 60])

    assert watcher.tick() == []
    assert store.get(key).last_compact is None


@pytest.mark.parametrize("options,expected", [
    ({}, True),
    ({"keepalive_minutes": 1}, False),
    ({"handoff_idle_hours": 0.5}, False),
    ({"handoff_ctx_tokens": 1}, False),
])
def test_app_wiring_controls_scheduled_idle_compaction(tmp_path, monkeypatch, options, expected):
    from agent2telegramtopic import app
    from agent2telegramtopic.config import Config

    class Client:
        pass

    monkeypatch.setattr(app, "TelegramClient", lambda _token: Client())
    monkeypatch.setattr(app, "state_db_path", lambda _name: tmp_path / "bot.db")
    config = Config(bot_name="bot", agent_kind="codex", allowed_users=frozenset({9}), **options)
    mux = app.build_app(config, "fake", str(tmp_path / "lanes"))
    key = LaneKey(123, 7)
    bridge = FakeBridge()
    now = [1000 + 46 * 60]
    watcher = IdleWatcher(mux.lane_store, lambda _key: bridge,
                          lambda item: item._internal_context_tokens(),
                          idle_minutes=mux.idle_minutes, min_tokens=mux.compact_min_tokens,
                          enabled=mux.idle_compact_enabled, keepalive_minutes=mux.keepalive_minutes,
                          clock=lambda: now[0])
    mux.lane_store.upsert(make_lane())
    assert watcher.tick() == ([key] if expected else [])
    assert bridge.compacts == int(expected)
    if not expected:
        # Disabled scheduled compaction must not suppress the context refresh.
        assert mux.lane_store.get(key).ctx_tokens == bridge.ctx


def test_final_eligibility_check_observes_a_just_finished_user_turn():
    lane = make_lane()
    key = LaneKey(123, 7)
    bridge = FakeBridge()
    now = [1000 + 46 * 60]
    watcher, store = make_watcher([lane], {key: bridge}, now)

    def context_after_turn(_bridge):
        store.touch(key, now[0])
        return 40000

    watcher.ctx_reader = context_after_turn
    assert watcher.tick() == []
    assert bridge.compacts == 0


@pytest.mark.parametrize("blocked", ["stall", "dialog"])
def test_legacy_compaction_ignores_stall_and_open_dialog(blocked):
    lane = make_lane()
    key = LaneKey(123, 7)
    bridge = FakeBridge()
    bridge._stall_armed = blocked == "stall"
    bridge._dialog = object() if blocked == "dialog" else None
    now = [1000 + 46 * 60]
    watcher, _store = make_watcher([lane], {key: bridge}, now)

    assert watcher.tick() == [key]
    assert bridge.compacts == 1


@pytest.mark.parametrize("blocked", ["closing", "active", "internal"])
def test_legacy_compaction_still_skips_closing_or_active_turn(blocked):
    lane = make_lane()
    key = LaneKey(123, 7)
    bridge = FakeBridge()
    bridge._closing = blocked == "closing"
    bridge._turn_active = threading.Event()
    if blocked == "active":
        bridge._turn_active.set()
    bridge._internal_turn = blocked == "internal"
    now = [1000 + 46 * 60]
    watcher, _store = make_watcher([lane], {key: bridge}, now)

    assert watcher.tick() == []
    assert bridge.compacts == 0


def test_44_minutes_under_threshold_and_busy_lanes_are_skipped():
    lanes = [make_lane(thread_id=1), make_lane(thread_id=2),
             make_lane(thread_id=3, busy=True)]
    keys = [LaneKey(123, i) for i in (1, 2, 3)]
    bridges = {key: FakeBridge(ctx) for key, ctx in zip(keys, (40000, 20000, 40000))}
    now = [1000 + 46 * 60]
    lanes[0].last_activity = now[0] - 44 * 60
    watcher, _ = make_watcher(lanes, bridges, now)

    assert watcher.tick() == []
    assert all(bridge.compacts == 0 for bridge in bridges.values())


def test_watcher_delivers_internal_compact_without_telegram(tmp_path):
    from agent2telegramtopic.config import lane_state_dir
    from agent2telegramtopic.lane import LaneBridge

    class Telegram:
        def __init__(self):
            self.messages = []

        def send_message(self, *args, **kwargs):
            self.messages.append((args, kwargs))

        def send_chat_action(self, *args, **kwargs):
            pass

    class Session:
        def __init__(self):
            self.commands = []
            self.submitted = threading.Event()

        def send_command(self, command):
            self.commands.append(command)
            self.submitted.set()

    now = 1000 + 46 * 60
    key = LaneKey(123, 8)
    lane = make_lane(thread_id=8, last_activity=1000)
    store = LaneStore(":memory:")
    store.upsert(lane)
    session, tg = Session(), Telegram()
    state = lane_state_dir("test", key.chat_id, key.thread_id, tmp_path)
    state.mkdir(parents=True)
    bridge = LaneBridge(tg, key, state / "sent", state / "queue",
                        agent="codex", session=session, lane_store=store)
    bridge._transcript = tmp_path / "rollout.jsonl"
    bridge._transcript.write_text("")
    bridge._last_resolve = float("inf")
    watcher = IdleWatcher(store, lambda _key: bridge, lambda _bridge: 40000,
                          clock=lambda: now)

    assert watcher.tick() == [key]
    assert session.submitted.wait(1)
    assert session.commands == ["/compact"]
    assert tg.messages == []
    # A matching Codex compact completion persists the marker that prevents a
    # second compaction in this idle period.
    with bridge._transcript.open("a") as f:
        for rec in ({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "idle-compact"}},
                    {"type": "compacted"},
                    {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "idle-compact"}},
                    {"type": "event_msg", "payload": {"type": "token_count", "info": {
                        "last_token_usage": {"input_tokens": 12000}}}}):
            f.write(json.dumps(rec) + "\n")
    bridge.outbound_tick()
    assert store.get(key).last_compact is not None
    assert watcher.tick() == []
    assert session.commands == ["/compact"]


def test_noop_compaction_does_not_restart_after_next_idle_window(tmp_path):
    from agent2telegramtopic.config import lane_state_dir
    from agent2telegramtopic.lane import LaneBridge

    class Telegram:
        def send_message(self, *args, **kwargs):
            pass

        def send_chat_action(self, *args, **kwargs):
            pass

    class Session:
        def __init__(self):
            self.commands = []
            self.submitted = threading.Event()

        def send_command(self, command):
            self.commands.append(command)
            self.submitted.set()

    key = LaneKey(123, 9)
    store = LaneStore(":memory:")
    store.upsert(make_lane(thread_id=9, last_activity=1000))
    session = Session()
    state = lane_state_dir("test", key.chat_id, key.thread_id, tmp_path)
    state.mkdir(parents=True)
    bridge = LaneBridge(Telegram(), key, state / "sent", state / "queue",
                        agent="codex", session=session, lane_store=store)
    bridge._transcript = tmp_path / "rollout.jsonl"
    bridge._transcript.write_text("")
    bridge._last_resolve = float("inf")
    now = [1000 + 46 * 60]
    watcher = IdleWatcher(store, lambda _key: bridge, lambda _bridge: 40000,
                          clock=lambda: now[0])

    assert watcher.tick() == [key]
    assert session.submitted.wait(1)
    with bridge._transcript.open("a") as stream:
        stream.write(json.dumps({"type": "system", "subtype": "local_command",
                                 "content": "Not enough messages to compact."}) + "\n")
    bridge.outbound_tick()
    row = store.get(key)
    now[0] = row.last_activity + 46 * 60

    assert watcher.tick() == []
    assert session.commands == ["/compact"]


@pytest.mark.parametrize("blocked", ["busy", "pending", "handoff", "handed_off", "stalled",
                                     "dialog", "closing", "not_owned"])
def test_keepalive_submission_obeys_lane_eligibility(blocked):
    class Inbox:
        def pending(self):
            return [object()] if blocked == "pending" else []

    class KeepaliveBridge(FakeBridge):
        def __init__(self):
            super().__init__()
            self._turn_active = threading.Event()
            self._closing = False
            self._stall_armed = False
            self._dialog = None
            self.submitted = []

        def _ensure_inbox(self):
            return Inbox()

        def keepalive_internal(self):
            self.submitted.append(True)
            return self.done

    key = LaneKey(123, 81)
    lane = make_lane(thread_id=81, last_activity=1000,
                     busy=blocked == "busy")
    if blocked == "handoff":
        lane.handoff_phase = "writing"
    if blocked == "handed_off":
        lane.last_handoff = 1000
    bridge = KeepaliveBridge()
    if blocked == "closing":
        bridge._closing = True
    if blocked == "stalled":
        bridge._stall_armed = True
    if blocked == "dialog":
        bridge._dialog = object()
    watcher = IdleWatcher(LaneStore(":memory:"), lambda _key: bridge,
                          lambda _bridge: 92000, keepalive_minutes=5,
                          clock=lambda: 1300,
                          owned_live=(lambda _key, _bridge: blocked != "not_owned"))
    watcher.store.upsert(lane)

    assert watcher.tick() == []
    assert bridge.submitted == ([] if blocked else [True])


def test_keepalive_runs_at_interval_then_waits_from_last_keepalive(tmp_path, monkeypatch):
    from agent2telegramtopic.config import lane_state_dir
    from agent2telegramtopic.lane import LaneBridge

    class Telegram:
        def send_message(self, *args, **kwargs):
            pass

        def send_chat_action(self, *args, **kwargs):
            pass

    class Session:
        def __init__(self):
            self.commands = []
            self.submitted = threading.Event()

        def send_command(self, command):
            self.commands.append(command)
            self.submitted.set()

    key = LaneKey(123, 82)
    store = LaneStore(":memory:")
    start = time.time()
    store.upsert(make_lane(thread_id=82, last_activity=start))
    session = Session()
    state = lane_state_dir("test", key.chat_id, key.thread_id, tmp_path)
    state.mkdir(parents=True)
    bridge = LaneBridge(Telegram(), key, state / "sent", state / "queue",
                        agent="codex", session=session, lane_store=store)
    transcript = tmp_path / "keepalive.jsonl"
    transcript.write_text("")
    bridge._transcript = transcript
    bridge._last_resolve = float("inf")
    now = [start + 299]
    watcher = IdleWatcher(store, lambda _key: bridge, lambda _bridge: None,
                          keepalive_minutes=5, clock=lambda: now[0],
                          owned_live=lambda _key, _bridge: True)
    assert watcher.tick() == []
    assert session.commands == []

    now[0] = start + 300
    assert watcher.tick() == []
    assert session.submitted.wait(1)
    assert session.commands == ["[TG][AUTO] Keepalive: keeps this conversation's cache warm. Do nothing, use no tools, reply only: OK"]

    with transcript.open("a") as stream:
        for rec in ({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "keepalive"}},
                    {"type": "event_msg", "payload": {"type": "agent_message", "message": "OK",
                                                             "phase": "final_answer"}},
                    {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "keepalive"}}):
            stream.write(json.dumps(rec) + "\n")
    monkeypatch.setattr("agent2telegramtopic.lane.time.time", lambda: now[0])
    bridge.outbound_tick()
    row = store.get(key)
    assert row.last_keepalive == now[0]
    assert row.last_activity == start

    now[0] += 299
    watcher.tick()
    assert len(session.commands) == 1
    now[0] += 1
    watcher.tick()
    assert session.submitted.wait(1)
    assert len(session.commands) == 2


@pytest.mark.parametrize("mode", ["hours", "context"])
def test_automatic_handoff_persists_attempt_and_runs_once_across_restart(tmp_path, mode):
    class HandoffBridge(FakeBridge):
        def __init__(self):
            super().__init__(ctx=90000)
            self.started = 0
            self.compacts = 0
            self.keepalives = 0
            self._turn_active = threading.Event()
            self._closing = False
            self._stall_armed = False
            self._dialog = None
            self._internal_lock = threading.RLock()

        def _ensure_inbox(self):
            return None

        def _start_handoff(self, *, compact_fallback_min=None):
            row = store.get(key)
            assert row.handoff_attempt == row.last_activity
            assert compact_fallback_min == 30000
            self.started += 1

        def keepalive_internal(self):
            self.keepalives += 1

        def compact_internal(self):
            self.compacts += 1
            return self.done

    key = LaneKey(123, 90)
    db = tmp_path / "lanes.db"
    store = LaneStore(db)
    store.upsert(make_lane(thread_id=90, last_activity=1000))
    bridge = HandoffBridge()
    now = [1000 + (7200 if mode == "hours" else 45 * 60)]
    watcher = IdleWatcher(store, lambda _key: bridge, lambda b: b.ctx,
                          idle_minutes=45, min_tokens=30000,
                              enabled=False,
                          handoff_idle_hours=2 if mode == "hours" else 0,
                          handoff_ctx_tokens=80000 if mode == "context" else 0,
                          keepalive_minutes=1, clock=lambda: now[0],
                          owned_live=lambda _key, _bridge: True)
    assert watcher.tick() == []
    assert bridge.started == 1
    assert bridge.compacts == 0
    assert getattr(bridge, "keepalives", 0) == 0
    assert watcher.tick() == []
    assert bridge.started == 1
    assert bridge.compacts == 0

    store._db.close()
    restarted_store = LaneStore(db)
    store = restarted_store
    restarted = IdleWatcher(restarted_store, lambda _key: bridge, lambda b: b.ctx,
                            idle_minutes=45, min_tokens=30000,
                            enabled=False,
                            handoff_idle_hours=2 if mode == "hours" else 0,
                            handoff_ctx_tokens=80000 if mode == "context" else 0,
                            clock=lambda: now[0], owned_live=lambda _key, _bridge: True)
    restarted.tick()
    assert bridge.started == 1
    assert bridge.compacts == 0

    restarted_store.touch(key, now[0])
    now[0] += 7200 if mode == "hours" else 45 * 60
    restarted.tick()
    assert bridge.started == 2


@pytest.mark.parametrize("ctx", [None, 29999])
def test_automatic_handoff_skips_unknown_or_low_context(tmp_path, ctx):
    class Bridge(FakeBridge):
        def __init__(self):
            super().__init__()
            self._turn_active = threading.Event()
            self._closing = self._stall_armed = False
            self._dialog = None
            self.starts = 0
        def _ensure_inbox(self): return None
        def _start_handoff(self, *, compact_fallback_min=None):
            assert compact_fallback_min == 30000
            self.starts += 1

    key = LaneKey(123, 91)
    store = LaneStore(tmp_path / "unknown.db")
    store.upsert(make_lane(thread_id=91, last_activity=1000))
    bridge = Bridge()
    watcher = IdleWatcher(store, lambda _key: bridge, lambda _b: ctx,
                          handoff_idle_hours=1, clock=lambda: 5000,
                          owned_live=lambda _key, _bridge: True)
    watcher.tick()
    assert bridge.starts == 0


@pytest.mark.parametrize(("lifecycle", "expected"), [("task_started", 0), ("task_complete", 1)])
def test_codex_open_turn_defers_automatic_handoff(tmp_path, lifecycle, expected):
    class Bridge(FakeBridge):
        def __init__(self):
            super().__init__(ctx=90000)
            self.agent = "codex"
            self._transcript = tmp_path / "rollout.jsonl"
            self._transcript.write_text(json.dumps({
                "type": "event_msg", "payload": {"type": lifecycle},
            }) + "\n")
            self._turn_active = threading.Event()
            self._dialog = None
            self._closing = self._stall_armed = False
            self.starts = 0

        def _ensure_inbox(self): return None
        def _start_handoff(self, *, compact_fallback_min=None): self.starts += 1
        def keepalive_internal(self): pass

    key = LaneKey(123, 92)
    store = LaneStore(tmp_path / "open-turn.db")
    store.upsert(make_lane(thread_id=92, last_activity=1000))
    bridge = Bridge()
    watcher = IdleWatcher(store, lambda _key: bridge, lambda _bridge: 90000,
                          enabled=False, handoff_idle_hours=1, handoff_ctx_tokens=80000,
                          keepalive_minutes=0, clock=lambda: 5000,
                          owned_live=lambda _key, _bridge: True)
    watcher.tick()
    assert bridge.starts == expected

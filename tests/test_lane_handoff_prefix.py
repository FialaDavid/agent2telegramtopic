from agent2telegramtopic.lane import LaneBridge
from agent2telegramtopic.routing import LaneKey
from agent2telegramtopic.state import Lane, LaneStore
from agent2telegramtopic.lane import KEEPALIVE_PROMPT
from test_lane_commands import make_lane


def stored_lane(store, key, pending=True):
    store.upsert(Lane(key.chat_id, key.thread_id, "topic", "claude-code", "session",
                      "live", False, 1.0, None, 0, handoff_pending=pending))


def test_first_user_message_gets_prefix_once_and_persists_clear(tmp_path):
    lane, _ = make_lane(tmp_path)
    store = LaneStore(":memory:")
    stored_lane(store, lane.key)
    lane._lane_store = store
    lane.lane_cwd = tmp_path.resolve()
    prefix = (f"[TG][AUTO] This topic continues after a context reset: first read "
              f"{tmp_path.resolve()}/HANDOFF.md (and {tmp_path.resolve()}/PLAN.md if it exists), "
              "then answer the message below.")

    assert lane._handle({"message": {"text": "first", "message_id": 1}})
    assert lane._session.injected == [f"{prefix}\nfirst"]
    assert store.get(lane.key).handoff_pending is False
    lane._turn_active.clear()
    assert lane._handle({"message": {"text": "second", "message_id": 2}})
    assert lane._session.injected[-1] == "second"
    lane._stop.set()


def test_failed_injection_keeps_prefix_for_next_success(tmp_path):
    lane, _ = make_lane(tmp_path)
    store = LaneStore(":memory:")
    stored_lane(store, lane.key)
    lane._lane_store = store
    lane.lane_cwd = tmp_path.resolve()
    calls = []
    def inject(text, origin_prefix=True):
        calls.append(text)
        if len(calls) <= 3:
            raise RuntimeError("temporary failure")
        lane._session.injected.append(text)
    lane._session.inject = inject
    lane._stop.wait = lambda _: None
    assert not lane._handle({"message": {"text": "retry me", "message_id": 1}})
    assert store.get(lane.key).handoff_pending is True
    assert lane._handle({"message": {"text": "next", "message_id": 2}})
    assert "This topic continues after a context reset:" in calls[-1]
    assert calls[-1].endswith("\nnext")
    assert store.get(lane.key).handoff_pending is False
    lane._stop.set()


def test_queued_inbound_first_record_gets_prefix(tmp_path):
    lane, _ = make_lane(tmp_path)
    store = LaneStore(":memory:")
    stored_lane(store, lane.key)
    lane._lane_store = store
    lane.lane_cwd = tmp_path.resolve()
    inbox = lane._ensure_inbox()
    update = {"update_id": 9, "message": {"text": "queued", "message_id": 9}}
    record_id = inbox.reserve(update)
    lane._submit_inbound_update(update, record_id)
    lane._inbound_queue.join()
    assert lane._session.injected[0].endswith("\nqueued")
    assert "This topic continues after a context reset:" in lane._session.injected[0]
    assert store.get(lane.key).handoff_pending is False
    lane._stop.set()


def test_new_renew_and_close_clear_pending(tmp_path):
    for command in ("new", "renew", "close"):
        lane, _ = make_lane(tmp_path / command, on_close=lambda _key: None)
        store = LaneStore(":memory:")
        stored_lane(store, lane.key)
        lane._lane_store = store
        lane._on_renew = lambda _key: None
        assert lane._handle({"message": {"text": f"/{command}", "message_id": 1}})
        assert store.get(lane.key).handoff_pending is False
        lane._stop.set()


def test_control_inbound_gets_pending_prefix(tmp_path):
    lane, _ = make_lane(tmp_path)
    store = LaneStore(":memory:")
    stored_lane(store, lane.key)
    lane._lane_store = store
    lane.lane_cwd = tmp_path.resolve()
    update = {"_a2tt_control_send": True,
              "message": {"text": "private keepalive", "message_id": 1}}
    assert lane._handle(update)
    assert lane._session.injected == ["[TG][AUTO] " +
        f"[TG][AUTO] This topic continues after a context reset: first read {lane.lane_cwd}/HANDOFF.md "
        f"(and {lane.lane_cwd}/PLAN.md if it exists), then answer the message below.\nprivate keepalive"]
    assert store.get(lane.key).handoff_pending is False
    lane._stop.set()


def test_private_keepalive_command_does_not_consume_pending_prefix(tmp_path):
    from test_lane_private_kinds import bridge

    lane, _tg, session, _store, _transcript = bridge(tmp_path, "codex")
    store = LaneStore(":memory:")
    stored_lane(store, lane.key)
    lane._lane_store = store
    done = lane.keepalive_internal()
    assert session.submitted.wait(1)
    assert session.commands[-1] == KEEPALIVE_PROMPT
    assert "This topic continues after a context reset:" not in session.commands[-1]
    assert store.get(lane.key).handoff_pending is True
    lane._stop.set()


def test_missing_lane_cwd_leaves_pending_prefix_untouched(tmp_path):
    lane, _ = make_lane(tmp_path)
    store = LaneStore(":memory:")
    stored_lane(store, lane.key)
    lane._lane_store = store
    lane.lane_cwd = None

    assert lane._handle({"message": {"text": "first", "message_id": 1}})
    assert lane._session.injected == ["first"]
    assert store.get(lane.key).handoff_pending is True
    lane._stop.set()

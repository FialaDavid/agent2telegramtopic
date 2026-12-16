import os
import time
from dataclasses import replace

import pytest

import agent2telegramtopic.lane as lane_module
from agent2telegramtopic.state import Lane, LaneStore
from agent2telegramtopic.policy import auto_handoff_due
from test_lane_private_kinds import bridge, successful_records, complete


HEADINGS = ["## Standing facts", "## Goal", "## Current state", "## Files involved", "## What changed",
            "## What failed and why", "## Next step"]


def valid_handoff(standing_facts="Context detail. " * 12):
    return "\n\n".join(f"{heading}\n" + (standing_facts if heading == "## Standing facts" else "Context detail. " * 12)
                         for heading in HEADINGS)


def setup(tmp_path, agent="codex"):
    lane, tg, session, _unused, transcript = bridge(tmp_path, agent)
    lane.bot_name = "test-bot"
    session.injected = []
    session.inject = lambda text, origin_prefix=True: session.injected.append(text) or True
    store = LaneStore(":memory:")
    store.upsert(Lane(1, 2, "topic", "codex", "old-session", "live", False,
                      123.0, None, 92000))
    lane._lane_store = store
    lane._internal_context_tokens = lambda: 92000
    lane.tg.store = store
    path = tmp_path / "HANDOFF.md"
    path.write_text(valid_handoff(), encoding="utf-8")
    os.utime(path, (time.time() + 1, time.time() + 1))
    return lane, tg, session, store, transcript, path


def finish_handoff(lane, transcript, session, output=None):
    assert session.submitted.wait(1)
    if output is not None:
        path = lane.lane_cwd / "HANDOFF.md"
        path.write_text(output, encoding="utf-8")
        os.utime(path, (time.time() + 1, time.time() + 1))
    complete(lane, transcript, lane.agent, successful_records(lane.agent, "Inspect the new parser.\nMore detail"))


def wait_release(lane):
    assert lane._handoff_released.wait(2)


def wait_notice(tg):
    for _ in range(200):
        if tg.messages:
            return
        time.sleep(.01)


@pytest.mark.parametrize("agent", ["codex", "claude-code"])
def test_manual_handoff_archives_resets_and_prefixes_next_message(tmp_path, monkeypatch, agent):
    lane, tg, session, store, transcript, path = setup(tmp_path, agent)
    monkeypatch.setattr(store, "topic_titles", lambda: {lane.key: "topic"})
    archives = []
    archive_root = tmp_path / lane.bot_name / "archive"
    monkeypatch.setattr(lane_module, "state_db_path", lambda _bot: tmp_path / "bot-state.db")
    monkeypatch.setattr(lane_module.archive, "write_archive", lambda folder, record: archives.append((folder, record)))
    assert lane._handle({"message": {"text": "/handoff", "message_id": 1}})
    finish_handoff(lane, transcript, session)
    wait_release(lane)
    wait_notice(tg)
    assert session.commands[-1] == ("/clear" if agent == "claude-code" else "/new")
    assert len(archives) == 1
    assert archives[0][0] == archive_root
    record = archives[0][1]
    assert record["bot"] == lane.bot_name
    assert record["title"] == "topic"
    assert record["created_at"] == lane_module.archive.transcript_created_at(transcript)
    assert record["transcript"] == str(transcript.resolve())
    assert record["chat"] == lane.key.chat_id and record["thread"] == lane.key.thread_id
    assert record["agent"] == agent
    assert record["summary"] == path.read_text()
    assert record["summary_error"] is None
    assert record["session_id"] == "old-session"
    assert store.get(lane.key).handoff_pending is True
    assert not lane._private_boundary.exists()
    assert tg.messages[-1][1] == "🔄 Context handed off (92k → fresh). Next: Inspect the new parser."
    assert tg.options[-1] == {"disable_notification": True}
    assert lane._handle({"message": {"text": "continue", "message_id": 2}})
    assert lane._session.injected[-1].startswith("[TG][AUTO] This topic continues")
    assert lane._session.injected[-1].endswith("\ncontinue")
    assert lane._handle({"message": {"text": "again", "message_id": 3}})
    assert "This topic continues" not in lane._session.injected[-1]
    lane._stop.set()


def test_handoff_succeeds_when_private_boundary_is_missing(tmp_path, monkeypatch):
    lane, tg, session, store, transcript, _path = setup(tmp_path)
    monkeypatch.setattr(lane_module.archive, "write_archive", lambda *_: None)
    original_reset = lane._send_reset

    def reset_without_boundary():
        assert lane._private_boundary.exists()
        lane._private_boundary.unlink(missing_ok=True)
        original_reset()

    monkeypatch.setattr(lane, "_send_reset", reset_without_boundary)
    assert lane._start_handoff()
    finish_handoff(lane, transcript, session)
    wait_release(lane)
    wait_notice(tg)
    assert session.commands[-1] == "/new"
    assert store.get(lane.key).last_handoff > 0
    lane._stop.set()


def test_handoff_finishes_when_private_boundary_cannot_be_removed(tmp_path, monkeypatch):
    lane, tg, session, store, transcript, _path = setup(tmp_path)
    monkeypatch.setattr(lane_module.archive, "write_archive", lambda *_: None)
    original_unlink = type(lane._private_boundary).unlink

    def unlink(path, *args, **kwargs):
        if path == lane._private_boundary:
            raise PermissionError("boundary is locked")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(type(lane._private_boundary), "unlink", unlink)
    assert lane._start_handoff()
    finish_handoff(lane, transcript, session)
    wait_release(lane)
    wait_notice(tg)
    assert store.get(lane.key).last_handoff > 0
    assert tg.messages[-1][1].startswith("🔄 Context handed off")
    assert lane._private_boundary.exists()
    lane._stop.set()


def test_pending_handoff_refuses_to_start_without_touching_phase(tmp_path):
    lane, _tg, session, store, _transcript, _path = setup(tmp_path)
    store.set_handoff_pending(lane.key, True)

    assert lane._start_handoff() is False
    assert not session.submitted.is_set()
    assert session.commands == []
    assert store.get(lane.key).handoff_phase is None
    lane._stop.set()


def test_manual_handoff_when_already_pending_replies_once_and_is_consumed(tmp_path):
    lane, tg, session, store, _transcript, _path = setup(tmp_path)
    store.set_handoff_pending(lane.key, True)

    assert lane._handle({"message": {"text": "/handoff", "message_id": 1}}) is True

    assert tg.messages == [(lane.key, "ℹ️ Already handed off; the next message continues from HANDOFF.md.")]
    assert tg.options == [{"disable_notification": True}]
    assert session.injected == []
    assert session.commands == []
    assert not session.submitted.is_set()
    lane._stop.set()


def test_manual_handoff_marks_idle_period_attempt(tmp_path, monkeypatch):
    lane, _tg, _session, store, _transcript, _path = setup(tmp_path)

    class ThreadStub:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr(lane_module.threading, "Thread", ThreadStub)
    assert lane._handle({"message": {"text": "/handoff", "message_id": 1}}) is True

    row = store.get(lane.key)
    assert row.handoff_attempt == row.last_activity
    assert not auto_handoff_due(
        now=row.last_activity + 7200, last_activity=row.last_activity,
        ctx=92000, handoff_attempt=row.handoff_attempt, handoff_phase=None,
        compact_min_tokens=30000, handoff_idle_hours=1,
        handoff_ctx_tokens=0, idle_compact_minutes=0)
    lane._stop.set()


@pytest.mark.parametrize("problem,reason", [
    ("missing", "required headings are missing or repeated"),
    ("missing_standing", "required headings are missing or repeated"),
    ("order", "headings are out of order"),
    ("short", "HANDOFF.md is too short"),
    ("stale", "HANDOFF.md is stale"),
])
def test_validation_failures_keep_conversation(tmp_path, monkeypatch, problem, reason):
    lane, tg, session, store, transcript, path = setup(tmp_path)
    content = valid_handoff()
    if problem == "missing":
        content = content.replace("## Goal", "## Aim")
    elif problem == "missing_standing":
        content = content.replace("## Standing facts", "## Durable facts")
    elif problem == "order":
        content = content.replace("## Goal", "## TEMP").replace("## Next step", "## Goal").replace("## TEMP", "## Next step")
    elif problem == "short":
        content = "\n".join(HEADINGS)
    path.write_text(content)
    os.utime(path, (time.time() + (1 if problem != "stale" else -5),) * 2)
    assert lane._start_handoff()
    finish_handoff(lane, transcript, session)
    wait_release(lane)
    wait_notice(tg)
    assert session.commands == [lane_module.HANDOFF_PROMPT_TEMPLATE.format(cwd=str(tmp_path.resolve()))]
    assert tg.messages == [(lane.key, f"⚠️ Handoff failed ({reason}); conversation kept.")]
    assert tg.options == [{"disable_notification": True}]
    assert store.get(lane.key).handoff_pending is False
    assert store.get(lane.key).handoff_phase is None
    assert store.get(lane.key).last_activity == 123.0
    lane._stop.set()


def test_legacy_standing_facts_cannot_be_dropped(tmp_path):
    lane, tg, session, _store, transcript, path = setup(tmp_path)
    path.write_text("## Stálá fakta (nemazat)\n\nDevices have not arrived yet.\n\n" + valid_handoff())
    os.utime(path, (time.time() + 1, time.time() + 1))
    assert lane._start_handoff()
    finish_handoff(lane, transcript, session, valid_handoff("- none"))
    wait_release(lane)
    wait_notice(tg)
    assert session.commands == [lane_module.HANDOFF_PROMPT_TEMPLATE.format(cwd=str(tmp_path.resolve()))]
    assert tg.messages == [(lane.key, "⚠️ Handoff failed (standing facts were dropped); conversation kept.")]
    lane._stop.set()


def test_standing_facts_carried_forward_allows_reset(tmp_path, monkeypatch):
    lane, tg, session, _store, transcript, path = setup(tmp_path)
    path.write_text("## Stálá fakta (nemazat)\n\nDevices have not arrived yet.\n")
    os.utime(path, (time.time() + 1, time.time() + 1))
    monkeypatch.setattr(lane_module.archive, "write_archive", lambda *_: None)
    assert lane._start_handoff()
    finish_handoff(lane, transcript, session, valid_handoff("Devices have not arrived yet."))
    wait_release(lane)
    wait_notice(tg)
    assert session.commands[-1] == "/new"
    assert tg.messages[-1][1].startswith("🔄 Context handed off")
    lane._stop.set()


def test_no_prior_handoff_allows_none_standing_facts(tmp_path, monkeypatch):
    lane, tg, session, _store, transcript, path = setup(tmp_path)
    path.unlink()
    monkeypatch.setattr(lane_module.archive, "write_archive", lambda *_: None)
    assert lane._start_handoff()
    finish_handoff(lane, transcript, session, valid_handoff("- none"))
    wait_release(lane)
    wait_notice(tg)
    assert session.commands[-1] == "/new"
    assert tg.messages[-1][1].startswith("🔄 Context handed off")
    lane._stop.set()


def test_archive_failure_stops_before_reset(tmp_path, monkeypatch):
    lane, tg, session, store, transcript, _path = setup(tmp_path)
    monkeypatch.setattr(lane_module.archive, "write_archive", lambda *_: (_ for _ in ()).throw(OSError("disk")))
    lane._start_handoff()
    finish_handoff(lane, transcript, session)
    wait_release(lane)
    wait_notice(tg)
    assert session.commands == [lane_module.HANDOFF_PROMPT_TEMPLATE.format(cwd=str(tmp_path.resolve()))]
    assert tg.messages == [(lane.key, "⚠️ Handoff failed (archive failed); conversation kept.")]
    assert store.get(lane.key).handoff_pending is False
    assert store.get(lane.key).handoff_phase is None
    assert store.get(lane.key).last_activity == 123.0
    assert tg.options == [{"disable_notification": True}]
    lane._stop.set()


def test_reset_failure_keeps_conversation_without_pending_flag(tmp_path, monkeypatch):
    lane, tg, session, store, transcript, _path = setup(tmp_path)
    monkeypatch.setattr(lane_module.archive, "write_archive", lambda *_: None)
    original_send = session.send_command
    def send(command):
        if command == "/new":
            raise RuntimeError("reset rejected")
        original_send(command)
    session.send_command = send
    lane._start_handoff()
    finish_handoff(lane, transcript, session)
    wait_release(lane)
    wait_notice(tg)
    assert tg.messages == [(lane.key, "⚠️ Handoff written but the reset failed; conversation kept. See HANDOFF.md.")]
    assert store.get(lane.key).handoff_pending is False
    assert store.get(lane.key).handoff_phase is None
    assert store.get(lane.key).last_activity == 123.0
    assert tg.options == [{"disable_notification": True}]
    lane._stop.set()


def _wait_for_compact(session):
    deadline = time.monotonic() + 2
    while "/compact" not in session.commands and time.monotonic() < deadline:
        time.sleep(.01)


def test_automatic_writer_failure_compacts_after_notice(tmp_path, monkeypatch):
    lane, tg, session, store, transcript, _path = setup(tmp_path)
    monkeypatch.setattr(lane, "internal_outcome", lambda: ("error", ""))
    assert lane._start_handoff(compact_fallback_min=30000)
    finish_handoff(lane, transcript, session)
    wait_release(lane)
    _wait_for_compact(session)
    wait_notice(tg)
    assert tg.messages == [(lane.key, "⚠️ Handoff failed (writer turn did not complete successfully); conversation kept.")]
    assert session.commands[0] == lane_module.HANDOFF_PROMPT_TEMPLATE.format(cwd=str(tmp_path.resolve()))
    assert session.commands.count("/new") == 0
    assert session.commands.count("/compact") == 1
    assert store.get(lane.key).ctx_tokens == 92000
    lane._stop.set()


def test_automatic_reset_failure_compacts_after_notice(tmp_path, monkeypatch):
    lane, tg, session, store, transcript, _path = setup(tmp_path)
    monkeypatch.setattr(lane_module.archive, "write_archive", lambda *_: None)
    original_send = session.send_command
    def send(command):
        if command == "/new":
            raise RuntimeError("reset rejected")
        original_send(command)
    session.send_command = send
    assert lane._start_handoff(compact_fallback_min=30000)
    finish_handoff(lane, transcript, session)
    wait_release(lane)
    _wait_for_compact(session)
    wait_notice(tg)
    assert tg.messages == [(lane.key, "⚠️ Handoff written but the reset failed; conversation kept. See HANDOFF.md.")]
    assert session.commands.count("/compact") == 1
    assert "/new" not in session.commands
    lane._stop.set()


def test_manual_handoff_failure_does_not_compact(tmp_path, monkeypatch):
    lane, tg, session, _store, transcript, _path = setup(tmp_path)
    monkeypatch.setattr(lane, "internal_outcome", lambda: ("error", ""))
    assert lane._start_handoff()
    finish_handoff(lane, transcript, session)
    wait_release(lane)
    wait_notice(tg)
    time.sleep(.05)
    assert "/compact" not in session.commands
    lane._stop.set()


@pytest.mark.parametrize("ctx", [None, 29999])
def test_automatic_failure_does_not_compact_below_threshold(tmp_path, monkeypatch, ctx):
    lane, tg, session, store, transcript, _path = setup(tmp_path)
    if ctx is None:
        original_get = store.get
        monkeypatch.setattr(store, "get", lambda key: replace(original_get(key), ctx_tokens=None))
    else:
        store.set_ctx_tokens(lane.key, ctx)
    monkeypatch.setattr(lane, "internal_outcome", lambda: ("error", ""))
    assert lane._start_handoff(compact_fallback_min=30000)
    finish_handoff(lane, transcript, session)
    wait_release(lane)
    wait_notice(tg)
    time.sleep(.05)
    assert "/compact" not in session.commands
    lane._stop.set()


def test_successful_automatic_handoff_does_not_compact(tmp_path, monkeypatch):
    lane, tg, session, _store, transcript, path = setup(tmp_path)
    monkeypatch.setattr(lane_module.archive, "write_archive", lambda *_: None)
    assert lane._start_handoff(compact_fallback_min=30000)
    finish_handoff(lane, transcript, session)
    wait_release(lane)
    wait_notice(tg)
    time.sleep(.05)
    assert session.commands.count("/new") == 1
    assert "/compact" not in session.commands
    lane._stop.set()


def test_inbound_during_handoff_waits_and_is_replayed_in_order(tmp_path, monkeypatch):
    lane, tg, session, store, transcript, _path = setup(tmp_path)
    monkeypatch.setattr(lane_module.archive, "write_archive", lambda *_: None)
    lane._start_handoff()
    assert session.submitted.wait(1)
    for msg_id, text in ((11, "first"), (12, "second")):
        update = {"update_id": msg_id, "message": {"text": text, "message_id": msg_id}}
        rid = lane._ensure_inbox().reserve(update)
        lane._submit_inbound_update(update, rid)
    assert lane._session.injected == []
    finish_handoff(lane, transcript, session)
    wait_release(lane)
    lane._inbound_queue.join()
    assert len(lane._session.injected) == 2
    assert lane._session.injected[0].startswith("[TG][AUTO] This topic continues")
    assert lane._session.injected[0].endswith("\nfirst")
    assert lane._session.injected[1] == "second"
    assert tg.options[-1] == {"disable_notification": True}
    lane._stop.set()


@pytest.mark.parametrize("busy_kind", ["turn", "private"])
def test_busy_handoff_is_consumed_and_replies_once(tmp_path, busy_kind):
    lane, tg, _session, store, _transcript, _path = setup(tmp_path)
    if busy_kind == "turn":
        lane._turn_active.set()
    else:
        lane._internal_turn = True
        lane._turn_active.set()
        lane._internal_turn_done.clear()
        lane._internal_deadline = time.monotonic() + 10
    update = {"update_id": 1, "message": {"text": "/handoff", "message_id": 1}}
    rid = lane._ensure_inbox().reserve(update)
    lane._submit_inbound_update(update, rid)
    deadline = time.monotonic() + 2
    while not tg.messages and time.monotonic() < deadline:
        time.sleep(.01)
    if busy_kind == "private":
        # A private turn owns the worker until it completes. Its completion lets the
        # queued command reach _handle, where the normal busy checks consume it.
        lane._internal_turn = False
        lane._internal_turn_done.set()
    lane._inbound_queue.join()
    assert lane._ensure_inbox().pending() == []
    assert tg.messages == [(lane.key, "⏳ The agent is busy; try /handoff when it is idle.")]
    assert lane._session.injected == []
    lane._replay_pending_inbound()
    assert len(tg.messages) == 1
    assert tg.options == [{"disable_notification": True}]
    lane._stop.set()

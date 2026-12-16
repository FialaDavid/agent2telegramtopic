import json
import threading
import time

import pytest

import agent2telegramtopic.lane as lane_module
from agent2telegramtopic.lane import HANDOFF_PROMPT_TEMPLATE, KEEPALIVE_PROMPT, LaneBridge
from agent2telegramtopic.policy import keepalive_due
from agent2telegramtopic.routing import LaneKey


class Telegram:
    def __init__(self):
        self.messages, self.typings, self.edits, self.options = [], [], [], []

    def send_message(self, key, text, **kwargs):
        self.messages.append((key, text))
        self.options.append(kwargs)

    def send_chat_action(self, key, action):
        self.typings.append((key, action))

    def edit_message_text(self, *args, **kwargs):
        self.edits.append(args)


class Session:
    def __init__(self):
        self.commands = []
        self.submitted = threading.Event()

    def send_command(self, command):
        self.commands.append(command)
        self.submitted.set()

    def close(self):
        pass


class Store:
    def __init__(self, activity=123.0):
        self.activity = activity
        self.touches = []
        self.keepalives = []

    def set_busy(self, *args):
        pass

    def touch(self, key, ts):
        self.touches.append(ts)
        self.activity = ts

    def set_ctx_tokens(self, *args):
        pass

    def set_last_keepalive(self, key, ts):
        self.keepalives.append((key, ts))


def bridge(tmp_path, agent, activity=123.0):
    tg, session, store = Telegram(), Session(), Store(activity)
    state = tmp_path / agent
    state.mkdir()
    transcript = tmp_path / f"{agent}.jsonl"
    transcript.write_text("")
    lane = LaneBridge(tg, LaneKey(1, 2), state / "sent", state / "queue",
                      agent=agent, lane_cwd=tmp_path, session=session, lane_store=store)
    lane._transcript = transcript
    lane._last_resolve = float("inf")
    return lane, tg, session, store, transcript


def append(transcript, records):
    with transcript.open("a") as stream:
        for rec in records:
            stream.write(json.dumps(rec) + "\n")


def successful_records(agent, answer, tool=False):
    if agent == "claude-code":
        content = ([{"type": "tool_use", "id": "tool-1", "name": "Read", "input": {}}]
                   if tool else []) + [{"type": "text", "text": answer}]
        return [{"type": "user", "message": {"content": "[TG][AUTO] private turn"}},
                {"type": "assistant", "uuid": "final", "message": {"content": content}}]
    recs = [{"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t"}},
            {"type": "event_msg", "payload": {"type": "user_message", "message": "[TG][AUTO] private turn"}}]
    if tool:
        recs.append({"type": "response_item", "payload": {"type": "function_call", "call_id": "tool-1",
                                                               "name": "Read", "arguments": "{}"}})
    recs.extend([{"type": "event_msg", "payload": {"type": "agent_message", "message": answer,
                                                        "phase": "final_answer"}},
                 {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t"}}])
    return recs


def complete(lane, transcript, agent, records):
    append(transcript, records)
    if agent == "claude-code":
        lane._turn_end.touch()
    lane.outbound_tick()
    if agent == "claude-code" and lane._internal_turn:
        lane.outbound_tick()


@pytest.mark.parametrize("agent", ["claude-code", "codex"])
@pytest.mark.parametrize("kind", ["keepalive", "handoff"])
def test_private_turn_finishes_from_transcript_without_telegram_or_activity(tmp_path, agent, kind):
    lane, tg, session, store, transcript = bridge(tmp_path, agent)
    activity_wall = lane._last_activity_wall
    before_activity = store.activity
    done = lane.keepalive_internal() if kind == "keepalive" else lane.handoff_internal()
    assert session.submitted.wait(1)
    assert (KEEPALIVE_PROMPT in session.commands[0]) if kind == "keepalive" else (str(tmp_path.resolve()) in session.commands[0])
    answer = "OK" if kind == "keepalive" else "Next: inspect the changed file."
    complete(lane, transcript, agent, successful_records(agent, answer, tool=(kind == "handoff")))
    assert done.wait(1)
    assert lane.internal_outcome() == ("success", answer)
    assert tg.messages == [] and tg.typings == [] and tg.edits == []
    assert store.activity == before_activity and store.touches == []
    assert lane._last_activity_wall == activity_wall
    assert lane._private_boundary.exists()
    if kind == "keepalive":
        assert len(store.keepalives) == 1
        assert store.keepalives[0][0] == lane.key
        assert store.keepalives[0][1] >= activity_wall


@pytest.mark.parametrize("agent", ["claude-code", "codex"])
@pytest.mark.parametrize("failure", ["event", "empty"])
def test_private_refusal_is_error_and_private(tmp_path, monkeypatch, agent, failure):
    monkeypatch.setattr(lane_module, "CLOSE_SUMMARY_STOP_GRACE", 0)
    lane, tg, session, store, transcript = bridge(tmp_path, agent)
    done = lane.handoff_internal()
    assert session.submitted.wait(1)
    if failure == "event":
        records = ([{"type": "assistant", "isApiErrorMessage": True, "error": "refused",
                     "message": {"content": "refused"}}] if agent == "claude-code" else
                    [{"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t"}},
                     {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t",
                                                               "error": {"message": "refused"}}}])
    else:
        records = ([{"type": "user", "message": {"content": "private"}}] if agent == "claude-code" else
                   [{"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t"}},
                    {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t"}}])
    complete(lane, transcript, agent, records)
    assert done.wait(1)
    assert lane.internal_outcome() == ("error", "")
    assert tg.messages == [] and tg.typings == [] and tg.edits == []


@pytest.mark.parametrize("context,expected", [(92000, "💤 Keepalive (context 92k)"),
                                               (None, "💤 Keepalive (context unknown)")])
def test_keepalive_notice_is_silent_and_uses_context_label(tmp_path, context, expected):
    lane, tg, session, _store, transcript = bridge(tmp_path, "codex")
    lane.idle_notices = True
    lane._internal_context_tokens = lambda: context
    done = lane.keepalive_internal()
    assert session.submitted.wait(1)
    complete(lane, transcript, "codex", successful_records("codex", "OK"))
    assert done.wait(1)
    assert tg.messages == [(lane.key, expected)]
    assert tg.options == [{"disable_notification": True}]


def test_timed_out_keepalive_does_not_advance_schedule_or_send_notice(tmp_path, monkeypatch):
    monkeypatch.setattr(lane_module, "INTERNAL_COMMAND_TIMEOUT", 0.02)
    lane, tg, session, store, _transcript = bridge(tmp_path, "codex")
    lane.idle_notices = True
    done = lane.keepalive_internal()
    assert done.wait(0.5)
    assert lane.internal_outcome()[0] == "timeout"
    assert store.keepalives == []
    assert tg.messages == []


def test_error_keepalive_advances_schedule(tmp_path):
    lane, tg, _session, store, _transcript = bridge(tmp_path, "codex")
    lane.idle_notices = True
    lane._internal_turn = True
    lane._internal_kind = "keepalive"
    lane.internal_outcome = lambda: ("error", "")
    lane._finish_turn_locked()
    assert len(store.keepalives) == 1
    assert tg.messages == []
    last_keepalive = store.keepalives[0][1]
    assert not keepalive_due(last_keepalive + 30, store.activity, last_keepalive,
                             None, 10, None)


@pytest.mark.parametrize("agent", ["claude-code", "codex"])
def test_internal_timeout_outcome(tmp_path, monkeypatch, agent):
    monkeypatch.setattr(lane_module, "INTERNAL_COMMAND_TIMEOUT", 0.02)
    lane, tg, session, store, transcript = bridge(tmp_path, agent)
    done = lane.keepalive_internal()
    assert done.wait(0.5)
    assert lane.internal_outcome() == ("timeout", "")
    assert tg.messages == [] and tg.typings == [] and tg.edits == []


def test_handoff_prompt_has_absolute_cwd_and_ordered_headings():
    cwd = "/a/lane"
    prompt = HANDOFF_PROMPT_TEMPLATE.format(cwd=cwd)
    headings = ["## Standing facts", "## Goal", "## Current state", "## Files involved", "## What changed",
                "## What failed and why", "## Next step"]
    assert f"{cwd}/HANDOFF.md" in prompt and f"{cwd}/PLAN.md" in prompt
    assert [prompt.index(item) for item in headings] == sorted(prompt.index(item) for item in headings)
    assert prompt.index("## Standing facts") < prompt.index("## Goal")


@pytest.mark.parametrize("kind,expected", [
    ("compact", True), ("summary", True), ("keepalive", False), ("handoff", False),
])
def test_user_event_origin_during_internal_turn_respects_private_kind(tmp_path, kind, expected):
    lane, _tg, _session, _store, _transcript = bridge(tmp_path, "codex")
    lane._internal_turn = True
    lane._internal_kind = kind
    lane._handle_event(lane_module.readers.Ev("user", text="[TG] hello"))

    assert lane._turn_from_tg is expected


@pytest.mark.parametrize("agent", ["claude-code", "codex"])
@pytest.mark.parametrize("kind", ["summary", "compact"])
def test_existing_internal_kinds_still_touch_activity(tmp_path, agent, kind):
    lane, tg, session, store, transcript = bridge(tmp_path, agent)
    before = store.activity
    done = lane.summarize_internal() if kind == "summary" else lane.compact_internal()
    assert session.submitted.wait(1)
    if kind == "summary":
        records = successful_records(agent, "Summary")
        complete(lane, transcript, agent, records)
    elif agent == "claude-code":
        append(transcript, [{"type": "assistant", "uuid": "compact", "message": {"content": []}}])
        lane._compact_done.touch()
        lane.outbound_tick()
    else:
        append(transcript, [{"type": "event_msg", "payload": {"type": "task_started", "turn_id": "c"}},
                            {"type": "compacted"},
                            {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "c"}}])
        lane.outbound_tick()
    assert done.wait(1)
    assert store.touches and store.activity != before

import json
import threading

import pytest

from agent2telegramtopic.lane import LaneBridge
from agent2telegramtopic.routing import LaneKey


class Telegram:
    def __init__(self):
        self.messages = []

    def send_message(self, chat, text, **kwargs):
        self.messages.append((chat, text, kwargs))


class Session:
    def send_command(self, command):
        self.command = command


def bridge(tmp_path, *, agent="claude-code", ctx=120_000, handoff=100_000):
    tg = Telegram()
    path = tmp_path / "transcript.jsonl"
    path.write_text("")
    lane = LaneBridge(tg, LaneKey(1, 2), tmp_path / "sent", tmp_path / "queue",
                      agent=agent, session=Session())
    lane._transcript = path
    lane.handoff_ctx_tokens = handoff
    lane.idle_compact_minutes = 45
    lane._status_clear = lambda: None
    lane._pending_turn_end = False
    lane._turn_active = threading.Event()
    lane._turn_from_tg = False
    lane._turn_text_sent = True
    lane._turn_is_reaction = False
    lane._owner_chat = 1
    lane._passthrough_command = ""
    lane._internal_turn = False
    lane._lane_store = None
    lane._turn_started = 0
    lane._typing_count = 0
    lane._max_gap = 0
    lane._turn_error = ""
    lane._turn_end = tmp_path / "turn-end"
    lane._turn_end_backstop_enabled = False
    lane._consume_turn_end = lambda: None
    if agent == "claude-code":
        path.write_text(json.dumps({"type": "assistant", "message": {"usage": {
            "input_tokens": ctx}}}) + "\n")
    else:
        path.write_text(json.dumps({"type": "event_msg", "payload": {"type": "token_count",
            "info": {"last_token_usage": {"input_tokens": ctx}}}}) + "\n")
    return lane, tg, path


def finish(lane, *, internal=False):
    lane._internal_turn = internal
    lane._finish_turn_locked()


def test_warning_is_once_per_high_context_until_below_threshold(tmp_path):
    lane, tg, path = bridge(tmp_path)
    finish(lane)
    finish(lane)
    expected = "📈 Context 120k / 100k: after a 45-min pause a handoff will run. /handoff to do it now."
    assert tg.messages == [(LaneKey(1, 2), expected, {"disable_notification": True})]
    path.write_text(json.dumps({"type": "assistant", "message": {"usage": {
        "input_tokens": 79_999}}}) + "\n")
    finish(lane)
    path.write_text(json.dumps({"type": "assistant", "message": {"usage": {
        "input_tokens": 100_000}}}) + "\n")
    finish(lane)
    assert len(tg.messages) == 2


def test_warning_rearms_after_reset_and_ignores_internal_turns(tmp_path):
    lane, tg, _ = bridge(tmp_path)
    # An internal turn at high context must stay silent even while the warning latch is armed.
    internal_dir = tmp_path / "internal"
    internal_dir.mkdir()
    internal_lane, internal_tg, _ = bridge(internal_dir)
    finish(internal_lane, internal=True)
    assert internal_tg.messages == []

    finish(lane)
    assert len(tg.messages) == 1
    lane._send_reset()
    finish(lane)
    assert len(tg.messages) == 2


def test_codex_cumulative_only_and_zero_threshold_do_not_warn(tmp_path):
    lane, tg, path = bridge(tmp_path, agent="codex")
    path.write_text(json.dumps({"type": "event_msg", "payload": {"type": "token_count",
        "info": {"total_token_usage": {"input_tokens": 120_000}}}}) + "\n")
    finish(lane)
    assert tg.messages == []

    # Exercise the zero threshold guard with a known high context and an armed latch.
    zero_dir = tmp_path / "zero"
    zero_dir.mkdir()
    zero_lane, zero_tg, _ = bridge(zero_dir, ctx=120_000, handoff=0)
    finish(zero_lane)
    assert zero_tg.messages == []


def test_zero_threshold_skips_context_read(tmp_path, monkeypatch):
    lane, _tg, _path = bridge(tmp_path, handoff=0)
    reads = []
    monkeypatch.setattr(lane, "_early_warning_context_tokens", lambda: reads.append(True))
    finish(lane)
    assert reads == []

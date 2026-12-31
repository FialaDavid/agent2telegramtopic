import json
from pathlib import Path

from agent2telegramtopic.lane import LaneBridge
from agent2telegramtopic.routing import LaneKey


class Session:
    def __init__(self, fail=False):
        self.fail = fail

    def send_command(self, command):
        if self.fail:
            raise RuntimeError("send failed")


def bridge(tmp_path, agent="codex", session_id="old-session", session=None):
    marker = tmp_path / "state" / "lane_session.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"session_id": session_id}), encoding="utf-8")
    return LaneBridge(object(), LaneKey(1, 2), tmp_path / "sent", tmp_path / "queue",
                      agent=agent, lane_cwd=tmp_path / "cwd", session_marker=marker,
                      session_id=session_id, session=session or Session(),
                      codex_sessions_root=tmp_path / "codex")


def rollout(root, cwd, session_id, filename):
    path = root / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"type": "session_meta", "payload": {
        "id": session_id, "cwd": str(cwd.resolve()),
    }}) + "\n", encoding="utf-8")
    return path


def test_codex_reset_boundary_blocks_old_rollout_until_new_identity(tmp_path):
    lane = bridge(tmp_path)
    old = rollout(lane.codex_sessions_root, lane.lane_cwd, "old-session", "rollout-old.jsonl")
    lane._send_reset()
    assert lane.session_marker.with_name("lane_session.json.reset").read_text().strip() == "old-session"
    assert lane._lane_transcript() is None

    new = rollout(lane.codex_sessions_root, lane.lane_cwd, "new-session", "rollout-new.jsonl")
    new.touch()
    assert lane._lane_transcript() == new
    assert lane._resolved_session_id == "new-session"
    lane._last_resolve = -100
    lane._maybe_reresolve()
    assert not lane.session_marker.with_name("lane_session.json.reset").exists()
    assert old.exists()


def test_failed_codex_reset_does_not_write_boundary(tmp_path):
    lane = bridge(tmp_path, session=Session(fail=True))
    try:
        lane._send_reset()
    except RuntimeError:
        pass
    else:
        raise AssertionError("reset failure should propagate")
    assert not lane.session_marker.with_name("lane_session.json.reset").exists()


def test_claude_reset_ignores_only_marked_old_session(tmp_path):
    lane = bridge(tmp_path, agent="claude-code", session_id="old-session")
    transcript = tmp_path / "old.jsonl"
    transcript.write_text("{}\n", encoding="utf-8")
    lane.session_marker.write_text(json.dumps({"session_id": "old-session",
                                                "transcript_path": str(transcript)}), encoding="utf-8")
    lane._send_reset()
    lane.session_id = "new-empty-session"
    assert lane._lane_transcript() is None
    assert transcript.exists()

    ordinary = bridge(tmp_path / "ordinary", agent="claude-code", session_id="marked-session")
    marked = tmp_path / "ordinary" / "conversation.jsonl"
    marked.parent.mkdir(parents=True, exist_ok=True)
    marked.write_text("{}\n", encoding="utf-8")
    ordinary.session_marker.write_text(json.dumps({"session_id": "marked-session",
                                                    "transcript_path": str(marked)}), encoding="utf-8")
    assert ordinary._lane_transcript() == marked


def test_claude_reset_during_transcript_adoption_survives_bridge_restart(tmp_path):
    class ResetSession(Session):
        def send_command(self, command):
            lane.session_marker.write_text(json.dumps({"session_id": "new-session",
                                                       "transcript_path": str(new)}), encoding="utf-8")
            lane._last_resolve = -100
            lane._maybe_reresolve()
            assert lane.session_id == "new-session"

    lane = bridge(tmp_path, agent="claude-code", session=ResetSession())
    old = tmp_path / "old.jsonl"
    new = tmp_path / "new.jsonl"
    old.write_text("{}\n", encoding="utf-8")
    new.write_text("{}\n", encoding="utf-8")
    old_marker = json.dumps({"session_id": "old-session", "transcript_path": str(old)})
    lane.session_marker.write_text(old_marker, encoding="utf-8")

    lane._send_reset()

    restarted = LaneBridge(object(), lane.key, tmp_path / "sent", tmp_path / "queue",
                           agent="claude-code", lane_cwd=lane.lane_cwd,
                           session_marker=lane.session_marker, session_id=lane.session_id)
    assert restarted._lane_transcript() == new
    lane.session_marker.write_text(old_marker, encoding="utf-8")
    assert restarted._lane_transcript() is None


def test_second_reset_without_a_message_excludes_the_intermediate_session(tmp_path):
    lane = bridge(tmp_path, agent="claude-code")
    middle = tmp_path / "middle.jsonl"
    middle.write_text("{}\n", encoding="utf-8")
    lane._send_reset()
    lane.session_marker.write_text(json.dumps({"session_id": "middle-session",
                                               "transcript_path": str(middle)}), encoding="utf-8")

    lane._send_reset()

    assert lane._lane_transcript() is None

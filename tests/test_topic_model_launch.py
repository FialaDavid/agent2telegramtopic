import json
from dataclasses import replace

import pytest

from agent2telegramtopic import app as app_module, modelsel, status as status_module, transcript
from agent2telegramtopic.config import Config
from agent2telegramtopic.routing import LaneKey


@pytest.mark.parametrize("provider", ["codex", "claude-code"])
def test_topic_model_launch_and_status_are_lane_local(provider, tmp_path, monkeypatch):
    home = tmp_path / "home"
    codex_home = home / "codex-home"
    codex_home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    if provider == "codex":
        (codex_home / "config.toml").write_text(
            'model = "base-model"\nmodel_reasoning_effort = "low"\n'
            '[profiles.named]\nmodel = "legacy-model"\n', encoding="utf-8")
        (codex_home / "named.config.toml").write_text(
            'model = "named-model"\nmodel_reasoning_effort = "high"\n', encoding="utf-8")
        command = ("/fake/codex", "--profile", "named", "-c", 'feature_flag="on"')
        hooks = str(tmp_path / "hooks.json")
    else:
        command = ("/fake/claude", "--setting-sources", "user", "--model", "opus", "--effort", "high")
        hooks = str(tmp_path / "hooks.json")

    config = replace(Config("topic-test", provider, frozenset({8})),
                     codex_cmd=command if provider == "codex" else ("codex",),
                     claude_cmd=command if provider == "claude-code" else ("claude",),
                     hooks_settings_path=hooks)
    launched = []

    class FakeSession:
        created = True

        def __init__(self, argv, **kwargs):
            launched.append(argv)

    monkeypatch.setattr(app_module, "TelegramClient", lambda token: object())
    monkeypatch.setattr(app_module, "TmuxSession", FakeSession)
    monkeypatch.setattr(app_module, "is_default_instance", lambda: True)
    monkeypatch.setattr(app_module, "state_db_path", lambda bot: tmp_path / "db" / f"{bot}.db")
    monkeypatch.setattr(app_module, "lane_path", lambda root, chat, thread: tmp_path / "lanes" / str(chat) / str(thread))
    monkeypatch.setattr(app_module, "lanes_root", lambda *args: tmp_path / "lanes")
    monkeypatch.setattr(app_module, "lane_state_file", lambda bot, chat, thread, kind:
                        tmp_path / "state" / bot / str(chat) / str(thread) /
                        {"sent": "sent", "outbox": "outbox", "session": "session.json",
                         "turn_end": "turn_end", "compact_done": "compact_done"}[kind])
    monkeypatch.setattr(status_module, "lane_state_file", app_module.lane_state_file)
    monkeypatch.setattr(status_module, "lane_path", app_module.lane_path)
    mux = app_module.build_app(config, "fake-token", str(tmp_path / "lanes"))

    first, resumed = LaneKey(123, 10), LaneKey(123, 11)
    first_bridge = mux.lane_factory(first)
    first_bridge._activate_session()
    mux.status_writer._sessions = lambda: set()
    first_default = "named-model" if provider == "codex" else "opus"
    def check_launch(model, effort, resume=False):
        argv = launched[-1]
        flag = "-m" if provider == "codex" else "--model"
        assert argv.count(flag) == 1
        assert argv[argv.index(flag) + 1] == model
        assert ("resume-topic" in argv) == resume
        if provider == "codex":
            assert argv[argv.index("--profile") + 1] == "named"
            assert 'feature_flag="on"' in argv
            assert f'model_reasoning_effort="{effort}"' in argv
        else:
            assert argv[argv.index("--settings") + 1] == hooks
            assert argv[argv.index("--effort") + 1] == effort

    check_launch(first_default, "high")
    resumed_bridge = mux.lane_factory(resumed)
    marker = resumed_bridge.session_marker
    marker.write_text(json.dumps({"session_id": "resume-topic"}))
    modelsel.save(resumed_bridge.model_path, "manual-model", "medium", provider)
    resumed_bridge = mux.lane_factory(resumed)
    resumed_bridge._activate_session()
    check_launch("manual-model", "medium", resume=True)
    snapshot = mux.status_writer.snapshot()
    lanes = {lane["thread"]: lane for lane in snapshot["lanes"]}
    assert lanes[10]["selected_model"] == first_default
    assert lanes[11]["selected_model"] == "manual-model"
    assert snapshot["default_model"] == first_default

    modelsel.clear(resumed_bridge.model_path)
    mux.lane_factory(resumed)._activate_session()
    check_launch(first_default, "high", resume=True)
    assert json.loads(marker.read_text()) == {"session_id": "resume-topic"}

    if provider == "codex":
        (codex_home / "named.config.toml").write_text('model = "updated"\n')
        FakeSession.created = False
        attached = mux.lane_factory(first)
        attached._activate_session()
        mux.status_writer._sessions = lambda: {attached.tmux_session}
        snapshot = mux.status_writer.snapshot()
        assert snapshot["default_model"] == "updated"
        assert attached._selected_model() == ("named-model", "high")
        assert next(row for row in snapshot["lanes"] if row["thread"] == 10)["selected_model"] == "named-model"
        FakeSession.created = True
        mux.lane_factory(first)._activate_session()
        check_launch("updated", "low")


def test_codex_model_reads_both_turn_context_formats_and_ignores_usage(tmp_path):
    path = tmp_path / "rollout.jsonl"
    path.write_text("\n".join(json.dumps(entry) for entry in [
        {"type": "turn_context", "payload": {"model": "gpt-top-level"}},
        {"type": "token_usage_record", "payload": {"model": "must-ignore"}},
        {"type": "event_msg", "payload": {"type": "turn_context", "model": "gpt-legacy"}},
    ]) + "\n", encoding="utf-8")
    assert transcript.codex_model(path) == "gpt-legacy"
    path.write_text(json.dumps({"type": "turn_context", "payload": {"model": "gpt-latest"}}) + "\n"
                    + json.dumps({"type": "token_usage_record", "payload": {"model": "must-ignore"}}) + "\n",
                    encoding="utf-8")
    assert transcript.codex_model(path) == "gpt-latest"

import json
from dataclasses import replace

import pytest
from unittest.mock import patch

from agent2telegramtopic import master_model, modelsel
from agent2telegramtopic.config import CONFIG_ENV, Config


def test_parent_choice_is_per_config_and_stale_checked(tmp_path, monkeypatch):
    config = tmp_path / "one" / "config.json"
    config.parent.mkdir()
    config.write_text(json.dumps({"token": "x", "bot_username": "one", "agent": "claude-code",
                                  "allowed_user_ids": [42]}))
    monkeypatch.setenv(CONFIG_ENV, str(config))
    fallback = ("sonnet", "medium")
    cfg = Config("one", "claude-code", frozenset({42}), claude_cmd=("claude", "--model", "sonnet", "--effort", "medium"))
    assert master_model.get(cfg) == fallback
    result = master_model.set_choice(cfg, "claude-opus-5-5", "high", fallback)
    assert result == ("claude-opus-5-5", "high")
    assert master_model.get(cfg) == result
    assert master_model.get(replace(cfg, bot_name="two")) == fallback
    with pytest.raises(ValueError, match="stale"):
        master_model.set_choice(cfg, "sonnet", "low", fallback)
    with pytest.raises(ValueError, match="invalid"):
        master_model.set_choice(cfg, "made-up", "low", result)


def test_parent_change_backfills_old_inherited_choice_and_manual_override(tmp_path, monkeypatch):
    config = tmp_path / "bot" / "config.json"
    config.parent.mkdir()
    config.write_text("{}")
    monkeypatch.setenv(CONFIG_ENV, str(config))
    lanes = config.parent / "state" / "Bot" / "lanes"
    old_dir = lanes / "10" / "1"
    manual_dir = lanes / "10" / "2"
    old_dir.mkdir(parents=True)
    manual_dir.mkdir(parents=True)
    modelsel.save(manual_dir / "model.json", "opus", "high", "claude-code")
    fallback = ("sonnet", "medium")
    cfg = Config("one", "claude-code", frozenset({42}), claude_cmd=("claude", "--model", "sonnet", "--effort", "medium"))
    master_model.set_choice(replace(cfg, bot_name="Bot"), "claude-sonnet-5-6", "low", fallback)
    assert modelsel.load(old_dir / "launched_default.json", "claude-code") == {
        "model": "sonnet", "effort": "medium"}
    assert modelsel.selected(manual_dir / "launched_default.json", ("claude-sonnet-5-6", "low"), "claude-code") == fallback


def test_cli_dispatch_saves_choice(tmp_path, monkeypatch, capsys):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"token": "x", "bot_username": "Bot", "agent": "claude-code",
                                  "allowed_user_ids": [42]}))
    monkeypatch.setenv(CONFIG_ENV, str(config))
    assert master_model.cli(["--model", "claude-opus-5-6", "--effort", "xhigh",
                             "--expected-model", "", "--expected-effort", ""]) == 0
    assert json.loads(capsys.readouterr().out) == {"model": "claude-opus-5-6", "effort": "xhigh"}

@pytest.mark.parametrize("old", [(None, None), ("opus", None), (None, "high")])
def test_launch_snapshot_is_exact_even_without_flags(tmp_path, old):
    saved = tmp_path / "launched_default.json"
    new = ("claude-opus-5-6", "medium")
    assert modelsel.launched(saved, new, "claude-code") == new
    modelsel.save(saved, *old, "claude-code")
    assert modelsel.launched(saved, new, "claude-code") == old


def test_new_parent_preserves_old_launch_and_parked_profile_across_restarts(tmp_path, monkeypatch):
    from agent2telegramtopic import app
    from agent2telegramtopic.routing import LaneKey
    monkeypatch.setenv(CONFIG_ENV, str(tmp_path / "config.json"))
    cfg = Config("Bot", "claude-code", frozenset({21}), claude_cmd=("claude", "--model", "sonnet"))
    with patch.object(app, "TmuxSession") as tm, patch.object(app, "TelegramClient"):
        tm.return_value.created = True
        mux = app.build_app(cfg, "fake", str(tmp_path / "topics"))
        mux.status_writer._sessions = lambda: set()
        def create(n):
            lane = mux.lane_factory(LaneKey(21, n))
            lane._activate_session()
            return lane
        old = create(1)
        manual = create(2)
        modelsel.save(manual.model_path, "opus", "high", cfg.agent_kind)
        # A parked topic would follow the current profile, despite its older launch.
        modelsel.save(old.model_path.with_name("launched_default.json"), "haiku", "low", cfg.agent_kind)
        mux.status_writer.write()
        first = ("claude-opus-5-6", "medium")
        old.set_master_choice(*first, old.master_choice())
        assert create(1)._selected_model() == ("sonnet", None)
        assert create(2)._selected_model() == ("opus", "high")
        assert create(3)._selected_model() == first
        second = ("claude-sonnet-5-6", "high")
        old.set_master_choice(*second, first)
        assert create(3)._selected_model() == first
        assert create(4)._selected_model() == second
        snap = mux.status_writer.snapshot()
        assert {l["thread"]: l["selected_model"] for l in snap["lanes"]} == {
            1: "sonnet", 2: "opus", 3: first[0], 4: second[0]}

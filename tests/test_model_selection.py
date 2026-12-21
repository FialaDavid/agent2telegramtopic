import json

from agent2telegramtopic import modelsel


def test_codex_precedence_and_profile_base(tmp_path):
    root = tmp_path / "codex"
    root.mkdir()
    (root / "config.toml").write_text('model="base"\nmodel_reasoning_effort="low"\n[profiles.work]\nmodel="profile"\nmodel_reasoning_effort="high"\n')
    env = {"CODEX_HOME": str(root)}
    assert modelsel.resolve_default(["codex", "-p", "work"], "codex", env, tmp_path) == ("profile", "high")
    assert modelsel.resolve_default(["codex", "-p", "work", "-c", 'model="cli"', "-m", "explicit",
                                     "-c", 'model_reasoning_effort="xhigh"'], "codex", env, tmp_path) == ("explicit", "xhigh")
    assert modelsel.resolve_default(["codex"], "codex", env, tmp_path) == ("base", "low")


def test_invalid_config_values_are_unknown(tmp_path):
    root = tmp_path / "c"
    root.mkdir()
    (root / "config.toml").write_text('model="bad value"\nmodel_reasoning_effort="urgent"')
    assert modelsel.resolve_default(["codex"], "codex", {"CODEX_HOME": str(root)}, tmp_path) == (None, None)


def test_atomic_override_validation_and_argv_preservation(tmp_path):
    path=tmp_path/"model.json"
    modelsel.save(path, "gpt-5", "high", "codex")
    assert modelsel.load(path, "codex") == {"model":"gpt-5", "effort":"high"}
    args=modelsel.apply_to_argv(["codex", "-p", "work", "-c", "hooks=true", "-m", "old"], "codex", "gpt-5", "high")
    assert args == ["codex", "-p", "work", "-c", "hooks=true", "-m", "gpt-5", "-c", 'model_reasoning_effort="high"']
    path.write_text('{"model":"bad model","effort":"urgent"}')
    assert modelsel.load(path, "codex") is None
    assert modelsel.apply_to_argv(["agent", "--x"], "other", None, None) == ["agent", "--x"]


def test_claude_explicit_and_apply(tmp_path):
    assert modelsel.resolve_default(["claude", "--model", "sonnet", "--effort", "max"], "claude-code", {}, tmp_path) == ("sonnet", "max")
    assert modelsel.apply_to_argv(["claude", "--model", "old", "--setting-sources", "user"], "claude-code", "opus", "high") == ["claude", "--setting-sources", "user", "--model", "opus", "--effort", "high"]


def test_config_cli_forms_and_malformed_profile_are_safe_unknown(tmp_path):
    root = tmp_path / "codex"
    root.mkdir()
    (root / "config.toml").write_text('profiles = "broken"\n')
    env = {"CODEX_HOME": str(root)}
    assert modelsel.resolve_default(["codex", "-p", "work"], "codex", env, tmp_path) == (None, None)
    assert modelsel.resolve_default(["codex", "-c", "model = 'gpt-5'", "--config", "model_reasoning_effort = 'high'"], "codex", env, tmp_path) == ("gpt-5", "high")
    assert modelsel.resolve_default(["claude", "--model=sonnet", "--effort=max"], "claude-code", {}, tmp_path) == ("sonnet", "max")


def test_topic_overrides_are_independent_and_session_marker_is_untouched(tmp_path):
    default = ("gpt-5", "medium")
    one = tmp_path / "one"
    two = tmp_path / "two"
    one.mkdir()
    two.mkdir()
    (one / "session").write_text('{"session_id":"keep"}')
    modelsel.save(one / "model.json", "gpt-6", "high", "codex")
    assert modelsel.selected(one / "model.json", default, "codex") == ("gpt-6", "high")
    assert modelsel.selected(two / "model.json", default, "codex") == default
    assert json.loads((one / "session").read_text()) == {"session_id": "keep"}
    assert (one / "model.json").stat().st_mode & 0o777 == 0o600


def test_apply_preserves_partial_choice_and_removes_equivalent_conflicts():
    codex = ["codex", "-p", "work", "--model=old", "--config", "model = 'older'", "-c", 'model_reasoning_effort="low"', "--full-auto"]
    assert modelsel.apply_to_argv(codex, "codex", "gpt-5", None) == ["codex", "-p", "work", "-c", 'model_reasoning_effort="low"', "--full-auto", "-m", "gpt-5"]
    claude = ["claude", "--model=old", "--effort", "low", "--settings", "x"]
    assert modelsel.apply_to_argv(claude, "claude-code", None, "high") == ["claude", "--model=old", "--settings", "x", "--effort", "high"]
    assert modelsel.apply_to_argv(["custom", "--model", "x"], "custom", "opus", "high") == ["custom", "--model", "x"]


def test_claude_config_switch_does_not_consume_following_model():
    argv = ["claude", "-c", "--model", "sonnet"]
    assert modelsel.resolve_default(argv, "claude-code", {}) == ("sonnet", None)

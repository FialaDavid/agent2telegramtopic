import json

import pytest

from agent2telegramtopic.modelsel import apply_to_argv, load, resolve_default, save


def test_named_profile_without_base_config(tmp_path):
    (tmp_path / "work.config.toml").write_text(
        'model = "o4-mini"\nmodel_reasoning_effort = "persistent"\n'
    )
    assert resolve_default(["--profile", "work"], "codex", {"CODEX_HOME": str(tmp_path)}) == (
        "o4-mini", "persistent"
    )


def test_named_profile_over_legacy_over_base(tmp_path):
    (tmp_path / "config.toml").write_text(
        'model = "base"\nmodel_reasoning_effort = "low"\n'
        '[profiles.work]\nmodel = "legacy"\nmodel_reasoning_effort = "medium"\n'
    )
    (tmp_path / "work.config.toml").write_text('model = "named"\n')
    assert resolve_default(["-p", "work"], "codex", {"CODEX_HOME": str(tmp_path)}) == (
        "named", "medium"
    )


def test_legacy_and_base_fallback_and_malformed_config(tmp_path):
    (tmp_path / "config.toml").write_text(
        'model = "base"\nmodel_reasoning_effort = "high"\n'
        '[profiles.old]\nmodel = "legacy"\n'
    )
    assert resolve_default(["--profile", "old"], "codex", {"CODEX_HOME": str(tmp_path)}) == (
        "legacy", "high"
    )
    (tmp_path / "config.toml").write_text("model = [broken\n")
    assert resolve_default([], "codex", {"CODEX_HOME": str(tmp_path)}) == (None, None)


def test_argv_precedence_including_equals_forms_and_config_override(tmp_path):
    (tmp_path / "config.toml").write_text('model = "base"\nmodel_reasoning_effort = "low"\n')
    env = {"CODEX_HOME": str(tmp_path)}
    assert resolve_default(
        ["-p=work", "--model=cli", "-c=model=\"config\"", "-c", 'model_reasoning_effort="xhigh"'],
        "codex", env,
    ) == ("cli", "xhigh")
    assert resolve_default(["-c=model=\"config\"", "-c=model_reasoning_effort=\"max\""], "codex", env) == (
        "config", "max"
    )
    assert resolve_default(["--config", 'model="long-config"'], "codex", env) == (
        "long-config", "low"
    )
    assert resolve_default(["--config=model=bare-model"], "codex", env) == (
        "bare-model", "low"
    )


def test_profile_path_validation_and_invalid_override(tmp_path):
    (tmp_path / "config.toml").write_text('model = "base"\n')
    assert resolve_default(["--profile", "../escape"], "codex", {"CODEX_HOME": str(tmp_path)}) == (
        "base", None
    )
    override = tmp_path / "override.json"
    override.write_text('{"model":"valid", "effort":"nonsense"}')
    assert load(override, "codex") is None


def test_effort_roundtrip_and_apply_preserves_other_options(tmp_path):
    for effort in ("low", "medium", "high", "xhigh", "max", "ultra", "persistent"):
        # Provider effort sets intentionally vary; each is accepted by one provider.
        provider = "claude-code" if effort == "max" else "codex"
        from agent2telegramtopic.modelsel import save
        path = tmp_path / f"{effort}.json"
        save(path, "o4-mini", effort, provider)
        loaded = load(path, provider)
        assert loaded == {"model": "o4-mini", "effort": effort}
    argv = ["resume", "session-id", "--profile", "work", "-c", "color=\"always\"", "--model", "old"]
    assert apply_to_argv(argv, "codex", "new", "persistent") == [
        "resume", "session-id", "--profile", "work", "-c", 'color="always"',
        "-m", "new", "-c", 'model_reasoning_effort="persistent"',
    ]
    assert apply_to_argv(["--resume", "id", "--effort=max", "--setting", "x"], "claude-code", "m", "high") == [
        "--resume", "id", "--setting", "x", "--model", "m", "--effort", "high"
    ]
    assert apply_to_argv(
        ["-c", "hooks=true", "--config=theme=dark", "--config", 'model="old"',
         "-c", 'model_reasoning_effort="low"'],
        "codex", "new", "high",
    ) == ["-c", "hooks=true", "--config=theme=dark", "-m", "new",
         "-c", 'model_reasoning_effort="high"']
    assert apply_to_argv(["-c", "continue", "-p", "print"], "claude-code", "new", "high") == [
        "-c", "continue", "-p", "print", "--model", "new", "--effort", "high"
    ]


def test_save_rejects_invalid_field_without_changing_existing_file(tmp_path):
    path = tmp_path / "override.json"
    original = '{"model":"previous","effort":"low"}'
    path.write_text(original)
    with pytest.raises(ValueError):
        save(path, "new", "invalid", "codex")
    assert path.read_text() == original


def test_save_rejects_invalid_model_as_a_whole(tmp_path):
    path = tmp_path / "override.json"
    with pytest.raises(ValueError):
        save(path, "bad model", "high", "codex")
    assert not path.exists()

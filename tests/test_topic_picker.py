import json

from agent2telegramtopic.lane import LaneBridge
from agent2telegramtopic.routing import LaneKey
from agent2telegramtopic import modelsel


class Telegram:
    def __init__(self):
        self.sent, self.edits = [], []

    def send_message(self, chat, text, **kwargs):
        self.sent.append(text)

    def send_inline_keyboard(self, chat, text, rows):
        mid = len(self.sent) + 10
        self.sent.append((text, rows))
        return mid

    def edit_clear_keyboard(self, chat, mid, text):
        self.edits.append((mid, text))


class Session:
    def __init__(self): self.agent_alive = True
    def dialog_snapshot(self): return "", True


def make(tmp_path, agent="codex", default=("gpt-old", "medium")):
    tg = Telegram()
    lane = LaneBridge(tg, LaneKey(44, 12), tmp_path / "sent", tmp_path / "queue", agent=agent, session=Session())
    lane.model_path = tmp_path / "model.json"
    lane.model_default = default
    lane.restart_session = lambda: True
    return lane, tg


def click(lane, tg, mid, row=0):
    rows = tg.sent[-1][1]
    return lane.handle_dialog_callback({"data": rows[row][0]["callback_data"],
        "message": {"message_id": mid, "chat": {"id": 44}}})


def catalog(monkeypatch, tmp_path):
    root = tmp_path / "codex"
    root.mkdir()
    (root / "models_cache.json").write_text(json.dumps({"models": [
        {"slug": "gpt-a", "display_name": "GPT A", "visibility": "list",
         "default_reasoning_level": "medium", "supported_reasoning_levels": [{"effort": "low"}, {"effort": "medium"}, {"effort": "xhigh"}]},
        {"slug": "gpt-b", "visibility": "list", "supported_reasoning_levels": [{"effort": "high"}]},
    ]}))
    monkeypatch.setenv("CODEX_HOME", str(root))


def test_codex_picker_catalog_effort_applies_topic_only_and_cancel_is_noop(monkeypatch, tmp_path):
    catalog(monkeypatch, tmp_path)
    lane, tg = make(tmp_path)
    assert lane._handle_command("/model@somebot", 44)
    assert [r[0]["text"] for r in tg.sent[-1][1]][:2] == ["gpt-a", "gpt-b"]
    mid = len(tg.sent) + 9
    click(lane, tg, mid, 0)
    assert "Choose reasoning effort" in tg.sent[-1][0]
    click(lane, tg, mid + 1, 2)
    assert modelsel.load(lane.model_path, "codex") == {"model": "gpt-a", "effort": "xhigh"}

    lane._handle_command("/model", 44)
    mid = len(tg.sent) + 9
    click(lane, tg, mid, len(tg.sent[-1][1]) - 1)
    assert modelsel.load(lane.model_path, "codex") == {"model": "gpt-a", "effort": "xhigh"}


def test_direct_default_and_busy_rollback(monkeypatch, tmp_path):
    catalog(monkeypatch, tmp_path)
    lane, tg = make(tmp_path)
    lane._topic_model_command("model", "gpt-a xhigh", 44)
    assert modelsel.load(lane.model_path, "codex") == {"model": "gpt-a", "effort": "xhigh"}
    lane._turn_active.set()
    lane._topic_model_apply(44, None, None, clear=True)
    assert modelsel.load(lane.model_path, "codex")["model"] == "gpt-a"
    lane._turn_active.clear()
    lane._topic_model_command("model", "default", 44)
    assert modelsel.load(lane.model_path, "codex") is None


def test_focused_idle_allows_selection_and_native_overlay_or_snapshot_error_blocks(monkeypatch, tmp_path):
    catalog(monkeypatch, tmp_path)
    lane, tg = make(tmp_path)
    lane._topic_model_command("model", "gpt-a xhigh", 44)
    assert modelsel.load(lane.model_path, "codex") == {"model": "gpt-a", "effort": "xhigh"}

    for snapshot in (lambda: ("", False), lambda: (_ for _ in ()).throw(RuntimeError("snapshot unavailable"))):
        lane._session.dialog_snapshot = snapshot
        before = modelsel.load(lane.model_path, "codex")
        lane._topic_model_command("model", "gpt-b high", 44)
        assert modelsel.load(lane.model_path, "codex") == before
        assert "busy" in tg.sent[-1]


def test_inherited_effective_choice_does_not_restart(monkeypatch, tmp_path):
    catalog(monkeypatch, tmp_path)
    lane, tg = make(tmp_path, default=("gpt-a", "medium"))
    restarts = []
    lane.restart_session = lambda: restarts.append(True) or True
    lane._topic_model_command("model", "gpt-a medium", 44)
    assert modelsel.load(lane.model_path, "codex") is None
    assert restarts == []
    assert "already active" in tg.sent[-1]


def test_effort_menu_shows_current_effort_model_and_cancel(monkeypatch, tmp_path):
    catalog(monkeypatch, tmp_path)
    lane, tg = make(tmp_path)
    modelsel.save(lane.model_path, "gpt-a", "medium", "codex")
    lane._topic_model_command("effort", "", 44)
    text, rows = tg.sent[-1]
    assert text.startswith("Choose reasoning effort")
    assert [row[0]["text"] for row in rows] == ["low", "✓ medium", "xhigh", "Cancel"]
    assert "gpt-a" in text
    assert all(row[0]["callback_data"].startswith("mdl:") for row in rows)

    lane._topic_model_command("model", "", 44)
    assert "gpt-a / medium" in tg.sent[-1][0]
    assert tg.sent[-1][1][-1][0]["text"] == "Cancel"


def test_stale_menu_callback_is_harmless_and_callback_result_is_toast_or_none(monkeypatch, tmp_path):
    catalog(monkeypatch, tmp_path)
    lane, tg = make(tmp_path)
    lane._topic_model_command("model", "", 44)
    stale_mid = len(tg.sent) + 9
    stale_data = tg.sent[-1][1][0][0]["callback_data"]
    lane._topic_model_command("model", "", 44)
    stale_result = lane.handle_dialog_callback({"data": stale_data,
        "message": {"message_id": stale_mid, "chat": {"id": 44}}})
    assert isinstance(stale_result, str) or stale_result is None
    assert modelsel.load(lane.model_path, "codex") is None
    fresh_mid = len(tg.sent) + 9
    result = click(lane, tg, fresh_mid, len(tg.sent[-1][1]) - 1)
    assert isinstance(result, str) or result is None


def test_default_clears_without_catalog_and_missing_effort_uses_supported_high(monkeypatch, tmp_path):
    root = tmp_path / "empty"
    root.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(root))
    lane, _ = make(tmp_path)
    modelsel.save(lane.model_path, "gpt-a", "xhigh", "codex")
    lane._topic_model_command("model", "default", 44)
    assert modelsel.load(lane.model_path, "codex") is None

    catalog(monkeypatch, tmp_path)
    lane._topic_model_command("model", "gpt-b", 44)
    assert modelsel.load(lane.model_path, "codex") == {"model": "gpt-b", "effort": "high"}


def test_model_choices_are_isolated_between_topics(monkeypatch, tmp_path):
    catalog(monkeypatch, tmp_path)
    first, _ = make(tmp_path / "first")
    second, _ = make(tmp_path / "second")
    first._topic_model_command("model", "gpt-a xhigh", 44)
    second._topic_model_command("model", "gpt-b high", 44)
    assert modelsel.load(first.model_path, "codex") == {"model": "gpt-a", "effort": "xhigh"}
    assert modelsel.load(second.model_path, "codex") == {"model": "gpt-b", "effort": "high"}


def test_restart_failure_restores_previous_override(monkeypatch, tmp_path):
    catalog(monkeypatch, tmp_path)
    lane, tg = make(tmp_path)
    modelsel.save(lane.model_path, "gpt-b", "high", "codex")
    lane.restart_session = lambda: False
    lane._topic_model_command("model", "gpt-a xhigh", 44)
    assert modelsel.load(lane.model_path, "codex") == {"model": "gpt-b", "effort": "high"}
    assert "previous model choice restored" in tg.sent[-1]


def test_unconfigured_managed_command_remains_native_passthrough(tmp_path):
    lane, _ = make(tmp_path, default=(None, None))
    assert not lane._handle_command("/model", 44)


def test_claude_picker_shows_selected_separately_and_invalid_callback_is_stale(tmp_path):
    lane, tg = make(tmp_path, "claude-code", ("sonnet", "high"))
    modelsel.save(lane.model_path, "opus", "xhigh", "claude-code")
    lane._handle_command("/model", 44)
    rows = tg.sent[-1][1]
    assert [r[0]["text"] for r in rows].count("✓ opus") == 1
    mid = len(tg.sent) + 9
    assert lane.handle_dialog_callback({"data": "mdl:forged", "message": {"message_id": mid, "chat": {"id": 44}}})
    click(lane, tg, mid, len(rows) - 1)
    assert modelsel.load(lane.model_path, "claude-code")["model"] == "opus"



def test_terminal_turn_blocks_model_switch(monkeypatch, tmp_path):
    catalog(monkeypatch, tmp_path)
    lane, tg = make(tmp_path)
    lane._transcript = tmp_path / "rollout.jsonl"
    lane._transcript.write_text('{"type":"event_msg","payload":{"type":"task_started"}}\n')
    assert lane._handle_command("/model gpt-a high", 44)
    assert not lane.model_path.exists()
    assert lane._handle_command("/model gpt-a xhigh", 44)
    assert "busy" in tg.sent[-1]
    assert not lane.model_path.exists()


def test_unfinished_claude_subagent_blocks_switch_after_progress_poll(tmp_path):
    lane, tg = make(tmp_path, "claude-code", ("opus", "medium"))
    lane._transcript = tmp_path / "session.jsonl"
    log = tmp_path / "session/subagents/agent-active.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text('{"type":"user","message":{"role":"user","content":"Check this"}}\n')
    lane._poll_subagent_progress()
    lane._handle_command("/model sonnet high", 44)
    assert "busy" in tg.sent[-1]
    assert not lane.model_path.exists()
    with log.open("a") as out:
        out.write('{"type":"assistant","message":{"role":"assistant","stop_reason":"end_turn",'
                  '"content":[{"type":"text","text":"Done"}]}}\n')
    lane._handle_command("/model sonnet high", 44)
    assert modelsel.load(lane.model_path, "claude-code") == {"model": "sonnet", "effort": "high"}


def test_owner_scopes_reset_uses_idle_guard_and_rolls_back_both_files(tmp_path):
    lane, tg = make(tmp_path, "claude-code", ("claude-opus-5-5", "medium"))
    lane.master_choice = lambda: ("claude-opus-5-6", "high")
    lane.master_options = lambda: modelsel.catalog(lane.agent, lane.master_choice()[0])
    lane.set_master_choice = lambda *_: None
    active = tmp_path / "launched_default.json"
    modelsel.save(active, *lane.model_default, lane.agent)
    modelsel.save(lane.model_path, "sonnet", "high", lane.agent)
    lane._handle_command("/model", 44)
    assert "Selected: sonnet / high" in tg.sent[-1][0]
    lane._handle_command("/model default", 44)
    assert "Current default: claude-opus-5-6 / high" in tg.sent[-1][0]
    lane._turn_active.set()
    click(lane, tg, lane._model_menu[0], -2)
    assert "busy" in tg.sent[-1]
    lane._turn_active.clear()
    lane.restart_session = lambda: False
    lane._topic_model_apply(44, None, None, clear=True)
    assert modelsel.load(active, lane.agent)["model"] == "claude-opus-5-5"
    assert lane._selected_model() == ("sonnet", "high")
    lane.restart_session = lambda: True
    lane._topic_model_apply(44, None, None, clear=True)
    assert not lane.model_path.exists()
    assert modelsel.load(active, lane.agent)["model"] == "claude-opus-5-6"

import threading

from agent2telegramtopic import modelsel
from agent2telegramtopic.lane import LaneBridge


class Telegram:
    def __init__(self):
        self.mid = 10
        self.messages = []
        self.rows = None

    def send_inline_keyboard(self, chat, text, rows):
        self.mid += 1
        self.rows = rows
        self.messages.append(text)
        return self.mid

    def edit_clear_keyboard(self, *args):
        pass

    def send_message(self, chat, text, **kwargs):
        self.messages.append(text)


def lane(tmp_path):
    obj = LaneBridge.__new__(LaneBridge)
    obj._internal_lock = threading.RLock()
    obj.key = type("Key", (), {"chat_id": 7})()
    obj.tg = Telegram()
    obj._model_menu = None
    obj.model_path = tmp_path / "model.json"
    obj.agent = "codex"
    obj.model_default = ("gpt-5", "low")
    obj.master = ("gpt-5", "low")
    obj.master_choice = lambda: obj.master
    obj.master_options = lambda: {"gpt-5": ("low", "high"), "gpt-6": ("low", "high")}
    def set_master(model, effort, expected):
        if obj.master != expected:
            raise ValueError("stale")
        obj.master = (model, effort)
        return obj.master
    obj.set_master_choice = set_master
    return obj


def tap(obj, token, *, user=7, chat_type="private", message_id=None):
    return obj._model_callback({"data": token, "from": {"id": user}, "message": {
        "message_id": message_id or obj._model_menu[0], "chat": {"id": 7, "type": chat_type}}})


def token(obj, kind):
    return next(t for t, value in obj._model_menu[1].items() if value[0] == kind)


def token_value(obj, kind, expected):
    return next(t for t, value in obj._model_menu[1].items()
                if value[0] == kind and value[2] == expected)


def test_parent_menu_confirm_changes_only_master(tmp_path):
    obj = lane(tmp_path)
    obj._show_master_menu()
    tap(obj, token_value(obj, "master_model", "gpt-6"))
    tap(obj, token(obj, "master_effort"))
    tap(obj, token(obj, "master_confirm"))
    assert obj.master == ("gpt-6", "low")
    assert "Current topic unchanged." in obj.tg.messages[-1]


def test_parent_cancel_and_invalid_private_or_stale_callbacks(tmp_path):
    obj = lane(tmp_path)
    obj._show_master_menu()
    old_token = token(obj, "master_model")
    assert tap(obj, old_token, user=8) is not None
    assert tap(obj, old_token, chat_type="group") is not None
    tap(obj, token(obj, "cancel"))
    assert obj.master == ("gpt-5", "low")
    obj._show_master_menu()
    tap(obj, token(obj, "master_model"))
    tap(obj, token(obj, "master_effort"))
    obj.master = ("gpt-6", "low")
    assert "changed" in tap(obj, token(obj, "master_confirm"))

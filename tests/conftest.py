import pytest

from agent2telegramtopic.config import CONFIG_ENV


@pytest.fixture(autouse=True)
def default_instance(monkeypatch):
    """--config sets an environment variable; no test may inherit or leak one."""
    monkeypatch.delenv(CONFIG_ENV, raising=False)


@pytest.fixture(autouse=True)
def no_real_tmux_server_at_bridge_start(request, monkeypatch):
    """Bridge start (main) must not launch a real tmux server from unit tests; the one test that checks
    the real server is named test_bridge_start_creates_idle_private_tmux_server."""
    if request.node.name != "test_bridge_start_creates_idle_private_tmux_server":
        from agent2telegramtopic import app
        monkeypatch.setattr(app, "start_private_tmux_server", lambda: None)

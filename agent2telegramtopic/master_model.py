"""One default per bridge, with a saved launch choice for each existing topic."""
from __future__ import annotations

import argparse
import fcntl
import json
import sys
import time

from . import modelsel
from .config import build_config, load_config, state_dir, status_file


def path_for(bot_name):
    return state_dir() / bot_name / "master_model.json"


def fallback(config):
    cmd = config.claude_cmd if config.agent_kind == "claude-code" else config.codex_cmd
    return modelsel.resolve_default(cmd, config.agent_kind)


def get(config):
    return modelsel.selected(path_for(config.bot_name), fallback(config), config.agent_kind)


def options(config):
    return modelsel.catalog(config.agent_kind, fallback(config)[0])


def _parked_topics(bot_name):
    """Before the first change, parked topics follow the profile shown by the bridge."""
    try:
        data = json.loads(status_file(bot_name).read_text("utf-8"))
        if data["bot"] != bot_name or not 0 <= time.time() - data["updated_at"] <= 3 * data["heartbeat_seconds"] + 30:
            return set()
        return {(str(l["chat"]), str(l["thread"])) for l in data["lanes"] if l["alive"] is False}
    except (OSError, KeyError, TypeError, ValueError):
        return set()


def set_choice(config, model, effort, expected):
    """Compare and replace under the same lock for both Telegram and local CLI writers."""
    path = path_for(config.bot_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = get(config)
        if expected != current:
            raise ValueError("stale model choice")
        if effort not in options(config).get(model, ()):
            raise ValueError("invalid model or effort")
        if current == (model, effort):
            return current
        # Older topics may predate launch snapshots. Preserve their inherited choice
        # before publishing the replacement. Never modify a topic's manual model.json.
        parked = _parked_topics(config.bot_name) if not path.exists() else set()
        for directory in (path.parent / "lanes").glob("*/*"):
            active = directory / "launched_default.json"
            if (directory.is_dir() and not directory.is_symlink() and not directory.parent.is_symlink()
                    and (not active.exists() or (directory.parent.name, directory.name) in parked)):
                modelsel.save(active, *current, config.agent_kind)
        modelsel.save(path, model, effort, config.agent_kind)
        return model, effort


def cli(argv):
    parser = argparse.ArgumentParser(prog="agent2telegramtopic model-default")
    parser.add_argument("--model", required=True)
    parser.add_argument("--effort", required=True)
    parser.add_argument("--expected-model", required=True)
    parser.add_argument("--expected-effort", required=True)
    args = parser.parse_args(argv)
    try:
        config = build_config(load_config(), keychain_secrets=False)
        expected = (args.expected_model or None, args.expected_effort or None)
        selected = set_choice(config, args.model, args.effort, expected)
    except (ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps({"model": selected[0], "effort": selected[1]}))
    return 0

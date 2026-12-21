"""Validated topic-local model and effort selection."""
from __future__ import annotations

import json
import os
import re
import tempfile
import tomllib
from pathlib import Path

_IDENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-\[\]]{0,79}$")
_PROFILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_EFFORTS = {"codex": {"minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"},
            "claude-code": {"low", "medium", "high", "xhigh", "max"}}


def _valid(model, effort, provider):
    model = model if isinstance(model, str) and _IDENT.fullmatch(model) else None
    efforts = _EFFORTS.get(provider)
    effort = effort if isinstance(effort, str) and efforts and effort in efforts else None
    return model, effort


def _toml_value(raw):
    raw = raw.strip()
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]*", raw):
        return raw
    try:
        value = tomllib.loads("value = " + raw)["value"]
        return value if isinstance(value, str) else None
    except (ValueError, tomllib.TOMLDecodeError):
        return None


def _cli_flags(argv, provider):
    names = {"--model": "model"}
    if provider == "codex":
        names.update({"-m": "model", "-p": "profile", "--profile": "profile"})
    elif provider == "claude-code":
        names["--effort"] = "effort"
    i = 0
    while i < len(argv):
        arg = argv[i]
        key, separator, value = arg.partition("=")
        if key in names:
            if separator:
                yield names[key], value, i, i + 1
            elif i + 1 < len(argv):
                yield names[key], argv[i + 1], i, i + 2
                i += 1
        elif provider == "codex" and key in ("-c", "--config"):
            if separator:
                yield "config", value, i, i + 1
            elif i + 1 < len(argv):
                yield "config", argv[i + 1], i, i + 2
                i += 1
        i += 1


def _config_pair(item):
    if "=" not in item:
        return None, None
    key, raw = item.split("=", 1)
    key = key.strip()
    if key not in ("model", "model_reasoning_effort"):
        return None, None
    return key, _toml_value(raw)


def _read_toml(path):
    try:
        value = tomllib.loads(path.read_text("utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _config_selection(data):
    if not isinstance(data, dict):
        return {}
    profiles = data.get("profiles", {})
    return profiles if isinstance(profiles, dict) else {}


def resolve_default(argv, provider, env=None, home=None):
    env = os.environ if env is None else env
    home = Path(home or env.get("HOME") or Path.home())
    model = effort = None
    config_model = config_effort = None
    profile = None
    for kind, value, _, _ in _cli_flags(argv, provider):
        if kind == "model":
            model = value
        elif kind == "effort":
            effort = value
        elif kind == "profile":
            profile = value
        else:
            key, parsed = _config_pair(value)
            if key == "model":
                config_model = parsed
            if key == "model_reasoning_effort":
                config_effort = parsed
    if provider == "codex":
        root = Path(env.get("CODEX_HOME") or home / ".codex")
        base = _read_toml(root / "config.toml")
        legacy = _config_selection(base).get(profile, {}) if profile and _PROFILE.fullmatch(profile) else {}
        named = _read_toml(root / f"{profile}.config.toml") if profile and _PROFILE.fullmatch(profile) else {}
        default_model = default_effort = None
        for source in (named, legacy, base):
            if not isinstance(source, dict):
                continue
            default_model = default_model or source.get("model")
            default_effort = default_effort or source.get("model_reasoning_effort")
        model = model or config_model or default_model
        effort = effort or config_effort or default_effort
    return _valid(model, effort, provider)


def load(path, provider, *, snapshot=False):
    try:
        data = json.loads(Path(path).read_text("utf-8"))
        if not isinstance(data, dict):
            return None
        raw_model, raw_effort = data.get("model"), data.get("effort")
        model, effort = _valid(raw_model, raw_effort, provider)
        if (raw_model is not None and model is None) or (raw_effort is not None and effort is None):
            return None
        # A recorded launch with no explicit flags means "use the client default".
        if model or effort or (snapshot and "model" in data and "effort" in data):
            return {"model": model, "effort": effort}
        return None
    except (OSError, ValueError, TypeError):
        return None


def save(path, model, effort, provider):
    valid_model, valid_effort = _valid(model, effort, provider)
    if (model is not None and valid_model is None) or (effort is not None and valid_effort is None):
        raise ValueError("invalid model or effort")
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=target.parent,
                                         prefix=target.name + ".", delete=False) as f:
            tmp_path = Path(f.name)
            json.dump({"model": valid_model, "effort": valid_effort}, f)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except FileNotFoundError:
                pass


def clear(path):
    Path(path).unlink(missing_ok=True)


def launched(path, default, provider):
    """Keep the original launch pair intact, including an unspecified model or effort."""
    pair = load(path, provider, snapshot=True)
    return (pair["model"], pair["effort"]) if pair else default


def selected(path, default, provider):
    override = load(path, provider)
    default_model, default_effort = default
    if not override:
        return default_model, default_effort
    return override["model"] or default_model, override["effort"] or default_effort


def apply_to_argv(argv, provider, model, effort):
    valid_model, valid_effort = _valid(model, effort, provider)
    if (model is not None and valid_model is None) or (effort is not None and valid_effort is None):
        return list(argv)
    model, effort = valid_model, valid_effort
    if provider not in _EFFORTS or (model is None and effort is None):
        return list(argv)
    result = []
    removals = {}
    for kind, value, start, end in _cli_flags(argv, provider):
        if provider == "codex" and kind == "model" and model is not None:
            removals[start] = end
        elif provider == "claude-code" and (
            (kind == "model" and model is not None)
            or (kind == "effort" and effort is not None)
        ):
            removals[start] = end
        elif provider == "codex" and kind == "config":
            key, _ = _config_pair(value)
            if (key == "model" and model is not None) or (
                key == "model_reasoning_effort" and effort is not None
            ):
                removals[start] = end
    i = 0
    while i < len(argv):
        if i in removals:
            i = removals[i]
            continue
        result.append(argv[i])
        i += 1
    if provider == "codex":
        if model:
            result += ["-m", model]
        if effort:
            result += ["-c", f'model_reasoning_effort="{effort}"']
    else:
        if model:
            result += ["--model", model]
        if effort:
            result += ["--effort", effort]
    return result


def catalog(provider, default_model):
    """Available model IDs and their supported efforts for the local picker."""
    if provider == "claude-code":
        models = (default_model, "claude-opus-5-6", "claude-sonnet-5-6", "claude-opus-5-5",
                  "opus", "sonnet", "haiku", "fable")
        return dict.fromkeys(filter(None, models), ("low", "medium", "high", "xhigh", "max"))
    root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        data = json.loads((root / "models_cache.json").read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        return {}
    choices = {}
    for item in data["models"]:
        if not isinstance(item, dict) or item.get("visibility") != "list":
            continue
        model, _ = _valid(item.get("slug"), None, provider)
        levels = item.get("supported_reasoning_levels")
        if not model or not isinstance(levels, list):
            continue
        efforts = [level.get("effort") for level in levels if isinstance(level, dict)]
        efforts = [e for e in efforts if isinstance(e, str) and e in _EFFORTS[provider]]
        if efforts:
            choices[model] = tuple(dict.fromkeys(efforts))
    return choices

# Ported from agent2telegram attach.py (MIT)
"""Runnable Telegram bridge for a single bot."""

import argparse
from dataclasses import replace
from datetime import datetime, timezone
import logging
import json
import os
import sys
import threading
import time
from pathlib import Path

from agent2telegramtopic import archive, master_model, modelsel, redaction, transcript
from agent2telegramtopic import lane as lane_module
from agent2telegramtopic.config import (CONFIG_ENV, Config, app_dir, bot_token, build_config, config_file, hooks_settings_file,
                                 is_default_instance, lane_path, lane_state_file, load_config,
                                 lanes_root, state_db_path, status_file, write_hooks_settings)
from agent2telegramtopic.lane import BOT_COMMANDS, LaneBridge
from agent2telegramtopic.multiplexer import Multiplexer
from agent2telegramtopic.lock import AlreadyRunning, lock_file, single_instance_lock
from agent2telegramtopic.state import Lane, LaneStore
from agent2telegramtopic.status import StatusWriter
from agent2telegramtopic.telegram import TelegramClient
from agent2telegramtopic.tmux import launch_argv, session_name
from agent2telegramtopic.session import TmuxSession
import uuid
import shutil
import subprocess

CLOSE_COMPACTION_TIMEOUT = 300
log = logging.getLogger("agent2telegramtopic.app")


def _expected_agent_commands(config: Config) -> list[str]:
    """Return unique executable basenames used to recognize the configured agent TUI."""
    command = config.claude_cmd if config.agent_kind == "claude-code" else config.codex_cmd
    seen = set()
    expected = []
    agent = "claude" if config.agent_kind == "claude-code" else "codex"
    for executable in (*command[:1], agent):
        name = Path(str(executable)).name
        if name and name not in seen:
            seen.add(name)
            expected.append(name)
    return expected


def use_private_tmux() -> None:
    """Run agent sessions in this instance's own tmux server. tmux ignores a TMUX_TMPDIR that does not
    exist and silently uses the shared /tmp server, so the directory is created here."""
    tmux_dir = app_dir() / "tmux"
    tmux_dir.mkdir(parents=True, exist_ok=True)
    os.environ["TMUX_TMPDIR"] = str(tmux_dir)


def start_private_tmux_server() -> None:
    """Start the private tmux server at bridge start and keep it alive without sessions, so tools that
    run in its context (permission probes after a reboot) work before the first Telegram message."""
    if shutil.which("tmux") is None:
        return
    env = os.environ.copy()
    env.pop("TMUX", None)
    try:
        subprocess.run(
            ["tmux", "start-server", ";", "set-option", "-g", "exit-empty", "off"],
            env=env,
            check=True,
            timeout=10,
            capture_output=True,
            text=True,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        log.warning("Could not start private tmux server: %s", exc)


def _lane_command(argv: list[str]) -> list[str]:
    """Start the agent so that CLI calls it makes (topic-edit) find this bot's config, not the default."""
    if is_default_instance():
        return argv
    return ["env", f"{CONFIG_ENV}={config_file()}", *argv]


def build_app(config: Config, token: str, root: str) -> Multiplexer:
    client = TelegramClient(token)
    state_dir = state_db_path(config.bot_name).parent / config.bot_name
    lane_store = LaneStore(state_db_path(config.bot_name))
    multiplexer_ref = {}

    def make_bridge(key):
        # Delta (9.9): construct the agent session with this LaneKey's final paths.
        cwd = lane_path(root, key.chat_id, key.thread_id)
        state = lane_state_file(config.bot_name, key.chat_id, key.thread_id, "sent").parent
        cwd.mkdir(parents=True, exist_ok=True)
        state.mkdir(parents=True, exist_ok=True)
        # Delta (9.8): topic names are not stored in v0.4; use the specified thread label.
        tmux_name = session_name(
            config.agent_kind, f"topic {key.thread_id}", key.thread_id, key.chat_id,
        )
        marker_path = lane_state_file(config.bot_name, key.chat_id, key.thread_id, "session")
        try:
            marker = json.loads(marker_path.read_text("utf-8"))
            known_session_id = marker.get("session_id", "")
        except (OSError, ValueError, AttributeError):
            marker = {}
            known_session_id = ""
        if known_session_id and known_session_id == transcript.reset_session_id(marker_path):
            known_session_id = ""
        # Delta (9.8): Codex resumes only an identity recorded in this lane's marker.
        session_id = (known_session_id or str(uuid.uuid4())) if config.agent_kind == "claude-code" else known_session_id
        # Delta (10b): a bridge always has a durable slot record before its worker
        # can report compaction or parking state.
        existing = lane_store.get(key)
        lane_store.upsert(Lane(
            key.chat_id, key.thread_id,
            existing.name if existing is not None else f"topic {key.thread_id}",
            config.agent_kind, session_id,
            existing.status if existing is not None else "parked",
            existing.busy if existing is not None else False,
            existing.last_activity if existing is not None else time.time(),
            existing.last_compact if existing is not None else None,
            existing.ctx_tokens if existing is not None else 0,
            existing.last_keepalive if existing is not None else None,
            existing.last_handoff if existing is not None else None,
            existing.handoff_attempt if existing is not None else None,
            existing.handoff_pending if existing is not None else False,
            existing.handoff_phase if existing is not None else None,
            existing.user_turn_since_reset if existing is not None else False,
        ))
        resume = bool(known_session_id)
        base_cmd = config.claude_cmd if config.agent_kind == "claude-code" else config.codex_cmd
        argv = launch_argv(config.agent_kind, session_id, resume, base_cmd,
                           settings_path=config.hooks_settings_path, cwd=str(cwd))
        # Delta (9.13): tag user turns so LaneBridge can recognize Telegram origins after restart.
        signal_file = lane_state_file(config.bot_name, key.chat_id, key.thread_id, "turn_end")
        bridge_ref = {}
        def park_timed_out_lane(parked_key):
            # Keep the durable runtime state aligned with the killed session. The next
            # routed update will construct a new bridge and resume from the lane marker.
            current = lane_store.get(parked_key)
            bridge = bridge_ref.get("bridge")
            pending = False
            if bridge is not None:
                try:
                    inbox = bridge._ensure_inbox()
                    pending = inbox is not None and bool(inbox.pending())
                except Exception:
                    pending = False
            if current is not None:
                lane_store.upsert(replace(current, status="waiting" if pending else "parked", busy=False))
            else:
                lane_store.upsert(Lane(
                    parked_key.chat_id, parked_key.thread_id, f"topic {parked_key.thread_id}",
                    config.agent_kind, session_id, "waiting" if pending else "parked", False, time.time(), None, 0,
                ))
            mux = multiplexer_ref.get("mux")
            if mux is not None:
                mux._retire_parked_lane(parked_key)
                mux._slot_wakeup.set()

        bridge = LaneBridge(
            client, key, lane_state_file(config.bot_name, key.chat_id, key.thread_id, "sent"),
            lane_state_file(config.bot_name, key.chat_id, key.thread_id, "outbox"),
            agent=config.agent_kind, lane_cwd=cwd,
            session_marker=marker_path,
            # Delta (9.12): provide the chosen Claude identity before the first Stop hook.
            session_id=session_id,
            tmux_session=tmux_name, session=None, lane_store=lane_store,
            on_parked=park_timed_out_lane,
            config=config,
        )
        bridge.new_claude_session = config.agent_kind == "claude-code" and not resume
        bridge.master_choice = lambda: master_model.get(config)
        if config.allowed_users == {key.chat_id}:
            bridge.master_options = lambda: master_model.options(config)
            bridge.set_master_choice = lambda model, effort, expected: master_model.set_choice(
                config, model, effort, expected)

        def session_alive():
            if shutil.which("tmux") is None:
                return False
            return subprocess.run(["tmux", "has-session", "-t", tmux_name],
                                  capture_output=True).returncode == 0
        def activate_session():
            # Reattaching to a live TUI does not apply the new launch arguments.
            master = bridge.master_choice()
            active = state / "launched_default.json"
            override = master_model.path_for(config.bot_name).exists()
            inherited = modelsel.launched(active, master, config.agent_kind) if override else master
            selected = modelsel.selected(bridge.model_path, inherited, config.agent_kind)
            command = modelsel.apply_to_argv(argv, config.agent_kind, *selected)
            bridge._session = TmuxSession(_lane_command(command), cwd=cwd,
                name=tmux_name, origin_prefix="[TG] ", signal_file=signal_file,
                expected_agent_commands=_expected_agent_commands(config))
            bridge.model_default = inherited
            if getattr(bridge._session, "created", False) is True:
                try:
                    modelsel.save(active, *inherited, config.agent_kind)
                except OSError:
                    log.warning("Could not record launch default for %s", key)
            else:
                bridge.model_default = modelsel.launched(active, master, config.agent_kind)
        bridge._session_alive = session_alive
        bridge._activate_session = activate_session
        def close_lane(close_key, fresh=False):
            if close_key != key:
                return
            def park_after_command():
                def notify(text):
                    # The topic may already be deleted in Telegram; closing must not depend on it.
                    try:
                        bridge.tg.send_message(key.chat_id, text)
                    except Exception:
                        log.warning("could not send close notice for %s", key, exc_info=True)
                bridge._closing = True
                log.info("close %s started", key)
                # The /close command itself is still owned by the inbound worker.
                # Wait for only that in-flight command; queued updates stay durable
                # for the resumed lane.
                while bridge._inbound_processing.is_set() and not mux._stop.wait(0.01):
                    continue
                while bridge._turn_active.is_set() and not mux._stop.wait(0.1):
                    continue
                session_obj = bridge._session

                def session_alive():
                    alive = getattr(session_obj, "alive", False)
                    return bool(alive() if callable(alive) else alive)

                summary, summary_error = None, None
                if session_obj is not None and session_alive():
                    # Never block closing on the summary: any failure archives it as null.
                    event = bridge.summarize_internal()
                    if event is None:
                        summary_error = "the agent was busy"
                    elif not event.wait(lane_module.INTERNAL_COMMAND_TIMEOUT + 30) or bridge._internal_timed_out:
                        summary_error = "the summary turn timed out"
                    elif bridge._summary_error:
                        summary_error = bridge._summary_error
                    elif not bridge._summary_text:
                        summary_error = "the agent returned no summary"
                    else:
                        summary = bridge._summary_text
                log.info("close %s summary result: %s", key,
                         "ok" if summary is not None else f"error: {summary_error or 'skipped'}")
                if bridge._internal_timed_out and session_obj is not None and session_alive():
                    bridge._closing = False
                    lane_store.set_status(key, "live")
                    lane_store.set_busy(key, False)
                    log.info("close %s final status: live", key)
                    notify("⚠️ Couldn't close this topic's session. Try again.")
                    return
                if session_obj is not None:
                    if fresh or not session_alive() or lane_store.get(key).ctx_tokens < config.compact_min_tokens:
                        log.info("close %s compaction: skipped", key)
                    else:
                        event = bridge.compact_internal()
                        if event is None:
                            log.warning("close %s compaction could not start; continuing", key)
                            log.info("close %s compaction: failed-continuing", key)
                        elif not event.wait(CLOSE_COMPACTION_TIMEOUT) or bridge._internal_timed_out:
                            log.warning("close %s compaction did not complete; continuing", key)
                            log.info("close %s compaction: failed-continuing", key)
                        else:
                            log.info("close %s compaction: done", key)
                    if not fresh:
                        try:
                            session_obj.close()
                            log.info("close %s session close result: ok", key)
                        except Exception:
                            log.exception("could not close lane %s", key)
                            log.info("close %s session close result: error", key)
                        if session_alive():
                            bridge._closing = False
                            lane_store.set_status(key, "live")
                            lane_store.set_busy(key, False)
                            log.info("close %s final status: live", key)
                            notify("⚠️ Couldn't close this topic's session. Try again.")
                            return
                else:
                    log.info("close %s compaction: skipped", key)
                    log.info("close %s session close result: skipped", key)
                try:
                    lane_row = lane_store.get(key)
                    transcript_path = bridge._transcript if bridge._transcript and bridge._transcript.exists() else None
                    archive_path = archive.write_archive(state_dir / "archive", {
                        "bot": config.bot_name, "chat": key.chat_id, "thread": key.thread_id,
                        "title": lane_store.topic_titles().get(key),
                        "agent": config.agent_kind,
                        "session_id": bridge.session_id or lane_row.session_id,
                        "created_at": archive.transcript_created_at(transcript_path),
                        "closed_at": archive.iso_utc(datetime.now(timezone.utc)),
                        "transcript": str(transcript_path.resolve()) if transcript_path else None,
                        "summary": summary, "summary_error": summary_error,
                    })
                except Exception:
                    log.exception("could not write the archive record for %s", key)
                    log.info("close %s archive exception", key)
                    if fresh:
                        bridge._closing = False
                        lane_store.set_status(key, "live")
                        lane_store.set_busy(key, False)
                        log.info("close %s final status: live", key)
                        notify("⚠️ Couldn't close this topic's session. Try again.")
                        return
                    lane_store.set_status(key, "parked")
                    lane_store.set_busy(key, False)
                    mux._retire_parked_lane(key, bridge)
                    bridge.stop()
                    notify("⚠️ Couldn't close this topic's session. Try again.")
                    log.info("close %s final status: parked", key)
                    return
                log.info("close %s archive written: %s", key, archive_path)
                if fresh and not session_alive():
                    # The summary attempt ended with the session killed and this bridge stopped.
                    # Retire it, so the next message starts a new session with a clean context.
                    bridge._record_reset(bridge._reset_session_id())
                    bridge._clear_handoff_pending()
                    lane_store.set_user_turn_since_reset(key, False)
                    with mux._lane_lock:
                        bridge._closing = False
                        bridge.stop()
                        park_timed_out_lane(key)
                    log.info("close %s final status: %s (renewed)", key, lane_store.get(key).status)
                    notify("🗄️ Previous conversation archived (no summary). "
                           "Your next message starts a new one.")
                    return
                if fresh:
                    bridge._closing = False
                    lane_store.set_status(key, "live")
                    lane_store.set_busy(key, False)
                    log.info("close %s final status: live (renewed)", key)
                    bridge._cmd_new(key.chat_id, archive_prefix="🗄️ Previous conversation archived (summary saved).")
                    return
                with mux._lane_lock:
                    try:
                        inbox = bridge._ensure_inbox()
                        pending = inbox is not None and bool(inbox.pending())
                    except Exception:
                        pending = False
                    # Routing reserves before taking this lock, so the final snapshot
                    # sees every earlier reservation; later routes revalidate ownership.
                    lane_store.set_status(key, "waiting" if pending else "archived")
                    lane_store.set_busy(key, False)
                    mux._retire_parked_lane(key, bridge)
                    bridge.stop()
                mux._slot_wakeup.set()
                if pending:
                    notify("🗄️ Archived. You can delete this topic; writing here again resumes the session.")
                else:
                    try:
                        bridge.tg.client.delete_forum_topic(key.chat_id, key.thread_id)
                    except Exception:
                        log.warning("could not delete Telegram topic for %s", key, exc_info=True)
                        notify("🗄️ Archived. You can delete this topic; writing here again resumes the session.")
                log.info("close %s final status: %s", key, "waiting" if pending else "archived")
            threading.Thread(target=park_after_command, daemon=True).start()
        bridge._on_close = close_lane
        bridge._on_renew = lambda renew_key: close_lane(renew_key, fresh=True)
        bridge_ref["bridge"] = bridge
        return bridge

    mux = Multiplexer(client, config.allowed_users, state_dir, make_bridge,
                      lane_states_root=state_db_path(config.bot_name).parent / config.bot_name / "lanes",
                      lane_store=lane_store, max_live=config.max_live_lanes,
                      compact_min_tokens=config.compact_min_tokens,
                      idle_minutes=config.idle_compact_minutes,
                      idle_compact_enabled=not any((config.keepalive_minutes, config.handoff_idle_hours,
                                                    config.handoff_ctx_tokens)),
                      keepalive_minutes=config.keepalive_minutes,
                      handoff_idle_hours=config.handoff_idle_hours,
                      handoff_ctx_tokens=config.handoff_ctx_tokens)
    multiplexer_ref["mux"] = mux
    mux.status_writer = StatusWriter(status_file(config.bot_name), config, config_file(), lane_store, root)
    return mux


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="agent2telegramtopic run")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)
    level = getattr(logging, args.log_level.upper(), None)
    if not isinstance(level, int):
        parser.error("invalid --log-level")
    logging.basicConfig(level=level, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    redaction.install_log_redaction()
    log = logging.getLogger("agent2telegramtopic.app")
    try:
        try:
            raw = load_config()
        except ValueError as exc:
            log.error("%s", exc)
            return 2
        try:
            config = build_config(raw)
            token = bot_token(raw)
        except ValueError as exc:
            log.error("%s", exc)
            return 2
        use_private_tmux()
        start_private_tmux_server()
        bot = config.bot_name
        with single_instance_lock(lock_file(bot)):
            if raw.get("workdir"):
                selected_cwd = Path(raw["workdir"]).expanduser()
            else:
                selected_cwd = lanes_root(bot)
            selected_cwd.mkdir(parents=True, exist_ok=True)
            settings_path = hooks_settings_file(bot)
            write_hooks_settings(settings_path, sys.executable, bot, selected_cwd.resolve())
            config = replace(config, hooks_settings_path=str(settings_path))
            root = str(selected_cwd.resolve())
            app = build_app(config, token, root)
            app.client.set_my_commands(BOT_COMMANDS)
            app.bot_id = int(token.split(":", 1)[0])
            me = app.client.get_me()
            if me.get("has_topics_enabled") is not True:
                log.warning("Bot topics are not enabled (Threaded Mode); starting anyway, "
                            "the first message will tell the user how to turn them on")
                app.topics_enabled = False
            real = me.get("username")
            if real and real.lower() != config.bot_name.lower():
                log.warning("config bot_username %r differs from the Telegram bot @%s; "
                            "the service name and state directory follow the config value",
                            config.bot_name, real)
            log.info("started @%s (agent %s, config %s, lanes under %s)",
                     config.bot_name, config.agent_kind, config_file(), root)
            app.run_forever()
            return 0
    except AlreadyRunning:
        log.error("agent2telegramtopic is already running (lock %s)", lock_file(bot))
        return 3
    except KeyboardInterrupt:
        return 0
    except Exception:
        log.exception("Could not start agent2telegramtopic")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

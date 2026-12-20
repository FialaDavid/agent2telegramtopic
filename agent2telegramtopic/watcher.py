"""Nonblocking idle lane compaction scheduling."""

import logging
import time
from typing import Callable

from agent2telegramtopic.policy import auto_handoff_due, keepalive_due, needs_compact
from agent2telegramtopic.routing import LaneKey
from agent2telegramtopic.state import LaneStore
from agent2telegramtopic.transcript import codex_turn_open


def _turn_in_progress(lane, bridge) -> bool:
    active = getattr(bridge, "_turn_active", None)
    return (lane.busy or (active is not None and active.is_set())
            or getattr(bridge, "_internal_turn", False)
            or getattr(bridge, "_closing", False))


def _idle_blocked(lane, bridge) -> bool:
    return (_turn_in_progress(lane, bridge)
            or getattr(bridge, "_stall_armed", False)
            or getattr(bridge, "_dialog", None) is not None)


class IdleWatcher:
    def __init__(self, store: LaneStore, lane_provider: Callable[[LaneKey], object],
                 ctx_reader: Callable[[object], int | None], *, idle_minutes: int = 45,
                 min_tokens: int = 30000, enabled: bool = True, clock: Callable[[], float] = time.time,
                 log: logging.Logger | None = None, keepalive_minutes: int = 0,
                 handoff_idle_hours: float = 0, handoff_ctx_tokens: int = 0,
                 owned_live: Callable[[LaneKey, object], bool] | None = None):
        self.store = store
        self.lane_provider = lane_provider
        self.ctx_reader = ctx_reader
        self.idle_minutes = idle_minutes
        self.min_tokens = min_tokens
        self.enabled = enabled
        self.keepalive_minutes = keepalive_minutes
        self.handoff_idle_hours = handoff_idle_hours
        self.handoff_ctx_tokens = handoff_ctx_tokens
        self.owned_live = owned_live
        self.clock = clock
        self.log = log or logging.getLogger("agent2telegramtopic.watcher")

    def tick(self) -> list[LaneKey]:
        compacted = []
        for lane in self.store.list_live():
            key = LaneKey(lane.chat_id, lane.thread_id)
            bridge = self.lane_provider(key)
            if bridge is None:
                continue
            if _turn_in_progress(lane, bridge):
                continue
            try:
                ctx = self.ctx_reader(bridge)
            except Exception:
                ctx = None
            if ctx is None:
                self.log.debug("Idle compaction skipped for lane %s: context tokens unknown", key)
            elif ctx != lane.ctx_tokens:
                self.store.set_ctx_tokens(key, ctx)
                lane.ctx_tokens = ctx
            # Keep the context snapshot fresh even when only legacy idle
            # compaction is disabled by the keepalive/handoff settings.
            if not self.enabled:
                compact_due = False
            else:
                compact_due = (ctx is not None and needs_compact(
                    lane, self.clock(), self.idle_minutes * 60, self.min_tokens))

            if self.keepalive_minutes > 0 or self.handoff_idle_hours > 0 or self.handoff_ctx_tokens > 0:
                lock = getattr(bridge, "_internal_lock", None)
                if lock is not None:
                    try:
                        with lock:
                            current = self.store.get(key)
                            inbox = bridge._ensure_inbox() if callable(getattr(bridge, "_ensure_inbox", None)) else None
                            pending = bool(inbox and inbox.pending())
                            owned = self.owned_live is not None and self.owned_live(key, bridge)
                            blocked = (current is None or current.status != "live" or not owned
                                       or _idle_blocked(current, bridge) or pending)
                            transcript_path = getattr(bridge, "_transcript", None)
                            blocked = (blocked or (
                                getattr(bridge, "agent", None) == "codex"
                                and transcript_path is not None
                                and transcript_path.exists()
                                and codex_turn_open(transcript_path)
                            ))
                            if (not blocked and auto_handoff_due(self.clock(), current.last_activity,
                                    ctx, current.handoff_attempt, current.handoff_phase,
                                    self.min_tokens, self.handoff_idle_hours,
                                    self.handoff_ctx_tokens, self.idle_minutes,
                                    current.user_turn_since_reset)):
                                self.store.set_handoff_attempt(key, current.last_activity)
                                bridge._start_handoff(compact_fallback_min=self.min_tokens)
                            elif (not blocked and keepalive_due(self.clock(), current.last_activity,
                                    current.last_keepalive, current.last_handoff,
                                    self.keepalive_minutes, current.handoff_phase,
                                    current.user_turn_since_reset)):
                                bridge.keepalive_internal()
                    except Exception:
                        self.log.exception("Could not start keepalive or handoff for lane %s", key)
            if not compact_due:
                continue

            before = ctx
            # Serialize the final eligibility check and reservation with /close. The
            # close handler sets _closing under this same lock before it starts parking.
            lock = getattr(bridge, "_internal_lock", None)
            if lock is None:
                continue
            try:
                with lock:
                    # The lane may have finished a user turn after the initial
                    # scan. Its completion updates last_activity; evaluate that
                    # persisted state again while holding the submission lock.
                    current = self.store.get(key)
                    if (current is None
                            or not needs_compact(current, self.clock(),
                                                 self.idle_minutes * 60, self.min_tokens)
                            or _turn_in_progress(current, bridge)):
                        continue
                    done = bridge.compact_internal()
            except Exception:
                self.log.exception("Could not start idle compaction for lane %s", key)
                continue
            if done is None:
                continue
            # Completion owns the persisted last_compact marker. Reserving it here would
            # suppress retries after submission failures/timeouts and could overwrite the
            # completed context count if the turn finishes quickly.
            self.log.info("Started idle compaction for lane %s (%s): before=%s after=pending",
                          key, current.name, before)
            compacted.append(key)
        return compacted

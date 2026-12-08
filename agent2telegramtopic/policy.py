"""Pure lane scheduling and compaction decisions."""

from typing import Literal
import math

from agent2telegramtopic.state import Lane


def choose_eviction(live: list[Lane], max_live: int) -> Lane | None | Literal["queue"]:
    if len(live) < max_live:
        return None
    idle = [lane for lane in live if not lane.busy]
    if not idle:
        return "queue"
    return min(idle, key=lambda lane: lane.last_activity)


def needs_compact(lane: Lane, now: float, idle_seconds: float, min_tokens: int) -> bool:
    return (
        lane.status == "live"
        and not lane.busy
        and now - lane.last_activity >= idle_seconds
        and lane.ctx_tokens >= min_tokens
        and (lane.last_compact is None or lane.last_compact < lane.last_activity)
    )


def should_compact_before_park(lane: Lane, min_tokens: int) -> bool:
    return lane.ctx_tokens >= min_tokens


def keepalive_due(now: float, last_activity: float, last_keepalive: float | None,
                  last_handoff: float | None, keepalive_minutes: int,
                  handoff_phase: str | None, user_turn_since_reset: bool = True) -> bool:
    if keepalive_minutes <= 0 or handoff_phase is not None or not user_turn_since_reset:
        return False
    if last_handoff is not None and last_handoff >= last_activity:
        return False
    last_idle_marker = max(last_activity, last_keepalive if last_keepalive is not None else -math.inf)
    return now - last_idle_marker >= keepalive_minutes * 60


def handoff_eligible(ctx: int | None, handoff_attempt: float | None,
                     last_activity: float, handoff_phase: str | None,
                     compact_min_tokens: int) -> bool:
    return (handoff_phase is None and ctx is not None and ctx >= compact_min_tokens
            and handoff_attempt != last_activity)


def auto_handoff_due(now: float, last_activity: float, ctx: int | None,
                     handoff_attempt: float | None, handoff_phase: str | None,
                     compact_min_tokens: int, handoff_idle_hours: float,
                     handoff_ctx_tokens: int, idle_compact_minutes: int,
                     user_turn_since_reset: bool = True) -> bool:
    if not user_turn_since_reset:
        return False
    if not handoff_eligible(ctx, handoff_attempt, last_activity,
                            handoff_phase, compact_min_tokens):
        return False
    idle = now - last_activity
    return ((handoff_idle_hours > 0 and idle >= handoff_idle_hours * 3600)
            or (handoff_ctx_tokens > 0 and ctx >= handoff_ctx_tokens
                and idle >= idle_compact_minutes * 60))


def early_warning(ctx: int | None, handoff_ctx_tokens: int,
                  armed: bool) -> Literal["warn", "rearm"] | None:
    if handoff_ctx_tokens <= 0 or ctx is None:
        return None
    if ctx * 5 >= handoff_ctx_tokens * 4 and armed:
        return "warn"
    if ctx * 5 < handoff_ctx_tokens * 4 and not armed:
        return "rearm"
    return None

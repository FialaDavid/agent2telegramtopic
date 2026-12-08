from agent2telegramtopic.policy import (auto_handoff_due, choose_eviction, early_warning, keepalive_due,
                                        needs_compact, should_compact_before_park)
from agent2telegramtopic.config import Config
from agent2telegramtopic.state import Lane


DEFAULTS = Config(bot_name="test", agent_kind="codex", allowed_users=frozenset({9}))
IDLE_SECONDS = DEFAULTS.idle_compact_minutes * 60
MIN_TOKENS = DEFAULTS.compact_min_tokens
MAX_LIVE = DEFAULTS.max_live_lanes


def lane(thread_id, *, activity=0, busy=False, status="live", tokens=MIN_TOKENS,
         compact=None):
    return Lane(1, thread_id, f"Topic {thread_id}", "codex", f"session-{thread_id}",
                status, busy, activity, compact, tokens)


def test_choose_eviction_free_slot_returns_none():
    assert choose_eviction([lane(1)], MAX_LIVE) is None


def test_choose_eviction_selects_oldest_nonbusy_lane():
    older_busy = lane(1, activity=1, busy=True)
    newer_idle = lane(2, activity=3)
    older_idle = lane(3, activity=2)
    assert choose_eviction([older_busy, newer_idle, older_idle, lane(4, activity=4)], MAX_LIVE) == older_idle


def test_choose_eviction_queues_when_all_lanes_busy():
    assert choose_eviction([lane(i, busy=True) for i in range(MAX_LIVE)], MAX_LIVE) == "queue"


def test_needs_compact_false_before_idle_threshold_or_under_token_threshold():
    assert not needs_compact(lane(1, activity=100, tokens=MIN_TOKENS),
                             100 + IDLE_SECONDS - 0.01, IDLE_SECONDS, MIN_TOKENS)
    assert not needs_compact(lane(1, activity=0, tokens=MIN_TOKENS - 1),
                             IDLE_SECONDS, IDLE_SECONDS, MIN_TOKENS)


def test_needs_compact_rejects_busy_and_parked_lanes():
    assert not needs_compact(lane(1, busy=True), IDLE_SECONDS, IDLE_SECONDS, MIN_TOKENS)
    assert not needs_compact(lane(1, status="parked"), IDLE_SECONDS, IDLE_SECONDS, MIN_TOKENS)


def test_needs_compact_only_once_per_idle_period():
    assert not needs_compact(lane(1, activity=100, compact=100),
                             100 + IDLE_SECONDS, IDLE_SECONDS, MIN_TOKENS)
    assert needs_compact(lane(1, activity=101, compact=100),
                         101 + IDLE_SECONDS, IDLE_SECONDS, MIN_TOKENS)


def test_needs_compact_exact_boundaries_are_inclusive():
    assert needs_compact(lane(1, activity=100, tokens=MIN_TOKENS),
                         100 + IDLE_SECONDS, IDLE_SECONDS, MIN_TOKENS)


def test_should_compact_before_park_uses_token_threshold():
    assert should_compact_before_park(lane(1, tokens=MIN_TOKENS), MIN_TOKENS)
    assert not should_compact_before_park(lane(1, tokens=MIN_TOKENS - 1), MIN_TOKENS)


def test_keepalive_due_obeys_interval_handoff_and_phase():
    assert keepalive_due(1600, 1000, None, None, 10, None)
    assert not keepalive_due(1599.9, 1000, None, None, 10, None)
    assert not keepalive_due(2200, 1000, 1700, None, 10, None)
    assert keepalive_due(2300, 1000, 1700, None, 10, None)
    assert not keepalive_due(2200, 1000, None, 1000, 10, None)
    assert not keepalive_due(2200, 1000, None, None, 10, "writing")
    assert not keepalive_due(2200, 1000, None, None, 10, None, False)
    assert not keepalive_due(2200, 1000, None, None, 0, None)


def test_auto_handoff_due_idle_context_and_eligibility():
    base = dict(last_activity=1000, ctx=MIN_TOKENS, handoff_attempt=None,
                handoff_phase=None, compact_min_tokens=MIN_TOKENS,
                handoff_idle_hours=2, handoff_ctx_tokens=90000,
                idle_compact_minutes=45)
    assert auto_handoff_due(8200, **base)  # idle-hours trigger
    assert not auto_handoff_due(8200, **{**base, "user_turn_since_reset": False})
    ctx = {**base, "handoff_idle_hours": 0, "handoff_ctx_tokens": MIN_TOKENS}
    assert auto_handoff_due(3700, **ctx)
    assert not auto_handoff_due(3699.9, **ctx)
    assert not auto_handoff_due(8200, **{**base, "ctx": MIN_TOKENS - 1})
    assert not auto_handoff_due(8200, **{**base, "ctx": None})
    assert not auto_handoff_due(8200, **{**base, "handoff_attempt": 1000})
    assert not auto_handoff_due(8200, **{**base, "handoff_phase": "writing"})
    assert not auto_handoff_due(999999, **{**base, "handoff_idle_hours": 0,
                                           "handoff_ctx_tokens": 0})


def test_early_warning_threshold_and_rearming():
    assert early_warning(80, 100, True) == "warn"
    assert early_warning(79, 100, True) is None
    assert early_warning(80, 100, False) is None
    assert early_warning(79, 100, False) == "rearm"
    assert early_warning(80, 0, True) is None
    assert early_warning(None, 100, True) is None

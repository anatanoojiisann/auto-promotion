"""Versioned item deadlines. Legacy tasks retain their original timing rules."""

import random

from .aurax_hours import realtime_close
from .aurax_hours import rolling as is_rolling
from .models import DEFAULT_INTERACTION_INTERVAL_SECONDS, INTERACTION_ACTIONS, epoch

DURABLE = "phone_queue_v1"


def durable(policy):
    return policy.get("dispatch_policy") == DURABLE


def late(policy, due_at, now):
    if (
        not is_rolling(policy)
        and policy.get("promotion_track") == "realtime"
        and now >= realtime_close(due_at)
    ):
        return True
    if policy.get("dispatch_policy") == "desktop_window_v1":
        return now >= epoch(policy["ends_at"])
    return not durable(policy) and now - due_at > 900


def item_deadline(policy, due_at, action):
    end = epoch(policy["ends_at"])
    if not is_rolling(policy) and policy.get("promotion_track") == "realtime":
        end = min(end, realtime_close(due_at))
    if action in {"schedule_message", "schedule_file"}:
        return min(end, due_at)
    return (
        end
        if durable(policy) or policy.get("dispatch_policy") == "desktop_window_v1"
        else min(end, due_at + 900)
    )


def interaction_delay(policy, minimum=0):
    low, high = policy.get("interaction_interval_seconds") or DEFAULT_INTERACTION_INTERVAL_SECONDS
    return random.randint(max(low, minimum), max(high, minimum))


def pacing_floor(policy, action, account_interval=0):
    if action in INTERACTION_ACTIONS:
        interval = policy.get("interaction_interval_seconds")
        if interval:
            return interval[0]
        if policy.get("quota_snapshot", {}).get("interaction_counts_removed") is True:
            return policy["min_interval"]
    return max(policy["min_interval"], account_interval)

"""Local triage for new research batches only. No client, session or posting access."""

import json
import math
import re
import time
from datetime import datetime

VERSION = "reach_v1"
BUCKETS = ("growth", "affinity", "discussion", "need", "explore")
SHARES = (35, 25, 20, 15, 5)
WEIGHTS = (30, 25, 15, 15, 10, 5)
DAY = 86400


def timestamp(value):
    if type(value) in (int, float):
        return value if 0 < value < 10**11 else None
    try:
        dt = datetime.fromisoformat(value)
        return dt.timestamp() if dt.utcoffset() is not None else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def number(n):
    return n if type(n) is int and 0 <= n < 10**12 else None


def labeled_count(value, label):
    # Compact counters are rounded. They cannot establish a measured delta.
    count = number(value)
    if count is None or not isinstance(label, str):
        return None
    digits = rf"(?:{count}|{count:,})"
    unit = r"(?:views?|plays?|观看量|播放量|次观看|次播放|表示|回視聴|vues?)"
    if re.fullmatch(rf"{digits}\s*{unit}|{unit}[\s:：]*{digits}", label.strip(), re.I):
        return count
    return None


def signals(item):
    """Compact search hints, never evidence that an action or recommendation is allowed."""
    out = {"search_strategy": VERSION}
    if item.get("reach_bucket") in BUCKETS:
        out["reach_bucket"] = item["reach_bucket"]
    for field in ("relevance", "visibility", "creative_angle", "intent"):
        value = number(item.get(field))
        if value is not None and value <= 4:
            out[field] = value
    # Only compare two exact, labelled observations of the same root.
    for field in ("observed_at", "activity_at", "previous_observed_at"):
        stamp = timestamp(item.get(field))
        note = item.get("activity_evidence")
        if stamp and (
            field != "activity_at"
            or (
                isinstance(note, str)
                and note.strip().lower() not in ("", "unknown", "n/a", "未知", "待核")
            )
        ):
            out[field] = stamp
    for field in ("post_views", "previous_views"):
        value = labeled_count(item.get(field), item.get(field + "_evidence"))
        if value is not None and item.get("post_url"):
            out[field] = value
    if not item.get("post_url") or item.get("previous_post_url") != item["post_url"]:
        out.pop("previous_views", None)
    return out


def pack(item, summary):
    if item.get("search_strategy") != VERSION:
        return summary
    tag = "[reach_v1]" + json.dumps(signals(item), separators=(",", ":")) + " "
    # Leave the topic, discussion and gap sections intact in the 2,000-character MCP field.
    excess = len(tag) + len(summary) - 2000
    if excess > 0:
        cut = summary.find("\n【已有讨论】") if summary.startswith("【主题】") else len(summary)
        if cut - excess < 100:
            raise ValueError("Review overlong Grok summary")
        summary = summary[: cut - excess - 1] + "…" + summary[cut:]
    return tag + summary


def unpack(summary):
    tag = "[reach_v1]"
    if not summary.startswith(tag):
        return {}, summary
    metadata, end = json.JSONDecoder().raw_decode(summary, len(tag))
    if not isinstance(metadata, dict) or metadata.get("search_strategy") != VERSION:
        raise ValueError("Invalid reach metadata")
    return metadata, summary[end:].lstrip()


def rank(meta, published, now=None, *, activity_required_after_hours=24):
    """Unobserved signals receive half weight. Only measured deltas count as growth."""
    now = time.time() if now is None else now
    posted = timestamp(published)
    age = (now - posted) / 3600 if posted else None
    seen = timestamp(meta.get("observed_at"))
    old = timestamp(meta.get("previous_observed_at"))
    active = timestamp(meta.get("activity_at"))
    views, prior = number(meta.get("post_views")), number(meta.get("previous_views"))
    rate = None
    if (
        old
        and seen
        and old < seen <= now
        and views is not None
        and prior is not None
        and views >= prior
        and now - old <= DAY
    ):
        rate = (views - prior) * 3600 / (seen - old)
    fresh = bool(active and (not posted or posted <= active) and 0 <= now - active <= DAY)
    issue = None
    if age is not None:
        if not 0 <= age <= 168:
            issue = "outside_search_window"
        elif age > activity_required_after_hours and not (fresh or (rate or 0) > 0):
            issue = "recent_activity_unverified"
    recency = (
        0.5
        if age is None
        else 1
        if age <= 2
        else 0.8
        if age <= 12
        else 0.6
        if age <= 24
        else 0.35
        if age <= 72
        else 0.15
    )
    growth = 0.5 if rate is None else min(1, math.log10(1 + rate) / 4)

    def grade(field):
        n = number(meta.get(field))
        return n / 4 if n is not None and n <= 4 else 0.5

    values = (
        grade("relevance"),
        growth,
        recency,
        grade("visibility"),
        grade("creative_angle"),
        grade("intent"),
    )
    return {
        "score": round(sum(v * w for v, w in zip(values, WEIGHTS)), 3),
        "growth_per_hour": rate,
        "window_issue": issue,
        "requires_activity_check": age is not None and age > activity_required_after_hours,
        "long_tail": age is not None and age > 72,
    }


def check_review_time(entry, published, *, activity_required_after_hours=24):
    """An independent review must show when older discussions were still active."""
    target = timestamp(entry.get("published_at")) or timestamp(published)
    if not target:
        raise ValueError("Check target publication time")
    result = rank(
        signals(
            {
                "activity_at": entry.get("activity_at"),
                "activity_evidence": entry.get("activity_evidence"),
            }
        ),
        target,
        activity_required_after_hours=activity_required_after_hours,
    )
    if result["window_issue"]:
        raise ValueError("Recheck original discussion: " + result["window_issue"])


def order_key(result, meta):
    return (bool(result["window_issue"]), -result["score"], -(number(meta.get("post_views")) or 0))

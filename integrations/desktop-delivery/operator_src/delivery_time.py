"""One scheduling decision for preparation, account wakeups and the final intent guard."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ops_store import planning_window
from review_queue import epoch

BJ = timezone(timedelta(hours=8))
COASTS = (ZoneInfo("America/New_York"), ZoneInfo("America/Los_Angeles"))


def quiet(at):
    return any(1 <= datetime.fromtimestamp(at, z).hour < 9 for z in COASTS)


def next_open_window(first):
    while quiet(first):
        first = first - first % 3600 + 3600
    end = first - first % 3600 + 3600
    while not quiet(end):
        end += 3600
    return first, end


def timestamp(value):
    moment = datetime.fromisoformat(value)
    if moment.utcoffset() is None:
        raise ValueError("Explicit UTC offset required")
    return moment.timestamp()


def bounds(window):
    window = window or {}
    start = timestamp(window["starts_at"]) if window.get("starts_at") else None
    end = timestamp(window["until"]) if window.get("until") else None
    if start is not None and end is not None and start >= end:
        raise ValueError("End must follow start")
    return start, end


def eligible(now, window=None, *, account_due=0):
    """Inclusive lower bound and exclusive cutoff. No retroactive catch-up burst."""
    start, end = bounds(window)
    first = max(now, start or now, account_due or now)
    if end is not None and first >= end:
        return None
    first, close = next_open_window(first)
    if end is not None and first >= end:
        return None
    return first, min(end, close) if end is not None else close


def timing(day, now, starts_at=None, until=None):
    window = dict(starts_at=starts_at, until=until)
    start, end = bounds(window)
    day_window = planning_window(day)
    begin, finish = epoch(day_window["start"]), epoch(day_window["end_exclusive"])
    if start is not None and not begin <= start < finish:
        raise ValueError("Start outside the selected planning day")
    if end is not None and end <= begin:
        raise ValueError("Deadline before planning day")
    # The planning boundary groups receipts. Only an explicit end closes the batch.
    return eligible(max(now, begin), window)


def iso(at):
    return datetime.fromtimestamp(at, BJ).isoformat(timespec="seconds")

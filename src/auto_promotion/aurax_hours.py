"""Audience-local recurring windows for AuraX planning, dispatch and previews."""

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .models import epoch


RULES = json.loads(
    Path(__file__).with_name("aurax_promotion.json").read_text(encoding="utf-8")
)
EAST = ZoneInfo(RULES["window_timezone"])
QUIET = RULES["quiet_hours"]
COASTS = tuple(ZoneInfo(zone) for zone in QUIET["timezones"])
BRAND = re.compile(r"(?<![a-z0-9])aurax(?![a-z0-9])", re.IGNORECASE)
COUNTRY_NAMES = {
    "united states": "US",
    "united states of america": "US",
    "usa": "US",
    "canada": "CA",
    "australia": "AU",
    "new zealand": "NZ",
}


def is_aurax(project, name=""):
    project = (project or "default").casefold()
    return bool(
        (BRAND.match(project) and "aigram" not in project)
        or (
            project == "default"
            and BRAND.search(name)
            and "aigram" not in name.casefold()
        )
    )


def configured_policy(policy, name):
    """Resolve defaults only for new work. Leave source requests and existing hashes unchanged."""
    if not policy.promotion_track and not is_aurax(policy.project_id, name):
        return policy
    policy = policy.model_copy(deep=True)
    if policy.project_id == "default" and is_aurax(policy.project_id, name):
        policy.project_id = "aurax"
    if not policy.promotion_track:
        policy.promotion_track = RULES["default_track"]
    if "languages" not in policy.model_fields_set:
        policy.languages = ["en", "fr"]
    if "queries" not in policy.model_fields_set:
        policy.queries = list(RULES["tracks"][policy.promotion_track]["queries"])
    return policy


def at_hour(local, hour):
    return local.replace(hour=hour, minute=0, second=0, microsecond=0)


def next_publish_at(at, policy, name="", *, quiet_only=False):
    if policy.get("aurax_round_date"):
        from datetime import date

        from .aurax_round_schedule import BEIJING, round_window

        bounds = round_window(date.fromisoformat(str(policy["aurax_round_date"])))
        opening, closing = bounds.start.timestamp(), bounds.close.timestamp()
        if at < opening:
            return opening
        if at < closing:
            return at
        local_day = datetime.fromtimestamp(at, BEIJING).date()
        next_bounds = round_window(local_day)
        if at >= next_bounds.start.timestamp():
            next_bounds = round_window(local_day + timedelta(days=1))
        return next_bounds.start.timestamp()
    track = policy.get("promotion_track")
    if not track and not is_aurax(policy.get("project_id"), name):
        return at
    windows = RULES["tracks"][track]["windows"] if track and not quiet_only else ()
    override = (
        policy.get("local_ig_window_override_until")
        or policy.get("local_facebook_window_override_until")
        or policy.get("local_x_window_override_until")
    )
    while True:
        reopen = at
        for zone in COASTS:
            local = datetime.fromtimestamp(at, zone)
            if QUIET["start_hour"] <= local.hour < QUIET["end_hour"]:
                reopen = max(reopen, at_hour(local, QUIET["end_hour"]).timestamp())
        if reopen > at:
            at = reopen
            continue
        if not windows:
            return at
        if override and epoch(policy["starts_at"]) <= at < epoch(override):
            return at
        local = datetime.fromtimestamp(at, EAST)
        for start, end in windows:
            if start <= local.hour < end:
                return at
            if local.hour < start:
                at = at_hour(local, start).timestamp()
                break
        else:
            at = at_hour(local + timedelta(days=1), windows[0][0]).timestamp()


def realtime_close(due):
    local = datetime.fromtimestamp(due, EAST)
    return at_hour(local, RULES["tracks"]["realtime"]["windows"][-1][1]).timestamp()


def draft_blocker(policy, name, due, now):
    if next_publish_at(due, policy, name) != due:
        return "aurax_scheduled_outside_window"
    if policy.get("promotion_track") == "realtime" and due >= realtime_close(now):
        return "aurax_realtime_window_elapsed"
    return None


def candidate_order(opportunity, policy, now):
    content = opportunity["payload"]
    base = (-content["value"], opportunity["id"])
    if not policy.get("promotion_track") and not is_aurax(policy.get("project_id")):
        return base
    countries = set()
    for tag in content.get("audience", []):
        label = tag.strip().casefold().removeprefix("country:").strip()
        countries.add(COUNTRY_NAMES.get(label, label.upper()))
    region = 2
    if countries.intersection(RULES["primary_markets"]):
        region = 0
    elif countries.intersection(RULES["secondary_markets"]):
        region = 1
    fresh = False
    if policy.get("promotion_track") == "realtime" and content.get("published_at"):
        published = datetime.fromisoformat(
            content["published_at"].replace("Z", "+00:00")
        ).timestamp()
        fresh = (
            0 <= now - published <= RULES["tracks"]["realtime"]["lookback_hours"] * 3600
        )
    priority = {"P0": 0, "P1": 1, "P2": 2}.get(content.get("priority"), 3)
    return (not fresh, priority, region, *base)


def dispatch_blocker(policy, name, now, due, *, native=False):
    if not policy.get("promotion_track") and not is_aurax(
        policy.get("project_id"), name
    ):
        return None
    if next_publish_at(due, policy, name) != due:
        return "aurax_scheduled_outside_window"
    if policy.get("promotion_track") == "realtime" and now >= realtime_close(due):
        return "aurax_realtime_window_elapsed"
    if next_publish_at(now, policy, name, quiet_only=native) != now:
        return "aurax_publish_window_closed"
    return None


def preview(now, platform=None):
    windows = {}
    starts = []
    local = datetime.fromtimestamp(now, EAST)
    for track in RULES["tracks"]:
        policy = {"project_id": "aurax", "promotion_track": track}
        at = next_publish_at(now, policy)
        windows[track] = {
            "open": at == now,
            "next_allowed_utc": datetime.fromtimestamp(at, timezone.utc).isoformat(),
        }
        for day in (local, local + timedelta(days=1)):
            for hour, _ in RULES["tracks"][track]["windows"]:
                opening = at_hour(day, hour).timestamp()
                if opening > now and next_publish_at(opening, policy) == opening:
                    starts.append((opening, track))
    return {
        **RULES,
        "platforms": {platform: RULES["platforms"][platform]}
        if platform
        else RULES["platforms"],
        "at_utc": datetime.fromtimestamp(now, timezone.utc).isoformat(),
        "availability": windows,
        "upcoming_window_starts": [
            {"promotion_track": track, "at_utc": datetime.fromtimestamp(at, timezone.utc).isoformat()}
            for at, track in sorted(starts)[:3]
        ],
    }

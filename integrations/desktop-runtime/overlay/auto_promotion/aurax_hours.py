"""Audience-local recurring windows for AuraX planning, dispatch and previews."""

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .models import epoch

RULES = json.loads(Path(__file__).with_name("aurax_promotion.json").read_text(encoding="utf-8"))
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
        or (project == "default" and BRAND.search(name) and "aigram" not in name.casefold())
    )


def rolling(policy):
    return policy.get("local_aurax_rolling") is True or policy.get("local_nscandy_rolling") is True


def configured_policy(policy, name):
    """Resolve defaults only for new work. Leave source requests and existing hashes unchanged."""
    if policy.project_id == "nscandy":
        # Do not import the AuraX discovery queries or its product evidence.
        return policy.model_copy(
            update={"promotion_track": policy.promotion_track or "high_relevance"}, deep=True
        )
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
    track = policy.get("promotion_track")
    if not track and not is_aurax(policy.get("project_id"), name):
        return at
    quiet_only = quiet_only or rolling(policy)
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
    if (
        not rolling(policy)
        and policy.get("promotion_track") == "realtime"
        and due >= realtime_close(now)
    ):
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
        fresh = 0 <= now - published <= RULES["tracks"]["realtime"]["lookback_hours"] * 3600
    priority = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}.get(content.get("priority"), 4)
    return (not fresh, priority, region, *base)


def dispatch_blocker(policy, name, now, due, *, native=False):
    if rolling(policy):
        if policy.get("ends_at") and now >= epoch(policy["ends_at"]):
            return "delivery_window_elapsed"
    if not policy.get("promotion_track") and not is_aurax(policy.get("project_id"), name):
        return None
    if next_publish_at(due, policy, name) != due:
        return "aurax_scheduled_outside_window"
    if (
        not rolling(policy)
        and policy.get("promotion_track") == "realtime"
        and now >= realtime_close(due)
    ):
        return "aurax_realtime_window_elapsed"
    if next_publish_at(now, policy, name, quiet_only=native) != now:
        return "aurax_publish_window_closed"
    if rolling(policy) and policy.get("starts_at") and now < epoch(policy["starts_at"]):
        return "scheduled_time_pending"
    return None


def preview(now, platform=None):
    rules = dict(RULES)
    if platform in (None, "facebook", "instagram"):
        opening = next_publish_at(now, {"project_id": "aurax"}, quiet_only=True)
        rules["local_comment_default"] = {
            "scope": "new standalone single-account local AuraX Facebook/Instagram browser comments without scheduled_at",
            "interaction_interval_seconds": [1200, 4200],
            "pacing_scope": "account",
            "quiet_hours_only": True,
            "until_queue_empty": True,
            "start_required": True,
            "next_allowed_utc": datetime.fromtimestamp(opening, timezone.utc).isoformat(),
            "open": opening == now,
            "track_windows_apply_to_rolling": False,
        }
    if platform == "x":
        review = rules["x_review"]
        rules["review"] = review["review"]
        rules["discovery"] = {
            **rules["discovery"],
            "relevance": review["relevance"],
            "fill": review["fill"],
        }
        rules["tracks"] = {
            track: {**settings, "search": settings["search"] + " " + review["creative_search"]}
            for track, settings in RULES["tracks"].items()
        }
    elif platform:
        rules.pop("x_review")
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
        **rules,
        "platforms": {platform: RULES["platforms"][platform]} if platform else RULES["platforms"],
        "at_utc": datetime.fromtimestamp(now, timezone.utc).isoformat(),
        "availability": windows,
        "upcoming_window_starts": [
            {
                "promotion_track": track,
                "at_utc": datetime.fromtimestamp(at, timezone.utc).isoformat(),
            }
            for at, track in sorted(starts)[:3]
        ],
    }

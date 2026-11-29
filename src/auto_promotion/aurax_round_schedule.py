"""Audience-local time boundaries for the AuraX desktop round."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

BEIJING = ZoneInfo("Asia/Shanghai")
LOS_ANGELES = ZoneInfo("America/Los_Angeles")


@dataclass(frozen=True)
class RoundWindow:
    initialize: datetime
    start: datetime
    refill: datetime
    close: datetime


def round_window(day: date) -> RoundWindow:
    initialize = datetime.combine(day, time.min, BEIJING)
    start = datetime.combine(day, time(2), BEIJING)
    west_day = start.astimezone(LOS_ANGELES).date()
    close = datetime.combine(west_day, time(23), LOS_ANGELES).astimezone(BEIJING)
    return RoundWindow(initialize, start, close - timedelta(hours=2), close)

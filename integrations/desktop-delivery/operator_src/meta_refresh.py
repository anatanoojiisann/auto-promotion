"""Reacquire current page and account evidence on the enrolled read-only route."""

import asyncio
import time

from continuation import active, isolated, value
from permalinks import group_home
from read_public import evidence_issue, read_one, supplement_reel
from review_queue import FB_PRIMARY, FB_SECONDARY, ready

FATAL = {"UnexpectedExternalInteraction", "ReaderAccountMismatch", "LocalReleaseMismatch"}


def blocker(a):
    if not a or not ready(a, time.time(), public_read=True):
        return "ReaderUnavailable"
    if a.get("connection_state") != "healthy":
        return "MetaIdentityUnverified"
    if not a.get("writable"):
        return "MetaWriteUnconfirmed"
    return "MetaPageNotVerified"


async def caption_for_plan(q, reader, target, obs, fetch_board):
    """A public caption may supplement the primary Facebook account, never replace the speaker or controls."""
    plan = value(q, "plan", {})
    if (
        obs.get("account_id") != FB_PRIMARY
        or obs.get("evidence_issue") != "FacebookCaptionUnavailable"
        or not plan.get("active")
        or not {FB_PRIMARY, FB_SECONDARY}.issubset(plan.get("accounts", []))
        or FB_SECONDARY in isolated(q)
        or obs.get("interaction_skip")
    ):
        return obs
    board = await fetch_board()
    other = next((r for r in board.get("accounts", []) if r["account"] == FB_SECONDARY), None)
    if (
        board.get("day") != q.day
        or not other
        or other.get("unknown")
        or other.get("queued")
        or not active(q, plan["generation"])
    ):
        return obs
    return await supplement_reel(reader, target, obs, FB_SECONDARY)


async def refresh(a, target, reload_account, *, reader=read_one, pause=asyncio.sleep, caption=None):
    """One browser observation, bounded status checks only. Never infer write access."""
    if (
        not a
        or a["platform"] not in ("facebook", "instagram")
        or not ready(a, time.time(), public_read=True)
    ):
        raise ValueError("ReaderUnavailable")
    aid, platform = a["id"], a["platform"]
    opts = {"permitted_group": True} if group_home(target) else {}
    obs = await reader(platform, aid, target, **opts)
    if obs.get("external_interactions") != 0:
        raise ValueError("UnexpectedExternalInteraction")
    if obs.get("account_id") != aid:
        raise ValueError("ReaderAccountMismatch")
    if caption and aid == FB_PRIMARY and obs.get("evidence_issue") == "FacebookCaptionUnavailable":
        obs = await caption(target, obs)
    actual = obs.get("url") if obs.get("redirect_from") == target else target
    if (
        obs.get("read_state") != "observed"
        or obs.get("error")
        or obs.get("interaction_skip")
        or obs.get("evidence_issue")
        or not actual
        or evidence_issue(platform, actual, obs)
    ):
        raise ValueError("MetaTargetNotVerified")
    for delay in (0, 2, 4):
        if delay:
            await pause(delay)
        latest = await reload_account(aid)
        if not latest or latest.get("platform") != platform or latest.get("id") != aid:
            raise ValueError("ReaderAccountMismatch")
        if ready(latest, time.time()) and latest.get("writable") is True:
            return latest, obs
        if not ready(latest, time.time(), public_read=True):
            break
    raise ValueError(blocker(latest))

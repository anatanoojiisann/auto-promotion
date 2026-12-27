"""One bounded X discovery page through the registered, guarded reader."""

import math
import re
import time

from .models import digest
from .routing import route_for

READ_LANE_WAIT_SECONDS = 20


def search(engine, account_id, query, *, lookback_hours=12, timeout_seconds=30, max_results=100):
    from .core import Conflict

    if (
        not isinstance(query, str)
        or not query.strip()
        or len(query) > 1000
        or type(lookback_hours) not in {int, float}
        or not math.isfinite(lookback_hours)
        or not 0 < lookback_hours <= 168
        or type(timeout_seconds) is not int
        or not 1 <= timeout_seconds <= 120
        or type(max_results) is not int
        or not 1 <= max_results <= 100
    ):
        raise Conflict("InvalidXReadWindowOrBudget")
    account = engine.account(account_id)
    if account["platform"] != "x":
        raise Conflict("XAccountRequired")
    if account["mode"] != "live":
        raise Conflict("LiveXReaderRequired")
    # This reserved query opts into the registered account's read-only home feed;
    # it never starts the older automated X discovery batches.
    timeline_for_you = query.strip() == "__AUTO_PROMOTION_FOR_YOU__"
    upper = engine.clock()
    lower = upper - lookback_hours * 3600
    started = time.monotonic()
    with engine.lanes.acquire(
        account_id,
        resource=route_for(account, {}).resource,
        read_wait_seconds=READ_LANE_WAIT_SECONDS,
    ):
        current = engine.account(account_id)
        if current.get("disabled") or current.get("outbound_block"):
            result = {
                "candidates": [],
                "read_state": "blocked",
                "reason": "AccountDisabled"
                if current.get("disabled")
                else "AccountOutboundBlocked",
                "read_primary_request_count": 0,
                "read_primary_response_count": 0,
                "account_block_reason": (current.get("outbound_block") or {}).get("reason"),
            }
        else:
            try:
                result = engine.call(
                    current,
                    "discover",
                    {
                        "high_frequency": True,
                        "read_only": True,
                        "query": query.strip(),
                        "timeline_for_you": timeline_for_you,
                        "lower_at": lower,
                        "upper_at": upper,
                        "cursor": None,
                        "timeout_seconds": timeout_seconds,
                        "read_request_limit": 30,
                    },
                )
            except Conflict as exc:
                if not timeline_for_you or not hasattr(exc, "safe_code"):
                    raise
                from .execution_diagnostics import safe_code

                detail = getattr(exc, "read_diagnostics", {}) or {}
                result = dict(
                    candidates=[],
                    read_state="unobservable",
                    reason=safe_code(exc.safe_code),
                    failure_stage=safe_code(detail.get("execution_step"), "read_provider"),
                    coverage_complete=False,
                )
    observations = result.get("candidates", [])[:max_results]
    # Search-page observations never imply an unresolved need or permission to reply.
    value = {
        **result,
        "candidates": observations,
        "observations": observations,
        "decisions": [],
        "quality_status": "context_review_required",
        "coverage_complete": False,
        "read_complete": False,
        "reader": "unified_x_readonly_v1",
        "account_id": account_id,
        "window": {"lower_at": lower, "upper_at": upper},
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "external_interactions": 0,
    }
    engine.store.audit_best_effort(
        "x.readonly_search",
        {
            "account_id": account_id,
            "query_hash": digest(query.strip()),
            "count": len(observations),
            "reader": value["reader"],
            "read_state": result.get("read_state"),
            "elapsed_seconds": value["elapsed_seconds"],
            "lower_at": lower,
            "upper_at": upper,
        },
        now=engine.clock(),
    )
    return value


def context(engine, account_id, post_id, *, source_author=None, timeout_seconds=45):
    """Observe the exact public post and nearby visible thread; never claim completeness."""
    from .core import Conflict

    if (
        not isinstance(post_id, str)
        or not re.fullmatch(r"[0-9]{1,25}", post_id)
        or type(timeout_seconds) is not int
        or not 1 <= timeout_seconds <= 120
    ):
        raise Conflict("InvalidXContextTargetOrBudget")
    account = engine.account(account_id)
    if account["platform"] != "x" or account["mode"] != "live":
        raise Conflict("LiveXReaderRequired")
    with engine.lanes.acquire(
        account_id,
        resource=route_for(account, {}).resource,
        read_wait_seconds=READ_LANE_WAIT_SECONDS,
    ):
        current = engine.account(account_id)
        if current.get("disabled") or current.get("outbound_block"):
            return {
                "candidates": [],
                "read_state": "blocked",
                "reason": "AccountDisabledOrBlocked",
                "context_complete": False,
            }
        try:
            result = engine.call(
                current,
                "discover",
                {
                    "high_frequency": True,
                    "read_only": True,
                    "query": "",
                    "context_target": post_id,
                    "context_author": source_author if isinstance(source_author, str) else "",
                    "lower_at": 0,
                    "upper_at": engine.clock(),
                    "cursor": None,
                    "timeout_seconds": timeout_seconds,
                    "read_request_limit": 30,
                },
            )
        except Conflict as exc:
            if not hasattr(exc, "safe_code"):
                raise
            from .execution_diagnostics import safe_code

            detail = getattr(exc, "read_diagnostics", {}) or {}
            return dict(
                candidates=[],
                read_state="unobservable",
                target_visible=False,
                reason=safe_code(exc.safe_code),
                failure_stage=safe_code(detail.get("execution_step"), "read_provider"),
                external_interactions=0,
                coverage_complete=False,
                context_complete=False,
                context_target=post_id,
            )
    if (
        result.get("account_id", account_id) != account_id
        or result.get("context_target", post_id) != post_id
    ):
        raise Conflict("XContextBindingMismatch")
    matches = [p for p in result.get("candidates", []) if p.get("id") == post_id]
    if (
        len(matches) == 1
        and source_author
        and re.fullmatch(r"@?[A-Za-z0-9_]{1,15}", source_author)
        and str(matches[0].get("author_id") or "").lstrip("@").casefold()
        != source_author.lstrip("@").casefold()
    ):
        result = {
            **result,
            "candidates": [],
            "reason": "XContextAuthorMismatch",
            "read_state": "unobservable",
            "read_page_complete": False,
            "read_page_fingerprint": None,
        }
        matches = []
    if len(matches) == 1 and result.get("read_state") in ("partial", "observed"):
        if (
            not result.get("url")
            and matches[0].get("url")
            and re.fullmatch(
                r"https://(?:www\.)?x\.com/(?:i/web|[A-Za-z0-9_]{1,15})/status/" + post_id,
                matches[0]["url"],
            )
        ):
            result["url"] = matches[0]["url"]
        # The native reader can emit /i/web/status/ID for a handle-based request.
        # Keep the original permalink only after both author and post ID matched above.
        if (
            source_author
            and re.fullmatch(r"@?[A-Za-z0-9_]{1,15}", source_author)
            and result.get("url") == "https://x.com/i/web/status/" + post_id
        ):
            result["url"] = f"https://x.com/{source_author.lstrip('@')}/status/{post_id}"
        diag = result.get("context_layout_diagnostics") or {}
        rows = {row["id"]: row for row in result["candidates"]}
        ids = diag.get("visible_reply_ids", [])
        if (
            diag.get("reply_scope") == "visible_chain"
            and ids
            and len(set(ids)) == len(ids)
            and all(k != post_id and k in rows for k in ids)
        ):
            result["visible_replies"] = [rows[k] for k in ids]
            result["comment_state"] = "visible"
        elif (
            diag.get("reply_scope") == "visible_empty"
            and not ids
            and diag.get("reported_reply_count") == 0
        ):
            result["visible_replies"] = []
            result["comment_state"] = "empty"
        if diag.get("scope_incomplete") or not result.get("comment_state"):
            result["comment_state"] = "unverified"
        result["discussion_scope"] = "visible_only"
        if diag.get("brand_review_ids"):
            result["brand_review_required"] = True
    result.setdefault("read_state", "partial" if len(matches) == 1 else "unobservable")
    # Identity of this local observation, never a platform receipt or a write grant.
    observed_at = result.get("read_observed_at")
    if (
        len(matches) == 1
        and result.get("read_state") in ("partial", "observed")
        and result.get("read_observation_source")
        in ("playwright_primary_response", "playwright_visible_dom")
        and type(observed_at) in (int, float)
        and 0 < observed_at < math.inf
        and not result.get("external_interactions")
        and not result.get("read_id")
    ):
        result["read_id"] = "x-read-" + digest([account_id, post_id, observed_at, result])
    return {
        **result,
        "account_id": account_id,
        "context_target": post_id,
        "target_visible": len(matches) == 1,
        "context_complete": False,
        "quality_status": "context_review_required",
        "external_interactions": result.get("external_interactions", 0),
    }

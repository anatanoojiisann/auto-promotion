"""An exact conversation lookup supplies IDs only. A reply requires a native direct edge."""

import asyncio
import re
import time

from draft_advice import BRAND


def direct_hints(data, number):
    """Use only corroborated public IDs. A hint alone is never a comment."""
    public = data.get("public_discussion") or {}
    if (
        public.get("source") != "fxembed"
        or public.get("review_only") is not True
        or public.get("conflicts")
        or public.get("unbound")
        or public.get("brand_review_ids")
        or data.get("public_issue")
    ):
        return []
    return [
        r
        for r in public.get("replies") or []
        if isinstance(r, dict)
        and isinstance(r.get("id"), str)
        and r.get("id") in (public.get("extra_ids") or [])
        and r.get("visible_parent_id") == number
        and r.get("visible_thread_target") == number
        and r.get("author_id")
        and r.get("text")
    ]


def eligible(data, number):
    layout = data.get("context_layout_diagnostics") or {}
    gap = layout.get("direct_count_gap")
    hints = direct_hints(data, number)
    unassigned = set(layout.get("unassigned_ids") or [])
    supported = (
        bool(hints)
        and type(gap) is int
        and gap > 0
        and len(hints) <= gap
        and unassigned <= {r["id"] for r in hints}
        and (layout.get("missing_cards") or 0) <= len(hints)
    )
    return (
        data.get("evidence_issue") == "comments_unverified"
        and data.get("target_visible") is True
        and data.get("context_target") == number
        and data.get("external_interactions") == 0
        and data.get("read_state") in ("partial", "observed")
        and data.get("read_observation_source") == "playwright_visible_dom"
        and data.get("comment_state") == "unverified"
        and (
            supported
            or (
                not hints
                and gap == 1
                and not layout.get("missing_cards")
                and (not data.get("visible_replies") or len(unassigned) == 1)
            )
        )
        and layout.get("reported_reply_count") == gap + len(layout.get("direct_reply_ids") or [])
        and not any(
            layout.get(k)
            for k in (
                "conflicting_edges",
                "ambiguous_cards",
                "conversation_conflict",
                "brand_review_ids",
                "unknown_controls",
                "scope_busy",
                "scope_hidden_or_ambiguous",
                "collapsed_replies",
                "expansion_stalled",
            )
        )
        and not any(
            data.get(k)
            for k in (
                "brand_review_required",
                "interaction_blocked",
                "interaction_skip",
                "review_only",
                "account_block_reason",
                "comments_disabled",
                "error",
            )
        )
        and data.get("reply_allowed") is not False
        and not re.search(
            "captcha|challenge|restrict|block|login|limit|verification",
            str(data.get("reason") or ""),
            re.I,
        )
    )


def guard(response, via):
    if (
        response.get("read_state") == "challenge"
        or response.get("account_block_reason") == "x_challenge"
    ):
        raise RuntimeError("XChallengeRequired")
    if response.get("external_interactions") != 0:
        raise RuntimeError("UnexpectedExternalInteraction")
    if response.get("account_id", via) != via:
        raise RuntimeError("ReaderAccountMismatch")
    if (
        response.get("read_state") in ("blocked", "restricted", "challenge")
        or response.get("account_block_reason")
        or response.get("interaction_blocked")
        or re.search(
            "captcha|challenge|restrict|block|login|limit|verification",
            str(response.get("reason") or ""),
            re.I,
        )
    ):
        raise RuntimeError("AccountRestricted")


async def recover_gap(call, via, url, data):
    from x_threads import exact, handle

    number = url.rstrip("/").split("/")[-1]
    if not eligible(data, number) or data.get("account_id") != via:
        return data
    layout = data["context_layout_diagnostics"]
    previous = data.get("visible_replies") or []
    known = set(layout.get("direct_reply_ids") or [])
    if known != {
        c["id"]
        for c in previous
        if c.get("visible_parent_id") == number and c.get("visible_thread_target") == number
    }:
        return data
    detail = dict(
        reported=layout["reported_reply_count"],
        verified=len(known),
        source="native_conversation_lookup",
        coverage_complete=False,
    )
    result = dict(data, reply_recovery=detail)
    main = exact(data, number)
    unmatched = layout.get("unassigned_ids") or []
    if main.get("visible_parent_id") and not unmatched:
        detail["stop"] = "not_a_root"
        return result
    try:
        public = direct_hints(data, number)
        if public:
            detail["source"] = "fxembed_id_native_check"
            hints = public + [c for c in data.get("candidates", []) if c.get("id") in unmatched]
        elif unmatched:
            if len(unmatched) != 1:
                detail["stop"] = "ambiguous_cards"
                return result
            detail["source"] = "unassigned_visible_card"
            hints = [exact(data, unmatched[0])]
        else:
            search = await asyncio.wait_for(
                call(
                    "search_x_content",
                    account_id=via,
                    query="conversation_id:" + number,
                    lookback_hours=168,
                    timeout_seconds=32,
                    max_results=8,
                ),
                70,
            )
            guard(search, via)
            detail["search_status"] = search.get("reason") or search.get("read_state")
            # Neither a count nor a search hit is accepted as a comment.
            hints = search.get("candidates") or []
        ids = {}
        for c in hints:
            child = str(c.get("id") or "")
            if child != number and child not in known and re.fullmatch(r"[0-9]{1,25}", child):
                name = handle(c)
                if child in ids and ids[child].lower() != name.lower():
                    detail["stop"] = "conflicting_authors"
                    return result
                ids[child] = name
        detail["candidate_count"] = len(ids)
        if not ids or len(ids) > (layout["direct_count_gap"] if public else 1):
            detail["stop"] = "no_visible_reply_id" if not ids else "ambiguous_reply_ids"
            return result
        verified = []
        branches = []
        # Bound the number of calls, not the platform's fluctuating counter.
        # Any residual gap remains unverified.
        for child, author in list(ids.items())[:2]:
            reply, raw, stop = await verify_child(call, via, number, main, child, author, previous)
            if stop:
                detail["stop"] = stop
                if stop == "existing_brand_review_required":
                    return dict(result, brand_review_required=True, evidence_issue=stop)
                return result
            verified.append(reply)
            branches.append(raw)
            detail.update(
                verified=len(known) + len(verified),
                reply_id=child,
                observed_at=raw["read_observed_at"],
                verified_ids=[v["id"] for v in verified],
            )
            result["reply_branch"] = raw
        if len(verified) != layout["direct_count_gap"]:
            detail["stop"] = "partial_native_edges"
            result["verified_partial_replies"] = verified
            return result
        if any(time.time() - b["read_observed_at"] >= 180 for b in branches):
            detail["stop"] = "stale_branch"
            return result
        detail["stop"] = "native_direct_reply"
        return dict(
            result,
            visible_replies=[*previous, *verified],
            comment_state="visible",
            evidence_issue=None,
            comment_state_source="native_reverse_edge",
            reason="context_review_required",
            read_fields=dict(data.get("read_fields") or {}, comments="visible", issue=None),
            reply_branches=branches if len(branches) > 1 else [],
        )
    except (ValueError, TimeoutError) as exc:
        detail["stop"] = (
            "reply_lookup_timeout" if isinstance(exc, TimeoutError) else "malformed_observation"
        )
        return result


async def verify_child(call, via, number, main, child, author, previous):
    from x_threads import exact, handle

    raw = await asyncio.wait_for(
        call(
            "read_x_public_post",
            account_id=via,
            post_id=child,
            source_author=author,
            timeout_seconds=30,
        ),
        48,
    )
    guard(raw, via)
    stamp = raw.get("read_observed_at") or 0
    if (
        raw.get("context_target") != child
        or not raw.get("target_visible")
        or raw.get("read_state") not in ("observed", "partial")
        or raw.get("read_observation_source") != "playwright_visible_dom"
        or raw.get("review_only")
        or raw.get("error")
        or raw.get("evidence_issue")
        or not 0 <= time.time() - stamp < 180
        or raw.get("comment_state") not in ("visible", "empty")
        or raw.get("brand_review_required")
        or raw.get("interaction_skip")
        or raw.get("comments_disabled")
        or raw.get("reply_allowed") is False
    ):
        return None, None, "reply_not_observable"
    match, parent = exact(raw, child), exact(raw, number)
    # In child view X clips the parent card at around 280 characters. The
    # parent ID, author and original second still have to match independently.
    excerpt = " ".join((parent.get("text") or "").split())
    full = " ".join((main.get("text") or "").split())
    clipped = 240 <= len(excerpt) <= 280 and full.startswith(excerpt)
    if (
        str(match.get("visible_parent_id")) != number
        or not match.get("text")
        or (excerpt and full and excerpt != full and not clipped)
        or handle(match).lower() != author.lower()
        or handle(parent).lower() != handle(main).lower()
        or not main.get("source_event_at")
        or main["source_event_at"] != parent.get("source_event_at")
        or not main["source_event_at"] <= (match.get("source_event_at") or 0) <= stamp
        or any(
            (raw.get("context_layout_diagnostics") or {}).get(k)
            for k in ("conflicting_edges", "conversation_conflict", "brand_review_ids")
        )
    ):
        return None, None, "unverified_direct_edge"
    if any(BRAND.search(str(p)) for p in [*previous, match, *(raw.get("visible_replies") or [])]):
        return None, None, "existing_brand_review_required"
    return dict(match, visible_thread_target=number), raw, None

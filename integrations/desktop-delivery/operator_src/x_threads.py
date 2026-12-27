"""Verify an X reply's own branch one permalink at a time, without inferring DOM adjacency."""

import re


def post_id(url):
    from permalinks import normalize

    return normalize("x", url).rstrip("/").rsplit("/", 1)[-1]


def exact(data, number):
    cards = [p for p in data.get("candidates", []) if str(p.get("id")) == number]
    if len(cards) != 1:
        raise ValueError("parent_binding_unverified")
    return cards[0]


def handle(card):
    name = (card.get("author_id") or "").lstrip("@")
    if not re.fullmatch(r"[A-Za-z0-9_]{1,15}", name):
        raise ValueError("parent_author_unverified")
    return name


def link(data, number):
    return f"https://x.com/{handle(exact(data, number))}/status/{number}"


def trace_edges(url, via, observations):
    """Audit native edges across saved reads. This cannot approve a discussion."""
    authors, parents, observed = {}, {}, {}
    for d in observations:
        if (
            not d
            or d.get("read_observation_source") != "playwright_visible_dom"
            or page_issue(d, via, d.get("context_target"), evidence_only=True)
        ):
            continue
        cards = d.get("candidates") or []
        ids = {p.get("id") for p in cards}
        if len(ids) != len(cards) or d.get("context_target") not in ids:
            continue
        for c in cards:
            child, parent = c.get("id"), c.get("visible_parent_id")
            if not child or not re.fullmatch("[0-9]{1,25}", str(child)):
                continue
            if not parent or parent not in ids:
                continue
            if (
                child != d["context_target"]
                and c.get("visible_thread_target") != d["context_target"]
            ):
                continue
            upstream = exact(d, parent)
            if not (
                0
                < (upstream.get("source_event_at") or 0)
                <= (c.get("source_event_at") or 0)
                <= (d.get("read_observed_at") or 0)
            ):
                continue
            for card in (c, upstream):
                identity = (handle(card).casefold(), card["source_event_at"])
                if authors.setdefault(card["id"], identity) != identity:
                    raise ValueError("parent_identity_conflict")
            if parents.setdefault(child, parent) != parent:
                raise ValueError("parent_binding_unverified")
            observed[child] = max(observed.get(child, 0), d["read_observed_at"])
    path = [post_id(url)]
    while path[-1] in parents:
        if parents[path[-1]] in path or len(path) > 4:
            raise ValueError("parent_binding_unverified")
        path.append(parents[path[-1]])
    return dict(
        ids=path,
        edge_times=[observed[n] for n in path[:-1]],
        review_only=True,
        publication_authorized=False,
    )


def page_issue(d, via, number, *, evidence_only=False):
    if d.get("account_id") != via:
        return "ReaderAccountMismatch"
    if d.get("external_interactions") != 0:
        return "UnexpectedExternalInteraction"
    if d.get("review_only") or d.get("read_observation_source") == "fxembed":
        return "parent_native_required"
    if d.get("read_state") == "challenge" or d.get("account_block_reason") == "x_challenge":
        return "XChallengeRequired"
    if d.get("read_state") in ("blocked", "restricted") or d.get("account_block_reason"):
        return "AccountRestricted"
    if (
        d.get("context_target") != number
        or not d.get("target_visible")
        or d.get("read_state") not in ("observed", "partial")
        or d.get("account_block_reason")
        or d.get("interaction_blocked")
        or d.get("interaction_skip")
        or d.get("brand_review_required")
        or d.get("comments_disabled")
        or d.get("reply_allowed") is False
        or any(
            (d.get("context_layout_diagnostics") or {}).get(k)
            for k in ("conflicting_edges", "conversation_conflict", "ambiguous_cards")
        )
        or re.search(
            "captcha|challenge|restrict|block|login|limit|verification",
            str(d.get("reason") or ""),
            re.I,
        )
    ):
        return d.get("error") or "parent_binding_unverified"
    if evidence_only:
        return d.get("error")
    if d.get("error") or d.get("evidence_issue"):
        return d.get("error") or d["evidence_issue"]
    if d.get("comment_state") not in ("visible", "empty"):
        return "parent_binding_unverified"
    return None


def visible_edge(parent, child):
    return any(
        str(c.get("id")) == child
        and str(c.get("visible_parent_id")) == parent.get("context_target")
        and c.get("visible_thread_target") == parent.get("context_target")
        for c in parent.get("visible_replies") or []
    )


async def resolve(url, data, hint, via, observe):
    """Leave the target unchanged. Record immediate parent separately from the verified root."""
    from preflight import observed_x_parent

    node, here = data, url
    wanted = post_id(hint) if hint and post_id(hint) != post_id(url) else None
    seen = [post_id(url)]
    pages = []
    missing = []
    for depth in range(5):
        direct = observed_x_parent(here, node)
        public = node.get("public_discussion") or {}
        public_parent = str(public.get("parent_hint") or "")
        via_hint = False
        if (
            public.get("source") == "fxembed"
            and public.get("review_only") is True
            and not node.get("public_issue")
            and re.fullmatch(r"[1-9][0-9]{0,24}", public_parent)
        ):
            if direct and post_id(direct) != public_parent:
                raise ValueError("parent_binding_unverified")
            if not direct:
                direct = "https://x.com/i/web/status/" + public_parent
                via_hint = True
        if not direct:
            if not pages and not wanted:
                return None
            if not pages:
                # Without a forward edge require a native reverse edge on the hinted post.
                direct = hint
            else:
                if wanted and seen[-1] != wanted:
                    raise ValueError("parent_binding_unverified")
                break
        number = post_id(direct)
        if number in seen or depth >= 4 or (wanted and seen[-1] == wanted):
            raise ValueError("parent_binding_unverified")
        forward = str(exact(node, seen[-1]).get("visible_parent_id")) == number
        parent = link(node, number) if forward else direct
        page = await observe(parent)
        # A missing branch can block drafting without erasing a verified parent ID.
        # Check identity and safety independently. Keep the native verdict intact.
        issue = page_issue(page, via, number)
        if (
            issue == "comments_unverified"
            and page.get("evidence_issue") == issue
            and page.get("target_visible")
            and page.get("discussion_scope") == "visible_only"
            and page.get("read_observation_source") == "playwright_visible_dom"
            and not page_issue(page, via, number, evidence_only=True)
        ):
            missing.append(number)
            issue = None
        if issue:
            data["unverified_ancestor"] = page
            raise ValueError(issue)
        if not forward and not visible_edge(page, seen[-1]):
            raise ValueError("parent_binding_unverified")
        child = exact(node, seen[-1])
        match = exact(page, number)
        if via_hint:
            attached = [p for p in page.get("visible_replies") or [] if p.get("id") == seen[-1]]
            if (
                len(attached) != 1
                or handle(attached[0]).casefold() != handle(child).casefold()
                or not child.get("source_event_at")
                or attached[0].get("source_event_at") != child["source_event_at"]
                or not match.get("source_event_at")
                or page.get("read_observation_source") != "playwright_visible_dom"
            ):
                raise ValueError("parent_binding_unverified")
        if forward and handle(match).casefold() != handle(exact(node, number)).casefold():
            raise ValueError("parent_author_unverified")
        if (
            child.get("source_event_at")
            and match.get("source_event_at")
            and (match["source_event_at"] > child["source_event_at"])
        ):
            raise ValueError("parent_time_conflict")
        # A URL from a search result cannot override a conflicting native chain.
        pages.append(page)
        seen.append(number)
        data["x_parent_ids"] = seen.copy()
        here, node = parent, page
    if not pages or (wanted and seen[-1] != wanted):
        raise ValueError("parent_binding_unverified")
    data.update(
        parent_read=pages[-1],
        intermediate_reads=pages[:-1],
        x_thread=dict(
            ids=seen,
            direct_parent_id=seen[1],
            main_id=seen[-1],
            main_url=here,
            evidence="native_permalink_chain",
            unresolved_comments=missing,
        ),
    )
    if missing:
        raise ValueError("comments_unverified")
    return here

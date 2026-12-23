"""Public, already rendered X posts only. No extra API call or hidden text."""

import re
from urllib.parse import urlsplit

ID = re.compile(r"[0-9]{1,25}")
BRAND = re.compile(
    r"(?<![a-z0-9])(?:aura\s*x(?:ailab)?\b|aurax\.one\b|com\.insvideo\.app\b|(?:id)?6779545792\b)",
    re.I,
)


def detail_edges(data, visible, facts=None):
    """Only keep public parent IDs for the same visible status IDs in this view."""
    links = {}
    stack = [data]
    budget = 18000
    while stack and budget:
        budget -= 1
        obj = stack.pop()
        if isinstance(obj, list):
            stack.extend(obj)
        elif isinstance(obj, dict):
            key, row = obj.get("rest_id"), obj.get("legacy")
            if (
                obj.get("__typename") == "Tweet"
                and isinstance(key, str)
                and key in visible
                and isinstance(row, dict)
                and row.get("id_str", key) == key
            ):
                parent = row.get("in_reply_to_status_id_str")
                for value in (parent, obj.get("in_reply_to_status_id_str")):
                    if isinstance(value, str) and ID.fullmatch(value):
                        links.setdefault(key, set()).add(value)
                if facts is not None:
                    thread = row.get("conversation_id_str") or obj.get("conversation_id_str")
                    count = row.get("reply_count")
                    if isinstance(thread, str) and ID.fullmatch(thread):
                        facts.setdefault(key, set()).add(
                            (thread, count if type(count) is int else None)
                        )
            stack.extend(v for v in obj.values() if isinstance(v, (list, dict)))
    return links if not stack else {}


def visible_edges(scan, ids, facts=None, conflicts=None):
    # Observe only the browser's successful, native detail loads. Never persist a
    # response body, headers, account data or any off-screen post as evidence.
    edges = {}
    for response in getattr(scan, "detail_views", ()):
        u = urlsplit(response.url)
        if (
            u.scheme != "https"
            or u.netloc not in ("x.com", "www.x.com", "api.x.com", "api.twitter.com", "twitter.com")
            or u.path.rstrip("/").split("/")[-1] != "TweetDetail"
        ):
            continue
        try:
            for key, values in detail_edges(response.json(), ids, facts).items():
                edges.setdefault(key, set()).update(values)
        except Exception:
            continue
    if conflicts is not None:
        conflicts.update(key for key, vals in edges.items() if len(vals) > 1)
    return {key: next(iter(values)) for key, values in edges.items() if len(values) == 1}


def scope(posts, target, parents, diagnostics, dom=None, facts=None, conflicts=None):
    """Walk exact parents, never assume the next card or a quote is a reply."""
    dom = dom or {}
    lookup = {p["id"]: p for p in posts}
    if target not in lookup or len(posts) != len(lookup):
        diagnostics["reply_scope"] = "unverified"
        return
    # A rendered recommendation can precede the heading. Only a distinct,
    # unambiguous conversation of the visible card proves that it is unrelated.
    # Reply counts may change between native pages. A different conversation
    # for the same ID, however, invalidates every path through that ID.
    threads = {k: {cid for cid, _ in v} for k, v in (facts or {}).items()}
    info = {}
    for k, ids in threads.items():
        if len(ids) == 1:
            counts = {n for _, n in facts[k] if type(n) is int and n >= 0}
            info[k] = (next(iter(ids)), max(counts, default=None))
    ambiguous = {k for k, ids in threads.items() if len(ids) > 1} | set(conflicts or ())
    if target in ambiguous:
        diagnostics.update(
            reply_scope="unverified", scope_incomplete=True, conversation_conflict=True
        )
        return
    thread, count = info.get(target, (None, None))
    other = {k for k, (cid, _) in info.items() if thread and cid != thread}
    after = [k for k in dom.get("after", ()) if k not in other]
    parent = parents.get(target)
    if parent and parent != target and parent in lookup and parent not in other | ambiguous:
        # Parent may itself be a reply. Keep only a platform-observed direct edge.
        lookup[target]["visible_parent_id"] = parent
    replies, hits = [], []
    by_thread = 0
    for key, post in lookup.items():
        if key == target or key in other or ("after" in dom and key not in after):
            continue
        cursor, seen = key, set()
        while (
            cursor in lookup
            and cursor not in seen
            and cursor != target
            and cursor not in other
            and cursor not in ambiguous
        ):
            seen.add(cursor)
            cursor = parents.get(cursor)
        if cursor != target:
            # A virtualized parent can be off-screen. Bind a visible
            # child to its native conversation root only, never a subthread.
            if (
                not thread
                or thread != target
                or not cursor
                or cursor in lookup
                or cursor in other
                or cursor in ambiguous
                or not seen
                or any(info.get(k, (None, None))[0] != target for k in seen)
            ):
                continue
            by_thread += 1
        if parents[key] in lookup:
            post["visible_parent_id"] = parents[key]
        post["visible_thread_target"] = target
        replies.append(key)
        if BRAND.search(post["text"]) or BRAND.search(post.get("query_visible_text", "")):
            hits.append(key)
    diagnostics.update(
        visible_reply_ids=replies,
        brand_review_ids=hits,
        visible_replies=len(replies),
        reply_scope="unverified",
        conflicting_edges=len(ambiguous),
        bound_by_conversation=by_thread,
        unassigned_ids=[key for key in after if key and key not in replies],
        missing_cards=sum(k not in lookup for k in after if k),
    )
    direct = [key for key in replies if parents[key] == target]
    reported = diagnostics.get("reported_reply_count")
    diagnostics.update(
        direct_reply_ids=direct,
        nested_replies=len(replies) - len(direct),
        direct_count_gap=max(0, reported - len(direct)) if type(reported) is int else None,
    )
    if replies:
        diagnostics["reply_scope"] = "visible_chain"
        diagnostics["reply_visibility"] = "partial_replies"
    elif (
        diagnostics.get("reported_reply_count") == 0
        and not dom.get("collapsed")
        and (dom.get("empty_boundary") or (count == 0 and dom.get("stable_empty")))
        and count in (None, 0)
        and not dom.get("busy")
        and not dom.get("incomplete")
        and not after
    ):
        diagnostics.update(reply_scope="visible_empty", reply_visibility="zero_replies_reported")
    elif diagnostics.get("reported_reply_count"):
        diagnostics["reply_visibility"] = "replies_unavailable"
    # A "show more" control is not itself a visible reply. It rules out
    # an empty thread, but does not invalidate individually verified edges.
    if dom.get("collapsed"):
        diagnostics["collapsed_replies"] = True
        diagnostics["scope_incomplete"] = True
    if dom.get("busy") or dom.get("incomplete") or any(k not in replies for k in after):
        diagnostics["scope_incomplete"] = True
        diagnostics["scope_busy"] = bool(dom.get("busy"))
        diagnostics["scope_hidden_or_ambiguous"] = bool(dom.get("incomplete"))
        diagnostics["scope_unassigned_cards"] = sum(k not in replies for k in after)

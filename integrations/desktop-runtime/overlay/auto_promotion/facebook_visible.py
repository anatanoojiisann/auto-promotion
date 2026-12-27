"""Bound public Facebook text to one active post. Never infer publication rights."""

import re
from urllib.parse import parse_qs, urlsplit

FB = "www.facebook.com"
DOT = "\u00b7"
EMPTY = re.compile(
    r"^(?:尚無留言|還沒有留言|还没有任何评论哦?|还没有评论|No comments yet|Be the first to comment)[!。]?$",
    re.I,
)
COUNT = re.compile(r"^[\d,.\s]+[萬万kKmM]?$")
TRANSLATION = re.compile(
    r"^(?:[·\s]*)(?:查看翻译|隐藏翻译|查看原文|查看翻譯|隱藏翻譯|為此翻譯評分|翻譯年糕|See translation|Hide translation)$",
    re.I,
)
META = {
    "AI 内容",
    "AI 內容",
    "AI info",
    "AI content",
    DOT,
    "关注",
    "追蹤",
    "Follow",
    "Sponsored",
    "赞助",
}


def lines(text):
    return [s for line in text.splitlines() if (s := line.replace("\ufeff", "").strip())]


def path(url):
    u = urlsplit(url)
    if u.scheme != "https" or u.netloc != FB or u.fragment:
        return ""
    return u.path.rstrip("/")


def reel_text(target, data):
    """Require identical author and agreeing caption in the original and comment panel."""
    contexts = data.get("context") or []
    if not contexts or not all(isinstance(s, str) for s in contexts):
        return None
    blocks = []
    panels = 0
    for raw in dict.fromkeys(contexts):
        seq = lines(raw)
        ends = [i for i, s in enumerate(seq) if s in {"评论", "留言", "Comments"}]
        if len(ends) > 1:
            return None
        if ends:
            seq = seq[: ends[0]]
        elif "Reels" in seq:
            seq = seq[: seq.index("Reels")]
        else:
            return None
        starts = [
            i
            for i in range(len(seq) - 2)
            if seq[i + 1] == DOT and seq[i + 2] in ("关注", "追蹤", "Follow")
        ]
        # An earlier loading frame can contain only the player. It must
        # corroborate the panel; never promote a single header on its own.
        if not starts or len(starts) > 2 or (ends and len(starts) != 2):
            return None
        if ends:
            panels += 1
        for first, last in zip(starts, starts[1:] + [len(seq)]):
            owner, body = seq[first], []
            for s in seq[first + 3 : last]:
                if TRANSLATION.fullmatch(s) or COUNT.fullmatch(s):
                    break
                if not body and (
                    s in META or re.search(r" · (原声|原聲|Original audio)$", s, re.I)
                ):
                    continue
                body.append(s)
            caption = "\n".join(body).strip()
            if not caption or EMPTY.fullmatch(caption):
                return None
            clipped = re.search(r"(?:…|\.{3})\s*(?:展开|展開|See more|查看更多)?$", caption, re.I)
            caption = re.sub(
                r"\s*(?:收起|See less)$", "", caption[: clipped.start()] if clipped else caption
            ).strip()
            if not caption:
                return None
            blocks.append((owner, caption, bool(clipped)))
    if not panels or len({b[0] for b in blocks}) != 1:
        return None
    whole = {text for _, text, clipped in blocks if not clipped}
    if len(whole) != 1:
        return None
    text = whole.pop()
    if not all(text.startswith(part) for _, part, _ in blocks):
        return None
    return dict(
        url=target,
        author=blocks[0][0],
        body=text[:4000],
        published=None,
        source="exact_original",
        evidence="matching_visible_reel_headers",
        translated_possible=True,
    )


def reel_header_evidence(target, data, current):
    """Keep missing caption, missing panel and uncaptioned UI distinct.

    A single byline needs the exact story's matching author and native
    profile key. Earlier frames must not contradict the final observation.
    """
    contexts = data.get("context") or []
    status = {"state": "unverified"}
    if (
        not contexts
        or not all(isinstance(s, str) for s in contexts)
        or not data.get("reel_comment_control_opened")
        or data.get("context_reason")
        or current.get("url") != target
        or current.get("source") != "exact_original"
        or not current.get("published")
    ):
        return status, None
    clock = current.get("clock_diagnostics") or {}
    if clock.get("conflict") or clock.get("limited") or clock.get("distinct_times") != 1:
        return status, None
    story = current.get("reel_story") or {}
    if story.get("revision") != "reel-fields-v1" or not clock.get("bound_fragments"):
        return status, None
    status.update(
        story_empty=story.get("explicit_empty"),
        story_messages=story.get("message_count"),
        feedback_count=story.get("feedback_count"),
        story_authors=story.get("author_count"),
        viewer_can_comment=story.get("viewer_can_comment"),
        permission_conflict=story.get("permission_conflict"),
    )
    if story.get("message_count", 0) > 1 or story.get("author_count", 0) > 1:
        return dict(status, state="ambiguous_story"), None
    final = lines(contexts[-1])

    def headers(seq):
        return [
            i
            for i in range(len(seq) - 2)
            if seq[i + 1] == DOT and seq[i + 2] in ("关注", "追蹤", "Follow")
        ]

    def panel(seq):
        return [i for i, s in enumerate(seq) if s in {"评论", "留言", "Comments"}]

    cuts = panel(final)
    if len(cuts) != 1:
        return status, None
    last = final[: cuts[0]]
    starts = headers(last)
    if not starts or len({last[i] for i in starts}) != 1:
        return status, None
    author = last[starts[0]]
    composer = data.get("composer_review") or {}
    bound_owner = (
        composer.get("revision") == "fb-composer-v1"
        and composer.get("target") == target
        and composer.get("ready") is True
        and composer.get("author_basis") == "story_profile"
        and composer.get("author") == story.get("author") == author
        and story.get("author_count") == 1
    )
    if len(starts) != 2 and not bound_owner:
        return status, None
    if (
        not 1 < len(author) <= 250
        or author in META
        or COUNT.fullmatch(author)
        or any(v and v != author for v in (current.get("author"), story.get("author")))
    ):
        return dict(status, state="author_conflict"), None
    pairs = []
    for raw in contexts:
        seq = lines(raw)
        end = panel(seq)
        if len(end) > 1:
            return status, None
        seq = seq[: end[0]] if end else seq[: seq.index("Reels")] if "Reels" in seq else seq
        slots = headers(seq)
        if (len(slots) > 2 and not bound_owner) or any(seq[i] != author for i in slots):
            return dict(status, state="author_conflict"), None
        frame = []
        for a, b in zip(slots, slots[1:] + [len(seq)]):
            text = []
            for s in seq[a + 3 : b]:
                if TRANSLATION.fullmatch(s) or COUNT.fullmatch(s):
                    break
                if not text and (
                    s in META or re.search(r" · (原声|原聲|Original audio)$", s, re.I)
                ):
                    continue
                text.append(s)
            clean = "\n".join(text).strip()
            clean = re.sub(r"\s*(?:收起|See less)$", "", clean).strip()
            clipped = re.search(r"(?:…|\.{3})\s*(?:展开|展開|See more|查看更多)?$", clean, re.I)
            frame.append(((clean[: clipped.start()] if clipped else clean).strip(), bool(clipped)))
        pairs.append(frame)
    if len(pairs[-1]) != 2 and not bound_owner:
        return status, None
    status.update(
        confirmed_headers=True, frames=len(pairs), author_confirmed=story.get("author") == author
    )
    primary = dict(current, author=author)
    primary.pop("reel_story", None)
    complete = reel_text(target, dict(data, context=contexts[-1:]))
    if complete and complete.get("author") == author and len(complete["body"]) < 4000:
        body = complete["body"]
        if all(
            not t or t == body or (cut and body.startswith(t))
            for frame in pairs
            for t, cut in frame
        ):
            primary.update(
                body=body, evidence="settled_matching_reel_headers", translated_possible=True
            )
            return dict(status, state="settled_headers"), primary
    message = story.get("message")
    if (
        message
        and story.get("author") == author
        and story.get("message_count") == 1
        and all(
            not t or t == message or (cut and message.startswith(t))
            for frame in pairs
            for t, cut in frame
        )
    ):
        primary.update(body=message, evidence="exact_reel_story_message")
        return dict(status, state="bound_message"), primary
    if all(not t and not cut for frame in pairs for t, cut in frame) and not story.get(
        "message_count"
    ):
        return dict(status, state="no_visible_caption"), primary
    return dict(status, state="caption_incomplete"), primary


def public_body(target, row):
    """Use the exact author link + timestamp header. Never use a comment as body."""
    seq = lines(row.get("text", ""))
    author_path = path(target).split("/posts/")[0]

    def owner_link(a):
        href = a.get("href", "")
        p = path(href)
        params = parse_qs(urlsplit(href).query, keep_blank_values=True)
        return (
            p == author_path
            and not set(params) & {"comment_id", "reply_comment_id", "fbid", "story_fbid"}
            or p == "/profile.php"
            and author_path[1:].isdigit()
            and params == {"id": [author_path[1:]]}
        )

    names = {
        a.get("text", "").strip()
        for a in row.get("links", [])
        if owner_link(a)
        and a.get("text", "").strip()
        and not re.match(r"^(?:上線狀態指標|在线状态指示|Online status indicator)", a["text"])
    }
    # Facebook repeats navigation labels before the real author in a dialog.
    seq = [s for s in seq if s != "Facebook"]
    if len(names) != 1:
        return None
    name = names.pop()
    owners = [i for i, s in enumerate(seq[:14]) if s == name]
    if not owners and seq and seq[0] in (name + " 的貼文", name + " 的帖子", name + "'s post"):
        owners = [
            i
            for i, s in enumerate(seq[:12])
            if s.startswith(name + "──和 ")
            or re.fullmatch(re.escape(name) + r" 在相簿「[^」]+」新增了相片", s)
        ]
    if not owners or owners[0] > 12:
        return None
    seq = seq[owners[0] + 1 :]
    times = [
        i
        for i, s in enumerate(seq[:12])
        if re.search(r"^\d{4}年\d{1,2}月\d{1,2}日.*\d{1,2}:\d\d$", s)
    ]
    if not times or any(
        EMPTY.fullmatch(s) or s in {"Reply", "回覆", "回复"} for s in seq[: times[0]]
    ):
        return None
    stamp = times[0]
    body = []
    for s in seq[stamp + 1 :]:
        if not body and (
            s in META or "\u034f" in s or re.fullmatch(r"\d+\s*(?:小时|小時|天|分钟|分鐘|[hm])", s)
        ):
            continue
        if (
            TRANSLATION.fullmatch(s)
            or COUNT.fullmatch(s)
            or s in {name, "点赞", "讚", "评论", "留言", "Like", "Comment", "Reply"}
            or EMPTY.fullmatch(s)
            or re.match(r"^\d{4}年\d+月", s)
        ):
            break
        body.append(s)
    else:
        return None
    if any(s in {"點擊開始遊戲", "开始玩", "開始玩", "Play game", "留言搶頭香。"} for s in body):
        return None
    complete = (
        body
        and not re.fullmatch(r"\+?\d[\d,.]*", "".join(body))
        and not re.search(r"(?:展开|展開|See more|查看更多|顯示更多)$", body[-1], re.I)
    )
    result = dict(
        url=target,
        author=name,
        body="\n".join(body)[:4000] if complete else None,
        published=None,
        displayed_time=seq[stamp],
        source="exact_original",
        evidence="visible_post_header",
        translated_possible=True,
    )
    if complete and len("\n".join(body)) > 4000:
        result["body_truncated"] = True
    # Preserve a labelled age only when it directly precedes the exact header
    # and both visible forms agree. The absolute tooltip has no timezone.
    age = (
        re.fullmatch(
            r"(\d{1,3})\s*(小时|小時|分钟|分鐘|天)[，,]\s*(?:大約|约|約|大约)?\s*\1\s*\2前[，,]\s*查看(?:帖子|貼文)",
            seq[stamp - 1],
        )
        if stamp
        else None
    )
    if age:
        result.update(displayed_absolute=seq[stamp], displayed_time=age[1] + age[2] + "前")
    return result if complete or age else None


def profile_placeholder(row, link, *, reel=False):
    """Identify an author's profile anchor, never a comment permalink.

    Facebook can attach a nonnumeric comment query to an author's profile.
    The browser deliberately labels that value ``invalid``; it must not be
    used as proof of a comment or treated as a conflicting reel permalink.
    """
    href = link.get("href", "")
    u = urlsplit(href)
    p = path(href)
    query = parse_qs(u.query, keep_blank_values=True)
    if (
        query.get("comment_id") != ["invalid"]
        or "reply_comment_id" in query
        or set(query) - {"id", "comment_id"}
    ):
        return False
    if p == "/profile.php":
        if len(query.get("id", [])) != 1 or not query["id"][0].isdigit():
            return False
    elif (
        not re.fullmatch(r"/[A-Za-z0-9._-]+", p)
        or "id" in query
        or p.lower().endswith(".php")
        or p.lower() in {"/reel", "/reels", "/watch", "/groups", "/share", "/videos"}
    ):
        return False
    if reel:
        # The author name may span several nodes or be preceded by a badge.
        # This path has no numeric comment identity and cannot bind a row.
        # reel_discussion independently requires a unique numeric permalink.
        return True
    author = next(iter(lines(row.get("text", ""))), "")
    return bool(
        author
        and any(
            other.get("href") == href and other.get("text", "").strip() == author
            for other in row.get("links", [])
        )
    )


def reel_discussion(wanted, data):
    """Bind each visible row through its own permalink, never through position."""
    chrome_panel = (
        data.get("layout") == "reel"
        and data.get("read_state") == "observed"
        and data.get("comment_state") == "visible"
        and not data.get("context_reason")
        and (data.get("context") or [])[:1] == ["reel_thread_opened_v6"]
        and path(data.get("url") or "") == wanted
        and re.fullmatch(r"/reel/\d+", wanted)
    )
    if (not data.get("reel_comment_control_opened") and not chrome_panel) or not data.get(
        "articles"
    ):
        return data
    selected = {}
    for row in data["articles"]:
        ids = set()
        ignored = []
        for link in row.get("links", []):
            href = link.get("href", "")
            query = parse_qs(urlsplit(href).query, keep_blank_values=True)
            if not ({"comment_id", "reply_comment_id"} & query.keys()):
                continue
            if profile_placeholder(row, link, reel=True):
                ignored.append(link)
                continue
            if (
                path(href) != wanted
                or not re.fullmatch(r"\d+", query.get("comment_id", [""])[0])
                or len(query["comment_id"]) != 1
                or set(query) - {"comment_id", "reply_comment_id"}
                or (
                    "reply_comment_id" in query
                    and (
                        len(query["reply_comment_id"]) != 1
                        or not query["reply_comment_id"][0].isdigit()
                    )
                )
            ):
                return dict(data, comment_state="unverified", context_reason="reel_link_conflict")
            ids.add((query["comment_id"][0], query.get("reply_comment_id", [""])[0]))
        if len(ids) != 1 or not row.get("text", "").strip():
            return dict(data, comment_state="unverified", context_reason="reel_row_unbound")
        k = ids.pop()
        if k in selected and selected[k]["text"] != row["text"]:
            return dict(data, comment_state="unverified", context_reason="reel_row_changed")
        # Retain excluded profile anchors separately for audit. Downstream
        # checks must see only independently bound comment permalinks.
        selected[k] = (
            dict(
                row,
                links=[link for link in row.get("links", []) if link not in ignored],
                ignored_profile_links=ignored,
            )
            if ignored
            else row
        )
    # Store one level of exact permalink ancestry. Never manufacture a
    # missing top-level comment, or infer deeper ancestry from DOM order.
    paths = {}
    for parent, child in selected:
        key = child or parent
        if (
            child == parent
            or key in paths
            or not re.fullmatch(r"[1-9][0-9]{0,24}", key)
            or not re.fullmatch(r"[1-9][0-9]{0,24}", parent)
        ):
            return dict(data, comment_state="unverified", context_reason="reel_parent_conflict")
        paths[key] = parent if child else None
    if any(parent and paths.get(parent) for parent in paths.values()):
        return dict(data, comment_state="unverified", context_reason="reel_parent_conflict")
    edges = [
        dict(id=key, parent_id=parent, parent_visible=parent in paths)
        for key, parent in paths.items()
    ]
    return dict(
        data,
        articles=list(selected.values()),
        comment_state="visible",
        comment_edges=edges,
        ignored_reel_profiles=sum(
            len(r.get("ignored_profile_links", ())) for r in selected.values()
        ),
        thread_binding="reel_comment_permalinks",
        coverage_complete=False,
    )


def clean_post_rows(rows, wanted):
    """Exclude author-only placeholders corroborated by the named child and its real link."""
    profiles = {}
    clean = []
    for row in rows:
        links = row.get("links", [])
        genuine = [a for a in links if comment_key(a.get("href", ""), wanted)]
        if len(genuine) != 1:
            continue
        for link in links:
            if profile_placeholder(row, link):
                profiles[link["href"]] = (row.get("text", ""), genuine[0]["href"])
    for row in rows:
        links = row.get("links", [])
        urls = {a.get("href") for a in links}
        ignored = []
        for a in links:
            text, ref = profiles.get(a.get("href"), ("", None))
            # Enclosing rows cap the number of links. In that case require
            # the full, unique child text and the exact same profile anchor.
            if (
                text
                and row.get("text", "").count(text) == 1
                and (
                    ref in urls
                    or any(
                        a == link
                        for child in rows
                        if child.get("text") == text
                        for link in child.get("links", [])
                    )
                )
            ):
                ignored.append(a)
        clean.append(
            dict(
                row,
                links=[a for a in links if a not in ignored],
                ignored_profile_links=ignored,
            )
            if ignored
            else row
        )
    return clean


def comment_key(href, wanted):
    """Only a direct numeric comment or child on a normal post of this owner."""
    p = path(href)
    args = parse_qs(urlsplit(href).query, keep_blank_values=True)
    if p == "/permalink.php":
        owners = args.pop("id", [])
        stories = args.pop("story_fbid", [])
        if (
            len(owners) != 1
            or not re.fullmatch("[1-9][0-9]*", owners[0])
            or len(stories) != 1
            or not re.fullmatch("pfbid[A-Za-z0-9]{15,200}", stories[0])
        ):
            return None
        p = f"/{owners[0]}/posts/{stories[0]}"
    if (
        not re.fullmatch(r"/[\w.-]+/posts/(?:pfbid[A-Za-z0-9]{15,200}|[0-9]+)", p)
        or p.rsplit("/", 1)[0] != wanted.rsplit("/", 1)[0]
    ):
        return None
    if set(args) not in ({"comment_id"}, {"comment_id", "reply_comment_id"}):
        return None
    if any(len(v) != 1 or not re.fullmatch("[1-9][0-9]*", v[0]) for v in args.values()):
        return None
    return (p, args["comment_id"][0], args.get("reply_comment_id", [""])[0])


def post_sample(target, data):
    """Observe one owner, one post card, one set of native child links. No URL rewriting."""
    wanted = path(target)
    if (
        not re.fullmatch(r"/[\w.-]+/posts/pfbid[A-Za-z0-9]{15,200}", wanted)
        or path(data.get("url", "")) != wanted
        or data.get("interaction_skip")
        or data.get("read_state") != "observed"
        or data.get("external_interactions") != 0
        or not data.get("identity_observed_at")
        or not data.get("observed_at")
    ):
        return
    rows = data.get("articles", [])
    roots = [
        r
        for r in rows
        if any(a.get("href", "").rstrip("/") == target.rstrip("/") for a in r.get("links", []))
    ]
    if len(roots) != 1:
        return
    root = roots[0]
    original = public_body(target, root)
    if (
        not original
        or not original.get("author")
        or not 25 <= len(original.get("body") or "") < 4000
        or not original.get("displayed_absolute")
    ):
        return
    parents, headers, nested, children = set(), set(), set(), {}
    post_links = set()
    for row in rows:
        keys = set()
        # A standalone avatar with no comment anchor proves nothing. Exclude
        # the entire child from both samples, never use it as evidence.
        refs = row.get("links", [])
        if row is not root and len(refs) == 1 and not refs[0].get("text"):
            avatar = refs[0].get("href", "")
            if (
                re.fullmatch(r"/[A-Za-z0-9._-]+", path(avatar))
                and not path(avatar).lower().endswith(".php")
                and urlsplit(avatar).query == "comment_id=invalid"
            ):
                continue
        for link in row.get("links", []):
            href = link.get("href", "")
            p = path(href)
            if set(parse_qs(urlsplit(href).query, keep_blank_values=True)) & {
                "comment_id",
                "reply_comment_id",
            }:
                key = comment_key(href, wanted)
                if not key:
                    return
                keys.add(key)
                parents.add(key[0])
            elif re.search(r"/(?:posts|permalink|reel)/", urlsplit(href).path):
                if (
                    row is not root
                    or not p
                    or "?" in href
                    or not re.fullmatch(r"/[\w.-]+/posts/pfbid[A-Za-z0-9]{15,200}", p)
                    or p.rsplit("/", 1)[0] != wanted.rsplit("/", 1)[0]
                ):
                    return
                post_links.add(p)
                # A music credit can link back to this post. It is not a timestamp.
                credit = lines(link.get("text", ""))
                if (
                    p == wanted
                    and len(credit) == 2
                    and credit[1].startswith("· ")
                    and credit == lines(original["body"])[:2]
                ):
                    continue
                if not TRANSLATION.fullmatch(link.get("text", "").strip()):
                    headers.add(p)
        if row is root:
            nested = keys
        elif keys:
            if len(keys) != 1 or not row.get("text", "").strip():
                return
            key = keys.pop()
            if key in children:
                return
            children[key] = row
    if len(parents) != 1 or len(headers) != 1:
        return
    parent = parents.pop()
    if post_links - {wanted, parent}:
        return
    if not re.fullmatch(
        r"/[\w.-]+/posts/pfbid[A-Za-z0-9]{15,200}", parent
    ) or headers.pop() not in (wanted, parent):
        return
    shared = {
        key: row["text"]
        for key, row in children.items()
        if key in nested and not key[2] and root["text"].count(row["text"]) == 1
    }
    if not shared:
        return
    return dict(
        url="https://" + FB + parent,
        root=root,
        children=children,
        shared=shared,
        original=original,
    )


def discussion_evidence(target, data):
    """Expose references to the actual visible rows without changing eligibility or order."""
    if (
        not target
        or not isinstance(data, dict)
        or data.get("read_state") != "observed"
        or data.get("external_interactions") != 0
        or data.get("interaction_skip")
        or data.get("interaction_blocked")
        or data.get("comment_state") != "visible"
        or data.get("thread_binding")
        not in {"exact_permalink", "native_story_permalink", "reel_comment_permalinks"}
    ):
        return data
    wanted = path(target)
    if not wanted or wanted != path(data.get("url") or "") or urlsplit(target).query:
        return data
    accepted = {wanted}
    proof = data.get("post_proof") or {}
    original = data.get("original") or {}
    alias = proof.get("native_permalink") or ""
    story = str(original.get("post_id") or "")
    if (
        data["thread_binding"] == "native_story_permalink"
        and story.isdigit()
        and story == str(proof.get("post_id"))
        and proof.get("target_link_visible") is True
        and proof.get("binding") in {"canonical_story_id", "visible_target_and_public_caption"}
        and re.fullmatch(r"/[\w.-]+/posts/(?:pfbid[a-zA-Z0-9]{15,200}|[0-9]+)", path(alias))
        and not urlsplit(alias).query
    ):
        accepted.add(path(alias))
    refs, conflicted = {}, set()
    for i, row in enumerate(data.get("articles", [])):
        if not row.get("text", "").strip():
            continue
        found = set()
        for link in row.get("links", []):
            href = link.get("href") or ""
            if path(href) not in accepted:
                continue
            q = parse_qs(urlsplit(href).query, keep_blank_values=True)
            if set(q) not in ({"comment_id"}, {"comment_id", "reply_comment_id"}) or any(
                len(v) != 1 or not re.fullmatch("[1-9][0-9]{0,24}", v[0]) for v in q.values()
            ):
                continue
            root = q["comment_id"][0]
            child = q.get("reply_comment_id", [None])[0]
            if root != child:
                found.add((child or root, root if child else None, href))
        if len(found) != 1:
            continue
        cid, root, href = found.pop()
        if cid in refs and refs[cid]["root_comment_id"] != root:
            conflicted.add(cid)
        # Prefer a dedicated row over an enclosing post containing the same link.
        if cid not in refs or refs[cid]["row"] == 0:
            refs[cid] = dict(id=cid, root_comment_id=root, href=href, row=i)
    for cid in conflicted:
        refs.pop(cid, None)
    safe = [
        v
        for v in refs.values()
        if v["root_comment_id"] not in conflicted
        and not (refs.get(v["root_comment_id"]) or {}).get("root_comment_id")
    ]
    hints = sorted(
        {
            s.strip()
            for s in data.get("controls", [])
            if isinstance(s, str)
            and re.fullmatch(
                r"Most relevant|All comments|Newest|Most recent|最相关|最相關|所有留言|全部评论|最新留言|最新评论|由新到舊",
                s.strip(),
                re.I,
            )
        }
    )
    return dict(
        data,
        visible_comment_refs=safe,
        discussion_scope="visible_only",
        visible_comment_count=len(safe),
        comment_order_labels=hints,
        coverage_complete=False,
        chronological_order_verified=False,
    )


def read_bound_post(target, read):
    """One additional same-account read at most. Alias observations are research only."""
    pending = []
    first = read(target, pending)
    if not pending or first.get("reason") != "FacebookPostAmbiguous":
        return first
    raw = pending[0]
    a = post_sample(target, raw)
    if not a or a["url"] == target.rstrip("/"):
        return first
    other = read(a["url"], None)
    if other.get("interaction_skip"):
        return dict(first, interaction_skip=other["interaction_skip"])
    if other.get("thread_binding") != "exact_permalink" or other.get("comment_state") != "visible":
        return dict(first, secondary_issue=other.get("reason") or "FacebookAliasUnconfirmed")
    b = post_sample(a["url"], other)
    if (
        not b
        or a["url"] != b["url"]
        or raw.get("account_id") != other.get("account_id")
        or not 0 <= other["observed_at"] - raw["observed_at"] < 180
        or any(
            a["original"][k] != b["original"][k] for k in ("author", "body", "displayed_absolute")
        )
    ):
        return first
    shared = sorted(k[1] for k, v in a["shared"].items() if b["shared"].get(k) == v)
    if not shared:
        return first
    # No invented native links. Only the intersection can be used to corroborate
    # the page. Other rows remain scoped to the independently opened permalink.
    root = a["root"]
    return dict(
        raw,
        original=a["original"],
        articles=[root, *a["children"].values()],
        context=[root["text"][:4000]],
        body_excerpt=root["text"][:4000],
        thread_binding="corroborated_permalink",
        comment_state="visible",
        review_only=True,
        coverage_complete=False,
        post_alias_evidence=dict(
            target=target,
            observed_url=a["url"],
            shared_ids=shared,
            second_observed_at=other["observed_at"],
            second_read_id=other.get("read_id"),
            displayed_absolute=a["original"]["displayed_absolute"],
        ),
    )


def focus(target, data, pending=None):
    if (
        not isinstance(data, dict)
        or data.get("read_state") != "observed"
        or data.get("external_interactions", 0)
        or data.get("interaction_skip")
        or not path(target)
        or path(target) != path(data.get("url", ""))
    ):
        return data
    wanted = path(target)
    if set(parse_qs(urlsplit(data["url"]).query, keep_blank_values=True)) & {
        "comment_id",
        "reply_comment_id",
        "story_fbid",
        "fbid",
        "multi_permalinks",
    }:
        return dict(
            read_state="unobservable", reason="FacebookReadTargetChanged", external_interactions=0
        )
    current = data.get("original") or {}
    if re.fullmatch(r"/reel/\d+", wanted):
        for block in data.get("context", []):
            if not isinstance(block, str):
                continue
            for line in lines(block):
                if line in {
                    "页面目前无法显示",
                    "目前無法顯示此頁面",
                    "This page isn't available right now",
                }:
                    return dict(
                        data,
                        read_state="unobservable",
                        reason="FacebookPageUnavailable",
                        comment_state="unverified",
                        coverage_complete=False,
                    )
                if re.fullmatch(
                    r"只有关注此个人主页超过\s*\d+\s*小时的用户以及好友能评论[。.]?|只有好友能评论[。.]?|Only (?:friends|followers) can comment[.]?",
                    line,
                    re.I,
                ):
                    return dict(
                        data,
                        interaction_skip={
                            "scope": "target",
                            "reason": "participation_restricted",
                            "evidence": line,
                        },
                        comment_state="unverified",
                    )
        data = reel_discussion(wanted, data)
        # Only keep compact proof in the MCP response. Do not forward
        # uncorroborated story fragments, raw page JSON or access tokens.
        if current.get("reel_story"):
            proof, stable = reel_header_evidence(target, data, current)
            current = {k: v for k, v in current.items() if k != "reel_story"}
            data = dict(data, original=current, reel_fields=proof)
            panel = (data.get("reel_pages") or {}).get("panel") or {}
            control = data.get("comment_control") or {}
            if (
                proof.get("confirmed_headers")
                and panel.get("consecutive_final")
                and proof.get("state") == "no_visible_caption"
                and proof.get("author_confirmed")
                and proof.get("story_empty") is True
                and proof.get("story_messages") == 0
                and not current.get("body")
                and not panel.get("caption_expanded")
            ):
                proof["caption_explicitly_empty"] = True
            if (
                proof.get("confirmed_headers")
                and data.get("thread_binding") == "reel_comment_permalinks"
                and panel.get("frames", 0) >= 3
                and panel.get("frames_with_editors") == 0
                and control.get("count") == 0
                and control.get("editable_nodes") == 0
                and control.get("hidden_nodes") == 0
                and not control.get("placeholder_only")
            ):
                proof["editor_absent_across_frames"] = True
            if proof.get("viewer_can_comment") is False and not proof.get("permission_conflict"):
                data = dict(
                    data,
                    comments_disabled=True,
                    interaction_skip=dict(
                        scope="target",
                        reason="reel_viewer_cannot_comment",
                        evidence="exact_reel_story",
                    ),
                )
            if stable and not current.get("body"):
                current = stable
                data = dict(data, original=stable)
            if proof.get("state") in ("author_conflict", "ambiguous_story"):
                return dict(
                    data, context_reason="reel_original_conflict", comment_state="unverified"
                )
        if current.get("clock_diagnostics"):
            data = dict(data, clock_diagnostics=current["clock_diagnostics"])
        if not current.get("body") and data.get("reel_comment_control_opened") is True:
            original = reel_text(target, data)
            if original:
                if (
                    current.get("url") == target
                    and current.get("source") == "exact_original"
                    and current.get("published")
                ):
                    original.update(
                        published=current["published"],
                        time_source=current.get("time_source", "original"),
                    )
                return dict(data, original=original)
        return data
    if not re.fullmatch(r"/[\w.-]+/posts/\w+", wanted):
        return data
    data = dict(data, articles=clean_post_rows(data.get("articles", []), wanted))
    roots, replies, conflict = [], [], False
    for row in data.get("articles", []):
        main, child, other = False, False, False
        for link in row.get("links", []):
            href = link.get("href", "")
            q = parse_qs(urlsplit(href).query, keep_blank_values=True)
            p = path(href)
            reply = bool(set(q) & {"comment_id", "reply_comment_id"})
            if reply and p == "/permalink.php":
                key = comment_key(href, wanted)
                if key and key[0] == wanted:
                    child = True
                else:
                    other = True
                continue
            if reply and p == wanted and not comment_key(href, wanted):
                conflict = True
            if not reply and re.match(
                r"^(?:隐藏|隱藏|Hide |Report |举报|檢舉)", link.get("text", ""), re.I
            ):
                continue
            if p == wanted and not set(q) & {"story_fbid", "fbid", "multi_permalinks"}:
                if reply:
                    child = True
                else:
                    main = True
            elif reply or re.search(r"/(?:posts|permalink|reel)/", p):
                other = True
        if main and other:
            conflict = True
        elif main:
            roots.append(row)
        elif child and not other:
            replies.append(row)
    if len(roots) == 1 and not conflict:
        # Rows outside the verified post are not discussion evidence.
        for link in roots[0].get("links", []):
            u = urlsplit(link.get("href", ""))
            query = parse_qs(u.query)
            if (
                "comment_id" in query
                and (comment_key(link["href"], wanted) or (None,))[0] != wanted
            ):
                conflict = True
    if conflict or len(roots) != 1:
        if pending is not None and conflict:
            pending.append(data)
        return dict(
            read_state="unobservable",
            reason="FacebookPostAmbiguous" if conflict or roots else "FacebookPostBindingNotReady",
            url=target,
            external_interactions=0,
            coverage_complete=False,
        )
    root = roots[0]
    original = (
        current
        if current.get("body") and current.get("url") == target
        else public_body(target, root)
    )
    if (
        not (original or {}).get("body")
        and data.get("layout") == "dialog"
        and data.get("body_excerpt")
    ):
        original = public_body(target, dict(root, text=data["body_excerpt"])) or original
    if not original:
        original = current or None
    if not (original or {}).get("body"):
        # A clipped root is useful to an operator but is never the full body.
        short = lines(root.get("text", ""))
        positions = [
            i for i, s in enumerate(short[:14]) if re.fullmatch(r"\d{4}年\d+月\d+日.*\d\d?:\d\d", s)
        ]
        if len(positions) == 1:
            start = positions[0]
            chunk = short[start + 1 :]
            while chunk and (
                chunk[0] in META or re.fullmatch(r"\d+(?:小时|小時|分钟|分鐘|天)", chunk[0])
            ):
                chunk.pop(0)
            if (
                chunk
                and len(chunk[0]) >= 30
                and not any(EMPTY.fullmatch(s) for s in chunk)
                and any(
                    path(a.get("href", "")) == wanted and "?" not in a.get("href", "")
                    for a in root.get("links", [])
                )
            ):
                data = dict(data, header_excerpt=chunk[0][:220], excerpt_incomplete=True)
    text = root.get("text", "")
    empty = any(EMPTY.fullmatch(s) for s in lines(text)) and not replies
    state = "visible" if replies else "empty" if empty else "unverified"
    return dict(
        data,
        original=original,
        articles=[root] + replies,
        body_excerpt=text[:4000],
        context=[text[:4000]],
        comment_state=state,
        thread_binding="exact_permalink",
    )

"""Cross-check Facebook profile posts. No browser, queue, or sending methods."""

import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from . import desktop_site as site

ABS = re.compile(
    r"(\d{4})年(\d{1,2})月(\d{1,2})日\s*(?:(?:星期|周|週)[一二三四五六日天])?\s*(上午|下午)?\s*(\d{1,2}):(\d{2})"
)

ACCOUNT = site.account("fb_primary")
HOST = "www.facebook.com"
POST = re.compile(r"/([A-Za-z0-9._-]+)/posts/(pfbid[A-Za-z0-9]{15,200}|[1-9]\d{0,24})/?")
AGE = re.compile(r"\d+\s*(?:小时|小時|分钟|分鐘|天|周|週|[mhwd]|hrs?|days?)", re.I)
EMPTY = {
    "还没有任何评论哦",
    "还没有任何评论",
    "还没有评论",
    "尚無留言",
    "還沒有留言",
    "No comments yet",
    "Be the first to comment",
}
LIMITED = re.compile(
    r"(?:.{1,150} (?:限制了谁能评论这篇帖子|限制了誰能留言|limited who can comment on this post)|只有好友能评论|Only (?:friends|followers) can comment|评论已关闭|Comments (?:are|have been) turned off)[。.]?",
    re.I,
)


def norm(t):
    return (
        " ".join(t.replace("\ufeff", "").replace("\u200b", "").split())
        if isinstance(t, str)
        else ""
    )


def url(u):
    if not isinstance(u, str) or re.search(r"[\x00-\x20]", u):
        return None
    try:
        p = urlsplit(u)
    except ValueError:
        return None
    if p.scheme != "https" or p.netloc != HOST or p.fragment:
        return None
    return p


def exact(u):
    p = url(u)
    if p and not p.query and POST.fullmatch(p.path):
        return p.path.rstrip("/")
    return ""


def byline(link, profile, author, actor):
    u = url(link.get("href", ""))
    if not u or norm(link.get("text")) != author:
        return False
    q = parse_qs(u.query, keep_blank_values=True)
    if u.path == "/profile.php" and set(q) == {"id"} and q["id"] == [actor]:
        return profile == actor or not profile.isdigit()
    return not u.query and u.path.rstrip("/").casefold() == "/" + profile.casefold()


def header_clock(text, stamp):
    labels = [s.strip() for s in text.splitlines() if s.strip()][:18]
    match = next((ABS.fullmatch(s) for s in labels if ABS.fullmatch(s)), None)
    if not match:
        return None
    y, m, d, period, h, minute = match.groups()
    hour = int(h)
    if period:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if period == "下午" else 0)
    parts = tuple(map(int, (y, m, d, hour, minute)))
    for z in (timezone(timedelta(hours=8)), ZoneInfo("America/Los_Angeles")):
        t = datetime.fromtimestamp(stamp, z)
        if (t.year, t.month, t.day, t.hour, t.minute) == parts:
            return match.group()
    return None


def comment(link):
    u = url(link.get("href", ""))
    if not u:
        return None
    q = parse_qs(u.query, keep_blank_values=True)
    if not {"comment_id", "reply_comment_id"} & q.keys():
        return None
    path = u.path.rstrip("/")
    if path == "/permalink.php" and len(q.get("id", [])) == len(q.get("story_fbid", [])) == 1:
        path = "/" + q.pop("id")[0] + "/posts/" + q.pop("story_fbid")[0]
    if not POST.fullmatch(path):
        # Profile links sometimes have a placeholder comment_id. Never turn
        # them into comments or accept a real permalink from another scope.
        if path in ("/profile.php", "/user") or (
            re.fullmatch(r"/[\w.-]+", path) and not path.endswith(".php")
        ):
            return None
        raise ValueError("foreign_comment_link")
    if set(q) not in ({"comment_id"}, {"comment_id", "reply_comment_id"}) or any(
        len(v) != 1 or not re.fullmatch(r"[1-9]\d{0,24}", v[0]) for v in q.values()
    ):
        raise ValueError("malformed_comment_link")
    return path, q["comment_id"][0], q.get("reply_comment_id", [""])[0]


def comments(rows, roots, alias):
    children = {}
    all_ids = set()
    enclosed = set()
    for j, row in enumerate(rows):
        keys = set()
        for a in row.get("links", []):
            hit = comment(a)
            if not hit:
                continue
            path, parent, child = hit
            if path != alias:
                raise ValueError("comments_wrong_target")
            keys.add((parent, child))
        all_ids |= keys
        if j in roots:
            enclosed |= keys
        if j in roots:
            continue
        if not keys:
            if re.search(r"(?m)^(回复|回覆|Reply)$", row.get("text", "")):
                raise ValueError("unbound_comment_cards")
            continue
        if len(keys) != 1:
            raise ValueError("nested_comment_unverified")
        key = keys.pop()
        text = norm(row.get("text"))
        if not text or not any(text in norm(rows[r]["text"]) for r in roots):
            raise ValueError("comment_not_in_root")
        if key in children and norm(children[key]["text"]) != text:
            raise ValueError("comment_content_conflict")
        children[key] = row
    if all_ids != set(children):
        raise ValueError("unbound_comment_cards")
    if len({child or parent for parent, child in children}) != len(children):
        raise ValueError("comment_parent_conflict")
    # Several stickers from one author can have identical visible labels.
    # Count them separately only if the enclosing post contains every ID.
    for text in {norm(c["text"]) for c in children.values()}:
        keys = {k for k, c in children.items() if norm(c["text"]) == text}
        if not any(norm(rows[r]["text"]).count(text) == len(keys) for r in roots):
            raise ValueError("comment_count_conflict")
        if len(keys) > 1 and not keys <= enclosed:
            raise ValueError("duplicate_comment_unverified")
    if any(child and (parent, "") not in children for parent, child in children):
        raise ValueError("comment_parent_missing")
    empty = any(
        s.strip().rstrip(".!。") in EMPTY for j in roots for s in rows[j]["text"].splitlines()
    )
    if empty and (
        children or any(re.search(r"(?m)^(回复|回覆|Reply)$", row.get("text", "")) for row in rows)
    ):
        raise ValueError("empty_conflict")
    return ("visible" if children else "empty" if empty else "unverified"), children


def restriction(native):
    line = next(
        (
            line.strip()
            for line in native.get("body_excerpt", "").splitlines()
            if LIMITED.fullmatch(line.strip())
        ),
        None,
    )
    if line:
        return line
    source = native.get("post_story") or {}
    stories = source.get("stories") or []
    if (
        len(stories) == 1
        and source.get("dialogs") == 1
        and not source.get("limited")
        and stories[0].get("feedback_count") == 1
        and stories[0].get("permissions") == [False]
    ):
        return "can_viewer_comment=false"


def bind(target, native, public):
    """Bind an original and a visible discussion, preserving research-only provenance."""
    out = dict(
        native,
        review_only=True,
        coverage_complete=False,
        comment_state="unverified",
        post_proof={},
        public_trace=dict(provider="yt-dlp", attempted=bool(public), adopted=[]),
    )
    info = out["post_proof"]
    trace = out["public_trace"]
    for key in ("original", "exact_original", "comment_edges", "thread_binding"):
        out.pop(key, None)

    def stop(code):
        out.update(evidence_issue=code, reason=code)
        trace["reason"] = code
        return out

    if (
        not exact(target)
        or POST.fullmatch(exact(target))[1].lower()
        in ("groups", "reel", "watch", "share", ".", "..")
        or native.get("account_id") != ACCOUNT
        or native.get("external_interactions") != 0
        or native.get("read_state") != "observed"
        or not native.get("identity_observed_at")
        or not native.get("observed_at")
        or native.get("error")
        or native.get("interaction_blocked")
        or native.get("account_block_reason")
        or native.get("interaction_skip")
        or native.get("comments_disabled")
        or native.get("reply_allowed") is False
    ):
        return stop(
            "interaction_skip"
            if native.get("interaction_skip")
            else native.get("reason") or "native_unverified"
        )
    if exact(native.get("url") or "") != exact(target):
        return stop("target_changed")
    if re.search(
        r"内容暂时无法显示|目前無法查看此內容|This content isn.t available",
        native.get("body_excerpt", "")[:190],
        re.I,
    ):
        return stop("FacebookPageUnavailable")
    limited = restriction(native)
    if limited:
        out.update(
            comments_disabled=True,
            interaction_skip=dict(
                scope="target", reason="participation_restricted", evidence=limited
            ),
        )
        if not public:
            return stop("interaction_skip")
    visible = native.get("post_story") or {}
    stories = visible.get("stories", [])
    if (
        visible.get("error")
        or visible.get("dialogs") != 1
        or visible.get("limited")
        or len(stories) != 1
    ):
        return stop("ambiguous_story")
    s = stories[0]
    post = s.get("post", "")
    if not re.fullmatch("[1-9][0-9]{0,24}", post) or any(
        len(s.get(k, [])) != 1 for k in ("authors", "actors", "clocks", "links")
    ):
        return stop("incomplete_story")
    owner, actor, stamp, alias = (s[k][0] for k in ("authors", "actors", "clocks", "links"))
    profile = POST.fullmatch(exact(target))[1]
    requested_id = exact(target).split("/")[-1]
    if requested_id.isdigit() and requested_id != post:
        return stop("target_id_conflict")
    if alias.split("/")[-1].isdigit() and alias.split("/")[-1] != post:
        return stop("alias_id_conflict")
    owner = norm(owner)
    if (
        not owner
        or not re.fullmatch("[1-9][0-9]{0,24}", actor)
        or (profile.isdigit() and actor != profile)
        or not POST.fullmatch(alias)
        or alias.split("/")[1].casefold() != profile.casefold()
        or type(stamp) is not int
        or not 1200000000 < stamp <= native["observed_at"]
    ):
        return stop("story_identity_conflict")
    info.update(
        post_id=post,
        native_permalink="https://" + HOST + alias,
        author=owner,
        actor_id=actor,
        published=stamp,
    )
    if (
        not public
        or public.get("account_id") != ACCOUNT
        or public.get("external_interactions") != 0
        or public.get("target") != target
        or public.get("source") != "yt-dlp"
        or public.get("review_only") is not True
    ):
        return stop("public_target_unverified")
    g = public.get("diagnostics") or {}
    pv = public.get("post") or {}
    trace.update(issue=public.get("issue"), page_ids=g.get("page_ids", []))
    if (
        public.get("issue") not in (None, "PostPublicPreviewOnly")
        or g.get("other_owner")
        or g.get("revision") != "post-v1"
    ):
        return stop(public.get("issue") or "public_conflict")
    if pv.get("published") and pv["published"] != stamp:
        return stop("public_time_conflict")
    if pv.get("author") and norm(pv["author"]) != owner:
        return stop("public_owner_conflict")
    if pv.get("actor_id") and pv["actor_id"] != actor:
        return stop("public_owner_conflict")
    canonical = exact(target).rsplit("/", 1)[0] + "/" + post
    numeric = (
        g.get("page_ids") == [post]
        and pv.get("permalink_id") == post
        and canonical
        in {exact(link) for link in [g.get("og"), *(g.get("canonical") or [])] if link}
    )
    if g.get("page_ids") and not numeric:
        return stop("public_id_conflict")
    if pv.get("post_id") and pv["post_id"] != post:
        return stop("public_id_conflict")
    if numeric:
        trace["adopted"].append("canonical_post_id")
    rows = native.get("articles") or []
    roots = []
    for j, row in enumerate(rows):
        links = row.get("links", [])
        anchors = {
            exact(a.get("href", ""))
            for a in links
            if AGE.fullmatch(norm(a.get("text"))) and exact(a.get("href", ""))
        }
        if not anchors:
            continue
        if anchors != {alias}:
            return stop("native_header_conflict")
        if any(byline(a, profile, owner, actor) for a in links) and header_clock(
            row.get("text", ""), stamp
        ):
            roots.append(j)
    if not roots:
        return stop("native_header_unverified")
    if len(roots) > 2:
        return stop("duplicate_roots")
    root = rows[roots[-1]]
    if len(roots) == 2:
        outer = norm(rows[roots[0]]["text"])
        inner = norm(root["text"])
        if not inner or outer == inner or outer.count(inner) != 1:
            return stop("duplicate_roots")
    first = re.sub(
        r"^(?:在线状态指示标 在线 |Online status indicator Online )", "", norm(root["text"])
    )
    if not (first == owner or first.startswith(owner + " ") or first.startswith(owner + "──和 ")):
        return stop("wrong_visible_owner")
    dialog = norm(native.get("body_excerpt", ""))
    if not (dialog.startswith(owner + " ") or dialog.startswith(owner + "──和 ")):
        return stop("wrong_dialog_owner")
    if not header_clock(native["body_excerpt"], stamp):
        return stop("wrong_dialog_time")
    requested = any(exact(a.get("href", "")) == exact(target) for a in root.get("links", []))
    messages = s.get("messages") or []
    body = messages[0].strip() if len(messages) == 1 else ""
    excerpt = norm(pv.get("excerpt", ""))
    agreement = bool(
        body
        and excerpt
        and (
            norm(body) == excerpt
            or (len(excerpt.rstrip("… .")) >= 45 and norm(body).startswith(excerpt.rstrip("… .")))
        )
    )
    if not numeric:
        if not (
            requested and norm(pv.get("title")) == owner and agreement and len(norm(body)) >= 45
        ):
            return stop("numeric_link_missing")
        trace["adopted"].append("public_owner_and_caption")
    if agreement:
        trace["adopted"].append("caption_match")
    info.update(
        binding="canonical_story_id" if numeric else "visible_target_and_public_caption",
        target_link_visible=requested,
        header_rows=len(roots),
        published_visible=True,
    )
    if s.get("feedback_count", 0) > 1 or len(s.get("permissions", [])) > 1:
        return stop("feedback_conflict")
    if s.get("feedback_count") == 1:
        info.update(feedback_totals=s.get("totals", []), viewer_permission=s.get("permissions", []))
    if limited:
        return stop("interaction_skip")
    try:
        state, children = comments(rows, roots, alias)
    except ValueError as exc:
        return stop(str(exc))
    totals = info.get("feedback_totals", [])
    if (state == "empty" and any(totals)) or (state == "visible" and 0 in totals):
        return stop("feedback_conflict")
    hidden = re.search(
        r"(?m)^(查看隐藏的评论|查看隱藏的留言|View hidden comments)$", root.get("text", ""), re.I
    )
    info.update(hidden_notice=bool(hidden), editor_observed=bool(native.get("editor_diagnostics")))
    if hidden and not children:
        return stop("comments_hidden")
    if state == "empty" and any(line.strip().rstrip(".!。") in EMPTY for line in body.splitlines()):
        return stop("empty_conflict")
    out.update(
        thread_binding="native_story_permalink",
        comment_state=state,
        comment_edges=[dict(id=b or a, parent_id=a if b else post) for a, b in children],
        discussion_scope="visible_only",
        articles=[root, *children.values()],
    )
    matches = []
    for c in public.get("comments", []):
        key = (c.get("id"), "")
        if (
            key in children
            and norm(c.get("text"))
            and norm(c["text"]) in norm(children[key]["text"])
        ):
            matches.append(key[0])
    if matches:
        trace.update(confirmed_comment_ids=sorted(set(matches)))
        trace["adopted"].append("comment_text_match")
    info.update(comment_ids=[b or a for a, b in children], comment_state=state)
    if not body or len(body) > 16000 or body.endswith(("…", "...")):
        return stop("post_body_missing")
    if not agreement and norm(body)[: min(len(norm(body)), 45)] not in norm(root["text"]):
        return stop("post_body_unverified")
    original = dict(
        url=target,
        author=owner,
        body=body,
        published=stamp,
        source="exact_original",
        evidence="native_post_story",
        time_source="native_post_story",
        post_id=post,
        displayed_absolute=header_clock(root["text"], stamp),
    )
    out.update(original=original, exact_original=original)
    if state == "unverified":
        return stop("comments_unverified")
    return dict(out, evidence_issue=None, reason="context_review_required", read_state="observed")


def context(engine, account_id, instance, target):
    """Read one registered post. Never click or assume permission from public data."""
    from .core import Conflict
    from .facebook_reading import read
    from .local_release_control import outbound_blocker
    from .reel_metadata import context as metadata

    if (
        account_id != ACCOUNT
        or not exact(target)
        or POST.fullmatch(exact(target))[1].lower()
        in ("groups", "share", "watch", "reel", ".", "..")
    ):
        raise Conflict("FacebookInvalidContextTarget")
    with engine.store.connect() as db:
        if outbound_blocker(db):
            raise Conflict("LocalReleaseTransition")
    raw = read(engine, account_id, instance, target=target, post_context=True)
    if (
        raw.get("read_state") != "observed"
        or raw.get("interaction_skip")
        or raw.get("interaction_blocked")
        or raw.get("error")
        or not raw.get("identity_observed_at")
        or raw.get("external_interactions") != 0
        or raw.get("account_id") != ACCOUNT
        or raw.get("comments_disabled")
        or raw.get("reply_allowed") is False
    ):
        return raw
    if re.search(
        r"内容暂时无法显示|目前無法查看此內容|This content isn.t available",
        raw.get("body_excerpt", "")[:190],
        re.I,
    ) or restriction(raw):
        return bind(target, raw, None)
    from .facebook_visible import focus

    scoped = focus(target, raw)
    if scoped.get("interaction_skip") or (
        scoped.get("thread_binding") == "exact_permalink"
        and (scoped.get("original") or {}).get("body")
        and scoped.get("comment_state") in ("visible", "empty")
    ):
        return scoped
    public = metadata(engine, account_id, target, post=True)
    return bind(target, raw, public)

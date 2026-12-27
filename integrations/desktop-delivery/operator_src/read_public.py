"""Read one explicit public target on its own managed local MCP session.

No searches, imports, interaction tools or automatic retries of platform reads.
Pin the managed MCP release across observations, independently of sender health.
The caller records observations separately from human review decisions and receipts.
"""

import asyncio
import json
import re
import time
from contextlib import nullcontext
from urllib.parse import parse_qs, urlsplit

from local_channel import session as managed_session
from permalinks import group_home, normalize
from site_config import FB, FB_PRIMARY, FB_SECONDARY, IG, X

IG_READ_SECONDS = 120
TOOLS = {
    "local_release_status",
    "list_accounts",
    "facebook_read",
    "instagram_read",
    "read_x_public_post",
    "read_x_fxembed_context",
    "read_facebook_reel_metadata",
    "read_facebook_post_context",
    "search_x_content",
}


def request(platform, account_id, url, author=None, *, group_page=False, permitted_group=False):
    if group_page:
        if platform == "facebook" and account_id in FB and group_home(url + "posts/1/") == url:
            return "facebook_read", dict(instance=FB[account_id], group=url)
        raise ValueError("InvalidGroup")
    url = normalize(platform, url)
    if platform == "facebook" and permitted_group and group_home(url) and account_id in FB:
        return "facebook_read", dict(instance=FB[account_id], target=url)
    u = urlsplit(url)
    if u.scheme != "https" or u.query or u.fragment or u.username or u.password:
        raise ValueError("CleanPublicTargetRequired")
    if platform == "instagram" and account_id in IG and u.netloc == "www.instagram.com":
        m = re.fullmatch(r"/(?:reel|p)/([a-zA-Z0-9_-]{1,64})/?", u.path)
        if m:
            return "instagram_read", dict(target=url, timeout_seconds=IG_READ_SECONDS)
    if platform == "facebook" and account_id in FB and u.netloc == "www.facebook.com":
        if re.fullmatch(
            r"/(?:reel/\d+|[\w.-]+/posts/(?:pfbid\w+|\d+))/?", u.path
        ) and not u.path.startswith("/groups/"):
            return "facebook_read", dict(instance=FB[account_id], target=url)
        # Group membership and rules must be checked independently before
        # reading an individual group post. This helper handles public posts only.
    if platform == "x" and account_id in X and u.netloc in {"x.com", "www.x.com"}:
        m = re.fullmatch(r"/(i/web|[A-Za-z0-9_]{1,15})/status/([0-9]{1,25})/?", u.path)
        if m:
            handle = m[1] if m[1] not in {"i/web", "i"} else (author or "").removeprefix("@")
            if author and author.removeprefix("@").casefold() != handle.casefold():
                raise ValueError("XAuthorMismatch")
            if not handle:
                return "read_x_public_post", dict(post_id=m[2], timeout_seconds=105)
            if not re.fullmatch(r"[a-zA-Z0-9_]{1,15}", handle):
                raise ValueError("InvalidPublicHandle")
            return "read_x_public_post", dict(
                post_id=m[2], source_author=handle, timeout_seconds=105
            )
    raise ValueError("UnsupportedPublicTargetOrAccount")


def canonical_post(target, data):
    if (
        data.get("read_state") != "unobservable"
        or data.get("reason") != "FacebookReadTargetChanged"
        or data.get("external_interactions") != 0
        or data.get("interaction_skip")
    ):
        return None
    suggestion = data.get("canonical_candidate")
    try:
        one = normalize("facebook", target)
        two = normalize("facebook", suggestion)
    except ValueError:
        return None
    if suggestion != two or one == two or group_home(one) or group_home(two):
        return None
    if not all("/posts/" in u for u in (one, two)):
        return None
    return two if one.rstrip("/").split("/")[-1] == two.rstrip("/").split("/")[-1] else None


def _primary_empty_reel(path, data):
    """An empty panel has no permalink. Require local evidence for this exact Reel."""
    if (
        data.get("account_id") != FB_PRIMARY
        or data.get("layout") != "reel"
        or data.get("comment_state") != "empty"
        or data.get("articles") != []
        or data.get("context_reason")
        or data.get("external_interactions") != 0
        or data.get("read_state") != "observed"
        or not data.get("read_id")
        or not re.fullmatch(r"/reel/\d+", path)
    ):
        return False
    context = data.get("context", [])
    if not isinstance(context, list) or not context or not all(isinstance(s, str) for s in context):
        return False
    if not re.fullmatch(r"reel_thread_opened_v(?:4|5|6)", context[0]):
        return False
    required = {
        "reel_empty_panel": path.rsplit("/", 1)[1],
        "comment_editors": "1",
        "visible_comment_links": "0",
        "matching_links": "0",
        "public_rows": "0",
    }
    for key, value in required.items():
        if [s for s in context if s.startswith(key + "=")] != [key + "=" + value]:
            return False
    labels = [s.partition("=")[2] for s in context if s.startswith("empty_label=")]
    if len(labels) != 1 or not re.fullmatch(
        r"还没有任何评论哦?|还没有评论|尚無留言|還沒有留言|暫無留言|目前沒有留言|目前尚無留言|尚未有留言|還沒有人留言|留言搶頭香|no comments yet|be the first to comment",
        labels[0].rstrip("!！.。"),
        re.IGNORECASE,
    ):
        return False
    body = data.get("body_excerpt", "")
    return bool(
        body
        and body.strip().splitlines()[-1:] == labels
        and "exact_reel_comment_link" not in context
    )


def _secondary_empty_reel(path, data):
    """Recognize the enrolled Tabbit reader's explicit empty comment panel."""
    if (
        data.get("account_id") != FB_SECONDARY
        or data.get("read_state") != "observed"
        or data.get("reel_comment_control_opened") is not True
        or data.get("external_interactions") != 0
        or data.get("interaction_skip")
        or data.get("articles")
        or not data.get("observed_at")
        or not data.get("identity_observed_at")
        or not re.fullmatch(r"/reel/\d+", path)
    ):
        return False
    actual = urlsplit(data.get("url") or "")
    if (actual.scheme, actual.netloc, actual.path.rstrip("/")) != (
        "https",
        "www.facebook.com",
        path,
    ):
        return False
    contexts = data.get("context")
    if (
        not isinstance(contexts, list)
        or not contexts
        or not all(isinstance(x, str) for x in contexts)
    ):
        return False
    author_pattern = r"(?m)^([^\n]{2,80})\n\s*·\n(?:关注|追蹤|Follow)\s*$"
    first, last = (contexts[0] if len(contexts) > 1 else data.get("body_excerpt", "")), contexts[-1]
    first_authors = re.findall(author_pattern, first)
    last_authors = re.findall(author_pattern, last)
    if (
        not first_authors
        or not last_authors
        or set(first_authors) != set(last_authors)
        or (len(contexts) == 1 and (len(first_authors) < 2 or len(last_authors) < 2))
    ):
        return False
    lines = [line.strip() for line in last.splitlines() if line.strip()]
    try:
        heading = max(i for i, line in enumerate(lines) if line in ("评论", "留言", "Comments"))
    except ValueError:
        return False
    tail = lines[heading + 1 :]
    return (
        bool(tail)
        and tail[0] in ("还没有任何评论哦", "还没有任何评论", "尚無留言", "No comments yet")
        and any(
            re.fullmatch(r"(?:写评论|寫留言|Write a comment)[…\.]*", line, re.I) for line in tail
        )
        and not any(re.fullmatch(r"(?:回复|回覆|Reply)", line, re.I) for line in tail)
        and "comment_id=" not in last
    )


def _numeric_comment_path(u):
    """Compare native numeric permalinks without changing the observed link."""
    args = parse_qs(u.query, keep_blank_values=True)
    owner, story = args.pop("id", []), args.pop("story_fbid", [])
    if (
        u.scheme != "https"
        or u.netloc != "www.facebook.com"
        or u.fragment
        or u.path != "/permalink.php"
        or len(owner) != 1
        or not re.fullmatch("[1-9][0-9]*", owner[0])
        or len(story) != 1
        or not re.fullmatch("pfbid[A-Za-z0-9]{15,200}", story[0])
        or set(args) not in ({"comment_id"}, {"comment_id", "reply_comment_id"})
        or any(len(v) != 1 or not re.fullmatch("[1-9][0-9]*", v[0]) for v in args.values())
    ):
        return ""
    return f"/{owner[0]}/posts/{story[0]}"


def _confirmed_post_alias(target, data):
    """Allow only the server's bounded double read for research. Never grant preflight."""
    proof = data.get("post_alias_evidence") or {}
    if not isinstance(proof, dict):
        return None
    url = proof.get("observed_url") or ""
    ids = proof.get("shared_ids")
    first, second = data.get("observed_at"), proof.get("second_observed_at")
    post = re.fullmatch(
        r"https://www\.facebook\.com/([\w.-]+)/posts/pfbid[A-Za-z0-9]{15,200}/?", target
    )
    original = data.get("original") or {}
    if (
        not post
        or data.get("review_only") is not True
        or data.get("url", "").rstrip("/") != target.rstrip("/")
        or data.get("thread_binding") != "corroborated_permalink"
        or proof.get("target") != target
        or not isinstance(url, str)
        or url == target.rstrip("/")
        or data.get("external_interactions") != 0
        or not re.fullmatch(
            re.escape("https://www.facebook.com/" + post[1] + "/posts/")
            + r"pfbid[A-Za-z0-9]{15,200}",
            url,
        )
        or type(first) not in (int, float)
        or type(second) not in (int, float)
        or not 0 <= second - first < 180
        or original.get("url") != target
        or not original.get("body")
        or not original.get("author")
        or not proof.get("displayed_absolute")
        or proof.get("displayed_absolute") != original.get("displayed_absolute")
        or not isinstance(ids, list)
        or not ids
        or not all(isinstance(i, str) and re.fullmatch("[1-9][0-9]*", i) for i in ids)
    ):
        return None
    rows = data.get("articles") or []
    shared = set()
    for idx, row in enumerate(rows):
        for link in row.get("links", []):
            href = link.get("href", "")
            parsed = urlsplit(href)
            args = parse_qs(parsed.query, keep_blank_values=True)
            if not {"comment_id", "reply_comment_id"} & args.keys():
                continue
            if parsed.path == "/permalink.php":
                if _numeric_comment_path(parsed) != urlsplit(url).path:
                    return None
            elif (
                href.partition("?")[0].rstrip("/") != url
                or parsed.fragment
                or "comment_id" not in args
                or set(args) - {"comment_id", "reply_comment_id"}
                or any(len(v) != 1 or not re.fullmatch("[1-9][0-9]*", v[0]) for v in args.values())
            ):
                return None
            if (
                idx
                and "reply_comment_id" not in args
                and row.get("text")
                and rows[0]["text"].count(row["text"]) == 1
            ):
                if link in rows[0].get("links", []):
                    shared.add(args["comment_id"][0])
    return urlsplit(url).path if set(ids) <= shared else None


def corroborated_comments(target, data):
    """Index actual child rows of a double-checked post, never its aggregate header."""
    alias = _confirmed_post_alias(target, data)
    if not alias or data.get("comment_state") != "visible" or data.get("read_state") != "observed":
        return []
    by_id, conflicts = {}, set()
    for index, row in enumerate(data["articles"][1:], 1):
        if not (row.get("text") or "").strip():
            continue
        keys = {}
        for link in row.get("links", []):
            href = link.get("href") or ""
            u = urlsplit(href)
            args = parse_qs(u.query, keep_blank_values=True)
            if "comment_id" not in args:
                continue
            if u.scheme != "https" or u.netloc != "www.facebook.com" or u.fragment:
                return []
            if u.path.rstrip("/") != alias and _numeric_comment_path(u) != alias:
                return []
            root, child = args["comment_id"][0], args.get("reply_comment_id", [None])[0]
            if child == root:
                return []
            keys[(child or root, root if child else None)] = href
        if len(keys) != 1:
            continue
        (cid, parent), href = next(iter(keys.items()))
        if cid in by_id and by_id[cid]["root_comment_id"] != parent:
            conflicts.add(cid)
        by_id.setdefault(cid, dict(id=cid, root_comment_id=parent, href=href, row=index))
    return [
        r
        for r in by_id.values()
        if r["id"] not in conflicts
        and r["root_comment_id"] not in conflicts
        and not (by_id.get(r["root_comment_id"]) or {}).get("root_comment_id")
    ]


def native_story_alias(target, data):
    """Accept a verified discussion alias only within a scoped research observation."""
    proof = data.get("post_proof") or {}
    original = data.get("original") or {}
    ref = urlsplit(target)
    link = urlsplit(proof.get("native_permalink") or "")
    source = data.get("post_story") or {}
    stories = source.get("stories") or []
    if (
        data.get("account_id") != FB_SECONDARY
        or not data.get("identity_observed_at")
        or not data.get("review_only")
        or data.get("external_interactions") != 0
        or data.get("evidence_issue")
        or original.get("url") != target
        or not original.get("body")
        or original.get("evidence") != "native_post_story"
        or link.scheme != "https"
        or link.netloc != "www.facebook.com"
        or link.query
        or link.fragment
        or link.path.rsplit("/", 1)[0] != ref.path.rstrip("/").rsplit("/", 1)[0]
        or source.get("limited")
        or source.get("dialogs") != 1
        or len(stories) != 1
        or proof.get("comment_state") != data.get("comment_state")
        or proof.get("comment_state") not in ("visible", "empty")
    ):
        return None
    s = stories[0]
    pid = s.get("post")
    if (
        not pid
        or pid != proof.get("post_id")
        or pid != original.get("post_id")
        or not proof.get("author")
        or proof["author"] != original.get("author")
        or proof.get("published") != original.get("published")
        or s.get("clocks") != [proof["published"]]
        or s.get("links") != [link.path]
        or s.get("actors") != [proof.get("actor_id")]
        or not proof.get("header_rows")
        or not proof.get("published_visible")
    ):
        return None
    trace = data.get("public_trace") or {}
    if proof.get("binding") == "canonical_story_id":
        if trace.get("page_ids") != [pid] or "canonical_post_id" not in trace.get("adopted", []):
            return None
    elif proof.get("binding") == "visible_target_and_public_caption":
        if not proof.get("target_link_visible") or "public_owner_and_caption" not in trace.get(
            "adopted", []
        ):
            return None
    else:
        return None
    edges = data.get("comment_edges", [])
    ids = [e.get("id") for e in edges]
    if (
        ids != proof.get("comment_ids")
        or bool(ids) != (proof["comment_state"] == "visible")
        or len(set(ids)) != len(ids)
        or any(e.get("parent_id") not in [pid, *ids] for e in edges)
    ):
        return None
    return link.path


def evidence_issue(platform, target, data):
    """A readable page is not proof of a reviewable discussion."""
    if data.get("external_interactions", 0):
        return "UnexpectedExternalInteraction"
    if data.get("interaction_skip"):
        return "interaction_skip"
    if data.get("read_state") not in {"observed", "partial", "ok", "complete"}:
        return data.get("reason") or data.get("read_state") or "unavailable"
    if data.get("read_state") == "partial" and data.get("reason") in {
        "InstagramTimestampUnavailable",
        "InstagramPostBodyNotReady",
        "FacebookTimestampUnavailable",
        "XCaptionUnavailable",
    }:
        return data["reason"]
    path = urlsplit(target).path.rstrip("/")
    if platform == "x":
        matches = [p for p in data.get("candidates", []) if str(p.get("id")) == path.split("/")[-1]]
        if not data.get("target_visible") or len(matches) != 1:
            return "target_unobservable"
        if data.get("brand_review_required"):
            return "existing_brand_review_required"
        if data.get("discussion_scope") == "visible_only" and data.get("comment_state") not in (
            "visible",
            "empty",
        ):
            return "comments_unverified"
        return None
    actual = urlsplit(data.get("url") or "")
    if actual.scheme != "https" or actual.netloc != urlsplit(target).netloc:
        return "target_changed"
    if platform == "instagram":
        media = re.fullmatch(r"/(?:[\w.]+/)?(?:reels?|p)/([\w-]+)/?", actual.path)
        if not media or media[1] != path.split("/")[-1]:
            return "target_changed"
        if data.get("comment_state") not in {"visible", "empty"}:
            return "comments_unverified"
    elif platform == "facebook":
        if path != actual.path.rstrip("/"):
            return "target_changed"
        # A Facebook dialog can combine the requested post with comments from
        # a different post by the same author. Do not treat those as its thread.
        post_match = re.search(r"/posts/([^/]+)$", path)
        story_alias = None
        if post_match and data.get("post_proof") is not None:
            if data.get("evidence_issue"):
                return data["evidence_issue"]
            story_alias = native_story_alias(target, data)
            if not story_alias:
                return "comments_wrong_target"
        if post_match and data.get("comment_state") == "visible":
            alias = (
                _confirmed_post_alias(target, data)
                if data.get("thread_binding") == "corroborated_permalink"
                else story_alias
            )
            if data.get("thread_binding") == "corroborated_permalink" and not alias:
                return "comments_wrong_target"
            for item in data.get("articles", []):
                for link in item.get("links", []):
                    u = urlsplit(link.get("href") or "")
                    query = parse_qs(u.query)
                    if u.netloc != actual.netloc or "comment_id" not in query:
                        continue
                    if u.path == "/permalink.php" and (alias or path.split("/")[1].isdigit()):
                        if _numeric_comment_path(u) != (alias or path):
                            return "comments_wrong_target"
                        continue
                    linked = re.search(r"/posts/([^/]+)$", u.path.rstrip("/"))
                    linked_id = linked[1] if linked else (query.get("story_fbid") or [None])[0]
                    if linked_id and linked_id != post_match[1] and u.path.rstrip("/") != alias:
                        return "comments_wrong_target"
        if path.startswith("/reel/"):
            if _secondary_empty_reel(path, data):
                return None
            if data.get("comment_state") == "empty":
                return None if _primary_empty_reel(path, data) else "comments_unverified"
            matched = False
            for item in data.get("articles", []):
                for link in item.get("links", []):
                    u = urlsplit(link.get("href") or "")
                    if u.netloc != actual.netloc or "comment_id=" not in u.query:
                        continue
                    if u.path.rstrip("/") != path:
                        return "comments_wrong_target"
                    matched = True
            if not matched or data.get("comment_state") == "unverified":
                return "comments_unverified"
    return None


def facebook_control_issue(url, data):
    """Bind structural evidence to the native target and reviewed author. Never authorize a click."""
    if "composer_review" not in data and not data.get("facebook_controls_required"):
        return None  # Legacy snapshots do not assert structural readiness.
    check = data.get("composer_review")
    if (
        not isinstance(check, dict)
        or check.get("revision") != "fb-composer-v1"
        or check.get("target") != url
        or data.get("external_interactions") != 0
    ):
        return "FacebookControlsUnverified"
    if check.get("ready") is not True:
        reason = check.get("reason")
        return (
            reason
            if isinstance(reason, str) and re.fullmatch(r"[A-Za-z]{1,75}", reason)
            else "FacebookControlsUnverified"
        )
    author = (data.get("exact_original") or {}).get("author")
    if (
        not isinstance(author, str)
        or not author.strip()
        or not isinstance(check.get("author"), str)
        or not check["author"].strip()
    ):
        return "FacebookControlAuthorUnverified"
    if " ".join(author.split()) != " ".join(check["author"].split()):
        return "FacebookControlAuthorMismatch"
    if check.get("button") not in ("visible", "deferred", "disabled_empty"):
        return "FacebookSubmitControlUnverified"
    if urlsplit(url).path.startswith("/reel/"):
        expected = {"visible": "linked_comment", "empty": "explicit_empty"}.get(
            data.get("comment_state")
        )
        if (
            not expected
            or check.get("thread_basis") != expected
            or check.get("author_basis") not in ("story_profile", "repeated_profile")
            or _editor_state("facebook", data) != "enabled"
        ):
            return "FacebookReelScopeUnverified"
    elif check.get("thread_basis") != "exact_post" or check.get("author_basis") != "post_header":
        return "FacebookOriginalPostNotReady"
    return None


def _editor_state(platform, data):
    """Describe the observed editor only. A visible editor never grants permission."""
    revision = {"facebook": "reel-editor-v1", "instagram": "ig-comment-control-20261221-v1"}
    ctrl = data.get("comment_control")
    if (
        not isinstance(ctrl, dict)
        or platform not in revision
        or ctrl.get("revision") != revision[platform]
        or type(ctrl.get("count")) is not int
        or data.get("read_state") != "observed"
        or data.get("interaction_skip")
        or data.get("external_interactions") != 0
    ):
        return "unknown"
    if ctrl["count"] == 0:
        return "not_visible"
    if 1 < ctrl["count"] <= 50:
        return "multiple"
    if ctrl["count"] != 1 or type(ctrl.get("disabled")) is not bool:
        return "unknown"
    return "disabled" if ctrl["disabled"] else "enabled"


def read_fields(platform, target, data, issue):
    """Separate navigation, target identity and evidence. No approval is implied."""
    path = urlsplit(target).path.rstrip("/")
    target_id = path.split("/")[-1]
    actual = urlsplit(data.get("url") or "")
    text = (data.get("body_excerpt") or "").strip()
    stamp = data.get("root_time") or (data.get("exact_original") or {}).get("published")
    comments = data.get("comment_state") or "unverified"
    if platform == "x":
        exact = [v for v in data.get("candidates", []) if str(v.get("id")) == target_id]
        matched = len(exact) == 1 and data.get("target_visible") is True
        opened = matched or data.get("observed_target_id") == target_id
        item = exact[0] if matched else {}
        text = (item.get("text") or "").strip()
        stamp = item.get("source_event_at") if matched else None
        diag = data.get("context_layout_diagnostics") or {}
        if matched and data.get("visible_replies") and data.get("comment_state") == "unverified":
            comments = "partial_verified_replies"
        elif (
            matched
            and data.get("discussion_scope") == "visible_only"
            and data.get("comment_state") in ("visible", "empty")
        ):
            comments = data["comment_state"]
        elif matched and diag.get("reported_reply_count") == 0 and not diag.get("visible_replies"):
            comments = "zero_reported"
        elif matched and len(data.get("candidates", [])) > 1:
            comments = "nearby_only"
    else:
        opened = (
            actual.scheme == "https"
            and actual.netloc == urlsplit(target).netloc
            and (
                actual.path.rstrip("/") == path
                or (
                    platform == "instagram"
                    and re.fullmatch(
                        r"/(?:[\w.]+/)?(?:reels?|p)/" + re.escape(target_id) + "/?", actual.path
                    )
                    is not None
                )
            )
        )
        matched = bool(
            opened
            and data.get("read_state") in ("observed", "partial", "ok", "complete")
            and issue not in ("target_changed", "comments_wrong_target")
        )
    fields = dict(
        opened=True if opened else None,
        target_observed=matched,
        excerpt_present=bool(text),
        original_excerpt_present=bool((data.get("exact_original") or {}).get("body")),
        timestamp_observed=bool(
            stamp or (data.get("exact_original") or {}).get("published_minute")
        ),
        comments=comments if matched else "unverified",
        issue=issue,
    )
    if platform == "instagram" or (platform == "facebook" and path.startswith("/reel/")):
        fields["comment_editor"] = _editor_state(platform, data) if matched else "unknown"
    if matched and platform == "facebook" and isinstance(data.get("composer_review"), dict):
        controls = data["composer_review"]
        fields["submit_control"] = controls.get("button", "unknown")
        fields["composer_issue"] = facebook_control_issue(target, data)
        if not path.startswith("/reel/"):
            fields["comment_editor"] = "unknown" if fields["composer_issue"] else "enabled"
    if matched and platform == "facebook" and path.startswith("/reel/"):
        detail = data.get("reel_fields") or {}
        if detail.get("confirmed_headers"):
            fields["caption_status"] = (
                "present"
                if fields["original_excerpt_present"]
                else "empty_in_story_and_panel"
                if detail.get("caption_explicitly_empty")
                else "unverified"
            )
            if detail.get("viewer_can_comment") is False and not detail.get("permission_conflict"):
                fields["editor_detail"] = "viewer_cannot_comment"
            elif (
                detail.get("editor_absent_across_frames")
                and fields["comment_editor"] == "not_visible"
            ):
                fields["editor_detail"] = "absent_in_loaded_panel"
    return fields


async def supplement_reel(read, target, primary, other):
    """Merge only public text. Never substitute another user's comment panel or controls."""
    if (
        primary.get("account_id") != FB_PRIMARY
        or other != FB_SECONDARY
        or primary.get("url") != target
        or primary.get("external_interactions") != 0
        or primary.get("interaction_skip")
        or primary.get("read_state") != "observed"
        or primary.get("evidence_issue") != "FacebookCaptionUnavailable"
        or not re.fullmatch(r"https://www\.facebook\.com/reel/\d+/?", target)
        or evidence_issue("facebook", target, primary) is not None
    ):
        return primary
    try:
        extra = await asyncio.wait_for(read("facebook", other, target), timeout=330)
    except Exception as exc:
        from review_queue import read_error

        issue = read_error(exc)
        if issue in (
            "ReaderAccountMismatch",
            "UnexpectedExternalInteraction",
            "LocalReleaseMismatch",
        ):
            raise
        extra = dict(account_id=other, error=issue)
    if extra.get("account_id") != other or extra.get("external_interactions", 0):
        raise RuntimeError(
            "ReaderAccountMismatch"
            if not extra.get("external_interactions")
            else "UnexpectedExternalInteraction"
        )
    issue = extra.get("error") or extra.get("evidence_issue") or extra.get("reason") or ""
    if re.search(
        "verification|captcha|challenge|login|restricted|ratelimit|cooldown|blocked", issue, re.I
    ):
        return dict(primary, supplement_blocked=issue, supplement_reader=other)
    proof = extra.get("exact_original") or {}
    actual = urlsplit(extra.get("url") or "")
    expected = urlsplit(target)
    if (
        actual.scheme != expected.scheme
        or actual.netloc != expected.netloc
        or actual.path.rstrip("/") != expected.path.rstrip("/")
        or actual.fragment
        or set(parse_qs(actual.query, keep_blank_values=True))
        & {"comment_id", "reply_comment_id", "story_fbid", "fbid", "multi_permalinks"}
        or extra.get("read_state") != "observed"
        or extra.get("interaction_skip")
        or extra.get("external_interactions") != 0
        or extra.get("error")
        or issue not in ("", "comments_unverified")
        or proof.get("url") != target
        or proof.get("source") != "exact_original"
        or not proof.get("author")
        or not proof.get("body")
    ):
        return primary
    # An independently readable public caption cannot overrule a different
    # author on the enrolled reader's original or its verified comment panel.
    control = primary.get("composer_review") or {}
    authors = [(primary.get(k) or {}).get("author") for k in ("exact_original", "original")]
    if control.get("ready") is True:
        if control.get("target") != target or not control.get("author"):
            return dict(
                primary,
                supplement_blocked="FacebookControlAuthorUnverified",
                supplement_reader=other,
            )
        authors.append(control["author"])
    if (
        not isinstance(proof["author"], str)
        or not proof["author"].strip()
        or any(
            a
            and (not isinstance(a, str) or " ".join(a.split()) != " ".join(proof["author"].split()))
            for a in authors
        )
    ):
        return dict(
            primary, supplement_blocked="FacebookReelAuthorConflict", supplement_reader=other
        )
    # Chrome may already have the exact clock even if the caption was missing.
    # Preserve its evidence and never silently choose between conflicting clocks.
    direct = primary.get("exact_original") or {}
    if (
        direct.get("url") == target
        and direct.get("source") == "exact_original"
        and direct.get("published")
    ):
        from original_fields import time_value

        native_time = time_value(direct["published"])
        if native_time is not None:
            if proof.get("published") and time_value(proof["published"]) != native_time:
                return dict(
                    primary, supplement_blocked="FacebookReelClockConflict", supplement_reader=other
                )
            proof = dict(
                proof,
                published=direct["published"],
                time_source=direct.get("time_source", "original"),
            )
    combined = dict(
        primary,
        supplement_reader=other,
        original=proof,
        exact_original=proof,
        evidence_issue=None,
        supplement_kind="public_caption_only",
    )
    combined["read_fields"] = read_fields("facebook", target, combined, None)
    return combined


def check_reader_release(active, *, expected=None):
    """The managed launcher verifies the sealed files. Pin this MCP, never a sender PID."""
    release = active.get("release") or {}
    runtime = active.get("runtime") or {}
    name = release.get("active")
    fingerprint = runtime.get("source_fingerprint")
    identity = (name, fingerprint)
    if (
        not isinstance(name, str)
        or not name
        or active.get("loaded_release") != name
        or runtime.get("release_id", name) != name
        or not isinstance(fingerprint, str)
        or not re.fullmatch(r"[a-f0-9]{64}", fingerprint)
        or expected is not None
        and expected != identity
    ):
        raise RuntimeError("LocalReleaseMismatch")
    if release.get("phase") in ("draining", "starting", "reverting"):
        raise RuntimeError("LocalReleaseTransition")
    if release.get("phase") != "idle":
        raise RuntimeError("LocalReleaseMismatch")
    return identity


async def wait_reader_release(call, *, expected=None):
    return check_reader_release(await call("local_release_status"), expected=expected)


async def fx_first(call, account_id, url, payload, expected_parent):
    """One public observation per target. A missing discussion is never an empty one."""
    number = payload["post_id"]
    try:
        result = await asyncio.wait_for(
            call(
                "read_x_fxembed_context",
                account_id=account_id,
                post_id=number,
                source_author=payload.get("source_author", ""),
            ),
            60,
        )
    except TimeoutError:
        return None, "FxTimeout"
    except RuntimeError as exc:
        reason = str(exc).split()[-1] if str(exc) else ""
        if re.fullmatch(r"Fx[A-Za-z0-9]{1,48}", reason):
            return None, reason
        if "Unknown tool" in str(exc) and "read_x_fxembed_context" in str(exc):
            return None, "FxUnavailable"
        raise
    if result.get("account_id") != account_id or result.get("context_target") != number:
        raise RuntimeError("ReaderAccountMismatch")
    if (
        result.get("external_interactions") != 0
        or result.get("review_only") is not True
        or result.get("read_observation_source") != "fxembed"
    ):
        raise RuntimeError("UnexpectedExternalInteraction")
    preview = assess_read("x", url, result, source_author=payload.get("source_author"))
    diag = preview.get("context_layout_diagnostics") or {}
    if diag.get("brand_review_ids") or preview.get("brand_review_required"):
        preview.update(brand_review_required=True, evidence_issue="existing_brand_review_required")
        preview["read_fields"]["issue"] = preview["evidence_issue"]
        return preview, None
    if (
        preview.get("error")
        or preview.get("interaction_blocked")
        or preview.get("interaction_skip")
        or preview.get("comments_disabled")
        or preview.get("reply_allowed") is False
        or re.search(
            r"login|challenge|captcha|verification|blocked|restricted|rate.?limit|cooldown",
            str(preview.get("reason") or ""),
            re.I,
        )
    ):
        issue = preview.get("error") or preview.get("reason") or "interaction_blocked"
        preview["read_fields"]["issue"] = issue
        return dict(preview, evidence_issue=issue), None
    exact = [c for c in preview.get("candidates", []) if c.get("id") == number]
    fields = preview.get("exact_original") or {}
    if (
        len(exact) != 1
        or not preview.get("target_visible")
        or not fields.get("author")
        or not fields.get("body")
        or not fields.get("published")
        or preview.get("evidence_issue") == "wrong_target_author"
    ):
        return None, "FxTargetMismatch"
    if exact[0].get("visible_parent_id") != expected_parent:
        return preview, "FxParentUnverified"
    if (
        preview.get("evidence_issue")
        or preview.get("issue")
        or diag.get("conflicts")
        or diag.get("unbound")
        or diag.get("direct_count_gap")
        or diag.get("collapsed_replies")
        or preview.get("comment_state") != "visible"
        or not preview.get("visible_replies")
    ):
        return preview, "FxNativeContextNeeded"
    return preview, None


async def read_one(
    platform,
    account_id,
    url,
    author=None,
    *,
    group_page=False,
    permitted_group=False,
    _managed_client=None,
    preview_x=False,
    expected_parent=None,
    supplement_public=False,
    require_native=False,
    native_only=False,
):
    tool, payload = request(
        platform, account_id, url, author, group_page=group_page, permitted_group=permitted_group
    )
    url = payload.get("target", url)
    # The bounded desktop worker can keep a managed transport open. Eligibility,
    # fingerprint, account and the exact target are still checked on every call.
    async with (
        managed_session() if _managed_client is None else nullcontext(_managed_client)
    ) as session:

        async def call(name, **kwargs):
            if name not in TOOLS:
                raise ValueError("ReadOnly")
            raw = await session.call_tool(name, kwargs)
            if raw.isError:
                raise RuntimeError(raw.content[0].text[:220])
            d = raw.structuredContent or json.loads(raw.content[0].text)
            if d.get("external_interactions", 0):
                raise RuntimeError("UnexpectedExternalInteraction")
            return d

        status = await call("local_release_status")
        release_identity = check_reader_release(status)
        post_context_fallback = bool(
            status.get("facebook_post_context") == "native_story_v1"
            and supplement_public
            and not native_only
            and account_id == FB_SECONDARY
            and tool == "facebook_read"
            and not group_page
            and re.fullmatch(r"/[\w.-]+/posts/(?:pfbid\w+|\d+)/?", urlsplit(url).path)
        )
        rows = (await call("list_accounts", platform=platform))["accounts"]
        account = next((a for a in rows if a["id"] == account_id), None)
        if (
            not account
            or account.get("disabled")
            or account.get("outbound_block")
            or (
                account.get("status") != "healthy" or account.get("cooldown_until", 0) > time.time()
            )
        ):
            raise RuntimeError("ReaderUnavailable")
        preview = fallback = None
        if tool == "read_x_public_post" and not native_only:
            preview, fallback = await fx_first(call, account_id, url, payload, expected_parent)
            await wait_reader_release(call, expected=release_identity)
            if not fallback:
                if preview.get("evidence_issue") or not require_native:
                    preview["public_trace"] = dict(
                        provider="fxembed",
                        attempted=True,
                        adopted=["preview"],
                        reason=preview.get("evidence_issue"),
                    )
                    return preview
                # A candidate about to be qualified still lacks account-specific evidence.
                fallback = "NativeControlsRequired"
        # Inner tool deadlines include browser observation only; leave room for
        # account arbitration, the identity check and MCP cleanup on each call.
        try:
            native_started = time.time()
            data = await asyncio.wait_for(
                call(tool, account_id=account_id, **payload),
                timeout=310 if account_id == FB_SECONDARY else 180,
            )
        except (RuntimeError, TimeoutError) as exc:
            # Keep already verified public fields for a later focused read.
            # Identity, authorization and challenge errors still propagate unchanged.
            code = (
                "ReadDeadlineExceeded"
                if isinstance(exc, TimeoutError)
                else str(exc).rpartition(" ")[-1]
            )
            if not preview or code not in {
                "AccountBusy",
                "DeferredForSend",
                "TemporaryDatabaseBusy",
                "ReadDeadlineExceeded",
                "ReaderUnavailable",
                "TargetClosedError",
                "ChromeReadTimeout",
            }:
                raise
            await wait_reader_release(call, expected=release_identity)
            return dict(
                preview,
                error=code,
                evidence_issue=code,
                fx_preview_issue=fallback,
                read_fields=dict(preview["read_fields"], issue=code),
            )
        if data.get("account_id", account_id) != account_id:
            raise RuntimeError("ReaderAccountMismatch")
        if post_context_fallback:
            # Prefer the exact native post when it independently passes the
            # same candidate checks. Research-only story data is a fallback,
            # never a substitute for account permission or editor evidence.
            from candidate_checks import native_issue

            initial = assess_read(
                platform,
                url,
                dict(data, account_id=account_id),
                group_page=group_page,
                source_author=payload.get("source_author"),
            )
            issue = native_issue(platform, url, account_id, initial, native_started, time.time())
            restricted = (
                data.get("interaction_skip")
                or data.get("interaction_blocked")
                or data.get("comments_disabled")
                or data.get("reply_allowed") is False
                or data.get("account_block_reason")
                or data.get("error")
                or re.search(
                    r"block|restrict|login|challenge|captcha|cooldown|limit|verification",
                    str(data.get("reason") or ""),
                    re.I,
                )
            )
            remaining = 320 - (time.time() - native_started)
            if issue and data.get("read_state") == "observed" and not restricted and remaining > 15:
                data = await asyncio.wait_for(
                    call("read_facebook_post_context", account_id=account_id, **payload),
                    timeout=min(145, remaining),
                )
                if data.get("account_id", account_id) != account_id:
                    raise RuntimeError("ReaderAccountMismatch")
        if fallback:
            data = dict(data, fx_preview_issue=fallback)
            if preview is None:
                data["public_issue"] = fallback
        if platform == "facebook" and not group_page and (canonical := canonical_post(url, data)):
            new_tool, args = request(platform, account_id, canonical)
            other = await asyncio.wait_for(
                call(new_tool, account_id=account_id, **args), timeout=145
            )
            if other.get("account_id", account_id) != account_id:
                raise RuntimeError("ReaderAccountMismatch")
            data = dict(other, redirect_from=url, redirect_read_id=data.get("read_id"))
            url = canonical
        data = dict(data, account_id=account_id)
        if (
            platform == "facebook"
            and not group_page
            and status.get("facebook_controls") == "fb-composer-v1"
        ):
            data["facebook_controls_required"] = True
        data = assess_read(
            platform, url, data, group_page=group_page, source_author=payload.get("source_author")
        )
        if (
            preview
            and data.get("context_target") == payload["post_id"]
            and data.get("exact_original")
            and not data.get("error")
            and not data.get("review_only")
            and not data.get("interaction_blocked")
            and not data.get("interaction_skip")
            and data.get("evidence_issue") in (None, "", "comments_unverified")
        ):
            from public_context import merge_discussion

            data = merge_discussion(data, payload["post_id"], preview)
        elif preview and data.get("evidence_issue") and not data.get("target_visible"):
            data = dict(data, public_preview=preview)
        if platform == "facebook" and supplement_public and not group_page:
            from public_context import supplement

            data = await supplement(call, platform, account_id, url, data)
        if (
            platform == "x"
            and not preview_x
            and data.get("evidence_issue") == "comments_unverified"
        ):
            from x_reply_gap import recover_gap

            data = await recover_gap(call, account_id, url, data)
        if platform == "x" and not native_only:
            fields = []
            if data.get("public_discussion"):
                fields.append("public_discussion")
            if data.get("public_preview"):
                fields.append("preview")
            if (data.get("reply_recovery") or {}).get("source") == "fxembed_id_native_check":
                fields.append("reply_ids")
            data["public_trace"] = dict(
                provider="fxembed",
                attempted=True,
                adopted=fields,
                reason=data.get("public_issue") or data.get("evidence_issue") or fallback,
                native_check=(data.get("reply_recovery") or {}).get("stop"),
            )
        if platform == "instagram":
            original = data.get("exact_original") or {}
            data["public_trace"] = dict(
                provider="native_instagram",
                attempted=False,
                adopted=[],
                reason="no_public_adapter",
                body_source=original.get("evidence"),
                collaborators=original.get("collaborators", []),
            )
        await wait_reader_release(call, expected=release_identity)
        return data


def assess_read(platform, url, data, *, group_page=False, source_author=None):
    """Evaluate a single observation without opening a page or touching the queue."""
    if platform == "facebook" and _secondary_empty_reel(urlsplit(url).path.rstrip("/"), data):
        data = dict(data, comment_state="empty", comment_state_source="explicit_tabbit_panel")
    issue = evidence_issue(platform, url, data)
    if (
        platform == "facebook"
        and not issue
        and data.get("thread_binding") == "corroborated_permalink"
        and not data.get("interaction_skip")
        and not data.get("interaction_blocked")
    ):
        refs = corroborated_comments(url, data)
        if refs:
            data = dict(
                data,
                visible_comment_refs=refs,
                visible_comment_count=len(refs),
                discussion_scope="visible_only",
                coverage_complete=False,
                chronological_order_verified=False,
                review_only=True,
            )
    if platform == "x" and not issue and data.get("reason") == "context_replies_unobservable":
        issue = "comments_unverified"
    if not group_page:
        from evidence_flow import original

        fields = (
            original(platform, url, data)
            if issue not in ("target_changed", "comments_wrong_target")
            else {}
        )
        data = dict(data, exact_original=fields)
        if platform == "facebook" and not issue:
            if data.get("comment_state") not in ("visible", "empty") and not data.get("articles"):
                issue = "comments_unverified"
            elif data.get("thread_binding") == "exact_permalink" and (
                not fields.get("body") or data.get("comment_state") not in ("visible", "empty")
            ):
                issue = (
                    "FacebookPostBodyUnavailable"
                    if not fields.get("body")
                    else "comments_unverified"
                )
            elif "/reel/" in url and not fields.get("body"):
                issue = "FacebookCaptionUnavailable"
        if (
            platform == "instagram"
            and not issue
            and (
                not data.get("root_time") or not data.get("body_excerpt") or not fields.get("body")
            )
        ):
            issue = (
                "InstagramTimestampUnavailable"
                if not data.get("root_time")
                else "InstagramPostBodyNotReady"
            )
        if platform == "x" and fields.get("author") and source_author:
            if fields["author"].lstrip("@").lower() != source_author.lstrip("@").lower():
                issue = "wrong_target_author"
    fields_read = read_fields(platform, url, data, issue)
    parent = data.get("parent_read") if platform == "x" else None
    if parent and not issue:
        if parent.get("account_id", data.get("account_id")) != data.get("account_id") or parent.get(
            "external_interactions"
        ):
            issue = "ReaderAccountMismatch"
        else:
            issue = parent.get("error") or parent.get("evidence_issue")
            if not issue and parent.get("comment_state") not in ("visible", "empty"):
                issue = "comments_unverified"
        if issue:
            fields_read.update(
                issue=issue,
                issue_scope="parent",
                parent_comments=(parent.get("read_fields") or {}).get("comments", "unverified"),
            )
    return dict(data, evidence_issue=issue, read_fields=fields_read)

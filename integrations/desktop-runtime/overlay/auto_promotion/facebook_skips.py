"""Facebook notices apply to a specific group and signed-in account, never globally."""

import json
import re
from urllib.parse import urlparse

from .models import canonical
from .store import Store

GROUP = re.compile(r"/groups/([A-Za-z0-9._-]+)(?:/|$)")
NOTICE = re.compile(
    r"(?:你的个人主页在这个小组中暂时受限|你的個人檔案在這個社團中暫時受限|"
    r"你(?:在此小组|在这个小组|在這個社團)(?:中)?(?:暂时受限|已被禁言|暫時受限)|"
    r"your profile is (?:temporarily )?(?:restricted|suspended) in this group|"
    r"you(?:'re| are|’re) (?:temporarily )?(?:restricted|suspended|muted) in this group)[.!。]?",
    re.IGNORECASE,
)
MEMBERSHIP_PENDING = {
    "取消加入申请",
    "取消加入申請",
    "取消申请",
    "取消申請",
    "Cancel request",
    "Cancel join request",
}
JOINED = {"已加入", "Joined"}
COMMENT = {"评论", "留言", "Comment"}
CLOSED = {
    "管理员暂时关闭了评论功能。",
    "管理员关闭了评论功能。",
    "管理員已關閉留言功能。",
    "Commenting has been turned off for this post.",
    "An admin turned off commenting for this post.",
}


def group_name(url):
    parsed = urlparse(url)
    if parsed.scheme == "https" and parsed.netloc in {
        "www.facebook.com",
        "facebook.com",
        "m.facebook.com",
    }:
        match = GROUP.match(parsed.path)
        return match[1].lower() if match else None


def group_aliases(name, articles):
    """Match a numeric group to its slug using independent native post headers, not shared URLs."""
    pairs = set()
    for article in articles:
        links = [
            urlparse(link["href"])
            for link in article.get("links", [])
            if group_name(link.get("href", ""))
        ]
        if not links or not re.fullmatch(r"/groups/\d+/user/\d+/?", links[0].path):
            continue
        for url in links[1:]:
            post = re.fullmatch(r"/groups/([A-Za-z0-9._-]+)/posts/(\d+)/?", url.path)
            if post and not url.query:
                pairs.add((links[0].path.split("/")[2], post[1].lower(), post[2]))
                break
    names = {(numeric, slug) for numeric, slug, _ in pairs}
    if len(pairs) >= 2 and len(names) == 1:
        aliases = set(names.pop())
        if name in aliases:
            return aliases
    return {name}


def key(account_id, name):
    return f"facebook_group_skip:{account_id}:{name}"


def group_skip(db, account_id, url):
    name = group_name(url)
    if name:
        found = db.execute(
            "SELECT value FROM meta WHERE key=?", (key(account_id, name),)
        ).fetchone()
        if found:
            return json.loads(found[0])


def apply_group_observation(db, account_id, requested, data):
    """Called only after owner, identity and freshness checks in facebook_read."""
    name = group_name(requested)
    if not name or data.get("read_state") != "observed":
        return
    observed = urlparse(data.get("url", ""))
    page = urlparse(requested)
    if group_name(data.get("url", "")) != name or observed.path.rstrip("/") != page.path.rstrip(
        "/"
    ):
        data["interaction_skip"] = {
            "scope": "target",
            "reason": "FacebookGroupContextUnverified",
        }
        return
    home = page.path.rstrip("/").lower() == f"/groups/{name}"
    controls = set(data.get("controls", []))
    lines = [line.strip() for line in data.get("body_excerpt", "").splitlines() if line.strip()]
    previous = group_skip(db, account_id, requested)
    # Only group header UI can create a group-wide restriction. Ignore feed posts
    # and replies mentioning moderation, or a single thread with comments off.
    if home:
        header = data.get("group_header", "").splitlines()
        notice = next((s.strip() for s in header if NOTICE.fullmatch(s.strip())), None)
        pending = set(data.get("group_header_controls", [])) & MEMBERSHIP_PENDING
        if notice or pending:
            aliases = group_aliases(name, data.get("articles", []))
            if previous:
                aliases.update(previous["groups"])
            skip = {
                "scope": "group",
                "groups": sorted(aliases),
                "account_id": account_id,
                "reason": "facebook_group_restricted" if notice else "facebook_membership_pending",
                "notice": notice or min(pending),
                "observed_at": data["observed_at"],
            }
            # Keep the platform's own date text. Its timezone may not be specified.
            if notice:
                deadline = re.search(
                    r"(?:直至|直到|至|until )\s*(\d{4}年\s*\d{1,2}月\s*\d{1,2}日\s*\d{1,2}:\d{2})",
                    data["group_header"],
                    re.IGNORECASE,
                )
                if deadline:
                    skip["until_display"] = deadline[1]
            for alias in aliases:
                db.execute(
                    "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key(account_id, alias), canonical(skip)),
                )
            Store.audit(db, "facebook.group_skipped", skip, now=data["observed_at"])
            previous = skip
        elif (
            previous
            and data["observed_at"] > previous["observed_at"]
            and set(data.get("group_header_controls", [])) & JOINED
            and data.get("articles")
            and controls & COMMENT
            and not any(NOTICE.fullmatch(line) for line in lines)
            and not any(line in CLOSED for line in lines)
        ):
            # Never infer restoration from a clock, a navigation failure or a login.
            for alias in previous["groups"]:
                db.execute(
                    "DELETE FROM meta WHERE key=? AND value=?",
                    (key(account_id, alias), canonical(previous)),
                )
            Store.audit(
                db,
                "facebook.group_participation_observed",
                previous,
                now=data["observed_at"],
            )
            previous = None
    if previous:
        data["interaction_skip"] = previous
    elif not home and not data.get("editor_diagnostics") and any(line in CLOSED for line in lines):
        data["interaction_skip"] = {
            "scope": "target",
            "reason": "facebook_comments_closed",
        }

"""Parse only the owner block of a bound media page and original header clocks."""

import math
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

IG_OWNER = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9._]{0,28}[A-Za-z0-9_])?")
IG_AGE = re.compile(
    r"\d+\s*(?:[smhdw]|秒|分鐘|分钟|小時|小时|天|週|周)(?:前)?(?:\s*[·•]\s*Edited)?", re.I
)
IG_EMPTY = {
    "No comments yet.",
    "No comments yet",
    "Start the conversation.",
    "暂无评论",
    "尚無留言",
}
IG_STOP = re.compile(
    r"Reply|回复|回覆|View all .*|See translation|查看翻译|查看翻譯|Liked by .*|More posts from .*|\d+ (?:likes?|replies|(?:second|minute|hour|day|week)s? ago)",
    re.I,
)
EDIT = {"Edited", "•", "·", "已编辑", "已編輯"}


def media(url):
    u = urlsplit(url or "")
    if (
        u.scheme != "https"
        or u.netloc not in ("www.instagram.com", "instagram.com")
        or u.query
        or u.fragment
    ):
        return None
    m = re.fullmatch(r"/(?:[\w.]+/)?(?:p|reels?)/([\w-]+)/?", u.path)
    return m[1] if m else None


def owner_block(url, data):
    """Duplicate /p/ and /reel/ links are a single identity, never captions."""
    mid = media(url)
    if not mid or media(data.get("url")) != mid or not data.get("root_time"):
        return {}
    posts = [p for p in data.get("posts", []) if isinstance(p, dict) and media(p.get("url")) == mid]
    lines = [s.strip() for s in (data.get("body_excerpt") or "").splitlines() if s.strip()]
    if not posts or len(lines) < 5 or not IG_OWNER.fullmatch(lines[0]):
        return {}
    owner = lines[0]
    if any(
        p.get("author_id") and str(p["author_id"]).lstrip("@").casefold() != owner.casefold()
        for p in posts
    ):
        return {}
    headers = [
        i
        for i in range(1, min(6, len(lines) - 1))
        if lines[i] in ("Follow", "Following", "关注", "追蹤", "已关注", "追蹤中")
        and lines[i + 1] == owner
    ]
    collaborators = []
    if lines[1] in ("and", "和", "与", "與"):
        # Coauthored posts often omit Follow. Require a bounded credit block,
        # then the same owner's byline, then an age. Never scan down to a reply.
        if not IG_OWNER.fullmatch(lines[2]) or lines[2].casefold() == owner.casefold():
            return {}
        collaborators = [lines[2]]
        i = 3
        labels = {
            "AI content",
            "AI-generated profile",
            "Paid partnership",
            "Original audio",
            "Follow",
            "Following",
            "关注",
            "已关注",
        }
        while i < min(8, len(lines)) and (
            lines[i] in labels or re.fullmatch(r"[^•]{1,100}•[^•]{1,140}", lines[i])
        ):
            i += 1
        if i >= len(lines) or lines[i] != owner:
            return {}
        i += 1
    else:
        if len(headers) != 1:
            return {}
        i = headers[0] + 2
    while i < len(lines) and lines[i] in EDIT:
        i += 1
    if i >= len(lines) or not IG_AGE.fullmatch(lines[i]):
        return {}
    start = i + 1
    for j in range(start, len(lines)):
        label = lines[j]
        if label in IG_EMPTY or IG_STOP.fullmatch(label):
            break
        if IG_OWNER.fullmatch(label):
            k = j + 1
            while k < len(lines) and lines[k] in EDIT:
                k += 1
            if k < len(lines) and IG_AGE.fullmatch(lines[k]):
                break
        if IG_AGE.fullmatch(label):
            return {}
    else:
        return {}
    body = "\n".join(lines[start:j]).strip()
    if (
        not body
        or not any(ch.isalpha() for ch in body)
        or re.search(r"(?:…|\.{3})\s*(?:more|展开|更多)$", body, re.I)
    ):
        return {}
    fields = dict(author=owner, body=body, evidence="media_owner_header")
    if collaborators:
        fields["collaborators"] = collaborators
    return fields


ABS = re.compile(
    r"(\d{4})年(\d{1,2})月(\d{1,2})日\s*(?:(?:(?:星期|周|週)[一二三四五六日天])|(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday))?\s*(上午|下午|AM|PM)?\s*(\d{1,2}):(\d{2})"
)
AGE = re.compile(
    r"(\d+)\s*(小时|小時|分钟|分鐘|天)[，,]\s*(?:大約|约|約|大约)?\s*\1\s*\2前[，,]\s*查看(?:帖子|貼文)"
)


def fb_article(url, data):
    """Recover a bounded owner caption from an exact, non-group permalink."""
    if (
        data.get("thread_binding") != "exact_permalink"
        or data.get("url") != url
        or data.get("external_interactions") != 0
        or not data.get("articles")
        or data.get("interaction_skip")
        or data.get("interaction_blocked")
        or data.get("read_state") != "observed"
        or not re.fullmatch(
            r"https://www\.facebook\.com/(?!groups/)[\w.-]+/posts/(?:pfbid\w+|\d+)/?", url
        )
    ):
        return {}
    post = data["articles"][0]
    lines = [
        s.strip()
        for s in (post.get("text") or "").splitlines()
        if s.strip() and s.strip() != "Facebook"
    ]
    if len(lines) < 5:
        return {}
    profile = url.split("/posts/")[0]
    names = set()
    stamps = set()
    for item in post.get("links", []):
        link = urlsplit(item.get("href") or "")
        if link.scheme != "https" or link.netloc != "www.facebook.com" or link.fragment:
            continue
        label = (item.get("text") or "").strip()
        path = "https://www.facebook.com" + link.path.rstrip("/")
        if (
            path == profile
            and label
            and (lines[0] == label or lines[0].startswith((label + " ·", label + " 在")))
        ):
            names.add(label)
        if "/posts/" in link.path and "comment_id=" not in link.query:
            if path != url.rstrip("/"):
                return {}
            if re.fullmatch(r"\d+\s*(分钟|分鐘|小時|小时|天)", label):
                stamps.add(label)
    if len(names) != 1 or len(stamps) != 1:
        return {}
    owner = names.pop()
    idx = next((j for j, s in enumerate(lines[:10]) if ABS.fullmatch(s)), None)
    if (
        idx is None
        or idx < 2
        or idx + 3 >= len(lines)
        or not AGE.fullmatch(lines[idx - 1])
        or lines[idx + 1] not in stamps
        or lines[idx + 2] != "·"
    ):
        return {}
    body = []
    for s in lines[idx + 3 :]:
        if s in (
            "查看翻译",
            "查看翻譯",
            "See translation",
            "还没有任何评论哦",
            "回复",
            "回覆",
            "Reply",
        ) or re.fullmatch(r"\+?\d+", s):
            break
        if ABS.fullmatch(s) or AGE.fullmatch(s) or s in ("查看更多", "See more", "展开", "更多"):
            return {}
        body.append(s)
    text = "\n".join(body).strip()
    if (
        not text
        or not any(c.isalpha() for c in text)
        or text.endswith(("…", "...", "查看更多", "See more"))
    ):
        return {}
    return dict(
        author=owner,
        body=text,
        url=url,
        source="exact_original",
        evidence="visible_post_header",
        displayed_time=lines[idx + 1] + "前",
        displayed_absolute=lines[idx],
        translated_possible=True,
        body_source="bound_article_header",
    )


def fb_clock(url, data, original):
    """Disambiguate two enrolled display zones with this header's relative age only."""
    if (
        not original
        or original.get("published")
        or original.get("url") != url
        or original.get("source") != "exact_original"
        or (
            data.get("thread_binding") != "exact_permalink"
            and not (
                data.get("thread_binding") == "corroborated_permalink"
                and data.get("review_only") is True
            )
        )
        or original.get("evidence") != "visible_post_header"
        or not data.get("articles")
        or data.get("url") != url
        or not original.get("author")
    ):
        return {}
    observed = data.get("observed_at")
    if type(observed) not in (float, int) or not math.isfinite(observed):
        return {}
    raw = original.get("displayed_absolute") or original.get("displayed_time") or ""
    match = ABS.fullmatch(raw)
    if not match:
        return {}
    header = [
        s.strip()
        for s in (data["articles"][0].get("text") or "").splitlines()
        if s.strip() and s.strip() != "Facebook"
    ][:18]
    if header.count(raw) != 1 or header.index(raw) < 2:
        return {}
    idx = header.index(raw)
    if not any(
        s == original["author"]
        or s.startswith(original["author"] + "──和 ")
        or (
            original.get("body_source") == "bound_article_header"
            and s.startswith((original["author"] + " ·", original["author"] + " 在"))
        )
        or re.fullmatch(re.escape(original["author"]) + r" 在相簿「[^」]+」新增了相片", s)
        for s in header[: idx - 1]
    ):
        return {}
    age = AGE.fullmatch(header[idx - 1])
    if not age:
        return {}
    y, m, d, period, h, minute = match.groups()
    hour = int(h)
    if period:
        if not 1 <= hour <= 12:
            return {}
        hour = hour % 12 + (12 if period in ("下午", "PM") else 0)
    try:
        zones = (timezone(timedelta(hours=8)), ZoneInfo("America/Los_Angeles"))
        wall = datetime(int(y), int(m), int(d), hour, int(minute))
    except (ValueError, ZoneInfoNotFoundError):
        return {}
    unit = 86400 if age[2] == "天" else 60 if age[2].startswith("分") else 3600
    lower = unit * int(age[1])
    valid = set()
    for z in zones:
        for fold in (0, 1):
            local = wall.replace(tzinfo=z, fold=fold)
            at = local.timestamp()
            if (
                datetime.fromtimestamp(at, z).replace(tzinfo=None) == wall
                and 0 <= observed - at
                and lower <= observed - at < lower + unit + 60
            ):
                valid.add(at)
    if len(valid) != 1:
        return {}
    return dict(
        published_minute=datetime.fromtimestamp(valid.pop(), timezone.utc).isoformat(
            timespec="minutes"
        ),
        time_source="header_minute_and_age",
        time_precision="minute",
    )


def time_value(value):
    if type(value) in (int, float) and math.isfinite(value) and 0 < value < 253402300800:
        return float(value)
    if isinstance(value, str):
        try:
            t = datetime.fromisoformat(value)
            return t.timestamp() if t.tzinfo else None
        except (ValueError, OverflowError, OSError):
            pass
    return None

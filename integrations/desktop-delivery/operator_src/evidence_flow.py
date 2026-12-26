"""Native post identity and group permission checks."""

import re
import time
from urllib.parse import parse_qs, urlsplit

from continuation import value
from permalinks import group_home
from review_queue import key


def group_ok(q, aid, url):
    home = group_home(url)
    if not home:
        return True
    verdict = value(q, "group:" + home, {})
    return (
        verdict.get("allowed") is True
        and not verdict.get("restricted")
        and verdict.get("account") == aid
        and verdict.get("until", 0) > time.time()
    )


def original(platform, url, data):
    """Return source-bound fields, never promote a reply timestamp to the original."""
    target = key(url)
    if platform == "x":
        exact = [
            c for c in data.get("candidates", []) if str(c.get("id")) == target.split("#", 1)[1]
        ]
        if len(exact) == 1 and data.get("target_visible"):
            c = exact[0]
            return dict(
                body=c.get("text"),
                author=c.get("author_id"),
                published=c.get("source_event_at"),
                source="exact_id",
            )
        return {}
    if not data.get("url") or key(data["url"]) != target:
        return {}
    if platform == "instagram":
        posts = [p for p in data.get("posts", []) if p.get("url") and key(p["url"]) == target]
        from original_fields import IG_STOP, owner_block

        parsed = owner_block(url, data)
        if parsed:
            return dict(published=data["root_time"], source="media", **parsed)
        single = posts[0].get("text") if len(posts) == 1 else None
        if (
            not isinstance(single, str)
            or not single.strip()
            or IG_STOP.fullmatch(single.strip())
            or single.strip() in {"SettingsMore", "More"}
            or re.fullmatch(
                r"\d+\s*(?:[smhdw]|秒|分钟|分鐘|小时|小時|天|週|周)(?:前)?", single.strip(), re.I
            )
        ):
            single = None
        result = dict(
            published=data.get("root_time"),
            body=single,
            source="media",
        )
        if (
            len(posts) == 1
            and isinstance(posts[0].get("author_id"), str)
            and posts[0]["author_id"].strip()
        ):
            result["author"] = posts[0]["author_id"]
        return result
    if (
        urlsplit(data["url"]).path.rstrip("/") != urlsplit(url).path.rstrip("/")
        or urlsplit(data["url"]).scheme != "https"
        or urlsplit(data["url"]).netloc != "www.facebook.com"
    ):
        return {}
    observed = data.get("original") or {}
    if not observed.get("body") and data.get("thread_binding") == "exact_permalink":
        from original_fields import fb_article

        parsed = fb_article(url, data)
        if (
            parsed
            and observed.get("author", parsed["author"]) == parsed["author"]
            and observed.get("url", url) == url
            and not observed.get("published")
            and observed.get("displayed_absolute", parsed["displayed_absolute"])
            == parsed["displayed_absolute"]
        ):
            observed = parsed
    if observed.get("url") == url and observed.get("source") == "exact_original":
        from original_fields import fb_clock

        return {**observed, **fb_clock(url, data, observed)}
    if data.get("thread_binding") == "exact_permalink":
        return {}
    matches = []
    for item in data.get("articles", []):
        for link in item.get("links", []):
            href = link.get("href") or ""
            if (
                urlsplit(href).netloc == "www.facebook.com"
                and key(href) == target
                and not set(parse_qs(urlsplit(href).query)) & {"comment_id", "reply_comment_id"}
            ):
                matches.append(item)
                break
    if len(matches) == 1:
        return dict(body=matches[0].get("text"), source="matching_permalink")
    return {}

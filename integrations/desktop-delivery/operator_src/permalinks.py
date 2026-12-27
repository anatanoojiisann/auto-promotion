"""Parse only exact public permalinks. Never strip a reply selector or invent a parent."""

import re
from urllib.parse import parse_qsl, urlsplit

GROUP = re.compile(r"/groups/([A-Za-z0-9_.-]+)/(?:posts|permalink)/([0-9]+)/?")
HOSTS = {
    "x": {"x.com", "www.x.com"},
    "facebook": {"www.facebook.com", "facebook.com", "m.facebook.com"},
    "instagram": {"instagram.com", "www.instagram.com"},
}
TRACKING = {
    "fbclid",
    "__tn__",
    "mibextid",
    "igsh",
    "igshid",
    "utm_campaign",
    "utm_source",
    "utm_medium",
}


def group_home(url):
    u = urlsplit(url)
    m = GROUP.fullmatch(u.path)
    if (
        u.scheme == "https"
        and u.netloc == "www.facebook.com"
        and m
        and m[1] not in {".", ".."}
        and not (u.query or u.fragment)
    ):
        return "https://www.facebook.com/groups/" + m[1] + "/"


def thread_parents(platform, row, target):
    """Keep a group homepage as context, never as the parent post of an original."""
    refs = [(name, row[name]) for name in ("root_url", "parent_url", "post_url") if row.get(name)]
    home = group_home(target) if platform == "facebook" and isinstance(target, str) else None
    if home and not row.get("is_reply") and row.get("target_type") not in ("reply", "comment"):
        refs = [
            (name, url)
            for name, url in refs
            if not (isinstance(url, str) and url.rstrip("/") == home.rstrip("/"))
        ]
    return refs


def normalize(platform, url):
    if not isinstance(url, str) or len(url) > 2048 or re.search(r"[\x00-\x20\\#]", url):
        raise ValueError("MissingOrUnsafeURL")
    u = urlsplit(url)
    if (
        u.scheme != "https"
        or u.netloc not in HOSTS[platform]
        or {".", ".."} & set(u.path.split("/"))
    ):
        raise ValueError("UnexpectedOrigin")
    pairs = parse_qsl(u.query, keep_blank_values=True, strict_parsing=True, max_num_fields=20)
    q = {k: v for k, v in pairs if k not in TRACKING and not (platform == "x" and k in {"s", "t"})}
    if len(dict(pairs)) != len(pairs):
        raise ValueError("AmbiguousParameters")
    path = u.path
    if (
        platform == "facebook"
        and re.fullmatch(r"/groups/[A-Za-z0-9_.-]+/?", path)
        and (set(q) == {"multi_permalinks"} and re.fullmatch("[0-9]{1,25}", q["multi_permalinks"]))
    ):
        path = path.rstrip("/") + "/posts/" + q["multi_permalinks"] + "/"
        q = {}
    if platform == "facebook" and path in ("/permalink.php", "/story.php"):
        if (
            set(q) != {"story_fbid", "id"}
            or not re.fullmatch("[0-9]{1,25}", q["id"])
            or not re.fullmatch("pfbid[A-Za-z0-9]{15,200}|[0-9]{1,25}", q["story_fbid"])
        ):
            raise ValueError("AmbiguousStory")
        path = "/" + q["id"] + "/posts/" + q["story_fbid"]
        q = {}
    if q:
        raise ValueError("RequiresExactSubthread")
    if platform == "instagram":
        m = re.fullmatch(r"/(?:[A-Za-z0-9_.]+/)?(p|reels?)/([A-Za-z0-9_-]{1,64})/?", path)
        if not m:
            raise ValueError("InvalidMedia")
        path = ("/p/" if m[1] == "p" else "/reel/") + m[2] + "/"
    if platform == "facebook" and not GROUP.fullmatch(path):
        m = re.fullmatch(r"/([A-Za-z0-9._-]+)/posts/(?:pfbid[A-Za-z0-9]{15,200}|[0-9]+)/?", path)
        if not (
            re.fullmatch("/reel/[0-9]+/?", path)
            or m
            and m[1].lower() not in {"groups", "reel", "share", "watch"}
        ):
            raise ValueError("InvalidPost")
    if platform == "x" and not re.fullmatch(
        r"/(?:i/web|[A-Za-z0-9_]{1,15})/status/[0-9]{1,25}/?", path
    ):
        raise ValueError("InvalidStatus")
    return ("https://x.com" if platform == "x" else "https://www." + platform + ".com") + path

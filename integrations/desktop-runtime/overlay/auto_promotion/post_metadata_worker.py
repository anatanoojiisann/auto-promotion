"""One bounded, unsigned public post page, metadata only. No browser profile."""

import json
import re
import sys
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, build_opener

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from reel_metadata_worker import LIMIT, NoRedirect, extractors
else:
    from .reel_metadata_worker import LIMIT, NoRedirect, extractors

TARGET = re.compile(
    r"https://www\.facebook\.com/(?!(?i:groups|reel|share|watch|\.{1,2})/)([A-Za-z0-9._-]+)/posts/(pfbid[A-Za-z0-9]{15,200}|[1-9][0-9]{0,24})/?"
)


def fetch(url):
    req = Request(
        url, headers={"Accept": "text/html", "User-Agent": "AutoPromotion-PublicMetadata/1.0"}
    )
    with build_opener(NoRedirect()).open(req, timeout=10) as r:
        if r.geturl() != url or r.headers.get_content_type() != "text/html":
            raise ValueError("PostUnexpectedPage")
        raw = r.read(LIMIT + 1)
        if len(raw) > LIMIT:
            raise ValueError("PostPageTooLarge")
        return raw.decode("utf-8")


def clean(u):
    if not isinstance(u, str):
        return ""
    try:
        p = urlsplit(u)
    except ValueError:
        return ""
    if p.scheme != "https" or p.netloc != "www.facebook.com" or p.fragment:
        return ""
    q = parse_qs(p.query, keep_blank_values=True)
    if {"comment_id", "reply_comment_id", "fbid", "multi_permalinks"} & q.keys():
        return ""
    if p.path == "/permalink.php" and len(q.get("id", [])) == len(q.get("story_fbid", [])) == 1:
        s = "https://www.facebook.com/" + q["id"][0] + "/posts/" + q["story_fbid"][0]
    elif "story_fbid" not in q:
        s = "https://www.facebook.com" + p.path.rstrip("/")
    else:
        return ""
    return s if TARGET.fullmatch(s) else ""


def parse(target, download=fetch):
    wanted = TARGET.fullmatch(target)
    if not wanted or wanted[1] in (".", ".."):
        raise ValueError("PostInvalidTarget")
    cls, _ = extractors()
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import traverse_obj

    ie = cls(
        YoutubeDL(
            {"quiet": True, "no_warnings": True, "cachedir": False, "skip_download": True},
            auto_init=False,
        )
    )
    html = download(target)
    if (
        re.search(r'<form\b[^>]*action=["\'][^"\']*/(?:checkpoint|captcha|login)[/?]', html, re.I)
        and "ScheduledServerJS" not in html
    ):
        return {"issue": "PostPublicLoginRequired"}
    docs = list(cls._parse_all_data_sjs(html) or [])
    if not docs:
        for match in re.finditer(r"<script\b([^>]{1,2048})>(.*?)</script\s*>", html, re.I | re.S):
            attrs, body = match.groups()
            if re.search(r"\sdata-sjs(?:=|\s|$)", attrs) and "ScheduledServerJS" in body:
                d = ie._parse_json(body, target, fatal=False)
                if d:
                    docs.append(d)
    stack = docs.copy()
    diag = {"documents": len(docs), "revision": "post-v1"}
    nodes = []
    for _ in range(250000):
        if not stack:
            break
        x = stack.pop()
        if isinstance(x, list):
            stack.extend(v for v in x if isinstance(v, (dict, list)))
        elif isinstance(x, dict):
            stack.extend(v for v in x.values() if isinstance(v, (dict, list)))
            nodes.append(x)
    if stack:
        return {"issue": "PostPageTooLarge"}

    # Only page-level references to this exact profile can nominate a post.
    # Never select the first Story: unrelated older posts can be in the same HTML.
    def owner_ok(link):
        return link and link.split("/")[3].casefold() == wanted[1].casefold()

    def page_link(raw):
        direct = clean(raw)
        if direct:
            return direct
        if not isinstance(raw, str):
            return ""
        try:
            u = urlsplit(raw)
        except ValueError:
            return ""
        if u.netloc != "www.facebook.com" or u.scheme != "https" or u.fragment:
            return ""
        if "/story.php" == u.path:
            return clean("https://www.facebook.com/permalink.php?" + u.query)
        if not u.query and re.fullmatch(r"/[\w.-]+/posts/[^/]{1,700}/[1-9][0-9]{0,24}/?", u.path):
            parts = u.path.rstrip("/").split("/")
            return clean("https://www.facebook.com/" + parts[1] + "/posts/" + parts[-1])
        return ""

    og = page_link(ie._html_search_meta("og:url", html, default=""))
    diag["og"] = og if owner_ok(og) else ""
    if og and not owner_ok(og):
        diag["other_owner"] = True
    canonical = set()
    for link in re.findall(r"<link\b[^>]{1,2048}>", html, re.I):
        if re.search(r"""\brel=["']canonical["']""", link, re.I):
            m = re.search(r"""\bhref=["']([^"']+)["']""", link, re.I)
            if m:
                from html import unescape

                href = page_link(unescape(m[1]))
                if owner_ok(href):
                    canonical.add(href)
                elif href:
                    diag["other_owner"] = True
    diag["canonical"] = sorted(canonical)[:4]
    refs = set(canonical)
    if diag["og"]:
        refs.add(og)
    ids = {v.split("/")[-1] for v in refs if v.split("/")[-1].isdigit()}
    for key in ("al:android:url", "al:ios:url"):
        u = ie._html_search_meta(key, html, default="")
        if not u.startswith("fb://"):
            continue
        q = parse_qs(urlsplit(u).query)
        if {"comment_id", "reply_comment_id", "multi_permalinks"} & set(q):
            continue
        if len(q.get("story_fbid", [])) == 1 and re.fullmatch(r"[1-9]\d{0,24}", q["story_fbid"][0]):
            if wanted[1].isdigit() and q.get("id", [wanted[1]]) != [wanted[1]]:
                continue
            ids.add(q["story_fbid"][0])
    diag.update(
        page_ids=sorted(ids)[:4],
        story_count=sum(x.get("__typename") == "Story" for x in nodes),
        comment_count=sum(x.get("__typename") == "Comment" for x in nodes),
    )
    if (
        diag.get("other_owner")
        or len(ids) > 1
        or len(canonical) > 1
        or wanted[2].isdigit()
        and ids
        and ids != {wanted[2]}
    ):
        return dict(issue="PostPublicConflict", diagnostics=diag)
    desc = ie._html_search_meta("og:description", html, default="") or ""
    title = ie._html_search_meta("og:title", html, default="") or ""
    # OG text is often clipped. Never assign this excerpt to a post body or author.
    preview = dict(excerpt=desc[:650], title=title[:450]) if desc or title else {}

    def ok(x):
        return not any(
            x.get(k) for k in ("is_reshare", "comment_id", "reply_comment_id", "attached_story")
        ) and x.get("__typename") in (None, "Story")

    keys = set()
    for x in nodes:
        if not isinstance(x.get("id"), str) or not ok(x):
            continue
        links = [clean(x[k]) for k in ("url", "permalink_url") if x.get(k)]
        if not links or not all(owner_ok(link) for link in links):
            continue
        if any(link == target.rstrip("/") or link.split("/")[-1] in ids for link in links):
            keys.add(x["id"])
    if len(keys) > 1:
        return dict(issue="PostPublicConflict", diagnostics=diag)
    fields = dict(
        post_id=set(), published=set(), author=set(), actor_id=set(), body=set(), links=set()
    )
    trusted = set()
    if keys:
        for x in nodes:
            if not isinstance(x.get("id"), str) or x["id"] not in keys or not ok(x):
                continue
            if x.get("post_id") and re.fullmatch(r"[1-9]\d{0,24}", str(x["post_id"])):
                fields["post_id"].add(str(x["post_id"]))
            if type(x.get("creation_time")) is int and 1200000000 < x["creation_time"] <= int(
                __import__("time").time()
            ):
                fields["published"].add(x["creation_time"])
            for name in ("url", "permalink_url"):
                if x.get(name):
                    link = clean(x[name])
                    if not owner_ok(link):
                        return dict(issue="PostPublicConflict", diagnostics=diag)
                    fields["links"].add(link)
            actor = x.get("actors")
            if isinstance(actor, list) and len(actor) == 1 and isinstance(actor[0], dict):
                if actor[0].get("name"):
                    fields["author"].add(str(actor[0]["name"]).strip()[:250])
                if actor[0].get("id"):
                    fields["actor_id"].add(str(actor[0]["id"]))
            body = traverse_obj(x, ("message", "text"))
            if isinstance(body, str) and 0 < len(body.strip()) <= 16000:
                fields["body"].add(body.strip())
            fb = traverse_obj(x, ("feedback", "id"))
            if isinstance(fb, str) and fb:
                trusted.add(fb)
    if any(len(values) > 1 for k, values in fields.items() if k != "links") or len(trusted) > 1:
        return dict(issue="PostPublicConflict", diagnostics=diag)
    info = {k: next(iter(v)) for k, v in fields.items() if v and k != "links"}
    info.update(links=sorted(fields["links"] | refs), **preview)
    if ids:
        info["permalink_id"] = next(iter(ids))
    if not info.get("post_id") and not ids and not keys:
        return dict(
            issue="PostPublicPreviewOnly" if preview else "PostPublicDataUnavailable",
            post=preview,
            diagnostics=diag,
        )
    # Do not read recommendation comments. Require a genuine public comment
    # URL pointing to this post as well as a bound feedback relation.
    comments = {}
    for x in nodes:
        if x.get("__typename") != "Comment" or not trusted:
            continue
        feedback = traverse_obj(x, ("feedback_target", "id")) or traverse_obj(
            x, ("parent_feedback", "id")
        )
        if not isinstance(feedback, str) or feedback not in trusted:
            continue
        link = x.get("url") or x.get("permalink_url")
        if not isinstance(link, str) or link.partition("?")[0].rstrip("/") not in info["links"]:
            continue
        q = parse_qs(urlsplit(link).query)
        cid = str(x.get("legacy_fbid") or "")
        if (
            not re.fullmatch(r"[1-9]\d{0,24}", cid)
            or q.get("comment_id") != [cid]
            or "reply_comment_id" in q
        ):
            continue
        text = traverse_obj(x, ("body", "text"))
        if isinstance(text, str) and 0 < len(text) < 3000:
            comments[cid] = text
    return dict(
        post=info,
        diagnostics=diag,
        comments=[dict(id=k, text=v) for k, v in list(comments.items())[:25]],
    )


if __name__ == "__main__":
    try:
        result = parse(sys.argv[1])
    except HTTPError as e:
        code = "ReelAccessLimited" if e.code in (401, 403, 429) else "PostPublicPageUnavailable"
        if e.code in (301, 302, 303, 307, 308):
            u = urlsplit(e.headers.get("Location", ""))
            code = (
                "PostPublicLoginRequired"
                if u.path.startswith(("/login", "/checkpoint", "/captcha"))
                else "PostPublicRedirect"
            )
        result = dict(issue=code)
    except OSError:
        result = dict(issue="PostPublicConnectionFailed")
    except ValueError as e:
        result = dict(
            issue=str(e)
            if str(e)
            in (
                "PostUnexpectedPage",
                "PostPageTooLarge",
                "PostInvalidTarget",
                "ReelParserIntegrity",
            )
            else "PostMetadataUnavailable"
        )
    except Exception:
        result = dict(issue="PostMetadataUnavailable")
    print(json.dumps(result, ensure_ascii=True))

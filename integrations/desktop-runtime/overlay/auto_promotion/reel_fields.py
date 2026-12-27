"""Interpret a single public response. Never follow a media or pagination URL."""

import re
import time
from urllib.parse import parse_qs, urlsplit


def collect(facebook, reel_id, html, documents):
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import parse_iso8601, traverse_obj

    ie = facebook(
        YoutubeDL(
            {"quiet": True, "no_warnings": True, "cachedir": False, "skip_download": True},
            auto_init=False,
        )
    )
    fields = {"author": {}, "body": {}, "published": {}}
    diag = dict(
        revision="reel-public-v2", target_videos=0, linked_fragments=0, documents=len(documents)
    )
    seeds, posts, actors = set(), set(), set()
    pending, fragments = [], []
    people = {}
    video_found = False

    def exact(url):
        if not isinstance(url, str):
            return False
        try:
            u = urlsplit(url)
        except ValueError:
            return False
        if u.scheme != "https" or u.netloc != "www.facebook.com" or u.fragment:
            return False
        if set(parse_qs(u.query, keep_blank_values=True)) & {
            "comment_id",
            "reply_comment_id",
            "story_fbid",
            "fbid",
            "multi_permalinks",
            "v",
        }:
            return False
        return bool(re.fullmatch(r"/(?:reel/|(?:[\w.-]+/)?videos/)" + reel_id + r"/?", u.path))

    def add(key, val, source):
        if key == "published":
            if isinstance(val, str):
                if re.fullmatch("[0-9]{10}", val):
                    val = int(val)
                elif re.fullmatch(r"\d{4}-\d\d-\d\dT.*(?:Z|[+-]\d\d:?\d\d)", val):
                    val = parse_iso8601(val)
                else:
                    return
            if type(val) is not int or not 1200000000 < val <= time.time():
                return
        else:
            if not isinstance(val, str):
                return
            val = val.strip()
            if not val or len(val) > (250 if key == "author" else 16000):
                return
        fields[key].setdefault(val, set()).add(source)

    def author(o, source):
        if not isinstance(o, dict):
            return
        if o.get("id"):
            actors.add(str(o["id"]))
        add("author", o.get("name"), source)

    def video(v):
        return (
            isinstance(v, dict)
            and v.get("id") == reel_id
            and v.get("__typename") in (None, "Video")
            and (not v.get("permalink_url") or exact(v["permalink_url"]))
        )

    def owns(s):
        a = s.get("attachments")
        return (
            isinstance(a, list)
            and len(a) == 1
            and isinstance(a[0], dict)
            and video(a[0].get("media"))
        )

    def valid(s):
        return (
            isinstance(s, dict)
            and s.get("__typename") in (None, "Story")
            and not any(
                s.get(k) for k in ("is_reshare", "comment_id", "reply_comment_id", "attached_story")
            )
            and all(not s.get(k) or exact(s[k]) for k in ("url", "permalink_url"))
            and (not s.get("attachments") or owns(s))
            and (not s.get("video") or video(s["video"]))
        )

    def story(s, source):
        if not valid(s):
            return
        names = s.get("actors") or []
        if not isinstance(names, list) or len(names) > 1:
            raise ValueError("ReelAmbiguous")
        if names:
            author(names[0], source)
        add("published", s.get("creation_time"), source)
        add("body", traverse_obj(s, ("message", "text")), source)
        for field in ("timestamp", "message"):
            nested = traverse_obj(s, ("comet_sections", field, "story"), expected_type=dict)
            if nested and s.get("id") and s["id"] == nested.get("id") and valid(nested):
                add("published", nested.get("creation_time"), source)
                add("body", traverse_obj(nested, ("message", "text")), source)

    # Public reels often split a creation story across independently decoded
    # Relay results. A matching attachment alone can also be a repost.
    stack = list(documents)
    for _ in range(250000):
        if not stack:
            break
        x = stack.pop()
        if isinstance(x, list):
            stack.extend(v for v in x if isinstance(v, (dict, list)))
            continue
        if not isinstance(x, dict):
            continue
        stack.extend(v for v in x.values() if isinstance(v, (dict, list)))
        if (
            x.get("__typename") in ("User", "Page", "Profile")
            and isinstance(x.get("id"), str)
            and isinstance(x.get("name"), str)
            and 0 < len(x["name"].strip()) <= 250
        ):
            people.setdefault(x["id"], set()).add(x["name"].strip())
        if video(x) and x.get("__typename") == "Video":
            video_found = True
            diag["target_videos"] += 1
            author(x.get("owner"), "video_owner")
            add("published", x.get("publish_time") or x.get("creation_time"), "video")
            add("body", traverse_obj(x, ("savable_description", "text")), "video")
            story(x.get("creation_story"), "creation_story")
        v = x.get("video")
        if video(v):
            seed = v.get("creation_story")
            if valid(seed) and isinstance(seed.get("id"), str) and seed["id"] and owns(seed):
                seeds.add(seed["id"])
        if (
            x.get("__typename") == "Story"
            and owns(x)
            and valid(x)
            and x.get("is_reshare") is False
            and (x.get("url") or x.get("permalink_url"))
        ):
            story(x, "permalink")
        if isinstance(x.get("id"), str) and (
            x.get("post_id") or x.get("__typename") == "Story" or x.get("actors")
        ):
            if len(pending) >= 15000:
                return {"issue": "ReelAmbiguous", "diagnostics": diag}
            pending.append(x)
    if stack or len(seeds) > 1:
        return {"issue": "ReelAmbiguous", "diagnostics": diag}
    diag["seed_count"] = len(seeds)
    for x in pending:
        if x["id"] not in seeds or not valid(x):
            continue
        fragments.append(x)
        if (
            video(x.get("video"))
            and owns(x)
            and exact(x.get("url"))
            and re.fullmatch(r"[1-9][0-9]{0,24}", str(x.get("post_id") or ""))
        ):
            posts.add(str(x["post_id"]))
    if len(posts) > 1:
        return {"issue": "ReelAmbiguous", "diagnostics": diag}
    diag["post_count"] = len(posts)
    if posts:
        video_found = True
        for x in fragments:
            if x.get("post_id") and str(x["post_id"]) not in posts:
                return {"issue": "ReelAmbiguous", "diagnostics": diag}
            # Unsigned pages omit is_reshare altogether. In that case require
            # the original story, matching post, permalink AND both video edges.
            if (
                x.get("post_id")
                and owns(x)
                and x.get("creation_time") is not None
                and (
                    x.get("is_reshare") is False
                    or ("is_reshare" not in x and video(x.get("video")))
                )
            ):
                diag["linked_fragments"] += 1
                story(x, "linked_story")
        if diag["linked_fragments"]:
            for x in fragments:
                if x.get("post_id") and owns(x) and not x.get("creation_time"):
                    story(x, "story_id")
                elif not x.get("post_id") and x.get("__typename") == "Story" and x.get("actors"):
                    story({"actors": x["actors"]}, "story_id")
    if len(actors) > 1:
        return {"issue": "ReelAmbiguous", "diagnostics": diag}
    if len(actors) == 1:
        for name in people.get(next(iter(actors)), ()):
            add("author", name, "video_owner_id")
    # Metadata from other videos, comment dates, counts and OG titles are not captions.
    canonical = ie._html_search_meta("og:url", html, default="")
    diag["exact_og_url"] = exact(canonical)
    if diag["exact_og_url"]:
        for k in ("video:release_date", "article:published_time", "uploadDate"):
            add("published", ie._html_search_meta(k, html, default=""), "page_time")
    for ld in ie._yield_json_ld(html, reel_id, fatal=False):
        if (
            not isinstance(ld, dict)
            or ld.get("@type") != "VideoObject"
            or not exact(ld.get("url") or ld.get("@id"))
        ):
            continue
        video_found = True
        add("published", ld.get("uploadDate") or ld.get("datePublished"), "json_ld")
        add("body", ld.get("description"), "json_ld")
        add("author", traverse_obj(ld, ("author", "name")), "json_ld")
    if not video_found:
        return {"issue": "ReelPublicVideoNotFound", "diagnostics": diag}
    data = dict(id=reel_id)
    diag["sources"] = {}
    diag["missing"] = []
    diag["conflicts"] = []
    for k, values in fields.items():
        if len(values) == 1:
            val = data[k] = next(iter(values))
            diag["sources"][k] = sorted(values[val])
        elif values:
            diag["conflicts"].append(k)
        else:
            diag["missing"].append(k)
    if diag["conflicts"]:
        data["issue"] = "ReelAmbiguous"
    elif diag["missing"] == ["body"]:
        data["issue"] = "ReelPublicCaptionMissing"
    elif diag["missing"]:
        data["issue"] = "ReelPublicEvidenceIncomplete"
    data["diagnostics"] = diag
    return data

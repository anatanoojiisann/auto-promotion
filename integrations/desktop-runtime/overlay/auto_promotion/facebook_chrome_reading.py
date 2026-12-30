"""Read-only Facebook search and post review on the registered account's executor."""

import json
import re
import sqlite3
import time
import uuid
from urllib.parse import parse_qs, quote, urlsplit

from . import desktop_site as site
from .executor_version import BOUND_VERSION, CHROME_VERSION, PREVIOUS_CHROME_VERSION, REEL_VERSION
from .facebook_reading import (
    valid_group_read_target,
    valid_public_post_target,
    valid_public_reel_target,
)
from .facebook_skips import apply_group_observation
from .meta_browser import MetaBrowser, identity_matches
from .r73_receipt_extension import VERSION as R73_VERSION
from .routing import route_for

CHROME_ACCOUNT = site.account("fb_secondary")
TABBIT_ACCOUNT = site.account("fb_primary")
TABBIT_ACCOUNT_INSTANCE = site.TABBIT_INSTANCE

ORIGIN = "https://www.facebook.com"
SCHEMA = """CREATE TABLE IF NOT EXISTS facebook_chrome_reads (
 id TEXT PRIMARY KEY, account_id TEXT NOT NULL, executor_id TEXT NOT NULL,
 url TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL,
 state TEXT NOT NULL, result TEXT NOT NULL DEFAULT '{}')"""
NEXT = """SELECT id,url,expires_at FROM facebook_chrome_reads
 WHERE account_id=? AND executor_id=? AND state='queued' AND expires_at>? AND created_at<=?
 ORDER BY created_at LIMIT 1"""


def read_url(query="", target="", group=""):
    if (
        not all(isinstance(x, str) for x in (query, target, group))
        or sum(map(bool, (query, target, group))) != 1
    ):
        raise ValueError("FacebookReadTargetOrQueryRequired")
    if query:
        if not query.strip() or len(query) > 200 or not query.isprintable():
            raise ValueError("FacebookInvalidQuery")
        return ORIGIN + "/search/posts/?q=" + quote(query.strip(), safe="")
    url = target or group
    u = urlsplit(url)
    if (
        not url.isascii()
        or not url.isprintable()
        or not url.startswith(ORIGIN + "/")
        or u.netloc != "www.facebook.com"
        or "?" in url
        or "#" in url
        or any(part in (".", "..") for part in u.path.split("/"))
    ):
        raise ValueError("FacebookInvalidContextTarget")
    if group and valid_group_read_target(group):
        return url
    if target and (
        valid_public_post_target(target)
        or valid_public_reel_target(target)
        or re.fullmatch(r"/groups/[\w.-]+/(?:permalink|posts)/\d+/?", u.path)
    ):
        return url
    raise ValueError("FacebookInvalidContextTarget")


def exact(expected, actual):
    if not isinstance(actual, str) or len(actual) > 2000:
        return False
    try:
        a, b = urlsplit(expected), urlsplit(actual)
        if b.scheme != "https" or b.netloc != "www.facebook.com" or b.fragment:
            return False
        if a.path.rstrip("/") != b.path.rstrip("/"):
            return False
        q = parse_qs(b.query, keep_blank_values=True)
        if a.path == "/search/posts/":
            return q.get("q") == parse_qs(a.query)["q"]
        return not q.keys() & {
            "comment_id",
            "reply_comment_id",
            "story_fbid",
            "fbid",
            "multi_permalinks",
        }
    except ValueError:
        return False


def is_bound(binding):
    return (
        binding.get("account_id") == CHROME_ACCOUNT
        and binding.get("browser") == "chrome"
        and binding.get("profile_url", "").startswith(ORIGIN + "/")
    )


def tabbit_bound(binding):
    return (
        binding.get("account_id") == TABBIT_ACCOUNT
        and binding.get("browser") == "tabbit"
        and binding.get("profile_url", "").startswith(ORIGIN + "/")
    )


def supports_tabbit(engine, account_id, instance):
    if account_id != TABBIT_ACCOUNT or instance != TABBIT_ACCOUNT_INSTANCE:
        return False
    from .desktop_executor import DesktopExecutor

    rows = [
        e
        for e in DesktopExecutor(engine).status()
        if e["account_id"] == TABBIT_ACCOUNT and e["online"]
    ]
    return (
        len(rows) == 1
        and rows[0]["browser"] == "tabbit"
        and rows[0]["matches_release"]
        and rows[0]["reported_version"] in (BOUND_VERSION, R73_VERSION)
    )


def read(
    engine,
    account_id,
    query="",
    target="",
    group="",
    timeout=95,
    *,
    pending=None,
    instance="chrome",
):
    from .core import Conflict
    from .desktop_executor import DesktopExecutor

    url = read_url(query, target, group)
    account = engine.account(account_id)
    connection = MetaBrowser(engine).connection(account_id)
    tabbit = (
        account_id == TABBIT_ACCOUNT
        and instance == TABBIT_ACCOUNT_INSTANCE
        and tabbit_bound(connection)
    )
    chrome = (
        account_id == CHROME_ACCOUNT
        and instance == "chrome"
        and connection.get("connector") == "chrome_browser_use"
        and connection["browser"] == "chrome"
    )
    if (
        not (chrome or tabbit)
        or account["mode"] != "live"
        or account["platform"] != "facebook"
        or account["disabled"]
        or account.get("outbound_block")
        or (account.get("cooldown_until") or 0) > engine.clock()
        or (tabbit and account.get("status") != "healthy")
    ):
        raise Conflict(
            "EnrolledFacebookTabbitRequired"
            if account_id == TABBIT_ACCOUNT
            else "EnrolledFacebookChromeRequired"
        )
    available = [
        x for x in DesktopExecutor(engine).status() if x["account_id"] == account_id and x["online"]
    ]
    if len(available) != 1:
        raise Conflict(
            "FacebookTabbitExecutorOffline" if tabbit else "FacebookChromeExecutorOffline"
        )
    executor = available[0]
    versions = (
        (BOUND_VERSION, R73_VERSION)
        if tabbit
        else (PREVIOUS_CHROME_VERSION, CHROME_VERSION, REEL_VERSION, R73_VERSION)
    )
    if tabbit and (
        executor["browser"] != "tabbit"
        or executor["reported_version"] not in (BOUND_VERSION, R73_VERSION)
        or not executor["matches_release"]
    ):
        raise Conflict("FacebookTabbitExecutorUpgradeRequired")
    if executor["reported_version"] not in versions or not executor["matches_release"]:
        raise Conflict("FacebookChromeExecutorUpgradeRequired")
    rid = uuid.uuid4().hex
    with engine.lanes.acquire(
        account_id, resource=route_for(account, {}).resource, read_wait_seconds=45
    ):
        if any(
            j["account_id"] == account_id and j["due"] and not j.get("blocker")
            for j in MetaBrowser(engine).pending()["jobs"]
        ):
            raise Conflict("FacebookReadDeferredForSend")
        with engine.store.connect(write=True) as db:
            db.execute(SCHEMA)
            now = engine.clock()
            db.execute("DELETE FROM facebook_chrome_reads WHERE expires_at<?", (now - 86400,))
            db.execute(
                "INSERT INTO facebook_chrome_reads(id,account_id,executor_id,url,created_at,expires_at,state)"
                " VALUES(?,?,?,?,?,?,'queued')",
                (rid, account_id, executor["id"], url, now, now + timeout),
            )
        end = time.monotonic() + timeout
        stage = "awaiting_executor"
        try:
            while time.monotonic() < end:
                row = engine.store.one(
                    "SELECT state,result FROM facebook_chrome_reads WHERE id=?", (rid,)
                )
                if row["state"] == "completed":
                    from .facebook_visible import focus

                    evidence = dict(json.loads(row["result"]), read_id=rid)
                    if tabbit:
                        evidence["read_transport"] = "tabbit_extension"
                    return focus(target, evidence, pending) if target else evidence
                if row["state"] == "leased":
                    stage = "awaiting_page"
                time.sleep(0.5)
            return dict(
                read_state="timeout",
                reason="FacebookTabbitReadTimeout" if tabbit else "FacebookChromeReadTimeout",
                failure_stage=stage,
                account_id=account_id,
                external_interactions=0,
                coverage_complete=False,
                read_id=rid,
            )
        finally:
            with engine.store.connect(write=True) as db:
                db.execute(
                    "UPDATE facebook_chrome_reads SET state='expired' WHERE id=? AND state IN ('queued','leased')",
                    (rid,),
                )


def reserve(engine, binding):
    if not (is_bound(binding) or tabbit_bound(binding)):
        return None

    def params():
        now = engine.clock()
        return binding["account_id"], binding["executor_id"], now, now

    try:
        if not engine.store.one(NEXT, params()):
            return None
    except sqlite3.OperationalError as err:
        if str(err) == "no such table: facebook_chrome_reads":
            return None
        raise
    with engine.store.connect(write=True) as db:
        row = db.execute(NEXT, params()).fetchone()
        if not row:
            return None
        # A separate verification can finish first. Never open the target
        # again once its specific submitted attempt is resolved or moderated.
        from .rolling_receipt import PREFIX, delayed_id

        link = db.execute("SELECT value FROM meta WHERE key=?", (PREFIX + row["id"],)).fetchone()
        if link:
            pending = db.execute(
                """SELECT i.attempt_id FROM items i JOIN meta_browser_claims c ON c.item_id=i.id
                WHERE i.id=? AND i.status='unknown' AND i.account_id=? AND c.submission_started=1
                AND json_extract(i.payload,'$.target')=? AND json_extract(i.result,'$.platform_status') IS NULL
                AND json_extract(i.result,'$.reason')='MetaBrowserReceiptUnresolved'
                AND json_extract(c.result,'$.moderation_observation') IS NULL""",
                (link["value"], binding["account_id"], row["url"]),
            ).fetchone()
            attempt = pending and pending["attempt_id"]
            if not attempt or row["id"] not in (
                delayed_id(attempt),
                uuid.uuid5(uuid.NAMESPACE_URL, PREFIX + attempt).hex,
            ):
                db.execute(
                    "UPDATE facebook_chrome_reads SET state='expired' WHERE id=?", (row["id"],)
                )
                return None
            from .meta_browser import desktop_not_before

            now = engine.clock()
            scheduled = db.execute(
                """SELECT i.id,i.status FROM items i JOIN tasks t ON t.id=i.task_id
                WHERE i.account_id=? AND t.state='active' AND
                (i.status='executing' OR (i.status='not_attempted' AND i.due_at<=?))""",
                (binding["account_id"], now + 105),
            ).fetchall()
            for job in scheduled:
                if job["status"] == "executing":
                    return None
                due = desktop_not_before(db, job["id"], now)
                if due is not None and due <= now + 105:
                    return None
        db.execute("UPDATE facebook_chrome_reads SET state='leased' WHERE id=?", (row["id"],))
        return dict(row)


def reel_clock(original):
    """Require the shared exact-Reel reader's bounded diagnostic for its new clock."""
    diag = original.get("clock_diagnostics")
    if not isinstance(diag, dict) or diag.get("revision") != "reel-story-v2":
        return None
    counts = (
        "matching_videos",
        "matching_stories",
        "documents",
        "bound_fragments",
        "distinct_times",
    )
    if any(type(diag.get(k)) is not int or not 0 <= diag[k] <= 250000 for k in counts):
        return None
    if any(type(diag.get(k)) is not bool for k in ("conflict", "limited")):
        return None
    return {k: diag[k] for k in (*counts, "revision", "conflict", "limited")}


def chrome_reel_caption(url, result, source):
    """Only adopt the exact Story's message after the native panel is bound.

    In Chrome the visible header may be a clipped automatic translation.
    The message, owner, clock, and thread must all belong to this one Reel.
    Never copy header text, OG descriptions, article text or story provenance.
    """
    item = result.get("original") or {}
    story = source.get("reel_story") if isinstance(source, dict) else None
    if (
        not isinstance(story, dict)
        or story.get("revision") != "reel-fields-v1"
        or result.get("thread_binding") != "reel_comment_permalinks"
        or result.get("comment_state") != "visible"
        or result.get("context_reason")
        or result.get("read_state") != "observed"
        or result.get("layout") != "reel"
        or result.get("context", [])[:1] != ["reel_thread_opened_v6"]
        or item.get("url") != url
        or item.get("source") != "exact_original"
        or item.get("time_source") != "exact_reel_creation_story"
        or not item.get("published")
    ):
        return result
    owner = story.get("author")
    message = story.get("message")
    proof = result.get("composer_review") or {}
    stats = dict(state="unverified", confirmed_headers=False)
    result["reel_fields"] = stats
    for field in ("author_count", "message_count"):
        if type(story.get(field)) is not int or not 0 <= story[field] <= 4096:
            return result
    stats.update(story_authors=story["author_count"], story_messages=story["message_count"])
    if story.get("permission_conflict") is not False:
        stats.update(state="permission_conflict", permission_conflict=True)
        return result
    if story.get("viewer_can_comment") is False:
        return dict(
            result,
            comments_disabled=True,
            interaction_skip=dict(
                scope="target", reason="reel_viewer_cannot_comment", evidence="exact_reel_story"
            ),
        )
    if (
        story["author_count"] != 1
        or not isinstance(owner, str)
        or not 1 < len(owner) <= 250
        or owner != owner.strip()
        or proof.get("ready") is not True
        or proof.get("author_basis") != "story_profile"
        or proof.get("thread_basis") != "linked_comment"
        or proof.get("target") != url
        or proof.get("author") != owner
        or item.get("author", owner) != owner
    ):
        stats["state"] = "owner_unverified"
        return result
    # Remove the complete linked discussion before interpreting any header.
    from .facebook_visible import lines

    text = result["body_excerpt"]
    first = result["articles"][0]["text"]
    if not first or first not in text:
        return result
    header = lines(text.split(first, 1)[0])
    starts = [
        i
        for i in range(len(header) - 2)
        if header[i + 1] == "·" and header[i + 2] in ("追蹤", "关注", "Follow")
    ]
    # Chrome can open the panel before it caches the player's caption.
    # A comments-only excerpt is distinguishable by exact reconstruction,
    # independent of whether a comment resembles caption text. The verified
    # story_profile proof above also checks the visible profile URL in the
    # native header, outside the linked comments, and rejects nearby videos.
    ctrl = result.get("comment_control") or {}
    panel_only = (
        not header
        and text == "\n\n".join(row["text"] for row in result["articles"])[:15500]
        and ctrl.get("revision") == "reel-editor-v1"
        and ctrl.get("count") == 1
        and ctrl.get("disabled") is False
        and item["clock_diagnostics"]["matching_videos"] >= 1
    )
    if not panel_only and (starts != [0] or header[0] != owner):
        stats["state"] = "header_unverified"
        return result
    stats.update(
        confirmed_headers=not panel_only,
        author_confirmed=True,
        state="caption_incomplete",
        header_basis="story_profile_and_linked_panel"
        if panel_only
        else "visible_player_and_story_profile",
    )
    if (
        story["message_count"] != 1
        or not isinstance(message, str)
        or not 0 < len(message) < 4000
        or not message.strip()
        or re.search(r"(?:…|\.{3}|查看更多|顯示更多|显示更多|see more)\s*$", message, re.I)
    ):
        return result

    def compact(value):
        return re.sub(r"[\s\u034f\u200b\u200e\u200f\u2060\ufeff]+", "", value)

    translated = any(
        t in ("隱藏翻譯", "隐藏翻译", "Hide translation", "查看原文", "See original")
        for t in header
    )
    if not translated and not panel_only:
        visible = [
            v
            for v in header[3:]
            if v not in ("AI 内容", "AI 內容", "AI info", "AI content", "·")
            and not re.search(r" · (?:原声|原聲|原始音訊|Original audio)$", v, re.I)
        ]
        snippet = re.split(
            r"(?:…|\.{3})|收起|See less|查看翻譯|查看翻译|See translation", "\n".join(visible), 1
        )[0]
        a, b = compact(snippet), compact(message)
        if not a or not (a.startswith(b) or (len(a) >= 8 and b.startswith(a))):
            stats["state"] = "caption_conflict"
            return result
    if item.get("body") and compact(item["body"]) != compact(message):
        stats["state"] = "caption_conflict"
        return result
    item.update(body=message, author=owner, evidence="exact_reel_story_message")
    stats.update(state="bound_message", translated_header=translated)
    return result


def observation(url, raw):
    if not isinstance(raw, dict) or len(json.dumps(raw, ensure_ascii=False)) > 180000:
        raise ValueError("FacebookChromeReadEvidenceInvalid")
    if raw.get("read_state") != "observed":
        reason = raw.get("reason", "")
        suggested = raw.get("canonical_candidate")
        if (
            reason == "FacebookReadTargetChanged"
            and isinstance(suggested, str)
            and valid_public_post_target(url)
            and valid_public_post_target(suggested)
            and url.rstrip("/").split("/")[-1] == suggested.rstrip("/").split("/")[-1]
        ):
            return dict(read_state="unobservable", reason=reason, canonical_candidate=suggested)
        return dict(
            read_state="unobservable",
            reason=reason
            if isinstance(reason, str) and re.fullmatch(r"[A-Za-z0-9_]{1,80}", reason)
            else "FacebookReadUnavailable",
        )
    if not exact(url, raw.get("url")):
        return dict(read_state="unobservable", reason="FacebookReadTargetChanged")
    result = dict(read_state="observed", url=url)
    if urlsplit(url).path != "/search/posts/" and re.search(
        r"/(?:posts|reel|permalink)/", urlsplit(url).path
    ):
        from .facebook_reading import checked_composer_review

        result["composer_review"] = checked_composer_review(url, raw.get("composer_review"))
    original = raw.get("original")
    if (
        isinstance(original, dict)
        and original.get("url") == url
        and original.get("source") == "exact_original"
    ):
        result["original"] = {
            k: v[:4000]
            for k, v in original.items()
            if isinstance(v, str)
            and k
            in (
                "url",
                "body",
                "description_hint",
                "source",
                "published",
                "displayed_time",
                "author",
            )
        }
    for key in (
        "title",
        "body_excerpt",
        "group_header",
        "comment_state",
        "layout",
        "context_reason",
    ):
        result[key] = str(raw.get(key, ""))[:16000]
    for key in ("controls", "group_header_controls", "matched_authors", "context"):
        result[key] = [s[:16000] for s in raw.get(key, [])[:100] if isinstance(s, str)]
    if re.fullmatch(r"/reel/\d+/?", urlsplit(url).path):
        item = result.get("original", {})
        if item and ("clock_diagnostics" in original or "time_source" in original):
            diag = reel_clock(original)
            if diag:
                item["clock_diagnostics"] = diag
            source = original.get("time_source")
            if (
                diag
                and not diag["conflict"]
                and not diag["limited"]
                and diag["distinct_times"] == 1
                and (
                    source == "exact_reel_publication"
                    or (
                        source == "exact_reel_creation_story"
                        and diag["bound_fragments"]
                        and diag["matching_stories"]
                    )
                )
                and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.000Z", item.get("published", ""))
            ):
                item["time_source"] = source
            else:
                item.pop("published", None)
        ctrl = raw.get("comment_control")
        if (
            isinstance(ctrl, dict)
            and ctrl.get("revision") == "reel-editor-v1"
            and result["layout"] == "reel"
            and result["comment_state"] in ("visible", "empty")
            and not result["context_reason"]
            and "reel_thread_opened_v6" in result["context"]
            and type(ctrl.get("count")) is int
            and 0 <= ctrl["count"] <= 50
            and (
                ctrl.get("disabled") is None
                or ctrl["count"] == 1
                and type(ctrl["disabled"]) is bool
            )
        ):
            result["comment_control"] = dict(
                revision=ctrl["revision"], count=ctrl["count"], disabled=ctrl.get("disabled")
            )
        if not result.get("original", {}).get("body") and not re.search(
            r"[^\s\d,.萬万KkMm]+", result["body_excerpt"]
        ):
            result.update(
                read_state="unobservable",
                reason="FacebookReelCountersOnly",
                comment_state="unverified",
                matched_authors=[],
            )
    result["editor_diagnostics"] = [
        x for x in raw.get("editor_diagnostics", [])[:5] if isinstance(x, dict)
    ]
    if urlsplit(url).path == "/search/posts/":
        result["search_links"] = []
        for link in raw.get("search_links", [])[:40]:
            if not isinstance(link, dict):
                continue
            try:
                href = read_url(target=link.get("href"))
            except ValueError:
                continue
            result["search_links"].append(
                dict(
                    href=href,
                    label=str(link.get("label", ""))[:160],
                    preview=str(link.get("preview", ""))[:500],
                )
            )
        result["timestamp_controls"] = [
            str(v)[:100] for v in raw.get("timestamp_controls", [])[:15]
        ]
        stats = raw.get("search_stats") or {}
        if isinstance(stats, dict) and stats.get("revision") == "fb-search-v2":
            fields = (
                "cards",
                "unique",
                "missing",
                "multiple",
                "duplicates",
                "truncated",
                "time_controls",
                "hovered",
            )
            if not all(type(stats.get(k)) is int and 0 <= stats[k] <= 100000 for k in fields):
                raise ValueError("FacebookSearchCountsInvalid")
            review = []
            for entry in raw.get("search_review", [])[:40]:
                if not isinstance(entry, dict) or entry.get("reason") not in (
                    "missing_permalink",
                    "multiple_permalinks",
                ):
                    raise ValueError("FacebookSearchReviewInvalid")
                urls = [read_url(target=u) for u in entry.get("urls", [])[:5]]
                if len(set(urls)) < 2 if entry["reason"] == "multiple_permalinks" else bool(urls):
                    raise ValueError("FacebookSearchReviewInvalid")
                review.append(
                    dict(
                        reason=entry["reason"],
                        urls=urls,
                        preview=str(entry.get("preview", ""))[:160],
                    )
                )
            if (
                len(review) != stats["missing"] + stats["multiple"]
                or len(result["search_links"]) != stats["unique"]
                or sum(e["reason"] == "missing_permalink" for e in review) != stats["missing"]
            ):
                raise ValueError("FacebookSearchCountsInvalid")
            result["search_stats"] = dict(revision="fb-search-v2", **{k: stats[k] for k in fields})
            result["search_review"] = review
            diag = raw.get("link_diagnostics")
            if isinstance(diag, dict):
                allowed = (
                    "time_recovered",
                    "story_recovered",
                    "stories",
                    "with_address",
                    "with_caption",
                    "matched",
                    "limited",
                    "placeholder",
                    "other",
                    "standard",
                    "anchors",
                    "owners",
                    "excluded",
                    "ambiguous",
                    "story_clocks",
                    "clock_matches",
                )
                result["link_diagnostics"] = {
                    k: diag[k]
                    for k in allowed
                    if type(diag.get(k)) is int and 0 <= diag[k] <= 250000
                }
                seen = {link["href"].rstrip("/").split("/")[-1] for link in result["search_links"]}
                result["review_only_urls"] = []
                for url_hint in raw.get("review_only_urls", [])[:24]:
                    if not isinstance(url_hint, str) or not (
                        valid_public_post_target(url_hint) or valid_public_reel_target(url_hint)
                    ):
                        continue
                    clean = read_url(target=url_hint)
                    ident = clean.rstrip("/").split("/")[-1]
                    if ident not in seen and not urlsplit(clean).path.lower().startswith(
                        "/groups/"
                    ):
                        seen.add(ident)
                        result["review_only_urls"].append(clean)
    result["articles"] = []
    for row in raw.get("articles", [])[:25]:
        if not isinstance(row, dict):
            continue
        links = [
            dict(href=link["href"][:600], text=str(link.get("text", ""))[:120])
            for link in row.get("links", [])[:32]
            if isinstance(link, dict)
            and isinstance(link.get("href"), str)
            and link["href"].startswith(ORIGIN + "/")
        ]
        result["articles"].append(dict(text=str(row.get("text", ""))[:4000], links=links))
    if "search_stats" in result:
        links = [row["href"] for row in result["search_links"]]
        if [[link["href"] for link in row["links"]] for row in result["articles"]] != [
            [h] for h in links
        ] or len({h.rstrip("/").split("/")[-1] for h in links}) != len(links):
            raise ValueError("FacebookSearchLinkMismatch")
    if result.get("layout") == "reel" and result.get("comment_state") == "visible":
        from .facebook_visible import reel_discussion

        panel = reel_discussion(urlsplit(url).path.rstrip("/"), result)
        return chrome_reel_caption(url, panel, original)
    return result


def finish(engine, binding, body):
    if not (is_bound(binding) or tabbit_bound(binding)):
        raise ValueError("FacebookChromeBindingRequired")
    meta = MetaBrowser(engine)
    connection = meta.connection(binding["account_id"])
    with engine.store.connect(write=True) as db:
        now = engine.clock()
        row = db.execute(
            "SELECT * FROM facebook_chrome_reads WHERE id=? AND account_id=? AND executor_id=? "
            "AND state='leased' AND expires_at>?",
            (body.get("read_id"), binding["account_id"], binding["executor_id"], now),
        ).fetchone()
        if not row:
            return {"recorded": False}
        if body.get("operation") == "read_error":
            stage, reason = body.get("stage"), body.get("reason")
            if (
                stage not in {"identity", "open_post", "observe_content"}
                or not isinstance(reason, str)
                or not re.fullmatch(r"\w{1,80}", reason)
            ):
                raise ValueError("FacebookReadFailureInvalid")
            result = dict(read_state="unobservable", failure_stage=stage, reason=reason)
        else:
            proof = body.get("identity_observation")
            if (
                not isinstance(proof, dict)
                or not identity_matches(connection, proof, now)
                or proof["observed_at"] < row["created_at"]
                or not isinstance(proof.get("evidence"), str)
                or not 0 < len(proof["evidence"]) <= 2000
            ):
                raise ValueError("FacebookReadIdentityMismatch")
            result = observation(row["url"], body.get("observation"))
            meta.save_identity_observation(
                db,
                binding["account_id"],
                {
                    k: proof[k]
                    for k in (
                        "identity",
                        "profile_url",
                        "browser",
                        "identity_verified",
                        "observed_at",
                        "evidence",
                    )
                },
            )
            result["identity_observed_at"] = proof["observed_at"]
        result.update(
            account_id=binding["account_id"],
            observed_at=now,
            external_interactions=0,
            coverage_complete=False,
            chronological_order_verified=False,
        )
        apply_group_observation(db, binding["account_id"], row["url"], result)
        db.execute(
            "UPDATE facebook_chrome_reads SET state='completed',result=? WHERE id=?",
            (json.dumps(result, ensure_ascii=False), row["id"]),
        )
    if result.get("read_state") == "observed":
        from .rolling_receipt import finish as finish_receipt

        finish_receipt(engine, meta, row["id"])
    return {"recorded": True}

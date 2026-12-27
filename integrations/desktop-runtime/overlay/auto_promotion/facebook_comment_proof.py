"""Reconcile one submitted profile post comment from a fresh enrolled Chrome read."""

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

from .facebook_chrome_reading import CHROME_ACCOUNT, ORIGIN
from .meta_browser import MODERATION_LABELS, fresh


def require(value, code):
    if not value:
        from .core import Conflict

        raise Conflict("FacebookReceipt" + code)


def verify_thread(payload, profile, observed):
    """The enclosing post must contain the same complete, unambiguous child article."""
    target = payload["target"]
    path = re.fullmatch(
        re.escape(ORIGIN) + r"/([A-Za-z0-9._-]+)/posts/(pfbid[A-Za-z0-9]+)/?", target
    )
    require(
        path and payload["action"] == "comment" and payload.get("source_author_id"),
        "Scope",
    )
    require(
        observed.get("read_state") == "observed"
        and observed.get("url") == target
        and not observed.get("interaction_skip")
        and observed.get("comment_state") == "visible",
        "Target",
    )
    articles = observed.get("articles", [])
    require(len(articles) >= 2, "Thread")
    root = articles[0]
    root_links = root.get("links", [])
    parent_profile = (
        ORIGIN + "/profile.php?id=" + path[1] if path[1].isdigit() else ORIGIN + "/" + path[1]
    )
    require(
        path[1] not in (".", "..", "groups")
        and any(link["href"].rstrip("/") == target.rstrip("/") for link in root_links)
        and any(
            link["href"].rstrip("/") == parent_profile
            and link["text"].strip() == payload["source_author_id"]
            for link in root_links
        ),
        "ParentAuthor",
    )
    body = payload["text"]
    excerpt = observed.get("body_excerpt", "")
    # Long parent posts may be truncated in the per-article excerpt while the
    # same authenticated page's enclosing excerpt still contains the child.
    parent_text = root["text"] if body in root["text"] else excerpt
    require(body and parent_text.count(body) <= 1, "NonUniqueText")
    matches = [a for a in articles[1:] if body in a.get("text", "")]
    require(len(matches) == 1, "CommentCount")
    comment = matches[0]
    text = comment["text"]
    # The desktop dialog clips long root text to 3100 characters. Allow a
    # complete child only if its *own* exact profile + direct permalink also
    # appear exactly once in that same bound root. No alias in this branch.
    child_links = comment.get("links", [])
    original = observed.get("original") or {}
    direct = (
        len(child_links) == 2
        and child_links[1].get("href", "").partition("?")[0].rstrip("/") == target.rstrip("/")
        and all(
            root_links.count(link) == 1
            and sum(entry.get("href") == link.get("href") for entry in root_links) == 1
            for link in child_links
        )
    )
    header = [s.strip() for s in text.partition(body)[0].splitlines() if s.strip()]
    clipped = (
        len(header) == 4
        and header[:2] == [payload["account_label"], "·"]
        and re.fullmatch(
            r"\d{4}年\d{1,2}月\d{1,2}日\s*(?:(?:周|星期)[一二三四五六日天])?\s*(?:上午|下午)?\s*\d{1,2}:\d{2}",
            header[2],
        )
        and re.fullmatch(r"\d{1,2}\s*(?:分鐘|分钟|秒|m|s|min)", header[3])
        and direct
        and header[3] == child_links[1]["text"].strip()
        and not observed.get("interaction_blocked")
        and observed.get("account_id") == CHROME_ACCOUNT
        and body not in root["text"]
        and body not in excerpt
        and len(root["text"]) in (3100, 4000)
        and observed.get("layout") == "dialog"
        and original.get("url") == target
        and original.get("source") == "exact_original"
        and original.get("author") == payload["source_author_id"]
        and observed.get("external_interactions") == 0
        and observed.get("identity_observed_at")
        and text.count(body) == 1
        and len(text) < 3100
        and len(
            [
                r
                for r in articles[1:]
                if any(link.get("href") == child_links[1]["href"] for link in r.get("links", []))
            ]
        )
        == 1
        and text.partition(body)[2].strip() in ("Reply", "回复", "回覆")
    )
    require(parent_text.count(body) == 1 or clipped, "NonUniqueText")
    require(
        (text in parent_text or clipped)
        and "\n" + body + "\n" in "\n" + text + "\n"
        and not any(
            label.casefold() in (root["text"] + "\n" + excerpt + "\n" + text).casefold()
            for label in MODERATION_LABELS
        )
        and not re.search(
            r"審核中|审核中|pending (?:admin |group )?(?:approval|review)|awaiting approval",
            text,
            re.I,
        ),
        "BodyOrModeration",
    )
    links = comment["links"]
    require(
        len(links) == 2
        and links[0]["href"] == profile
        and links[0]["text"].strip() == payload["account_label"]
        and text.splitlines()[0].strip() == payload["account_label"]
        and all(link in root_links for link in links),
        "CommentAuthor",
    )
    reference = links[1]["href"]
    parsed = urlsplit(reference)
    query = parse_qs(parsed.query, keep_blank_values=True)
    numeric = (
        path[1].isdigit()
        and reference.startswith(ORIGIN + "/permalink.php?")
        and set(query) == {"id", "story_fbid", "comment_id"}
        and query["id"] == [path[1]]
        and len(query["story_fbid"]) == 1
        and re.fullmatch(r"pfbid[A-Za-z0-9]+", query["story_fbid"][0])
    )
    named = (
        not path[1].isdigit()
        and re.fullmatch(
            re.escape(parent_profile) + r"/posts/pfbid[A-Za-z0-9]+/?\?comment_id=[1-9][0-9]*",
            reference,
        )
        and set(query) == {"comment_id"}
    )
    require(
        (numeric or named)
        and not parsed.fragment
        and len(query["comment_id"]) == 1
        and re.fullmatch(r"[1-9][0-9]*", query["comment_id"][0]),
        "Permalink",
    )

    def same_comment_alias(link):
        """Other children may share the observed comment's opaque post token."""
        if not named:
            return link == links[1]
        candidate = urlsplit(link["href"])
        args = parse_qs(candidate.query, keep_blank_values=True)
        return (
            candidate.scheme == parsed.scheme == "https"
            and candidate.netloc == parsed.netloc
            and candidate.path.rstrip("/") == parsed.path.rstrip("/")
            and not candidate.fragment
            and set(args) in ({"comment_id"}, {"comment_id", "reply_comment_id"})
            and len(args["comment_id"]) == 1
            and re.fullmatch(r"[1-9][0-9]*", args["comment_id"][0])
            and (
                "reply_comment_id" not in args
                or (
                    len(args["reply_comment_id"]) == 1
                    and re.fullmatch(r"[1-9][0-9]*", args["reply_comment_id"][0])
                )
            )
        )

    # Multiple child links with that same authenticated post alias are normal;
    # a different post, host, alias or non-comment link remains ambiguous.
    require(
        all(
            "/posts/" not in x["href"]
            or x["href"].rstrip("/") == target.rstrip("/")
            or same_comment_alias(x)
            for x in root_links
        ),
        "AmbiguousPost",
    )
    # Never construct or rewrite a native reference. Both the post and child
    # evidence above were collected by the same authenticated, exact-page read.
    return reference, query["comment_id"][0], text.partition(body)[0]


def reconcile(store, item, row, account, connection, read_id, now):
    require(isinstance(read_id, str) and re.fullmatch(r"[0-9a-f]{32}", read_id), "ReadId")
    require(
        item["account_id"] == account["id"] == CHROME_ACCOUNT
        and account["platform"] == "facebook"
        and connection["browser"] == "chrome"
        and connection["connector"] == "chrome_browser_use"
        and connection["profile_url"] == ORIGIN + "/profile.php?id=" + connection["identity"]
        and item["status"] == "unknown"
        and item["attempt_id"]
        and row
        and row["submission_started"] == 1,
        "SubmittedItem",
    )
    payload = json.loads(item["payload"])
    claim = json.loads(row["claim"])
    saved = json.loads(row["result"])
    guard = saved.get("submission_guarded_at")
    require(
        claim["item_id"] == item["id"]
        and claim["attempt_id"] == item["attempt_id"]
        and claim["payload"] == payload
        and payload["account_id"] == account["id"]
        and type(guard) in (float, int)
        and guard >= item["claimed_at"]
        and not saved.get("moderation_observation")
        and json.loads(item["result"]).get("platform_status") != "pending_admin_approval",
        "Attempt",
    )
    proof = store.one(
        "SELECT r.* FROM facebook_chrome_reads r JOIN desktop_executors e ON e.id=r.executor_id "
        "AND e.account_id=r.account_id AND e.state<>'revoked' "
        "WHERE r.id=? AND r.account_id=? AND r.state='completed' AND r.url=? AND r.created_at>?",
        (read_id, account["id"], payload["target"], guard),
    )
    require(proof, "ReadRequired")
    obs = json.loads(proof["result"])
    require(
        fresh(obs, now)
        and obs.get("account_id") == account["id"]
        and obs.get("external_interactions") == 0
        and proof["created_at"] <= obs.get("identity_observed_at", 0) <= obs["observed_at"],
        "FreshRead",
    )
    reference, comment_id, header = verify_thread(payload, connection["profile_url"], obs)
    # Use only the rendered absolute minute as corroboration, never as the
    # exact publish second. The registered desktop runs in China Standard Time.
    stamp = re.search(
        r"(?m)^(\d{4})年(\d{1,2})月(\d{1,2})日\s*(?:(?:周|星期)[一二三四五六日天])?\s*(上午|下午)?\s*(\d{1,2}):(\d{2})\s*$",
        header,
    )
    require(stamp, "AbsoluteMinute")
    y, m, d, ampm, h, minute = stamp.groups()
    hour = int(h)
    if ampm:
        require(1 <= hour <= 12, "Clock")
        hour = hour % 12 + (12 if ampm == "下午" else 0)
    when = datetime(
        int(y), int(m), int(d), hour, int(minute), tzinfo=timezone(timedelta(hours=8))
    ).timestamp()
    require(guard - 60 <= when <= min(guard + 300, obs["observed_at"]), "TimeMismatch")
    require(
        not store.one(
            "SELECT 1 FROM items WHERE id<>? AND external_reference=?",
            (item["id"], reference),
        ),
        "AlreadyLinked",
    )
    return {
        "status": "confirmed",
        "verified": True,
        "external_reference": reference,
        "observed_text": payload["text"],
        "identity": connection["identity"],
        "parent_target": payload["target"],
        "author_verified": True,
        "parent_verified": True,
        "observed_at": obs["observed_at"],
        "native_comment_id": comment_id,
        "receipt_evidence_sha256": hashlib.sha256(proof["result"].encode()).hexdigest(),
        "evidence": "Exact enrolled Facebook post with nested native comment. read_id=" + read_id,
    }

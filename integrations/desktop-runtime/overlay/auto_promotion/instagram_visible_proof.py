"""Confirm a visibly published comment from two enrolled, exact-post observations."""

import hashlib
import json
import re
from datetime import datetime

from .instagram_reading import matches_read_url, read_url
from .meta_browser import fresh


def require(value, code):
    if not value:
        from .core import Conflict

        raise Conflict("InstagramVisibleReceipt" + code)


def near_attempt(observation, claimed):
    """Instagram exposes native UTC seconds. Allow a small local clock skew."""
    times = set()
    for raw in observation.get("visible_times", []):
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                continue
            ts = dt.timestamp()
        except (AttributeError, ValueError, OSError, OverflowError):
            continue
        if claimed - 10 <= ts <= min(claimed + 120, observation["observed_at"] + 10):
            times.add(ts)
    return times


def exact_row(obs, username, body, when):
    excerpt = obs.get("body_excerpt", "")
    lines = [s.strip() for s in excerpt.splitlines() if s.strip()]
    if excerpt.count(body) != 1 or lines.count(body) != 1:
        return False
    i = lines.index(body)
    if not (
        2 <= i < len(lines) - 1
        and lines[i - 2].casefold() == username.casefold()
        and lines[i + 1].casefold() in {"reply", "回复", "回覆", "回覆留言"}
    ):
        return False
    age = re.fullmatch(r"(\d+)\s*(s|m|h|d|sec|min|hr|秒|分|小時|小时|天)", lines[i - 1], re.I)
    if not age or re.search(
        r"pending|awaiting approval|under review|not posted|failed to post|審核中|审核中|待审核|未发布",
        excerpt,
        re.I,
    ):
        return False
    scale = next(
        n
        for n, labels in [
            (1, ("s", "sec", "秒")),
            (60, ("m", "min", "分")),
            (3600, ("h", "hr", "小时", "小時")),
            (86400, ("d", "天")),
        ]
        if age[2].lower() in labels
    )
    delta = obs["observed_at"] - when - int(age[1]) * scale
    return -15 <= delta < scale + 20


def corroborate(store, before, after, a, b, claimed, expected, account, username, body):
    # A partial comment list is never negative proof. Require an early
    # independent sighting and the same unique new native time in both reads.
    candidates = near_attempt(b, claimed)
    require(
        len(candidates) == 1
        and not near_attempt(a, claimed)
        and a.get("visible_times")
        and set(a["visible_times"]) & set(b["visible_times"])
        and body not in a.get("body_excerpt", "")
        and a.get("body_excerpt")
        and before["executor_id"] == after["executor_id"],
        "NativeTime",
    )
    (when,) = candidates
    require(exact_row(b, username, body, when), "FreshRow")
    for old in store.rows(
        "SELECT id,created_at,result FROM instagram_read_jobs WHERE account_id=? AND url=? "
        "AND executor_id=? AND state='completed' AND created_at>? AND created_at<? ORDER BY created_at",
        (account, expected, after["executor_id"], claimed, min(claimed + 300, after["created_at"])),
    ):
        prior = json.loads(old["result"])
        if (
            old["id"] != after["id"]
            and prior.get("read_state") == "observed"
            and prior.get("account_id") == account
            and prior.get("external_interactions") == 0
            and prior.get("comment_state") == "visible"
            and matches_read_url(expected, prior.get("url"))
            and old["created_at"]
            <= prior.get("observed_at", 0)
            <= min(claimed + 330, after["created_at"] - 20)
            and near_attempt(prior, claimed) == candidates
            and exact_row(prior, username, body, when)
        ):
            return old["id"]
    require(False, "EarlyObservation")


def exact_native_link(a, b, expected, username, body, claimed):
    """Enrich an already corroborated comment only. Never construct a URL from an ID."""
    from .instagram_reading import native_owner_links

    links = native_owner_links(b.get("own_links"), expected, username, b.get("visible_times", []))
    exact = [x for x in links if x["body"] == body]
    if len(exact) != 1 or any(x["url"] == exact[0]["url"] for x in a.get("own_links", [])):
        return None
    row = exact[0]
    stamp = near_attempt(dict(b, visible_times=[row["at"]]), claimed)
    if len(stamp) != 1 or stamp != near_attempt(b, claimed) or stamp & near_attempt(a, claimed):
        return None
    if not exact_row(b, username, body, next(iter(stamp))):
        return None
    return row["url"]


def reconcile(store, item, row, account, connection, read_id, now):
    require(isinstance(read_id, str) and re.fullmatch(r"[0-9a-f]{32}", read_id), "ReadId")
    require(
        account["platform"] == "instagram"
        and item["status"] == "unknown"
        and item["attempt_id"]
        and row
        and row["submission_started"] == 1
        and connection["browser"] == "edge",
        "SubmittedItem",
    )
    payload = json.loads(item["payload"])
    claim = json.loads(row["claim"])
    require(
        claim["item_id"] == item["id"]
        and claim["attempt_id"] == item["attempt_id"]
        and claim["payload"] == payload
        and payload["account_id"] == account["id"]
        and payload["action"] == "comment"
        and item["claimed_at"],
        "Attempt",
    )
    expected = read_url("", payload["target"])
    review = store.one(
        "SELECT value FROM meta WHERE key=?",
        ("instagram_outbound_review:" + item["id"],),
    )
    review = json.loads(review["value"]) if review else {}
    require(
        review.get("payload_hash") == item["payload_hash"] and review.get("read_id"),
        "Baseline",
    )

    def read(rid):
        return store.one(
            "SELECT r.* FROM instagram_read_jobs r JOIN desktop_executors e "
            "ON e.id=r.executor_id AND e.account_id=r.account_id AND e.state<>'revoked' "
            "WHERE r.id=? AND r.account_id=? AND r.url=? AND r.state='completed'",
            (rid, account["id"], expected),
        )

    before = read(review["read_id"])
    after = read(read_id)
    require(before and after and before["id"] != after["id"], "ReadRequired")
    a, b = json.loads(before["result"]), json.loads(after["result"])
    require(
        before["created_at"]
        <= a["observed_at"]
        <= item["claimed_at"]
        < after["created_at"]
        <= b["observed_at"]
        <= now
        and item["claimed_at"] - a["observed_at"] <= 180
        and fresh(b, now)
        and all(
            v.get("account_id") == account["id"]
            and v.get("external_interactions") == 0
            and v.get("read_state") == "observed"
            and matches_read_url(expected, v.get("url"))
            for v in (a, b)
        )
        and a.get("comment_state") in {"empty", "visible"}
        and b.get("comment_state") == "visible",
        "ReadMismatch",
    )
    body = payload["text"]
    username = connection["identity"].removeprefix("@")
    excerpt = b.get("body_excerpt", "")
    lines = [line.strip() for line in excerpt.splitlines() if line.strip()]
    matches = [idx for idx, line in enumerate(lines) if line == body]
    require(
        len(matches) == 1 and excerpt.count(body) == 1 and body not in a.get("body_excerpt", ""),
        "CommentCount",
    )
    index = matches[0]
    require(
        index >= 2
        and lines[index - 2].casefold() == username.casefold()
        and re.fullmatch(
            r"\d+\s*(?:s|m|h|d|w|sec|min|hr|秒|分|小時|小时|天|週|周)",
            lines[index - 1],
            re.I,
        )
        and index + 1 < len(lines)
        and lines[index + 1].casefold() in {"reply", "回复", "回覆", "回覆留言"},
        "AuthorOrThread",
    )
    require(
        not re.search(
            r"pending (?:admin |group )?(?:review|approval)|awaiting approval|審核中|审核中",
            excerpt,
            re.I,
        ),
        "Moderation",
    )
    early = ""
    if a["comment_state"] == "visible":
        early = corroborate(
            store, before, after, a, b, item["claimed_at"], expected, account["id"], username, body
        )
    link = exact_native_link(a, b, expected, username, body, item["claimed_at"])
    return {
        "status": "confirmed",
        "verified": True,
        "external_reference": link or expected,
        "identity": connection["identity"],
        "observed_text": body,
        "parent_target": payload["target"],
        "author_verified": True,
        "parent_verified": True,
        "observed_at": b["observed_at"],
        "reference_kind": "native_comment" if link else "post_with_visible_comment",
        "receipt_evidence_sha256": hashlib.sha256(after["result"].encode()).hexdigest(),
        "evidence": "Unique exact comment by enrolled account on the verified original post. read_id="
        + read_id
        + (" early_read=" + early if early else ""),
    }

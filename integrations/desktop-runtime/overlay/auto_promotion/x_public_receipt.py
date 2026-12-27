"""Conservative X receipt corroboration through a registered public reader.

The caller cannot supply evidence.  A live, read-only platform observation must
show the saved reply and its direct native parent in the same visible view.
"""

import json
import math
import re
from urllib.parse import urlsplit

from .models import digest


def _status_url(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if (
        parsed.scheme != "https"
        or parsed.netloc not in ("x.com", "www.x.com")
        or parsed.query
        or parsed.fragment
    ):
        return None
    match = re.fullmatch(r"/([A-Za-z0-9_]{1,15})/status/([0-9]{1,25})/?", parsed.path)
    return match.groups() if match else None


def _owner(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if (
        parsed.scheme != "https"
        or parsed.netloc not in ("x.com", "www.x.com")
        or parsed.query
        or parsed.fragment
    ):
        return None
    match = re.fullmatch(r"/([A-Za-z0-9_]{1,15})/?", parsed.path)
    return match.group(1) if match else None


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def validate(row, claim, account, observation, reader_id, now):
    """Return verified evidence or None; never upgrade an incomplete observation."""
    item = claim.get("payload") or {}
    previous = claim.get("result") or {}
    target = _status_url(item.get("target"))
    reply = _status_url(claim.get("external_reference"))
    owner = _owner(account.get("owned_target_url"))
    source_author = item.get("source_author_id")
    started = claim.get("attempt_started_at")
    try:
        frozen_item = json.loads(row["payload"])
        frozen_result = json.loads(row["result"])
    except (KeyError, TypeError, ValueError):
        return None
    if (
        row["status"] != "unknown"
        or row["id"] != claim.get("item_id")
        or row["task_id"] != claim.get("task_id")
        or row["account_id"] != account.get("id")
        or row["attempt_id"] != claim.get("attempt_id")
        or row["claimed_at"] != started
        or row["external_reference"] != claim.get("external_reference")
        or frozen_item != item
        or frozen_result != previous
        or account.get("platform") != "x"
        or account.get("mode") != "live"
        or not claim.get("attempt_id")
        or not isinstance(reader_id, str)
        or not reader_id
        or previous.get("submission_started") is not True
        or previous.get("x_reply_parent_conflict")
        or item.get("action") != "reply"
        or item.get("media")
        or not isinstance(item.get("text"), str)
        or not item["text"].strip()
        or not target
        or not reply
        or not owner
        or target[1] == reply[1]
        or reply[0].casefold() != owner.casefold()
        or not isinstance(source_author, str)
        or source_author.lstrip("@").casefold() != target[0].casefold()
        or not _number(started)
        or not _number(now)
    ):
        return None
    if not isinstance(observation, dict):
        return None
    observed = observation.get("read_observed_at")
    if (
        observation.get("read_state") not in ("observed", "partial")
        or observation.get("target_visible") is not True
        or observation.get("context_target") != reply[1]
        or observation.get("external_interactions") != 0
        or observation.get("interaction_blocked")
        or observation.get("account_block_reason")
        or observation.get("error")
        or observation.get("read_primary_requests_blocked")
        or not _number(observed)
        or not 0 <= now - observed < 180
    ):
        return None
    cards = observation.get("candidates")
    if not isinstance(cards, list) or any(not isinstance(c, dict) for c in cards):
        return None
    children = [c for c in cards if c.get("id") == reply[1]]
    parents = [c for c in cards if c.get("id") == target[1]]
    if len(children) != 1 or len(parents) != 1:
        return None
    child, parent = children[0], parents[0]
    child_author, parent_author = child.get("author_id"), parent.get("author_id")
    published = child.get("source_event_at")
    id_time = ((int(reply[1]) >> 22) + 1288834974657) / 1000
    if (
        not isinstance(child_author, str)
        or child_author.lstrip("@").casefold() != owner.casefold()
        or not isinstance(parent_author, str)
        or parent_author.lstrip("@").casefold() != target[0].casefold()
        or child.get("text") != item["text"]
        or child.get("visible_parent_id") != target[1]
        or not _number(published)
        or abs(published - id_time) > 2
        or published < started - 120
        or published > now + 5
    ):
        return None
    proof = dict(
        item_id=claim.get("item_id"),
        attempt_id=claim["attempt_id"],
        reader=reader_id,
        parent_id=target[1],
        reply_id=reply[1],
        observed_at=observed,
        published_at=published,
    )
    return dict(
        status="confirmed",
        verified=True,
        external_reference=claim["external_reference"],
        published_at=published,
        reconciliation_source="x_registered_reader_direct_parent",
        receipt_contract="x_public_direct_parent_v1",
        receipt_reader=reader_id,
        receipt_evidence_sha256=digest(proof),
        x_public_parent_id=target[1],
        x_public_observed_at=observed,
    )


def observe(engine, row, claim, account, reader_id):
    """Use only the native public reader; no caller-supplied page or replay."""
    from .x_reading import context

    ref = _status_url(claim.get("external_reference"))
    if not ref:
        return None
    reader = engine.account(reader_id)
    if (
        reader.get("id") != reader_id
        or reader.get("platform") != "x"
        or reader.get("mode") != "live"
        or reader.get("disabled")
        or reader.get("outbound_block")
        or reader.get("status") != "healthy"
        or reader.get("connection_state") != "healthy"
        or not (reader.get("health") or {}).get("identity_verified")
        or (reader.get("cooldown_until") or 0) > engine.clock()
    ):
        return None
    observation = context(engine, reader_id, ref[1], source_author=ref[0])
    runtime = getattr(engine, "local_runtime", None)
    fingerprint = runtime.get("source_fingerprint") if isinstance(runtime, dict) else None
    if (
        not isinstance(observation, dict)
        or not isinstance(fingerprint, str)
        or not re.fullmatch(r"[a-f0-9]{64}", fingerprint)
        or observation.get("runtime_source_fingerprint") != fingerprint
    ):
        return None
    latest = engine.store.one("SELECT * FROM items WHERE id=?", (claim["item_id"],))
    return (
        validate(latest, claim, account, observation, reader_id, engine.clock()) if latest else None
    )

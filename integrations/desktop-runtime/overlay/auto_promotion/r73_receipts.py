"""R73 only: retain the one submission, spend one read in a delivery gap.

The authoritative item stays unknown until its native proof validator succeeds.
Manual acknowledgement is a separate, attempt-bound operator observation. No
routine here creates an item, authorizes a send or changes an account control.
"""

import json
import re
import sqlite3
from urllib.parse import urlsplit

from .models import canonical, digest
from .store import Store

# Inspect the already-loaded page once. Do not navigate, sleep or chase a link.
# The timestamp belongs to the actual CreateTweet response for this attempt.
X_VISIBLE = r"""({identity, id, text, submitted}) => {
  const visible = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden';
  const own = (post, selector) => [...post.querySelectorAll(selector)].filter(el =>
    el.closest('[data-testid=tweet]') === post && !el.closest('blockquote,[data-testid=quoteTweet]') && visible(el));
  const exact = [...document.querySelectorAll('[data-testid=tweet]')].filter(post => {
    if (!visible(post)) return false;
    const times = own(post,'a[href] time');
    if (times.length !== 1 || times[0].closest('a').pathname.toLowerCase() !==
        '/' + identity.toLowerCase() + '/status/' + id) return false;
    const when = Date.parse(times[0].dateTime);
    if (!Number.isFinite(when) || when < submitted - 5000 || when > submitted + 120000) return false;
    const names = own(post,'[data-testid=User-Name]');
    const authors = names.length === 1 ? (names[0].innerText.toLowerCase().match(/@[a-z0-9_]+/g) || []) : [];
    const bodies = own(post,'[data-testid=tweetText]');
    return authors.length === 1 && authors[0] === '@' + identity.toLowerCase()
      && bodies.length === 1 && bodies[0].innerText === text;
  });
  return exact.length === 1;
}"""


def scoped(policy):
    return (
        policy.get("aurax_r73") is True
        and policy.get("project_id") == "aurax"
        and policy.get("execution_channel") == "local"
        and policy.get("execution_method") == "browser"
        and bool(
            re.fullmatch(
                r"(?:x\.com#\d+|facebook\.com#[\w.-]+|instagram\.com#[\w-]+)",
                policy.get("aurax_r73_root") or "",
            )
        )
    )


def task_scope(db, task_id):
    row = db.execute("SELECT mode,policy FROM tasks WHERE id=?", (task_id,)).fetchone()
    return bool(row and row["mode"] == "live" and scoped(json.loads(row["policy"])))


def _unsafe(result):
    return any(
        result.get(k)
        for k in (
            "risk_warning",
            "rate_limited",
            "account_block_reason",
            "x_reply_parent_conflict",
            "platform_status",
            "confirmed_not_submitted",
            "confirmed_rejected",
            "identity_mismatch",
        )
    )


def history_item(item, platform):
    """A routing hint only. The native gate additionally proves the old job is settled."""
    try:
        payload, result = item["payload"], item["result"]
        state = result.get("r73_receipt", {})
        if (
            item["status"] != "unknown"
            or not item["attempt_id"]
            or not item["id"]
            or result.get("submission_started") is not True
            or result.get("verified")
            or _unsafe(result)
            or state.get("conflict")
            or not payload.get("target")
            or not payload.get("text")
            or payload.get("execution_mode") == "manual"
        ):
            return False
        if platform == "x":
            link = item["external_reference"]
            return bool(
                payload.get("action") == "reply"
                and link
                and re.fullmatch(r"https://x\.com/[a-zA-Z0-9_]{1,15}/status/[0-9]+", link)
                and result.get("external_reference") == link
                and result.get("reason") in {"XReceiptParentNotVerified", "R73XReceiptPending"}
            )
        return bool(
            platform in {"facebook", "instagram"}
            and payload.get("action") in {"reply", "comment"}
            and result.get("reason") == "MetaBrowserReceiptUnresolved"
            and result.get("execution_step") == "meta_browser_submit"
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def _discussion(platform, payload, policy, name):
    """Keep the exact target and the root, including earlier reviewed task names."""
    if platform == "x":
        from .interaction_intents import event_id

        event = event_id("x", payload)
        if not event:
            raise ValueError("R73UnknownTarget")
        keys = {"x.com#" + event}
    else:
        from .meta_browser import event_key

        event = event_key(platform, payload["target"], payload)
        keys = {platform + ".com#" + event.split(":")[-1]}
    legacy = re.fullmatch(r"Reviewed \d{4}-\d{2}-\d{2} ([\w.]+#[\w.-]+)", name)
    if legacy:
        keys.add(legacy[1])
    if policy.get("aurax_r73_root"):
        keys.add(policy["aurax_r73_root"])
    return keys


def _settled(db, old, now):
    if not old["attempt_id"] or not old["claimed_at"]:
        return False
    original = db.execute("SELECT * FROM tasks WHERE id=?", (old["task_id"],)).fetchone()
    manifest = json.loads(original["manifest"] or "{}")
    payload = json.loads(old["payload"])
    if (
        digest(manifest) != original["manifest_hash"]
        or payload not in manifest.get("items", [])
        or digest(payload) != old["payload_hash"]
        or digest(
            {
                "accounts": json.loads(original["account_snapshot"]),
                "policy": json.loads(original["policy"]),
            }
        )
        != original["policy_hash"]
    ):
        return False
    attempts = db.execute("SELECT * FROM attempts WHERE item_id=?", (old["id"],)).fetchall()
    jobs = db.execute(
        "SELECT * FROM execution_jobs WHERE reference_id=? AND kind='send'", (old["id"],)
    ).fetchall()
    if len(attempts) != 1 or len(jobs) != 1:
        return False
    a, j = attempts[0], jobs[0]
    return (
        a["id"] == old["attempt_id"]
        and a["outcome"] == j["state"] == "unknown"
        and a["started_at"] == old["claimed_at"]
        and a["mode"] == "live"
        and a["task_id"] == j["task_id"] == old["task_id"]
        and a["account_id"] == j["account_id"] == old["account_id"]
        and a["finished_at"] is not None
        and old["claimed_at"] <= a["finished_at"] <= now
        and j["version"] == old["payload_hash"]
        and j["owner"] is None
        and j["lease_until"] <= now
        and not db.execute(
            "SELECT 1 FROM cloud_receipt_outbox WHERE job_id=?", (j["id"],)
        ).fetchone()
    )


def _legacy_x_check(db, old, now):
    """Read-only evidence for two terminal pre-R73 shapes. Never resolve or retry the original."""
    aid = old["account_id"]
    task = db.execute("SELECT * FROM tasks WHERE id=?", (old["task_id"],)).fetchone()
    account = db.execute("SELECT * FROM accounts WHERE id=?", (aid,)).fetchone()
    result = json.loads(old["result"])
    payload = json.loads(old["payload"])
    policy = json.loads(task["policy"])
    snapshot = json.loads(task["account_snapshot"])
    if (
        old["status"] != "unknown"
        or task["mode"] != "live"
        or json.loads(task["account_ids"]) != [aid]
        or len(snapshot) != 1
        or snapshot[0].get("id") != aid
        or snapshot[0].get("platform") != "x"
        or snapshot[0].get("mode") != "live"
        or policy.get("aurax_r73")
        or policy.get("project_id") != "aurax"
        or policy.get("execution_channel") != "local"
        or policy.get("execution_method") != "browser"
        or payload.get("account_id") != aid
        or payload.get("action") != "reply"
        or payload.get("execution_mode") != "automatic"
        or not payload.get("text")
        or result.get("status") != "unknown"
        or result.get("verified") is not False
        or result.get("r73_receipt")
        or result.get("account_restriction")
        or result.get("browser_page_anomaly")
        or result.get("guard_persistence_failed")
        or db.execute("SELECT count(*) FROM items WHERE task_id=?", (task["id"],)).fetchone()[0]
        != 1
    ):
        return {"state": "legacy_scope_mismatch"}
    if (
        not account
        or account["platform"] != "x"
        or account["mode"] != "live"
        or not account["identity_hash"]
        or account["status"] != "healthy"
        or account["disabled"]
        or account["cooldown_until"] > now
        or db.execute(
            "SELECT 1 FROM account_blocks WHERE account_id=? AND state='active' "
            "AND (until_at IS NULL OR until_at>?)",
            (aid, now),
        ).fetchone()
    ):
        return {"state": "legacy_account_unavailable"}
    health = json.loads(account["health"])
    if (
        health.get("healthy") is not True
        or health.get("identity_verified") is not True
        or health.get("account_block_reason")
        or health.get("reason") != "account_read_verified"
    ):
        return {"state": "legacy_identity_required"}
    finished = db.execute(
        "SELECT finished_at FROM attempts WHERE id=?", (old["attempt_id"],)
    ).fetchone()[0]
    if result.get("reason") == "worker_lease_expired":
        if (
            task["state"] != "paused"
            or result.get("execution_step") != "account_state_check"
            or result.get("submission_started") is not False
            or result.get("external_reference")
            or old["external_reference"]
            or _unsafe(result)
            or not snapshot[0].get("backend_label")
            or snapshot[0]["backend_label"] != account["backend_label"]
        ):
            return {"state": "legacy_lease_ambiguous"}
        recovered = db.execute(
            "SELECT at FROM audit WHERE task_id=? AND kind='attempt.recovered_unknown' "
            "AND json_extract(details,'$.item_id')=? AND at BETWEEN ? AND ? ORDER BY id DESC LIMIT 1",
            (task["id"], old["id"], finished, now),
        ).fetchone()
        if not recovered:
            return {"state": "legacy_lease_audit_required"}
        resolved_at = recovered["at"]
    elif result.get("reason") == "XChallengeRequired":
        link = old["external_reference"]
        generation = result.get("account_block_generation")
        if (
            task["state"] != "completed"
            or result.get("execution_step") != "receipt_lookup"
            or result.get("submission_started") is not True
            or result.get("account_block_reason") != "x_challenge"
            or type(generation) is not int
            or generation < 1
            or not old["claimed_at"] <= result.get("account_block_since", 0) <= finished
            or _unsafe({k: v for k, v in result.items() if k != "account_block_reason"})
            or not link
            or link != result.get("external_reference")
            or not re.fullmatch(r"https://x\.com/[a-zA-Z0-9_]{1,15}/status/[0-9]+", link)
            or digest(["x", urlsplit(link).path.split("/")[1]]) != account["identity_hash"]
        ):
            return {"state": "legacy_challenge_ambiguous"}
        # Only the existing explicit, generation-fenced resume operation writes this audit.
        # A successful login, an expired stop or a remote clear alone cannot replace it.
        resumed = db.execute(
            "SELECT at FROM audit WHERE kind='account.outbound_resumed' "
            "AND json_extract(details,'$.account_id')=? AND json_type(details,'$.generation')='integer' "
            "AND json_extract(details,'$.generation')>? AND at>? AND at<=? ORDER BY id DESC LIMIT 1",
            (aid, generation, finished, now),
        ).fetchone()
        if not resumed:
            return {"state": "legacy_challenge_resume_required"}
        resolved_at = resumed["at"]
    else:
        return {"state": "legacy_unsupported"}
    if not resolved_at < health.get("last_verified_at", 0) <= now:
        return {"state": "legacy_identity_required"}
    later = _later_confirmation(db, old, resolved_at, now)
    if not later:
        return {"state": "legacy_later_confirmation_required"}
    return {"state": "history_only", "followup_task_id": later}


def _later_confirmation(db, old, resolved_at, now):
    """Additional corroboration only. A successful later reply cannot clear a challenge."""
    seen = _discussion("x", json.loads(old["payload"]), json.loads(old["policy"]), old["name"])
    for row in db.execute(
        "SELECT i.*,t.name,t.policy,a.finished_at FROM items i JOIN tasks t ON t.id=i.task_id "
        "JOIN attempts a ON a.item_id=i.id AND a.id=i.attempt_id AND a.task_id=t.id "
        "AND a.account_id=i.account_id AND a.started_at=i.claimed_at "
        "WHERE i.account_id=? AND i.status='confirmed' AND i.task_id<>? AND i.claimed_at>? "
        "AND t.mode='live' AND a.mode='live' AND a.outcome='confirmed' "
        "AND a.finished_at BETWEEN i.claimed_at AND ? ORDER BY a.finished_at DESC",
        (old["account_id"], old["task_id"], resolved_at, now),
    ):
        payload, policy, result = (json.loads(row[k]) for k in ("payload", "policy", "result"))
        link = row["external_reference"]
        if (
            not link
            or not re.fullmatch(r"https://x\.com/[a-zA-Z0-9_]{1,15}/status/[0-9]+", link)
            or digest(["x", urlsplit(link).path.split("/")[1]]) != old["identity_hash"]
            or result.get("verified") is not True
            or link == old["external_reference"]
            or result.get("external_reference", link) != link
            or _unsafe(result)
            or policy.get("execution_channel") != "local"
            or policy.get("project_id") != "aurax"
            or payload.get("action") != "reply"
            or payload.get("execution_mode") == "manual"
            or payload.get("account_id") != old["account_id"]
            or digest(payload) != row["payload_hash"]
        ):
            continue
        if seen.isdisjoint(_discussion("x", payload, policy, row["name"])):
            return row["task_id"]
    return None


def _old_row(db, item_id):
    return db.execute(
        "SELECT i.*,t.policy,t.name,t.manifest_hash,t.state AS old_state,t.created_at AS old_created,"
        "a.identity_hash,a.platform FROM items i JOIN tasks t ON i.task_id=t.id "
        "JOIN accounts a ON a.id=i.account_id WHERE i.id=? AND i.status='unknown' "
        "AND t.state IN ('completed','paused') AND t.mode='live' AND a.mode='live'",
        (item_id,),
    ).fetchone()


def _past_check(db, old, now):
    """All historical checks, without claiming anything or predicting the next discussion."""
    if not old or not old["manifest_hash"] or not old["identity_hash"]:
        return {"state": "history_scope_invalid"}
    policy, payload, result = (json.loads(old[k]) for k in ("policy", "payload", "result"))
    platform = old["platform"]
    aid = old["account_id"]
    reason = result.get("reason")
    info = dict(account_id=aid, reason=reason)
    if (
        policy.get("execution_channel") != "local"
        or policy.get("project_id") != "aurax"
        or policy.get("execution_method", "browser") != "browser"
        or payload.get("account_id") != aid
        or digest(payload) != old["payload_hash"]
    ):
        return dict(info, state="history_binding_mismatch")
    if not _settled(db, old, now):
        return dict(info, state="history_not_settled")
    _discussion(platform, payload, policy, old["name"])
    if platform == "x" and reason in {"worker_lease_expired", "XChallengeRequired"}:
        return dict(info, **_legacy_x_check(db, old, now))
    if old["old_state"] != "completed" or not history_item(
        dict(old, payload=payload, result=result), platform
    ):
        return dict(info, state="history_outcome_unsafe")
    if platform == "x":
        handle = urlsplit(old["external_reference"]).path.split("/")[1]
        if digest(["x", handle]) != old["identity_hash"]:
            return dict(info, state="history_identity_mismatch")
    else:
        saved = db.execute(
            "SELECT * FROM meta_browser_claims WHERE item_id=?", (old["id"],)
        ).fetchone()
        if not saved or saved["submission_started"] != 1:
            return dict(info, state="history_meta_claim_missing")
        claim = json.loads(saved["claim"])
        if (
            claim.get("attempt_id") != old["attempt_id"]
            or claim.get("task_id") != old["task_id"]
            or claim.get("item_id") != old["id"]
            or claim.get("payload") != payload
            or claim.get("manifest_hash") != old["manifest_hash"]
            or json.loads(saved["result"]).get("moderation_observation")
        ):
            return dict(info, state="history_meta_claim_mismatch")
    return dict(info, state="history_only")


def history_check(db, item_id, now):
    """Read-only evidence shared by MCP inspection and preflight. Never a dispatch grant."""
    try:
        return _past_check(db, _old_row(db, item_id), now)
    except (TypeError, ValueError, KeyError, IndexError, AttributeError, sqlite3.Error):
        return {"state": "history_evidence_invalid"}


def _history(db, task_id, account_id, old_id, now):
    head = db.execute(
        "SELECT t.*,a.platform,a.identity_hash FROM tasks t JOIN accounts a ON a.id=? "
        "WHERE t.id=? AND t.mode='live' AND a.mode='live' AND t.state IN ('draft','active')",
        (account_id, task_id),
    ).fetchone()
    if not head or not head["identity_hash"] or not scoped(json.loads(head["policy"])):
        return False
    old = _old_row(db, old_id)
    if not old or old["account_id"] != account_id or old["task_id"] == task_id:
        return False
    check = _past_check(db, old, now)
    if check["state"] != "history_only":
        return False
    if check.get("followup_task_id") and (
        old["old_created"] >= head["created_at"] or old["claimed_at"] >= head["created_at"]
    ):
        return False
    payload, policy = json.loads(old["payload"]), json.loads(old["policy"])
    items = db.execute("SELECT * FROM items WHERE task_id=?", (task_id,)).fetchall()
    if (
        len(items) != 1
        or items[0]["account_id"] != account_id
        or items[0]["status"] not in {"not_attempted", "executing"}
    ):
        return False
    current = json.loads(items[0]["payload"])
    if (
        current.get("action") not in ("reply", "comment")
        or current.get("execution_mode") == "manual"
        or digest(current) != items[0]["payload_hash"]
    ):
        return False
    return _discussion(head["platform"], payload, policy, old["name"]).isdisjoint(
        _discussion(head["platform"], current, json.loads(head["policy"]), head["name"])
    )


def released_history(db, task_id, account_id, old_id, now):
    """Scope a settled, non-repeatable outcome to another target. No record is rewritten."""
    try:
        return _history(db, task_id, account_id, old_id, now)
    except (TypeError, ValueError, KeyError, IndexError, AttributeError, sqlite3.Error):
        return False


def history_ids(db, task_id, account_id, now):
    try:
        if (
            not task_scope(db, task_id)
            or not db.execute(
                "SELECT 1 FROM accounts WHERE id=? AND platform='x'", (account_id,)
            ).fetchone()
        ):
            return None
        rows = db.execute(
            "SELECT id FROM items WHERE account_id=? AND status='unknown'", (account_id,)
        ).fetchall()
        if rows and all(released_history(db, task_id, account_id, r["id"], now) for r in rows):
            return {r["id"] for r in rows}
    except (TypeError, ValueError, KeyError, IndexError, sqlite3.Error):
        pass
    return None


def duplicate(db, task, payload, platform, item_id):
    """Final cross-account lock under the same write transaction as claim."""
    current = _discussion(platform, payload, json.loads(task["policy"]), task["name"])
    previous = db.execute(
        "SELECT i.payload,i.result,t.name,t.policy FROM items i JOIN tasks t ON i.task_id=t.id "
        "JOIN accounts a ON i.account_id=a.id WHERE i.id<>? AND a.platform=? AND t.mode='live' "
        "AND (i.attempt_id IS NOT NULL OR i.status IN ('executing','scheduled','unknown','confirmed')) "
        "AND json_extract(i.payload,'$.action') IN ('reply','comment')",
        (item_id, platform),
    )
    for past in previous:
        if json.loads(past["result"]).get("confirmed_not_submitted") is True:
            continue
        try:
            keys = _discussion(
                platform, json.loads(past["payload"]), json.loads(past["policy"]), past["name"]
            )
        except ValueError:
            # Keep the native contact, target and intent checks for legacy formats.
            continue
        if current.intersection(keys):
            return True
    return False


def delivery_state(row, safe, raw, previous):
    """Never accept a caller-supplied receipt state or treat a URL as a successful reply."""
    if safe["status"] not in ("unknown", "confirmed"):
        return
    prior = previous.get("r73_receipt") or {}
    visible = bool(
        prior.get("page_visible")
        or safe["status"] == "confirmed"
        or (
            raw.get("r73_page_visible") is True
            and safe.get("external_reference")
            and safe.get("submission_started") is True
        )
    )
    if safe["status"] == "confirmed":
        state = "confirmed"
    elif safe.get("platform_status") == "pending_admin_approval":
        state = "pending_review"
    elif prior.get("state") == "manual_verified":
        state = "manual_verified"
    elif (
        raw.get("r73_initial_checked")
        or prior.get("checked")
        or safe.get("submission_started") is not True
        or _unsafe(raw)
    ):
        state = "manual_required"
    else:
        state = "pending"
    safe["r73_receipt"] = dict(
        prior,
        state=state,
        page_visible=visible,
        checked=bool(
            prior.get("checked") or raw.get("r73_initial_checked") or state == "confirmed"
        ),
        conflict=bool(prior.get("conflict") or _unsafe(raw)),
        attempt_id=row["attempt_id"],
    )
    if state == "manual_required":
        safe["manual_review"] = "pending_user_manual_review"
    if state == "manual_verified":
        safe["manual_review"] = "user_verified"


def _bound(db, item_id):
    from .core import Conflict

    row = db.execute(
        "SELECT i.*,a.platform,a.disabled,a.status health,a.cooldown_until,a.identity_hash "
        "FROM items i JOIN accounts a ON a.id=i.account_id JOIN tasks t ON i.task_id=t.id "
        "WHERE i.id=? AND i.status IN ('unknown','confirmed') AND t.state='completed' "
        "AND a.mode='live'",
        (item_id,),
    ).fetchone()
    if not row or not task_scope(db, row["task_id"]):
        raise Conflict("R73OriginalReceiptRequired")
    payload, result = json.loads(row["payload"]), json.loads(row["result"])
    state = result.get("r73_receipt", {})
    if (
        not row["attempt_id"]
        or state.get("attempt_id") != row["attempt_id"]
        or digest(payload) != row["payload_hash"]
        or payload["account_id"] != row["account_id"]
        or row["platform"] not in {"x", "facebook", "instagram"}
    ):
        raise Conflict("R73AttemptBindingInvalid")
    return dict(row), result, state


def _save(db, row, result, kind, now):
    from .core import Conflict

    changed = db.execute(
        "UPDATE items SET result=? WHERE id=? AND attempt_id=? AND status='unknown' AND result=?",
        (canonical(result), row["id"], row["attempt_id"], row["result"]),
    )
    if changed.rowcount != 1:
        raise Conflict("R73ReceiptChanged")
    Store.audit(
        db,
        "r73.receipt." + kind,
        {
            "item_id": row["id"],
            "attempt_id": row["attempt_id"],
            "state": result["r73_receipt"]["state"],
        },
        row["task_id"],
        now,
    )


def mark_manual(engine, item_id, attempt_id, evidence):
    from .core import Conflict

    if not isinstance(evidence, str) or not evidence.strip() or len(evidence) > 1500:
        raise Conflict("R73ManualEvidenceRequired")
    with engine.store.connect(write=True) as db:
        now = engine.clock()
        row, result, state = _bound(db, item_id)
        if not attempt_id or row["attempt_id"] != attempt_id:
            raise Conflict("R73AttemptBindingInvalid")
        if state["state"] in {"confirmed", "manual_verified"}:
            return result
        if (
            state["state"] not in {"manual_required", "pending"}
            or state.get("conflict")
            or result.get("submission_started") is not True
            or _unsafe(result)
            or not _settled(db, row, now)
        ):
            raise Conflict("R73ManualScopeInvalid")
        state.update(state="manual_verified", manual_evidence=evidence.strip(), manual_at=now)
        result["manual_review"] = "user_verified"
        _save(db, row, result, "manual_verified", now)
        return result


def _defer(db, row, now):
    from .local_release_control import outbound_blocker

    if (
        outbound_blocker(db)
        or db.execute("SELECT value FROM meta WHERE key='global_stop'").fetchone()[0] != "0"
        or row["disabled"]
        or not row["identity_hash"]
        or row["health"] != "healthy"
        or row["cooldown_until"] > now
        or db.execute(
            "SELECT 1 FROM account_blocks WHERE account_id=? AND state='active'",
            (row["account_id"],),
        ).fetchone()
    ):
        return "R73ReadUnavailable"
    if not _settled(db, row, now):
        return "R73SubmissionNotSettled"
    if (
        db.execute(
            "SELECT 1 FROM account_lanes WHERE account_id=? AND expires_at>?",
            (row["account_id"], now),
        ).fetchone()
        or db.execute(
            "SELECT 1 FROM items i JOIN tasks t ON i.task_id=t.id JOIN accounts a ON i.account_id=a.id "
            "WHERE i.account_id=? AND (i.status='executing' OR (t.state='active' AND "
            "i.status='not_attempted' AND max(t.next_at,i.due_at,a.next_at)<=?)) LIMIT 1",
            (row["account_id"], now + 120),
        ).fetchone()
    ):
        return "R73SendPriority"


def _observe(engine, row):
    """Invoke the original native verifier. No execute, fallback, retry or new task."""
    if row["platform"] == "x":
        return engine.reconcile(row["id"], _r73=True)
    from .meta_browser import MetaBrowser

    target = json.loads(row["payload"])["target"]
    account = row["account_id"]
    owner = engine.store.one("SELECT owner FROM meta_browser_claims WHERE item_id=?", (row["id"],))
    if not owner:
        return {"reason": "R73ClaimUnavailable"}
    if row["platform"] == "instagram":
        from .instagram_reading import read

        observed = read(engine, account, target=target, timeout_seconds=45)
        field = "instagram_read_id"
    elif "/reel/" in urlsplit(target).path:
        from .facebook_reel_review import review

        return review(engine, row["id"], reconcile=True)
    else:
        from .facebook_chrome_reading import TABBIT_ACCOUNT, TABBIT_ACCOUNT_INSTANCE, read

        observed = read(
            engine,
            account,
            target=target,
            timeout=45,
            instance=TABBIT_ACCOUNT_INSTANCE if account == TABBIT_ACCOUNT else "chrome",
        )
        field = "facebook_read_id"
    if not observed.get("read_id") or observed.get("read_state") == "timeout":
        return {"reason": "R73ObservationUnavailable"}
    return MetaBrowser(engine).result(
        row["id"], {"status": "confirmed", field: observed["read_id"]}, owner["owner"]
    )


def reconcile_once(engine, item_id):
    """Reserve before the first external read, including across process restarts."""
    with engine.store.connect(write=True) as db:
        now = engine.clock()
        row, result, state = _bound(db, item_id)
        if state["state"] != "pending" or state["checked"]:
            return result
        reason = _defer(db, row, now)
        if reason:
            return {"status": "deferred", "reason": reason, "r73_receipt": state}
        state.update(
            checked=True,
            checked_at=now,
            state="manual_required",
            check_reason="R73CheckInterruptedOrIncomplete",
        )
        result["manual_review"] = "pending_user_manual_review"
        _save(db, row, result, "reserved", now)
    try:
        evidence = _observe(engine, row) or {}
    except Exception as exc:
        evidence = {"reason": getattr(exc, "safe_code", None) or type(exc).__name__}
    with engine.store.connect(write=True) as db:
        current, result, state = _bound(db, item_id)
        if current["attempt_id"] != row["attempt_id"] or current["status"] != "unknown":
            return result
        reason = str(evidence.get("reason") or "R73ReceiptUnconfirmed")
        state["check_reason"] = (
            reason if re.fullmatch(r"\w{1,100}", reason) else "R73ReceiptUnconfirmed"
        )
        if evidence.get("receipt_api_issue"):
            issue = str(evidence["receipt_api_issue"])
            state["receipt_api_issue"] = (
                issue if re.fullmatch(r"[\w.-]{1,90}", issue) else "read_error"
            )
        if _unsafe(evidence):
            state["conflict"] = True
        if (
            evidence.get("r73_page_visible") is True
            and row["external_reference"]
            and not state.get("conflict")
        ):
            state["page_visible"] = True
        _save(db, current, result, "observed", engine.clock())
        return result

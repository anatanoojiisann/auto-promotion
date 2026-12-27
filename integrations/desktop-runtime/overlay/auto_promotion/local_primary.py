"""Explicit single-store local authority; never silently fall back to a remote owner."""

import json
import math
import os
import socket
import time
import uuid
from urllib.parse import urlsplit

from . import desktop_site as site
from .models import canonical
from .store import Store


def state(db):
    row = db.execute("SELECT value FROM meta WHERE key='execution_local_primary'").fetchone()
    try:
        value = json.loads(row[0]) if row else {}
    except (ValueError, TypeError):
        return {"enabled": True, "invalid": True}
    return value if isinstance(value, dict) else {"enabled": True, "invalid": True}


def configured(db):
    return state(db).get("enabled") is True


def valid(db, account_id):
    grant = _bound_grant(db, account_id)
    if not grant:
        return None
    expiry = grant.get("valid_until")
    if expiry is not None and time.time() >= expiry:
        return None
    return grant


def _bound_grant(db, account_id):
    """Identity and ownership checks only. An expired record never permits dispatch."""
    mode = state(db)
    if mode.get("enabled") is not True:
        return None
    store = db.execute("SELECT value FROM meta WHERE key='execution_store_id'").fetchone()
    node = os.getenv("AP_NODE_ID", socket.gethostname())
    if not store or mode.get("store_id") != store[0] or mode.get("node_id") != node:
        return None
    row = db.execute(
        "SELECT value FROM meta WHERE key=?", ("local_primary_account:" + account_id,)
    ).fetchone()
    account = db.execute(
        "SELECT id,platform,mode,backend_label,identity_hash FROM accounts WHERE id=?",
        (account_id,),
    ).fetchone()
    try:
        grant = json.loads(row[0]) if row else {}
    except (ValueError, TypeError):
        return None
    if not account or not isinstance(grant, dict) or not grant.get("generation"):
        return None
    expiry = grant.get("valid_until")
    if expiry is not None and (type(expiry) not in (int, float) or not math.isfinite(expiry)):
        return None
    if not all(
        grant.get(key) == account[key]
        for key in ("id", "platform", "mode", "backend_label", "identity_hash")
    ):
        return None
    if (
        grant.get("node_id") != node
        or grant.get("store_id") != store[0]
        or grant.get("mode_generation") != mode.get("generation")
    ):
        return None
    return grant


def eligible(db):
    return [row[0] for row in db.execute("SELECT id FROM accounts") if valid(db, row[0])]


def _renewal_binding(db, grant, prior, now):
    """Resolve the previous channel without treating a changed owner as a renewal."""
    if not grant.get("ownership_evidence_ref"):
        return "missing_evidence"
    from .aurax_rolling import END
    from .models import epoch

    # An unbounded desktop batch has a schema placeholder in ends_at. Only
    # a completed, confirmed, same-owner batch can qualify as closed.
    rolling = bool(prior and prior["until_at"] == epoch(END))
    if prior and (prior["state"] != "ready" or (prior["until_at"] > now and not rolling)):
        return "prior_owner_active"
    unchanged = grant.get("prior_generation") == (
        prior["generation"] if prior else None
    ) and grant.get("prior_until") == (prior["until_at"] if prior else None)
    if unchanged and not rolling:
        return "unchanged"
    # TaskChannelRouter creates its own generation for each handoff. The
    # authoritative link is the original grant recorded in the local fence.
    if not prior or prior["channel"] != "local" or prior["fence_source"] != "local_primary":
        return "channel_changed"
    from .task_channels import binding_matches, channel_binding

    try:
        bound = channel_binding(db, grant["id"])
    except (TypeError, ValueError):
        return "invalid_binding"
    owner = (
        grant.get("rolling_source_generation", grant["generation"])
        if unchanged
        else grant["generation"]
    )
    if (
        not isinstance(bound, dict)
        or not bound.get("generation")
        or not owner
        or not binding_matches(prior, bound, grant["node_id"], grant["store_id"])
        or bound.get("fence_source") != "local_primary"
        or bound.get("primary_grant_generation") != owner
        or bound.get("coordination_task_id")
        or bound.get("x_history_ack_required")
    ):
        return "binding_changed"
    if not db.execute(
        "SELECT 1 FROM tasks t JOIN items i ON i.task_id=t.id "
        "WHERE t.id=? AND t.state='completed' AND i.account_id=? LIMIT 1",
        (prior["task_id"], grant["id"]),
    ).fetchone():
        return "previous_task_not_completed"
    if rolling:
        if prior["error"] or prior["retry_at"] > now:
            return "prior_owner_active"
        task = db.execute("SELECT policy FROM tasks WHERE id=?", (prior["task_id"],)).fetchone()
        try:
            policy = json.loads(task["policy"])
        except (TypeError, ValueError):
            return "invalid_rolling_policy"
        if (
            not isinstance(policy, dict)
            or policy.get("ends_at") != END
            or policy.get("execution_channel") != "local"
            or policy.get("execution_method") != "browser"
            or policy.get("project_id") != "aurax"
            or policy.get("local_aurax_rolling") is not True
        ):
            return "invalid_rolling_policy"
        if db.execute(
            "SELECT 1 FROM items WHERE task_id=? AND (account_id<>? OR status<>'confirmed') LIMIT 1",
            (prior["task_id"], grant["id"]),
        ).fetchone():
            return "prior_receipt_unverified"
        return "confirmed_local_rolling"
    return "completed_local_task"


def x_dispatch_status(db, account_id):
    """Same node, identity and generation check as PoolScheduler. Never creates a grant."""
    if not configured(db):
        return {"required": False, "registered": None}
    registered = bool(valid(db, account_id))
    status = {
        "required": True,
        "registered": registered,
        "reason": None if registered else "LocalPrimaryAccountNotAuthorized",
    }
    if account_id == site.account("x_secondary"):
        grant = _bound_grant(db, account_id)
        if grant and grant.get("valid_until") is not None:
            status.update(valid_until=grant["valid_until"], expired=not registered)
            if not registered:
                prior = db.execute(
                    "SELECT * FROM account_task_channels WHERE account_id=?", (account_id,)
                ).fetchone()
                evidence = _renewal_binding(db, grant, prior, time.time())
                status["renewal_binding"] = evidence
                status["renewal_binding_matches"] = evidence in (
                    "unchanged",
                    "completed_local_task",
                    "confirmed_local_rolling",
                )
    return status


def check_x_start(db, task_id):
    """Fail before freezing or queuing a task the local worker cannot ever pick up."""
    from .core import Conflict

    if not configured(db):
        return
    rows = db.execute(
        "SELECT DISTINCT a.id FROM items i JOIN accounts a ON a.id=i.account_id "
        "JOIN tasks t ON t.id=i.task_id WHERE i.task_id=? AND i.status='not_attempted' "
        "AND a.mode='live' AND t.mode='live' "
        "AND (a.platform='x' OR (a.platform IN ('facebook','instagram') "
        "AND json_extract(t.policy,'$.execution_channel')='local' "
        "AND COALESCE(json_extract(i.payload,'$.execution_mode'),'automatic')='automatic')) "
        "AND COALESCE(json_extract(t.policy,'$.execution_channel'),'inherit')<>'cloud'",
        (task_id,),
    )
    for row in rows:
        if not valid(db, row[0]):
            raise Conflict(
                "LocalPrimaryAccountNotAuthorized: "
                + row[0]
                + " 本机主控登记缺失或已失效，任务未启动"
            )


def enable(engine, evidence):
    """Administrative cutover, called locally after exclusive-owner verification.

    Each account stands alone. Evidence is produced by the cutover operator, not
    accepted by a public service endpoint. History and existing task state stay intact.
    """
    now = engine.clock()
    node = os.getenv("AP_NODE_ID", socket.gethostname())
    accepted, rejected = [], {}
    with engine.store.connect(write=True) as db:
        store = db.execute("SELECT value FROM meta WHERE key='execution_store_id'").fetchone()
        if not store or not store[0]:
            raise ValueError("LocalPrimaryStoreMissing")
        if db.execute(
            "SELECT 1 FROM execution_jobs WHERE state='leased' AND lease_until>? LIMIT 1", (now,)
        ).fetchone():
            raise ValueError("LocalPrimaryCutoverBusy")
        if db.execute("SELECT 1 FROM items WHERE status='executing' LIMIT 1").fetchone():
            raise ValueError("LocalPrimaryCutoverBusy")
        existing = state(db)
        if existing.get("enabled"):
            raise ValueError("LocalPrimaryAlreadyEnabled")
        generation = uuid.uuid4().hex
        for account_id, proof in evidence.items():
            account = db.execute(
                "SELECT id,platform,mode,backend_label,identity_hash FROM accounts WHERE id=?",
                (account_id,),
            ).fetchone()
            prior = db.execute(
                "SELECT * FROM account_task_channels WHERE account_id=?", (account_id,)
            ).fetchone()
            reason = None
            if not account or account["mode"] != "live" or not account["identity_hash"]:
                reason = "AccountIdentityUnavailable"
            elif (
                not isinstance(proof, dict)
                or proof.get("exclusive_local") is not True
                or not 0 <= now - proof.get("observed_at", 0) <= 120
            ):
                reason = "PriorOwnershipEvidenceRequired"
            elif prior and prior["until_at"] > now:
                reason = "PriorOwnershipStillActive"
            elif db.execute(
                "SELECT 1 FROM attempts WHERE account_id=? AND finished_at IS NULL LIMIT 1",
                (account_id,),
            ).fetchone():
                reason = "AttemptStillRunning"
            elif db.execute(
                "SELECT 1 FROM cloud_receipt_outbox r LEFT JOIN execution_jobs j ON j.id=r.job_id WHERE json_extract(r.lease,'$.account_id')=? OR j.account_id=? LIMIT 1",
                (account_id, account_id),
            ).fetchone():
                reason = "PriorReceiptPending"
            if reason:
                rejected[account_id] = reason
                continue
            grant = dict(account)
            grant.update(
                node_id=node,
                store_id=store[0],
                generation=uuid.uuid4().hex,
                mode_generation=generation,
                granted_at=now,
                prior_generation=prior["generation"] if prior else None,
                prior_until=prior["until_at"] if prior else None,
                ownership_observed_at=proof["observed_at"],
            )
            db.execute(
                "INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("local_primary_account:" + account_id, canonical(grant)),
            )
            Store.audit(db, "execution.local_primary_account_granted", grant, now=now)
            accepted.append(account_id)
        if not accepted:
            raise ValueError("NoLocalPrimaryAccountsEligible")
        mode = {
            "enabled": True,
            "node_id": node,
            "store_id": store[0],
            "generation": generation,
            "activated_at": now,
        }
        db.execute(
            "INSERT INTO meta VALUES('execution_local_primary',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (canonical(mode),),
        )
        Store.audit(
            db,
            "execution.local_primary_enabled",
            {**mode, "accounts": accepted, "rejected": rejected},
            now=now,
        )
    return {"accepted": accepted, "rejected": rejected, "generation": generation}


def extend_account(engine, account_id, proof, *, source, renew_expired_secondary=False):
    """Grant one account under the existing local mode after verified ownership.

    This local administrative operation accepts evidence from the trusted cutover
    operator, never from a public request. It does not start or modify a task.
    """
    if not isinstance(source, str) or not source.strip() or len(source) > 500:
        raise ValueError("ExplicitLocalAccountInstructionRequired")
    if not isinstance(proof, dict) or proof.get("exclusive_local") is not True:
        raise ValueError("PriorOwnershipEvidenceRequired")
    observed_at = proof.get("observed_at")
    now = engine.clock()
    valid_until = proof.get("valid_until")
    if valid_until is not None and (
        type(valid_until) not in (int, float)
        or not math.isfinite(valid_until)
        or valid_until <= now
    ):
        raise ValueError("InvalidLocalGrantExpiry")
    if (
        type(observed_at) not in (int, float)
        or not math.isfinite(observed_at)
        or not 0 <= now - observed_at <= 120
        or not isinstance(proof.get("evidence_ref"), str)
        or not proof["evidence_ref"].strip()
    ):
        raise ValueError("PriorOwnershipEvidenceRequired")
    node = os.getenv("AP_NODE_ID", socket.gethostname())
    with engine.store.connect(write=True) as db:
        mode = state(db)
        store = db.execute("SELECT value FROM meta WHERE key='execution_store_id'").fetchone()
        if (
            mode.get("enabled") is not True
            or not mode.get("generation")
            or not store
            or not store[0]
            or mode.get("store_id") != store[0]
            or mode.get("node_id") != node
        ):
            raise ValueError("LocalPrimaryModeBindingInvalid")
        account = db.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
        if (
            not account
            or account["mode"] != "live"
            or not account["identity_hash"]
            or account["status"] != "healthy"
            or account["disabled"]
            or account["cooldown_until"] > now
        ):
            raise ValueError("AccountIdentityUnavailable")
        expected = {
            "account_id": account_id,
            "identity_hash": account["identity_hash"],
            "node_id": node,
            "store_id": store[0],
            "mode_generation": mode["generation"],
        }
        if any(proof.get(key) != value for key, value in expected.items()):
            raise ValueError("PriorOwnershipEvidenceMismatch")
        if db.execute(
            "SELECT 1 FROM accounts WHERE platform=? AND identity_hash=? AND id<>?",
            (account["platform"], account["identity_hash"], account_id),
        ).fetchone():
            raise ValueError("LocalPrimaryIdentityAliasRequiresReconciliation")
        prior = db.execute(
            "SELECT * FROM account_task_channels WHERE account_id=?", (account_id,)
        ).fetchone()
        if proof.get("prior_generation") != (prior["generation"] if prior else None) or proof.get(
            "prior_until"
        ) != (prior["until_at"] if prior else None):
            raise ValueError("PriorOwnershipEvidenceMismatch")
        rolling_source = None
        if prior and (prior["until_at"] > now or prior["state"] != "ready"):
            old = (
                _bound_grant(db, account_id)
                if renew_expired_secondary and account_id == site.account("x_secondary")
                else None
            )
            if (
                old
                and old.get("valid_until")
                and old["valid_until"] <= observed_at
                and _renewal_binding(db, old, prior, now) == "confirmed_local_rolling"
            ):
                from .task_channels import channel_binding

                rolling_source = channel_binding(db, account_id)["primary_grant_generation"]
            else:
                raise ValueError("PriorOwnershipStillActive")
        existing = db.execute(
            "SELECT value FROM meta WHERE key=?", ("local_primary_account:" + account_id,)
        ).fetchone()
        expired = None
        if existing:
            grant = valid(db, account_id)
            if grant:
                return {
                    "account_id": account_id,
                    "already_authorized": True,
                    "generation": grant["generation"],
                }
            expired = _bound_grant(db, account_id)
            if (
                not renew_expired_secondary
                or account_id != site.account("x_secondary")
                or not expired
                or expired.get("valid_until") is None
                or valid_until is None
                or not 0 < expired["valid_until"] <= observed_at <= now < valid_until <= now + 86400
                or _renewal_binding(db, expired, prior, now)
                not in ("unchanged", "completed_local_task", "confirmed_local_rolling")
            ):
                raise ValueError("LocalPrimaryPriorGrantChanged")
            if db.execute(
                "SELECT 1 FROM items i JOIN tasks t ON t.id=i.task_id WHERE i.account_id=? "
                "AND (t.state='active' OR i.status IN ('claimed','submitting')) LIMIT 1",
                (account_id,),
            ).fetchone():
                raise ValueError("LocalPrimaryAccountBusy")
        if db.execute(
            "SELECT 1 FROM account_blocks WHERE account_id=? AND state='active' "
            "AND (until_at IS NULL OR until_at>?)",
            (account_id, now),
        ).fetchone():
            raise ValueError("LocalPrimaryAccountBlocked")
        if db.execute(
            "SELECT 1 FROM attempts WHERE account_id=? AND finished_at IS NULL", (account_id,)
        ).fetchone():
            raise ValueError("AttemptStillRunning")
        from .meta_phone_unknown_ack import closed_phone_history

        unsettled = db.execute(
            "SELECT id,status FROM items WHERE account_id=? AND status IN "
            "('executing','unknown','scheduled')",
            (account_id,),
        ).fetchall()
        if any(
            row["status"] != "unknown" or not closed_phone_history(db, account, row["id"], now)
            for row in unsettled
        ):
            raise ValueError("LocalPrimaryOutcomeUnresolved")
        if (
            db.execute(
                "SELECT 1 FROM execution_jobs WHERE account_id=? AND state='leased' "
                "AND lease_until>?",
                (account_id, now),
            ).fetchone()
            or db.execute(
                "SELECT 1 FROM account_lanes WHERE account_id=? AND expires_at>?", (account_id, now)
            ).fetchone()
        ):
            raise ValueError("LocalPrimaryAccountBusy")
        if db.execute(
            "SELECT 1 FROM cloud_receipt_outbox r LEFT JOIN execution_jobs j ON j.id=r.job_id "
            "WHERE json_extract(r.lease,'$.account_id')=? OR j.account_id=? LIMIT 1",
            (account_id, account_id),
        ).fetchone():
            raise ValueError("PriorReceiptPending")
        grant = {
            key: account[key]
            for key in ("id", "platform", "mode", "backend_label", "identity_hash")
        }
        grant.update(
            node_id=node,
            store_id=store[0],
            generation=uuid.uuid4().hex,
            mode_generation=mode["generation"],
            granted_at=now,
            prior_generation=prior["generation"] if prior else None,
            prior_until=prior["until_at"] if prior else None,
            ownership_observed_at=observed_at,
            ownership_evidence_ref=proof["evidence_ref"],
        )
        if valid_until is not None:
            grant["valid_until"] = valid_until
        key = "local_primary_account:" + account_id
        if expired:
            if rolling_source:
                grant["rolling_source_generation"] = rolling_source
            grant.update(renewed_from=expired["generation"], expired_at=expired["valid_until"])
            if (
                db.execute(
                    "UPDATE meta SET value=? WHERE key=? AND value=?",
                    (canonical(grant), key, existing[0]),
                ).rowcount
                != 1
            ):
                raise ValueError("LocalPrimaryPriorGrantChanged")
        else:
            db.execute("INSERT INTO meta VALUES(?,?)", (key, canonical(grant)))
        Store.audit(
            db,
            "execution.local_primary_account_granted",
            {**grant, "source": source.strip(), "extended_existing_mode": True},
            now=now,
        )
    return {
        "account_id": account_id,
        "already_authorized": False,
        "generation": grant["generation"],
    }


def _target(value):
    text = str(value or "").strip().lower().rstrip("/")
    if text.startswith("@"):
        return "telegram:" + text[1:]
    if "://" in text:
        url = urlsplit(text)
        host = (url.hostname or "").removeprefix("www.")
        if host in {"t.me", "telegram.me"}:
            return "telegram:" + url.path.strip("/")
        return host + url.path.rstrip("/")
    return text


def uncertain_duplicate(db, account, payload, item_id):
    """Do not recreate the same uncertain action under a new task id."""
    for old in db.execute(
        "SELECT i.id,i.task_id,i.payload FROM items i JOIN accounts a ON a.id=i.account_id WHERE i.id<>? AND i.status IN ('unknown','executing') AND a.platform=? AND (a.id=? OR (? IS NOT NULL AND a.identity_hash=?))",
        (
            item_id,
            account["platform"],
            account["id"],
            account["identity_hash"],
            account["identity_hash"],
        ),
    ):
        try:
            prior = json.loads(old["payload"])
        except ValueError:
            continue
        if (
            _target(prior.get("target")) == _target(payload.get("target"))
            and prior.get("action") == payload.get("action")
            and str(prior.get("text", "")).strip() == str(payload.get("text", "")).strip()
        ):
            return {
                "reason": "interaction_history_unresolved_or_published",
                "blocked_by_item_id": old["id"],
                "blocked_by_task_id": old["task_id"],
            }
    return None

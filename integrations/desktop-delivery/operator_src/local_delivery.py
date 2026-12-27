"""A single explicit start for an immutable list of reviewed local rolling drafts."""

import json
import re
import time
import uuid

from continuation import isolated, put, value
from coordinator import tracked
from delivery_evidence import ensure_account, fingerprint, verify
from delivery_state import ENGINE, PENDING, advance
from delivery_time import bounds, eligible, iso
from local_channel import call
from ops_store import current, planning_window
from publisher import exact, handle, proposal
from review_queue import dump, epoch
from review_standard import check
from slot_inventory import inventory


class Stopped(ValueError):
    pass


def plan_scope(q):
    p = value(q, "plan", {})
    # The accounting day is not a delivery cutoff. Always respect an explicit one.
    _, deadline = bounds(p.get("preparation_window"))
    if (
        not p.get("active")
        or not p.get("generation")
        or current(q.db) != q.day
        or p["day"] != q.day
    ):
        raise Stopped("Inactive, expired or changed plan")
    return dict(
        engine=ENGINE,
        day=q.day,
        planning_start=planning_window(q.day)["start"],
        generation=p["generation"],
        window=p.get("preparation_window"),
        deadline=deadline,
        accounts=p["accounts"],
        brand=p.get("brand"),
    )


def source(q, item):
    row = q.db.execute("SELECT * FROM q WHERE root=?", (item["root"],)).fetchone()
    ref = q.db.execute("SELECT v FROM settings WHERE k=?", ("staged:" + item["root"],)).fetchone()
    if not row or not ref or not row["bound"]:
        raise ValueError("Missing original binding")
    binding = json.loads(ref[0])
    if binding.get("engine") != ENGINE:
        raise ValueError("Legacy binding is read-only")
    if binding.get("id") != item["task"] or binding.get("starts_at") or binding.get("until"):
        raise ValueError("Expected a named rolling draft")
    decision = json.loads(row["decision"])
    if (
        row["reader"] != item["account"]
        or row["platform"] != item["platform"]
        or row["brand"] != item["brand"]
        or row["state"] != decision.get("decision")
        or (row["state"], decision.get("kind"))
        not in {("drafts", "conversation"), ("qualified", "recommendation")}
    ):
        raise ValueError("Original editorial decision required")
    check(q, row, decision)
    return fingerprint([binding, row["url"], row["source"], row["decision"], row["evidence"]])


def validate_source(q, item):
    if (
        source(q, item) != item["source"]
        or value(q, "draft_hold:" + item["task"])
        or (value(q, "preflight:" + item["task"]) or {}).get("coordination_hold")
        or item["account"] in isolated(q)
    ):
        raise ValueError("Changed or held draft")
    h = proposal(q, item["root"], bound=True)
    if h["item"]["target"] != item["target"] or h["item"]["text"] != item["text"]:
        raise ValueError("Target or text changed")
    return h


def accounts_by_id(reply):
    return {a["id"]: a for a in reply["accounts"]}


def schedule(scope, *, starts_at=None, until=None, previous=None):
    """Only change batch timing. Frozen per-task deadlines and native quiet hours still apply."""
    limit = scope["window"] or {}
    base = previous or limit
    requested = {
        "starts_at": starts_at or base.get("starts_at"),
        "until": until or base.get("until"),
    }
    if not requested["starts_at"]:
        requested["starts_at"] = scope["planning_start"]
    start, end = bounds(requested)
    floor, ceiling = bounds(limit)
    if start < max(floor or 0, epoch(scope["planning_start"])):
        raise ValueError("Batch starts before original authorization")
    if ceiling is not None and (end is None or end > ceiling):
        raise ValueError("Native task deadline would be exceeded. No changes made")
    if eligible(time.time(), requested) is None:
        raise ValueError("No non-quiet time before deadline")
    return requested


def effective(packet, now):
    window = packet["schedule"]
    result = eligible(now, window)
    return dict(
        requested=window,
        next_eligible=iso(result[0]) if result else None,
        open_until_exclusive=iso(result[1]) if result else None,
        native_deadline=(packet["scope"]["window"] or {}).get("until"),
    )


async def preview(q, client, tasks, invoke=call, *, starts_at=None, until=None):
    """No writes to either queue, no browser reads, no permission to start."""
    scope = plan_scope(q)
    if not tasks or len(set(tasks)) != len(tasks):
        raise ValueError("Provide distinct original task IDs")
    rows = [row for row in tracked(q) if row["task"] in tasks]
    by_id = {row["task"]: row for row in rows}
    if set(by_id) != set(tasks) or len(rows) != len(tasks):
        raise ValueError("Unknown, duplicate or unbound task")
    accounts = accounts_by_id(await invoke(client, "list_accounts"))
    entries = []
    discussions = set()
    for tid in tasks:
        row = by_id[tid]
        a = accounts[row["account"]]
        r = row["receipt"]
        if (
            row["authorization"]
            or r.get("state") != "draft"
            or r["attempt"]
            or r["receipt"]
            or r["verified"]
            or r["account"] != a["id"]
            or r["brand"] != row["brand"]
            or r["root"] != row["target"]
            or row["platform"] not in ("x", "facebook", "instagram")
            or row["brand"] not in ("aurax", "nscandy")
            or scope["brand"] not in ("both", row["brand"])
            or a["id"] not in scope["accounts"]
            or not a.get("identity_hash")
            or a.get("outbound_block")
            or a.get("disabled")
            or a["platform"] != row["platform"]
            or {row["root"], row["target"]} & discussions
            or value(q, "draft_hold:" + tid)
            or (value(q, "preflight:" + tid) or {}).get("coordination_hold")
        ):
            raise ValueError("Not an eligible original draft: " + tid)
        discussions.update((row["root"], row["target"]))
        h = proposal(q, row["root"], bound=True)
        task = await invoke(client, "get_task", task_id=tid)
        if (
            task["id"] != tid
            or task.get("campaign_id")
            or task["items"][0]["id"] != r["item"]
            or task["progress"].get("attempted") != 0
            or task.get("manifest_hash") != r["manifest"]
        ):
            raise ValueError("Task or receipt changed: " + tid)
        entries.append(
            dict(
                task=tid,
                account=a["id"],
                identity=a["identity_hash"],
                root=row["root"],
                brand=row["brand"],
                platform=row["platform"],
                target=h["item"]["target"],
                text=h["item"]["text"],
                author=h["item"]["source_author_id"],
                item=r["item"],
                source=source(q, row),
                digest=exact(task, h),
                manifest=task.get("manifest_hash"),
            )
        )
    packet = dict(
        scope=scope, entries=entries, schedule=schedule(scope, starts_at=starts_at, until=until)
    )
    # Readiness is a snapshot, not part of the frozen grant. The worker must recheck it.
    now = time.time()
    timing = effective(packet, now)
    timing["accounts"] = {}
    for aid in dict.fromkeys(entry["account"] for entry in entries):
        account = accounts[aid]
        due = max(account.get("next_at") or 0, account.get("cooldown_until") or 0)
        available = eligible(now, packet["schedule"], account_due=due)
        local = account.get("local_dispatch") or {}
        issue = None
        if local.get("required") and local.get("registered") is not True:
            issue = "LocalPrimaryAccountNotAuthorized"
        elif not available:
            issue = "interval_after_deadline"
        timing["accounts"][aid] = dict(
            next_eligible=iso(available[0]) if available and not issue else None,
            open_until_exclusive=iso(available[1]) if available else None,
            issue=issue,
        )
    return dict(**packet, timing=timing, digest=fingerprint(packet), started=False)


def load_run(q, token):
    run = value(q, "delivery", {})
    if (
        not token
        or run.get("engine") != ENGINE
        or run.get("token") != token
        or run.get("state") != "running"
        or run["packet"]["scope"] != plan_scope(q)
        or fingerprint(run["packet"]) != run["digest"]
    ):
        raise Stopped("Delivery stopped or superseded")
    return run


def save(q, run):
    run["updated"] = time.time()
    put(q, "delivery", run)


def authorize(q, previewed, expected):
    packet = {k: previewed[k] for k in ("scope", "entries", "schedule")}
    if not expected or fingerprint(packet) != expected or not packet["entries"]:
        raise ValueError("Exact delivery preview required")
    with q.db:
        q.db.execute("BEGIN IMMEDIATE")
        previous = value(q, "delivery", {})
        if (
            previous.get("state") in ("running", "paused", "interrupted")
            or value(q, "delivery_used:" + expected)
            or packet["scope"] != plan_scope(q)
        ):
            raise ValueError("Already running, previously authorized or changed scope")
        schedule(packet["scope"], **packet["schedule"])
        states = {}
        for item in packet["entries"]:
            validate_source(q, item)
            if q.db.execute(
                "SELECT 1 FROM authorizations WHERE day=? AND task=?", (q.day, item["task"])
            ).fetchone():
                raise ValueError("Already started or uncertain")
            states[item["task"]] = dict(state="waiting")
        run = dict(
            engine=ENGINE,
            batch_id=expected,
            execution=uuid.uuid4().hex,
            revision=0,
            packet=packet,
            digest=expected,
            token=uuid.uuid4().hex,
            state="running",
            started=time.time(),
            tasks=states,
            pid=None,
        )
        put(q, "delivery_used:" + expected, dict(packet=packet, started=run["started"]))
        save(q, run)
        q.log("*", "delivery_authorized", expected, dump(list(states)))
        return run["token"]


def status(q):
    run = value(q, "delivery", {})
    if not run:
        return dict(state="idle")
    result = {
        k: run.get(k) for k in ("digest", "state", "started", "updated", "pid", "reason", "tasks")
    }
    result["day"] = q.day
    result["engine"] = run.get("engine", "legacy_read_only")
    if run.get("engine") == ENGINE:
        result["timing"] = effective(run["packet"], time.time())
        result["revision"] = run["revision"]
        result["batch_id"] = run["batch_id"]
        result["accounts"] = {}
        for entry in run["packet"]["entries"]:
            info = run["tasks"][entry["task"]]
            lane = result["accounts"].setdefault(entry["account"], dict(counts={}))
            counts = lane["counts"]
            counts[info["state"]] = counts.get(info["state"], 0) + 1
            if info["state"] in PENDING and "next_task" not in lane:
                lane.update(next_task=entry["task"], reason=info.get("reason"))
                slot = eligible(time.time(), run["packet"]["schedule"], account_due=info.get("due"))
                lane["next_eligible"] = (
                    iso(slot[0])
                    if slot and run["state"] == "running" and info["state"] != "receipt_only"
                    else None
                )
    result["counts"] = {}
    for entry in run["tasks"].values():
        k = entry["state"]
        result["counts"][k] = result["counts"].get(k, 0) + 1
    result["receipt_only"] = [
        tid for tid, entry in run["tasks"].items() if entry["state"] in ("receipt_only", "unknown")
    ]
    if result["state"] == "running":
        try:
            load_run(q, run["token"])
        except Stopped as exc:
            result.update(state="suspended", reason=str(exc))
        else:
            if run.get("pid"):
                import psutil

                if not psutil.pid_exists(run["pid"]):
                    result.update(
                        state="interrupted", reason="worker_exited", recovery_required=True
                    )
    if result["state"] != "running":
        for lane in result.get("accounts", {}).values():
            lane["next_eligible"] = None
    return result


def stop(q, digest, *, token=None, reason="explicit_stop", state="stopped"):
    with q.db:
        q.db.execute("BEGIN IMMEDIATE")
        run = value(q, "delivery", {})
        if not digest or run.get("digest") != digest or token and run.get("token") != token:
            raise Stopped("Different delivery")
        if run["state"] == "running" or (
            state == "stopped" and run["state"] in ("paused", "interrupted")
        ):
            advance(run, state)
            if state in {"paused", "interrupted"}:
                for task, detail in run["tasks"].items():
                    if detail["state"] == "checking":
                        advance(run, "waiting", task, reason="fresh_preflight_required")
            run["reason"] = reason
            save(q, run)
            q.log("*", "delivery_" + state, digest, reason)
    return status(q)


def mark(q, token, item, state, **info):
    with q.db:
        q.db.execute("BEGIN IMMEDIATE")
        run = load_run(q, token)
        tid = item["task"]
        advance(run, state, tid, **info)
        save(q, run)
        q.log(item["root"], "delivery_" + state, tid, dump(info))


def guard(q, delivery, task, account, proof, slot):
    """Inside publisher's intent transaction. Never writes a human attestation."""
    token, item, started, signature, manifest, ig_review, revision = delivery
    run = load_run(q, token)
    tid = item["task"]
    if (
        item not in run["packet"]["entries"]
        or run["tasks"][tid]["state"] != "checking"
        or revision != run["revision"]
        or proof.get("generation") != run["packet"]["scope"]["generation"]
        or signature != proof.get("signature")
        or task["id"] != tid
        or not re.fullmatch("[0-9a-f]{64}", manifest)
        or task.get("manifest_hash") != manifest
        or item["manifest"]
        and item["manifest"] != manifest
        or inventory(q, item["account"], slot)["next_task"] != tid
    ):
        raise ValueError("Changed or inactive delivery")
    if exact(task, validate_source(q, item)) != item["digest"]:
        raise ValueError("Changed payload")
    now = time.time()
    available = eligible(now, run["packet"]["schedule"])
    if not available or available[0] > now:
        raise ValueError("Outside authorized schedule")
    ensure_account(account, item)
    evidence = verify(q, item, proof, started)
    if item["platform"] == "instagram":
        if (
            not ig_review
            or ig_review.get("item_id") != item["item"]
            or ig_review.get("read_id") != proof["detail"]["observation"]["read_id"]
            or ig_review.get("expires_at", 0) <= time.time()
        ):
            raise ValueError("Instagram review missing or expired")
    advance(run, "receipt_only", tid, intent=True, manifest=manifest, evidence=evidence)
    save(q, run)
    q.log(
        item["root"],
        "delivery_intent",
        tid,
        dump(dict(batch=run["digest"], manifest=manifest, evidence=evidence)),
    )


async def dispatch(q, client, token, item, invoke=call, reader=None):
    tid = item["task"]
    revision = load_run(q, token)["revision"]
    mark(q, token, item, "checking")
    started = time.time()
    h = validate_source(q, item)
    args = dict(task_id=tid, root=item["root"], expected=item["digest"], invoke=invoke)
    observed = await handle(
        q, client, "preflight", **args, **({"reader": reader} if reader else {})
    )
    load_run(q, token)
    proof = value(q, "preflight:" + tid)
    if not proof or proof.get("signature") != observed["signature"]:
        raise ValueError("Preflight changed")
    evidence = verify(q, item, proof, started)
    a = accounts_by_id(await invoke(client, "list_accounts"))[item["account"]]
    ensure_account(a, item)
    load_run(q, token)
    ig_review = None
    if item["platform"] == "instagram":
        note = (
            "Local check for explicitly authorized reviewed draft "
            + tid
            + ". Same author, post and visible discussion ("
            + evidence["discussion"]
            + "), verified comment editor. Final submit guard still required."
        )
        ig_review = await invoke(
            client,
            "record_instagram_outbound_review",
            item_id=item["item"],
            read_id=proof["detail"]["observation"]["read_id"],
            note=note,
        )
    load_run(q, token)
    frozen = await invoke(client, "prepare_task", task_id=tid)
    if (
        frozen.get("id") != tid
        or exact(frozen, h) != item["digest"]
        or not frozen.get("manifest_hash")
        or frozen.get("desktop_identity_checks")
    ):
        raise ValueError("Frozen task or identity needs review")
    delivery = (
        token,
        item,
        started,
        observed["signature"],
        frozen["manifest_hash"],
        ig_review,
        revision,
    )
    return await handle(q, client, "start", **args, delivery=delivery)


def retime(q, digest, *, starts_at=None, until=None):
    """Explicit compare-and-swap of timing only. Cannot edit a submitted task or revive a stop."""
    with q.db:
        q.db.execute("BEGIN IMMEDIATE")
        run = value(q, "delivery", {})
        if (
            not digest
            or run.get("digest") != digest
            or run.get("engine") != ENGINE
            or run.get("state") not in ("running", "paused", "interrupted")
            or not (starts_at or until)
        ):
            raise Stopped("No matching editable batch")
        packet = run["packet"]
        if fingerprint(packet) != digest or packet["scope"] != plan_scope(q):
            raise Stopped("Scope or authorization changed")
        if any(t["state"] == "checking" for t in run["tasks"].values()):
            raise Stopped("Preflight in progress. Retry after the current check")
        old = packet["schedule"]
        new = schedule(packet["scope"], starts_at=starts_at, until=until, previous=old)
        if old == new:
            raise ValueError("Schedule is unchanged")
        packet["schedule"] = new
        packet["revision"] = run["revision"] = run["revision"] + 1
        run["digest"] = fingerprint(packet)
        put(q, "delivery_used:" + run["digest"], dict(packet=packet, started=run["started"]))
        for entry in run["tasks"].values():
            if entry["state"] == "waiting" and entry.get("reason") == "window":
                entry.pop("due", None)
        save(q, run)
        q.log(
            "*", "delivery_retimed", digest, dump(dict(before=old, after=new, digest=run["digest"]))
        )
    return status(q)

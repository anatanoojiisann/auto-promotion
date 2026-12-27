"""Review-to-task handoff. Never invoked by the research worker."""

import hashlib
import json
import re
import time
from datetime import datetime, timezone

from capabilities import validate_route
from continuation import isolated, value
from delivery_state import ENGINE
from evidence_flow import group_ok
from local_channel import call
from preflight import check
from read_public import read_one
from review_queue import X_BRAND, dump, epoch, key, ready
from round_scope import account_goal, board_args
from slot_inventory import can_prepare, check_start, inventory, note_failure, windows


def record(q, task):
    """Keep local receipt evidence. Unknowns and earlier positive receipts cannot become unsent."""
    rows = []
    for item in task["items"]:
        payload = item["payload"]
        result = item.get("result") or {}
        state = item["status"] if item["status"] != "not_attempted" else task["state"]
        reference = result.get("external_reference") or item.get("external_reference")
        rows.append(
            (
                q.day,
                task["id"],
                item["id"],
                item["account_id"],
                key(payload["target"]),
                task["policy"]["project_id"],
                state,
                item.get("attempt_id"),
                reference,
                int(bool(result.get("verified"))),
                task.get("updated_at") or time.time(),
                task.get("manifest_hash"),
            )
        )
    with q.db as db:
        db.executemany(
            """INSERT INTO task_receipts VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(day,task,item) DO UPDATE SET state=excluded.state,attempt=excluded.attempt,
            receipt=excluded.receipt,verified=excluded.verified,observed=excluded.observed,manifest=excluded.manifest
            WHERE excluded.observed>=task_receipts.observed AND task_receipts.state!='confirmed'
            AND (task_receipts.state!='unknown' OR excluded.state='confirmed')""",
            rows,
        )
        if rows and all(r[6] == "confirmed" and r[9] for r in rows):
            db.execute(
                "UPDATE authorizations SET state='confirmed' WHERE day=? AND task=?",
                (q.day, task["id"]),
            )
    return dict(task=task["id"], state=task["state"], items=len(rows))


def proposal(q, root, *, bound=False):
    r = q.db.execute("SELECT * FROM q WHERE root=?", (root,)).fetchone()
    if (
        not r
        or bool(r["bound"]) != bound
        or r["state"] not in ("drafts", "qualified")
        or not r["decision"]
    ):
        raise ValueError("Expected one reviewed, correctly bound discussion")
    d = json.loads(r["decision"])
    aid = r["reader"]
    if (
        aid in isolated(q)
        or aid != d.get("account_id")
        or d.get("brand") != r["brand"]
        or d.get("root") != root
        or d.get("url") != r["url"]
        or not d.get("author")
        or not all(
            d.get(k) is True
            for k in (
                "checked_permissions",
                "checked_original",
                "checked_dedup",
                "eligible",
                "voice_reviewed",
            )
        )
        or (aid == X_BRAND and r["brand"] != "aurax")
        or not q.reach_meta(root)
    ):
        raise ValueError("Account, author or review needs verification")
    if not group_ok(q, aid, r["url"]):
        raise ValueError("Review group access")
    q.check_review_time(d, r["published"])
    issue = windows(q, d, epoch(d["published_at"]), time.time())["delivery_issue"]
    if issue:
        raise ValueError("Delivery window: " + issue)
    saved_window = value(q, "plan", {}).get("preparation_window", {})
    rolling_stop = saved_window.get("until")
    if rolling_stop and time.time() >= epoch(rolling_stop):
        raise ValueError("Deadline elapsed")
    policy = dict(
        project_id=r["brand"],
        promotion_track="high_relevance",
        execution_channel="local",
        execution_channel_source="Explicit local operations handoff",
        execution_method="browser",
        pacing_scope="account",
        public_only=True,
        timezone="Asia/Shanghai",
        daily_limit=account_goal(value(q, "plan", {}), aid),
        languages=[d.get("language") or "en"],
        interaction_interval_seconds=[1200, 4200],
        starts_at=datetime.fromtimestamp(time.time(), timezone.utc).isoformat(),
        ends_at=rolling_stop or "2099-12-31T00:00:00+00:00",
    )
    item = dict(
        account_id=aid,
        action="reply" if r["platform"] == "x" else "comment",
        target=r["url"].replace("/reel/", "/p/") if r["platform"] == "instagram" else r["url"],
        text=d["draft"],
        source_author_id=d["author"].lstrip("@"),
    )
    return dict(root=root, platform=r["platform"], account_ids=[aid], policy=policy, item=item)


def exact(task, handoff, *, paused_manifest=None):
    p = task["policy"]
    wanted = handoff["policy"]
    (item,) = task["items"]
    payload = item["payload"]
    pause = task.get("progress", {}).get("pause", {})
    reviewable_pause = (
        isinstance(paused_manifest, str)
        and re.fullmatch(r"[0-9a-f]{64}", paused_manifest) is not None
        and task.get("manifest_hash") == paused_manifest
        and task["state"] == "paused"
        and pause.get("reason") == "maintenance"
        and pause.get("previous_state") == "active"
        and task.get("progress", {}).get("attempted") == 0
    )
    if (
        (task["state"] != "draft" and not reviewable_pause)
        or task["account_ids"] != handoff["account_ids"]
        or task.get("mode") != "live"
        or item.get("status") != "not_attempted"
        or item.get("account_id") != handoff["account_ids"][0]
        or payload.get("execution_mode", "automatic") != "automatic"
        or payload.get("platform", handoff["platform"]) != handoff["platform"]
        or item.get("attempt_id")
        or item.get("external_reference")
        or item.get("claimed_at")
        or payload.get("media")
        or payload.get("target_owned")
        or any(
            p.get(k) != wanted[k]
            for k in (
                "project_id",
                "execution_channel",
                "execution_method",
                "pacing_scope",
                "interaction_interval_seconds",
                "public_only",
            )
        )
        or any(
            payload.get(k) != v
            for k, v in handoff["item"].items()
            if k not in ("source_author_id", "scheduled_at")
        )
        or (payload.get("source_author_id") or "").lstrip("@").casefold()
        != handoff["item"]["source_author_id"].casefold()
    ):
        raise ValueError("Changed task, account, payload or attempt")
    if "scheduled_at" in handoff["item"] or any(
        v for k, v in p.items() if k.endswith("_override_until")
    ):
        raise ValueError("Dated handoffs are read-only")
    # The native service fills scheduled_at even when the caller supplied no fixed schedule.
    if payload.get("scheduled_at") and not epoch(p["starts_at"]) <= epoch(
        payload["scheduled_at"]
    ) < epoch(p["ends_at"]):
        raise ValueError("Generated time outside policy")
    if not p.get("local_" + p["project_id"] + "_rolling"):
        raise ValueError("Missing rolling policy")
    elif wanted["ends_at"] != "2099-12-31T00:00:00+00:00":
        end = epoch(wanted["ends_at"])
        earliest = task.get("progress", {}).get("earliest_execution_at")
        if (
            time.time() >= end
            or epoch(p["ends_at"]) != end
            or task.get("progress", {}).get("deadline") != end
            or not isinstance(earliest, (int, float))
            or earliest >= end
            or epoch(p["starts_at"]) > item.get("due_at", 0)
        ):
            raise ValueError("Rolling deadline not enforced")
    return hashlib.sha256(
        dump([task["id"], task["policy_hash"], item["payload_hash"], item["id"]]).encode()
    ).hexdigest()


def exact_for_review(q, task, handoff, expected):
    """Review a maintenance-paused original only against its recorded start and manifest."""
    if task.get("state") != "paused":
        return exact(task, handoff)
    auth = q.db.execute(
        "SELECT manifest,state FROM authorizations WHERE day=? AND task=?", (q.day, task["id"])
    ).fetchone()
    rows = q.db.execute(
        "SELECT item,account,root,state,attempt,receipt,verified,manifest FROM task_receipts "
        "WHERE day=? AND task=?",
        (q.day, task["id"]),
    ).fetchall()
    if (
        not auth
        or auth["state"] != "started"
        or auth["manifest"] != expected
        or len(rows) != 1
        or len(task.get("items", [])) != 1
        or rows[0]["item"] != task["items"][0]["id"]
        or rows[0]["account"] != handoff["account_ids"][0]
        or rows[0]["root"] != handoff["root"]
        or rows[0]["state"] != "paused"
        or rows[0]["attempt"]
        or rows[0]["receipt"]
        or rows[0]["verified"]
    ):
        raise ValueError("Paused original lacks its recorded start or frozen manifest")
    return exact(task, handoff, paused_manifest=rows[0]["manifest"])


async def handle(
    q,
    client,
    op,
    *,
    task_id=None,
    root=None,
    until=None,
    starts_at=None,
    expected=None,
    invoke=call,
    review=None,
    reader=read_one,
    decision_hash=None,
    draft_generation=None,
    queue_draft=False,
    public_reader=None,
    delivery=None,
):
    """Only the exact delivery grant may cross the intent boundary."""
    if (op == "start") != (delivery is not None) or (delivery and review is not None):
        raise ValueError("Use delivery-preview and delivery-start with the exact task list")
    if starts_at or until:
        raise ValueError("Only the batch may specify a time")
    if queue_draft and (op != "stage" or not draft_generation or not decision_hash):
        raise ValueError("Expected an exact reviewed rolling draft")
    if op == "receipt":
        task = await invoke(client, "get_task", task_id=task_id)
        return record(q, task)
    tracking = "staged:" + root
    saved = q.db.execute("SELECT v FROM settings WHERE k=?", (tracking,)).fetchone()
    if op == "stage" and saved:
        raise ValueError("Already reserved. Reconcile original task only")
    if op != "stage":
        if not saved:
            raise ValueError("No recorded handoff")
        ref = json.loads(saved[0])
        if not task_id or ref.get("id") != task_id:
            raise ValueError("Original task required")
        if ref.get("until") or ref.get("starts_at") or ref.get("engine") != ENGINE:
            raise ValueError("Legacy tasks are read-only")

    def check_decision():
        if draft_generation is not None:
            plan = value(q, "plan", {})
            if (
                op != "stage"
                or not decision_hash
                or not plan.get("active")
                or plan.get("generation") != draft_generation
            ):
                raise ValueError("Draft approval expired after plan change")
        if decision_hash is not None:
            current = q.db.execute(
                "SELECT decision FROM q WHERE root=? AND bound=0", (root,)
            ).fetchone()
            if (
                op != "stage"
                or not current
                or not current[0]
                or hashlib.sha256(current[0].encode()).hexdigest() != decision_hash
            ):
                raise ValueError("Reviewed draft changed")

    check_decision()
    h = proposal(q, root, bound=op != "stage")
    window = value(q, "plan", {}).get("preparation_window", {})
    if op == "stage" and not value(q, "plan", {}).get("active"):
        raise ValueError("Research paused")
    if op == "repair-empty":
        import re

        task = await invoke(client, "get_task", task_id=task_id)
        old = h["item"]["text"]
        text = (review or {}).get("text")
        if (
            not isinstance(text, str)
            or not text.strip()
            or len(text) > 1000
            or (review or {}).get("old_text") != old
            or (review or {}).get("reason") != "contextual_rewrite_after_style_rejection"
            or task["state"] != "draft"
            or task.get("items")
            or task.get("manifest_hash")
            or task.get("account_ids") != h["account_ids"]
            or task.get("policy", {}).get("project_id") != h["policy"]["project_id"]
            or task.get("progress", {}).get("attempted") != 0
            or re.search(r"https?://|www\.", text, re.I)
            or not re.search(r"\baura\s*x\b", text, re.I)
            or not re.search(r"\b(?:i['’]m|i am|we|our)\b", text, re.I)
        ):
            raise ValueError(
                "Empty original draft, reviewed wording and transparent affiliation required"
            )
        # Record the exact correction before handing it back to the native style checker.
        # A failed or unknown set leaves the original task bound and cannot start it.
        with q.db:
            q.db.execute("BEGIN IMMEDIATE")
            row = q.db.execute(
                "SELECT decision FROM q WHERE root=? AND bound=1", (root,)
            ).fetchone()
            decision = json.loads(row[0]) if row else {}
            if decision.get("draft") != old:
                raise ValueError("Reviewed wording changed")
            decision["draft"] = text
            q.db.execute("UPDATE q SET decision=? WHERE root=?", (dump(decision), root))
            q.log(
                root,
                "draft_correction",
                "contextual rewrite of empty original task",
                dump(dict(task=task_id, before=old, after=text)),
            )
        h["item"]["text"] = text
        await invoke(client, "set_task_items", task_id=task_id, items=[h["item"]])
        task = await invoke(client, "get_task", task_id=task_id)
        digest = exact(task, h)
        record(q, task)
        return dict(
            task=task_id, root=root, digest=digest, item=h["item"], review_before_start=True
        )
    aid = h["account_ids"][0]
    accounts = (await invoke(client, "list_accounts"))["accounts"]
    a = next((r for r in accounts if r["id"] == aid), None)
    if (
        h["platform"] != "x"
        and op in ("stage", "preflight")
        and not (
            queue_draft and value(q, "board", {}).get("accounts", {}).get(aid, {}).get("queued")
        )
        and not ready(a, time.time())
        and ready(a, time.time(), public_read=True)
    ):
        from meta_refresh import caption_for_plan, refresh

        async def reload_account(owner):
            rows = (await invoke(client, "list_accounts"))["accounts"]
            return next((r for r in rows if r["id"] == owner), None)

        target = h["item"]["target"]

        async def caption(url, obs):
            return await caption_for_plan(
                q,
                reader,
                url,
                obs,
                lambda: invoke(client, "daily_promotion_board", **board_args(q)),
            )

        a, fresh_observation = await refresh(
            a, target, reload_account, reader=reader, caption=caption
        )
        if op == "preflight":
            original_reader = reader

            async def reader(platform, owner, url, **kwargs):
                if (platform, owner, url) == (h["platform"], aid, target):
                    return fresh_observation
                return await original_reader(platform, owner, url, **kwargs)

    if (
        not ready(a, time.time())
        or a.get("mode") != "live"
        or a.get("writable") is not True
        or a.get("platform") != h["platform"]
    ):
        raise ValueError("Account not ready")
    if h["item"]["action"] not in a.get("automatic_actions", []):
        raise ValueError("Account action not enabled")
    release = await invoke(client, "local_release_status")
    if (
        release["release"]["phase"] != "idle"
        or release["loaded_release"] != release["release"]["active"]
    ):
        raise ValueError("LocalReleaseMismatch")
    routes = await invoke(client, "promotion_readiness")
    validate_route(routes, aid, h["platform"], h["policy"]["project_id"])
    if (
        op == "stage"
        and window.get("until")
        and not routes["new_comment_defaults"].get("bounded_rolling")
    ):
        raise ValueError("Service lacks bounded rolling support")
    if h["policy"]["project_id"] == "aurax":
        await invoke(client, "get_aurax_promotion_policy", platform=h["platform"])
    if op in ("stage", "start"):
        board = await invoke(client, "daily_promotion_board", **board_args(q))
        slot = next(r for r in board["accounts"] if r["account"] == aid)
        stock = inventory(q, aid, slot)
        if stock["reserved"] >= stock["limit"] or (op == "stage" and not stock["missing"]):
            raise ValueError("Daily account goal already reserved")
        buffering = queue_draft and stock["can_buffer_behind_active"]
        if decision_hash and (
            (not queue_draft and not can_prepare(stock))
            or stock["unnamed_drafts"]
            or (slot.get("queued") and not buffering)
            or slot.get("paused")
        ):
            raise ValueError("Recheck existing task before preparing another first draft")
        if board.get("day") != q.day or slot["unknown"]:
            raise ValueError("Check day or unresolved receipts")
    if op == "stage":
        keys = list({root, key(h["item"]["target"])})
        if (await invoke(client, "promotion_discussion_bindings", keys=keys))["bound"]:
            q.bind(keys)
            raise ValueError("Already bound")
        with q.db:
            q.db.execute("BEGIN IMMEDIATE")
            check_decision()
            latest = inventory(q, aid, slot)
            if (
                not latest["missing"]
                or latest["unresolved_handoff"]
                or (
                    latest["pending_start"]
                    and not (queue_draft and latest["can_buffer_behind_active"])
                )
                or slot.get("paused")
                or (decision_hash and latest["unnamed_drafts"])
                or (decision_hash and not queue_draft and not can_prepare(latest))
            ):
                raise ValueError("Account handoff changed or already reserved")
            if draft_generation is not None:
                from ops_store import current
                from preparation import prepare

                eligible = prepare(q, queue_drafts=queue_draft)
                if current(q.db) != q.day or not any(
                    item["root"] == root
                    and item["account"] == aid
                    and item["decision_hash"] == decision_hash
                    for item in eligible["ordered" if queue_draft else "heads"]
                ):
                    raise ValueError("Rolling draft changed or account not eligible")
            q.db.execute(
                "INSERT INTO settings VALUES(?,?)",
                (tracking, dump(dict(state="creating", generation=draft_generation))),
            )
        task = await invoke(
            client,
            "create_task",
            name=("Reviewed " + q.day + " " + root[:55]),
            account_ids=[aid],
            policy=h["policy"],
        )
        task_id = task["id"]
        with q.db:
            q.db.execute(
                "UPDATE settings SET v=? WHERE k=?",
                (dump(dict(id=task_id, engine=ENGINE, generation=draft_generation)), tracking),
            )
        q.bind(keys)
        await invoke(client, "set_task_items", task_id=task_id, items=[h["item"]])
    task = await invoke(client, "get_task", task_id=task_id)
    digest = (
        exact_for_review(q, task, h, expected) if op in ("preflight", "attest") else exact(task, h)
    )
    if op == "stage" and value(q, "plan", {}).get("carry_round"):
        with q.db:
            q.db.execute(
                "UPDATE settings SET v=json_set(v,'$.item_id',?) WHERE k=? AND json_extract(v,'$.id')=?",
                (task["items"][0]["id"], tracking, task_id),
            )
    record(q, task)
    if op in ("stage", "preview"):
        return dict(
            task=task_id,
            digest=digest,
            root=root,
            review_before_start=True,
            policy=task["policy"],
            item=h["item"],
        )
    if op in ("preflight", "attest"):
        if digest != expected or (op == "attest" and not isinstance(review, dict)):
            raise ValueError("Check task and evidence")
        try:
            return await check(
                q,
                client,
                invoke,
                task,
                h,
                digest,
                review if op == "attest" else None,
                reader,
                **({"public_reader": public_reader} if public_reader else {}),
            )
        except (ValueError, RuntimeError, TimeoutError, BaseExceptionGroup) as exc:
            if op == "preflight" and task["state"] == "draft":
                from review_queue import read_error

                issue = str(exc)[:240] if isinstance(exc, ValueError) else read_error(exc)
                note_failure(q, root, task_id, digest, issue)
            raise
    if op != "start" or digest != expected:
        raise ValueError("Review the exact task before start")
    # The task-level manifest is still checked by the local channel when it exists.
    if task.get("account_ids") != [aid] or not a.get("writable"):
        raise ValueError("Recheck account")
    with q.db as db:
        db.execute("BEGIN IMMEDIATE")
        # Preserve the original unique-key rejection for a replay of this task.
        # A different task must pass the account limit inside this writer lock.
        if not db.execute(
            "SELECT 1 FROM authorizations WHERE day=? AND task=?", (q.day, task_id)
        ).fetchone():
            check_start(q, aid, slot, task_id)
        approved = value(q, "preflight:" + task_id, {})
        from local_delivery import guard

        guard(q, delivery, task, a, approved, slot)
        if (
            approved.get("digest") != expected
            or approved.get("coordination_hold")
            or approved.get("expires", 0) <= time.time()
            or aid in isolated(q)
            or not group_ok(q, aid, h["item"]["target"])
        ):
            raise ValueError("Missing or expired preflight")
        db.execute(
            "INSERT INTO authorizations VALUES(?,?,?,?,?)",
            (q.day, task_id, digest, time.time(), "receipt_required"),
        )
    # A transport error or a negative response never clears the committed intent.
    result = await invoke(
        client, "start_task", task_id=task_id, expected_manifest_hash=task.get("manifest_hash")
    )
    if result.get("started") is False:
        return result
    with q.db:
        q.db.execute(
            "UPDATE authorizations SET state='started' WHERE day=? AND task=?", (q.day, task_id)
        )
    return record(q, await invoke(client, "get_task", task_id=task_id))

"""Local batch runner. Only delivery-start creates authority. No research watch hooks."""

import asyncio
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

from continuation import isolated, value
from delivery_state import ENGINE, PENDING, advance
from delivery_time import eligible
from local_channel import call, session
from local_delivery import (
    Stopped,
    accounts_by_id,
    authorize,
    dispatch,
    load_run,
    mark,
    plan_scope,
    preview,
    retime,
    save,
    status,
    stop,
)
from publisher import record
from review_queue import critical_read_issue, read_error
from round_scope import board_args
from slot_inventory import inventory, note_failure


def failure(exc):
    if isinstance(exc, (ValueError, KeyError)):
        return str(exc)[:200]
    return read_error(exc)[:200] or type(exc).__name__


async def account_ready(q, client, token, item, a, invoke):
    """Request fresh evidence only from an enrolled, online Meta observer."""
    if a.get("identity_hash") != item["identity"] or a.get("platform") != item["platform"]:
        raise Stopped("AccountIdentityMismatch")
    identity = a.get("local_identity") or {}
    if (
        item["platform"] not in ("facebook", "instagram")
        or not identity.get("paired")
        or not identity.get("observer_online")
        or identity.get("state") != "awaiting_check"
    ):
        return a
    load_run(q, token)
    request = await invoke(client, "request_local_account_identity", account_id=a["id"])
    if request.get("account_id") != a["id"]:
        raise Stopped("ReaderAccountMismatch")
    for delay in (0, 2, 4, 8):
        if delay:
            await asyncio.sleep(delay)
        load_run(q, token)
        latest = accounts_by_id(await invoke(client, "list_accounts"))[a["id"]]
        if latest.get("identity_hash") != item["identity"]:
            raise Stopped("AccountIdentityMismatch")
        if latest.get("disabled") or latest.get("outbound_block") or latest.get("writable"):
            break
    return latest


async def receipt(q, client, token, item, invoke):
    """After a durable intent, even a timeout is resolved by reads of this task only."""
    tid = item["task"]
    entry = load_run(q, token)["tasks"][tid]
    if entry["state"] != "receipt_only":
        raise Stopped("No matching receipt request")
    task = await invoke(client, "get_task", task_id=tid)
    (row,) = task["items"]
    payload = row["payload"]
    if (
        task["id"] != tid
        or row["id"] != item["item"]
        or row["account_id"] != item["account"]
        or task.get("manifest_hash") != entry["manifest"]
        or payload["target"] != item["target"]
        or payload["text"] != item["text"]
        or task["policy"]["project_id"] != item["brand"]
    ):
        mark(
            q,
            token,
            item,
            "unknown",
            reason="Changed receipt binding. Verify the original task only",
        )
        return
    record(q, task)
    result = row.get("result") or {}
    ref = result.get("external_reference") or row.get("external_reference")
    outcome = row["status"]
    if outcome == "confirmed" and result.get("verified") is True and ref and row.get("attempt_id"):
        mark(q, token, item, "confirmed", receipt=ref)
    elif (
        item["platform"] == "facebook"
        and outcome == "unknown"
        and row.get("attempt_id")
        and result.get("platform_status") == "pending_admin_approval"
        and result.get("reason") == "MetaBrowserPendingGroupApproval"
    ):
        mark(q, token, item, "pending_admin_approval", reason="Original retained for moderation")
    elif outcome in ("unknown", "confirmed") or task["state"] == "draft":
        mark(q, token, item, "unknown", reason="Check original receipt only")
    elif task["state"] in ("paused", "completed", "cancelled") or outcome == "failed_known":
        mark(q, token, item, "blocked", reason=result.get("reason") or outcome)
    # For active/queued tasks keep receipt_only, never start them a second time.


async def step(q, client, token, *, invoke=call, reader=None, account=None):
    """Process at most one item per account. Other accounts survive an individual hold."""
    run = load_run(q, token)
    entries = run["packet"]["entries"]
    owners = list(dict.fromkeys(i["account"] for i in entries))
    for aid in owners:
        if account is not None and account != aid:
            continue
        run = load_run(q, token)
        items = [i for i in entries if i["account"] == aid]
        states = run["tasks"]
        waiting = [i for i in items if states[i["task"]]["state"] in PENDING]
        if not waiting:
            continue
        pending = next((i for i in waiting if states[i["task"]]["state"] == "receipt_only"), None)
        if pending:
            try:
                await receipt(q, client, token, pending, invoke)
            except Stopped:
                raise
            except Exception as exc:
                # A failed read cannot become a retry. Retain the manifest for a later poll.
                old = states[pending["task"]]
                mark(
                    q, token, pending, "receipt_only", manifest=old["manifest"], reason=failure(exc)
                )
            continue
        if any(states[i["task"]]["state"] in {"unknown", "blocked"} for i in items):
            for i in waiting:
                mark(
                    q, token, i, "blocked", reason="Resolve original account receipt or block first"
                )
            continue
        now = time.time()
        window = run["packet"]["schedule"]
        ready = eligible(now, window)
        if not ready:
            for i in waiting:
                mark(q, token, i, "held", reason="deadline")
            continue
        if ready[0] > now:
            for i in waiting:
                mark(q, token, i, "waiting", reason="window", due=ready[0])
            continue
        if all(
            states[i["task"]].get("reason") == "account_interval"
            and states[i["task"]].get("due", 0) > now
            and eligible(now, window, account_due=states[i["task"]]["due"])
            for i in waiting
        ):
            continue
        a = accounts_by_id(await invoke(client, "list_accounts")).get(aid)
        if not a or a.get("disabled") or a.get("outbound_block") or aid in isolated(q):
            for i in waiting:
                mark(q, token, i, "blocked", reason="Account unavailable or restricted")
            continue
        due = max(a.get("next_at") or 0, a.get("cooldown_until") or 0)
        if due > time.time():
            opening = eligible(time.time(), window, account_due=due)
            for i in waiting:
                if opening:
                    mark(q, token, i, "waiting", reason="account_interval", due=due)
                else:
                    mark(q, token, i, "held", reason="interval_after_deadline")
            continue
        dispatch_status = a.get("local_dispatch") or {}
        if dispatch_status.get("required") and dispatch_status.get("registered") is not True:
            for i in waiting:
                mark(q, token, i, "blocked", reason="LocalPrimaryAccountNotAuthorized")
            continue
        a = await account_ready(q, client, token, waiting[0], a, invoke)
        if a.get("disabled") or a.get("outbound_block"):
            for i in waiting:
                mark(q, token, i, "blocked", reason="Account unavailable or restricted")
            continue
        board = await invoke(client, "daily_promotion_board", **board_args(q))
        if board.get("day") != q.day:
            raise Stopped("Wrong board date")
        slot = next(s for s in board["accounts"] if s["account"] == aid)
        stock = inventory(q, aid, slot)
        held = {row["task"]: row["reason"] for row in stock["held_tasks"]}
        for i in waiting:
            if i["task"] in held:
                mark(q, token, i, "held", reason=held[i["task"]])
        waiting = [i for i in waiting if i["task"] not in held]
        if not waiting:
            continue
        item = next((i for i in waiting if i["task"] == stock["next_task"]), None)
        if item is None:
            for i in waiting:
                mark(q, token, i, "blocked", reason="Queue head, quota or unresolved account work")
            continue
        tid = item["task"]
        try:
            await dispatch(q, client, token, item, invoke, reader)
        except Stopped:
            raise
        except Exception as exc:
            latest = load_run(q, token)["tasks"][tid]
            if latest["state"] == "receipt_only":
                mark(
                    q, token, item, "receipt_only", manifest=latest["manifest"], reason=failure(exc)
                )
            elif critical_read_issue(
                failure(exc)
            ) or "Account identity or permission changed" in str(exc):
                raise Stopped(failure(exc)) from exc
            elif isinstance(exc, ValueError) and latest["state"] == "checking":
                # Only a pre-submission hold can yield its place. Keep the original binding.
                note_failure(q, item["root"], tid, item["digest"], failure(exc))
                mark(q, token, item, "held", reason=failure(exc))
            else:
                mark(q, token, item, "blocked", reason=failure(exc))
        else:
            await receipt(q, client, token, item, invoke)
    run = load_run(q, token)
    if account is not None:
        return status(q)
    return finish(q, token)


def finish(q, token):
    run = load_run(q, token)
    state_set = {t["state"] for t in run["tasks"].values()}
    if not state_set.intersection(PENDING):
        outcome = "confirmed" if state_set == {"confirmed"} else "needs_review"
        return stop(q, run["digest"], token=token, state=outcome, reason="queue_finished")
    return status(q)


def spawn_worker(q, token, *, spawn=subprocess.Popen):
    root = Path(__file__).resolve().parents[1]
    cmd = [
        sys.executable,
        "-B",
        "-X",
        "utf8",
        str(root / "operate.py"),
        "delivery-worker",
        "--live",
        "--round",
        q.day,
        "--worker-token",
        token,
    ]
    kw = dict(
        cwd=root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    if os.name == "nt":
        kw["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    with q.db:
        q.db.execute("BEGIN IMMEDIATE")
        run = load_run(q, token)
        if run.get("pid"):
            raise ValueError("Worker already registered")
        run.update(pid=spawn(cmd, **kw).pid)
        save(q, run)
    return status(q)


def registered_worker(pid):
    """Windows venv launchers delegate to their own Python child. Verify the exact parent."""
    if pid == os.getpid():
        return True
    if os.name != "nt" or sys.prefix == sys.base_prefix or pid != os.getppid():
        return False
    import psutil

    try:
        parent = psutil.Process(pid)
        return (
            Path(parent.exe()).samefile(sys.executable)
            and parent.cmdline()[1:] == sys.orig_argv[1:]
            and Path(psutil.Process().exe()).samefile(sys._base_executable)
        )
    except (psutil.Error, OSError, AttributeError):
        return False


async def monitor(q, token):
    with q.db:
        q.db.execute("BEGIN IMMEDIATE")
        run = load_run(q, token)
        if not registered_worker(run["pid"]) or run.get("connected"):
            raise Stopped("No matching worker registration")
        run["pid"] = os.getpid()
        run["connected"] = True
        save(q, run)
    try:
        from durable_delivery import drive

        async with session() as client:
            routes = await call(client, "promotion_readiness")
            resources = {a["id"]: a.get("resource") or "shared" for a in routes["accounts"]}
            for e in run["packet"]["entries"]:
                resources.setdefault(e["account"], "shared")
            await drive(q, token, lambda aid: step(q, client, token, account=aid), resources)
        result = finish(q, token)
        if result["state"] == "running":
            raise RuntimeError("Incomplete durable workflow")
        return result
    except Exception as exc:
        latest = value(q, "delivery", {})
        if latest.get("token") != token or latest.get("state") != "running":
            return status(q)
        state = "suspended" if isinstance(exc, Stopped) else "interrupted"
        return stop(q, latest["digest"], token=token, state=state, reason=failure(exc))


def resume(q, digest):
    """Explicit recovery only. Rotate the lease and keep every existing intent read-only."""
    with q.db:
        q.db.execute("BEGIN IMMEDIATE")
        run = value(q, "delivery", {})
        if (
            not digest
            or run.get("digest") != digest
            or run.get("engine") != ENGINE
            or run.get("state") not in ("interrupted", "running", "paused")
            or run["packet"]["scope"] != plan_scope(q)
        ):
            raise Stopped("No matching interrupted delivery")
        if run.get("pid"):
            import psutil

            if psutil.pid_exists(run["pid"]):
                raise ValueError("Existing worker still running")
        if run["state"] != "running":
            run["execution"] = uuid.uuid4().hex
        advance(run, "running")
        run.update(token=uuid.uuid4().hex, pid=None, connected=False, reason=None)
        save(q, run)
        q.log("*", "delivery_resumed", digest)
        return run["token"]


async def command(q, a):
    if a.op == "delivery-status":
        return status(q)
    if a.op in ("delivery-stop", "delivery-pause", "delivery-retime"):
        if a.op == "delivery-retime":
            result = retime(q, a.digest, starts_at=a.starts_at, until=a.until)
        elif a.op == "delivery-pause":
            result = stop(q, a.digest, state="paused", reason="explicit_pause")
        else:
            result = stop(q, a.digest)
        from durable_delivery import notify_change

        return dict(result, notification=notify_change(q))
    if a.op == "delivery-worker":
        return await monitor(q, a.worker_token)
    if a.op == "delivery-resume":
        token = resume(q, a.digest)
    elif a.op in ("delivery-preview", "delivery-start"):
        async with session() as client:
            packet = await preview(q, client, a.tasks, starts_at=a.starts_at, until=a.until)
        if a.op == "delivery-preview":
            return packet
        token = authorize(q, packet, a.digest)
    else:
        raise ValueError("Unknown delivery operation")
    try:
        return spawn_worker(q, token)
    except Exception as exc:
        stop(q, a.digest, token=token, state="interrupted", reason=failure(exc))
        raise

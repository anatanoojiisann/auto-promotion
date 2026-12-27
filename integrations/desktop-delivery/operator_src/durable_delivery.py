"""One local DBOS workflow per account. The operations ledger owns all outbound intent.

Only the opaque execution ID, account key and wait results enter the DBOS database.
Recovery may replay a step. The step always re-reads the ledger before selecting work.
"""

import asyncio
import hashlib
import os
import re
import time

from continuation import value
from dbos import DBOS, DBOSClient, DBOSPortableJSONSerializer, SetWorkflowID
from delivery_state import ENGINE, PENDING
from delivery_time import eligible
from local_delivery import Stopped, load_run, mark, stop

_host = None
CONTROL = "batch-change"


def location(q, run):
    batch = run.get("batch_id", "")
    if run.get("engine") != ENGINE or not re.fullmatch("[0-9a-f]{64}", batch):
        raise Stopped("Legacy batch cannot start a workflow")
    return q.path.resolve() / "workflows" / (batch + ".sqlite3")


def url(path):
    return "sqlite:///" + path.as_posix()


def lanes(run):
    return {
        e["account"]: run["execution"]
        + "-"
        + hashlib.sha256(e["account"].encode()).hexdigest()[:24]
        for e in run["packet"]["entries"]
    }


def notify_change(q):
    """Wake durable waits after the ledger transaction. The wake carries no authority."""
    run = value(q, "delivery", {})
    if not run.get("connected") or run.get("engine") != ENGINE:
        return "not_connected"
    path = location(q, run)
    if not path.exists():
        return "not_started"
    try:
        client = DBOSClient(
            system_database_url=url(path),
            serializer=DBOSPortableJSONSerializer(),
            retry_connection_errors=False,
        )
        try:
            active = client.list_workflows(
                workflow_ids=list(lanes(run).values()),
                status="PENDING",
                load_input=False,
                load_output=False,
            )
            for workflow in active:
                client.send(workflow.workflow_id, run["revision"], topic=CONTROL)
        finally:
            client.destroy()
    except Exception as exc:
        # A bounded control wait will still re-read the committed change.
        return "recheck_pending:" + type(exc).__name__
    return "notified"


def delay(run, owner, now):
    pending = [
        run["tasks"][item["task"]]
        for item in run["packet"]["entries"]
        if item["account"] == owner and run["tasks"][item["task"]]["state"] in PENDING
    ]
    if not pending:
        return None
    if any(entry["state"] == "receipt_only" for entry in pending):
        return 10.0
    window = run["packet"]["schedule"]
    due = min((e.get("due") or now) for e in pending)
    opened = eligible(now, window, account_due=due)
    if not opened:
        return 0.0
    return max(0.0, opened[0] - now)


class Host:
    def __init__(self, q, token, execute, resources):
        self.q, self.token, self.execute = q, token, execute
        self.loop = asyncio.get_running_loop()
        self.locks = {}
        self.resources = resources or {}
        self.run = load_run(q, token)
        self.owners = {wid: aid for aid, wid in lanes(self.run).items()}

    async def turn(self, wid):
        owner = self.owners[wid]
        lock = self.locks.setdefault(self.resources.get(owner) or owner, asyncio.Lock())
        async with lock:
            run = load_run(self.q, self.token)
            remaining = delay(run, owner, time.time())
            if remaining is None:
                return None
            # Waits are checkpointed independently for every account.
            if remaining > 0 and not any(
                run["tasks"][e["task"]]["state"] == "receipt_only"
                for e in run["packet"]["entries"]
                if e["account"] == owner
            ):
                return remaining
            try:
                await self.execute(owner)
            except Stopped as exc:
                # Preserve a control change, or fence the whole batch on an integrity error.
                latest = load_run(self.q, self.token)
                stop(self.q, latest["digest"], token=self.token, state="suspended", reason=str(exc))
                raise
            except Exception as exc:
                # A broken lane is isolated. Uncertain submissions stay receipt-only.
                latest = load_run(self.q, self.token)
                for e in latest["packet"]["entries"]:
                    if e["account"] != owner:
                        continue
                    state = latest["tasks"][e["task"]]["state"]
                    if state == "receipt_only":
                        mark(self.q, self.token, e, "unknown", reason="Original receipt required")
                    elif state in PENDING:
                        mark(self.q, self.token, e, "blocked", reason=type(exc).__name__)
            return delay(load_run(self.q, self.token), owner, time.time())


@DBOS.step(retries_allowed=False)
async def account_turn(wid):
    host = _host
    if host is None or wid not in host.owners:
        return None
    # DBOS startup recovery can use a different thread. SQLite and MCP belong to the host loop.
    try:
        if asyncio.get_running_loop() is host.loop:
            return await host.turn(wid)
        future = asyncio.run_coroutine_threadsafe(host.turn(wid), host.loop)
        return await asyncio.wrap_future(future)
    except Stopped:
        return None


@DBOS.workflow()
async def account_workflow(wid):
    while True:
        remaining = await account_turn(wid)
        if remaining is None:
            return
        if remaining > 0:
            # The durable timeout survives process loss. A control message interrupts it.
            await DBOS.recv_async(topic=CONTROL, timeout_seconds=min(remaining, 300.0))


async def drive(q, token, execute, resources=None):
    """Run only a previously authorized, PID-fenced batch, without a cloud connector."""
    global _host
    if _host is not None:
        raise Stopped("Worker already owns a batch")
    if os.getenv("DBOS__CLOUD", "").lower() in {"true", "1"} or os.getenv("DBOS__CONDUCTOR_KEY"):
        raise Stopped("This delivery worker requires local DBOS")
    host = Host(q, token, execute, resources)
    path = location(q, host.run)
    path.parent.mkdir(parents=True, exist_ok=True)
    _host = host
    try:
        DBOS(
            config=dict(
                name="local-promotion",
                system_database_url=url(path),
                run_admin_server=False,
                enable_otlp=False,
                log_level="ERROR",
                serializer=DBOSPortableJSONSerializer(),
                application_version=ENGINE,
            )
        )
        DBOS.launch()
        handles = []
        for wid in host.owners:
            # Startup recovery owns pending IDs; never start a second copy on re-entry.
            if await DBOS.get_workflow_status_async(wid) is None:
                with SetWorkflowID(wid):
                    h = await DBOS.start_workflow_async(account_workflow, wid)
            else:
                h = await DBOS.retrieve_workflow_async(wid)
            handles.append(h)
        await asyncio.gather(*(h.get_result() for h in handles))
    finally:
        _host = None
        await asyncio.to_thread(DBOS.destroy)

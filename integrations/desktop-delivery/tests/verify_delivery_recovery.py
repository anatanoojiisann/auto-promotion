"""Opt-in crash drill for DBOS SQLite. Use only synthetic tasks and a temporary directory."""

import asyncio
import json
import os
import platform
import subprocess
import sys
import tempfile
from pathlib import Path


def child(folder, phase, recovering):
    os.environ.pop("AP_DESKTOP_DELIVERY_CONFIG", None)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "operator_src"))
    platform.uname()
    from offline_checks import offline

    sys.addaudithook(offline)
    import test_local_delivery as fixtures
    from continuation import put, value
    from delivery_worker import finish, resume, step
    from durable_delivery import drive
    from local_delivery import status
    from review_queue import Queue

    base = Path(folder).resolve()
    assert base.is_relative_to(Path(tempfile.gettempdir()).resolve())
    assert base.parent.name.startswith("dbos-drill-") and base.name == phase
    fixture = fixtures.Delivery()
    fixture.setUp()
    try:
        snapshot = base / "mock.json"
        submissions = base / "mock-starts.txt"
        base.mkdir(exist_ok=True)
        # Create all fake evidence in the disposable fixture and reuse the same ledger on recovery.
        tid = fixture.seed()
        if not recovering:
            fixture.authorize()
            with fixture.q.db:
                run = value(fixture.q, "delivery")
                put(fixture.q, "delivery", dict(run, pid=os.getpid(), connected=True))
            import sqlite3

            db = sqlite3.connect(base / "operations.sqlite3")
            try:
                fixture.q.db.backup(db)
            finally:
                db.close()
            snapshot.write_text(json.dumps(fixture.tasks))
        q = Queue(base, fixture.q.day, database=base / "operations.sqlite3")
        fixture.q = q
        fixture.addCleanup(q.db.close)
        if recovering:
            fixture.tasks = json.loads(snapshot.read_text())
            digest = status(q)["digest"]
            fixture.token = resume(q, digest)

        async def invoke(client, name, **kwargs):
            if not recovering and phase == "preflight" and name == "prepare_task":
                os._exit(71)
            if name == "start_task":
                with submissions.open("a") as log:
                    log.write(kwargs["task_id"] + "\n")
                    log.flush()
                    os.fsync(log.fileno())
                if not recovering and phase == "ambiguous":
                    os._exit(71)
            result = await fixture.invoke(client, name, **kwargs)
            if name in ("prepare_task", "start_task"):
                snapshot.write_text(json.dumps(fixture.tasks))
                if name == "start_task" and not recovering and phase == "submitted":
                    os._exit(71)
            return result

        async def run(owner):
            await step(q, None, fixture.token, account=owner, invoke=invoke, reader=fixture.reader)
            if not recovering and phase == "verified":
                os._exit(71)

        asyncio.run(asyncio.wait_for(drive(q, fixture.token, run), timeout=18))
        result = finish(q, fixture.token)
        assert recovering and submissions.read_text().splitlines() == [tid]
        expected = "unknown" if phase == "ambiguous" else "confirmed"
        assert result["tasks"][tid]["state"] == expected, result["counts"]
        assert q.db.execute("SELECT count(*) FROM authorizations").fetchone()[0] == 1
        print(json.dumps(dict(phase=phase, simulated_calls=1, state=expected, real_calls=0)))
    finally:
        fixture.doCleanups()


def main():
    if len(sys.argv) == 4:
        child(sys.argv[1], sys.argv[2], sys.argv[3] == "recover")
        return
    with tempfile.TemporaryDirectory(prefix="dbos-drill-") as folder:
        for phase in ("preflight", "ambiguous", "submitted", "verified"):
            for mode, expected in [("crash", 71), ("recover", 0)]:
                command = [
                    sys.executable,
                    "-B",
                    "-X",
                    "utf8",
                    __file__,
                    str(Path(folder) / phase),
                    phase,
                    mode,
                ]
                result = subprocess.run(
                    command,
                    timeout=30,
                    capture_output=True,
                    encoding="utf-8",
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if result.returncode != expected:
                    raise RuntimeError(
                        (
                            phase,
                            mode,
                            result.returncode,
                            result.stdout[-300:],
                            result.stderr[-1200:],
                        )
                    )
                if mode == "recover":
                    print(result.stdout.strip(), flush=True)


if __name__ == "__main__":
    main()

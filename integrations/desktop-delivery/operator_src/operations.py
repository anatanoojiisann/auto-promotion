"""Narrow CLI for an existing local review ledger. No discovery or automatic start."""

import argparse
import asyncio
import sqlite3
from contextlib import closing

from continuation import value
from delivery_worker import command
from local_channel import session
from ops_store import DATABASE, checked_day, current
from preparation import prepare, queue_reviewed
from publisher import handle
from review_queue import Queue, dump, round_folder
from site_config import ROSTER, require_local_service

PREVIEW = {"delivery-preview", "delivery-start"}
CONTROL = {"delivery-retime", "delivery-pause", "delivery-stop", "delivery-resume"}
READ = {"delivery-status", "prepare"}
COMMANDS = PREVIEW | CONTROL | READ | {"delivery-worker", "queue-reviewed", "receipt"}


def cli():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("op", choices=sorted(COMMANDS))
    parser.add_argument("--round", required=True)
    parser.add_argument("--tasks", nargs="+")
    parser.add_argument("--task")
    parser.add_argument("--starts-at")
    parser.add_argument("--until")
    parser.add_argument("--digest")
    parser.add_argument("--worker-token", help=argparse.SUPPRESS)
    parser.add_argument("--live", action="store_true")
    return parser


def validate(args):
    op = args.op
    if op not in COMMANDS or (op not in READ and not args.live):
        raise ValueError("Explicit authorization and --live required")
    if bool(args.tasks) != (op in PREVIEW) or bool(args.task) != (op == "receipt"):
        raise ValueError("Provide the exact task scope")
    if bool(args.digest) != (op in CONTROL or op == "delivery-start"):
        raise ValueError("Check the current batch digest")
    if bool(args.worker_token) != (op == "delivery-worker"):
        raise ValueError("Worker tokens are internal")
    if (args.starts_at or args.until) and op not in PREVIEW | {"delivery-retime"}:
        raise ValueError("Use batch times only")
    if op == "delivery-retime" and not (args.starts_at or args.until):
        raise ValueError("Missing new batch time")


async def operate(args, *, database=DATABASE, folder=round_folder):
    validate(args)
    day = checked_day(args.round)
    if not database.is_file():
        raise ValueError("Existing operations ledger required")
    # Never bootstrap an empty or unrelated database from a delivery command.
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA user_version").fetchone()[0] != 1:
            raise ValueError("Expected an existing review ledger (schema 1)")
        if args.op not in {"delivery-status", "delivery-stop"} and current(db) != day:
            raise ValueError("Not the selected plan")
        if not db.execute("SELECT 1 FROM plans WHERE day=?", (day,)).fetchone():
            raise ValueError("Unknown plan")
    q = Queue(folder(day), day, database=database)
    with closing(q.db):
        # Reuse the one scoped SQLite connection for all checks and writes.
        if args.op not in {"delivery-status", "delivery-stop", "delivery-pause"}:
            if set(value(q, "plan", {}).get("accounts", [])) - set(ROSTER.values()):
                raise ValueError("Plan contains unregistered accounts")
        if args.op == "prepare":
            return prepare(q)
        if args.op == "queue-reviewed":
            async with session() as client:
                return await queue_reviewed(q, client)
        if args.op == "receipt":
            async with session() as client:
                return await handle(q, client, "receipt", task_id=args.task)
        return await command(q, args)


def main():
    parser = cli()
    args = parser.parse_args()
    try:
        validate(args)
        if args.op not in READ | {"delivery-stop", "delivery-pause", "delivery-retime"}:
            require_local_service()
        print(dump(asyncio.run(operate(args))))
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))

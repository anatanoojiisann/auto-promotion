"""Explicit setup for new AuraX plans. No service calls, send grants or legacy imports."""

import argparse
import json
import re
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path

import reach_strategy as strategy
from continuation import put, value
from ops_store import DATABASE, checked_day, connect, current, planning_window
from permalinks import normalize, thread_parents
from read_public import assess_read, request
from review_intake import Queue, parse_round
from review_queue import dump, epoch, key, round_folder
from site_config import CONFIG, ROSTER

READERS = ("x_reader_a", "x_reader_b", "x_delegated")


def initialize(database, day, roles):
    checked_day(day)
    if not roles or set(roles) - ROSTER.keys() or len(set(roles)) != len(roles):
        raise ValueError("Choose distinct configured roles")
    accounts = sorted(ROSTER[k] for k in roles)
    if any(not re.fullmatch(r"acc-[a-z0-9]{12}", a) for a in accounts):
        raise ValueError("Expected registered account IDs")
    plan = dict(
        day=day,
        accounts=accounts,
        brand="aurax",
        active=True,
        grok=0,
        generation=uuid.uuid4().hex,
        draft_goal=8,
        search_strategy=strategy.VERSION,
    )
    with closing(connect(database)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if current(db) or db.execute("SELECT 1 FROM plans WHERE day=?", (day,)).fetchone():
            raise ValueError("A plan is already selected or this day exists")
        db.execute("INSERT INTO plans(day,selected) VALUES(?,1)", (day,))
        db.execute("INSERT INTO ops_settings VALUES(?, 'continuation:plan', ?)", (day, dump(plan)))
    return dict(window=planning_window(day), roles=roles, brand="aurax", started=False)


def selected(q):
    plan = value(q, "plan", {})
    if (
        current(q.db) != q.day
        or plan.get("day") != q.day
        or not plan.get("active")
        or plan.get("brand") != "aurax"
        or not plan.get("generation")
        or set(plan["accounts"]) - set(ROSTER.values())
    ):
        raise ValueError("Check selected AuraX plan and role assignments")
    return plan


def reserve(q, plan, role):
    aid = ROSTER.get(role)
    if role not in READERS or aid not in plan["accounts"]:
        raise ValueError("Choose a participating Grok reader")
    n = plan["grok"] + 1
    ticket = f"grok-{q.day.replace('-', '')}-{n:02d}"
    if n > 3 or value(q, "ticket:" + ticket):
        raise ValueError("No further Grok requests for this plan")
    plan["grok"] = n
    put(q, "plan", plan)
    put(
        q,
        "ticket:" + ticket,
        dict(
            brand="aurax",
            kind="grok",
            native_grok=True,
            account=aid,
            generation=plan["generation"],
            at=time.time(),
        ),
    )
    return dict(ticket=ticket, submitted=False, valid_seconds=600)


def intake(q, plan, data):
    if data.get("search_strategy") != strategy.VERSION or not 1 <= len(data["candidates"]) <= 20:
        raise ValueError("Use reach_v1 with 1 to 20 candidates")
    rows, _ = parse_round(data, q.day)
    offset = q.db.execute("SELECT COALESCE(MAX(idx),0) FROM q").fetchone()[0]
    for item, r in zip(data["candidates"], rows, strict=True):
        platform = r["platform"]
        target = normalize(platform, r["url"])
        refs = thread_parents(platform, item, target)
        parents = {normalize(platform, u) for _, u in refs}
        if (
            r["brand"] != "aurax"
            or {r["reader"], r["public_reader"]} - set(plan["accounts"])
            or ("target_url" in item and normalize(platform, item["target_url"]) != target)
            or len(parents) > 1
            or parents
            and key(next(iter(parents))) != r["root"]
            or (item.get("is_reply") or item.get("target_type") in ("reply", "comment"))
            and (not parents or r["root"] == key(target))
        ):
            raise ValueError("Check brand, roles, target and parent permalink")
        if parents and r["root"] != key(target):
            r["hints"]["parent_url"] = next(iter(parents))
        keys = r["root"], key(target)
        if q.db.execute(
            "SELECT 1 FROM ops_q WHERE root IN (?,?) OR url=? UNION ALL "
            "SELECT 1 FROM ops_bindings WHERE root IN (?,?) LIMIT 1",
            (*keys, target, *keys),
        ).fetchone():
            raise ValueError("Discussion already recorded or bound")
        if not r["reach_meta"]:
            raise ValueError("Require reach_v1 evidence")
        r.update(idx=offset + r["idx"], state="held", reason="original_required")
        q.seed([r], transaction=True)
    return dict(held=[r["root"] for r in rows], reviewed=0)


def observe(q, data):
    r = q.db.execute("SELECT * FROM q WHERE root=?", (data["root"],)).fetchone()
    if not r or r["bound"] or r["token"] or r["state"] not in {"manual", "held"}:
        raise ValueError("Not open for observation")
    raw = data["observation"]
    via, url = q.source(r)["via"], r["url"]
    request(r["platform"], via, url)
    if (
        raw.get("account_id") != via
        or (r["platform"] == "x" and raw.get("context_target") != key(url).split("#", 1)[1])
        or raw.get("url") != url
        or not raw.get("read_id")
        or raw.get("error")
        or raw.get("evidence_issue")
        or raw.get("interaction_skip")
        or raw.get("external_interactions") != 0
        or raw.get("review_only")
        or raw.get("comment_state") not in ("empty", "visible")
        or raw.get("read_observation_source") == "fxembed"
    ):
        raise ValueError("Require exact native observation and visible discussion")
    if key(url) != r["root"]:
        parent = raw.get("parent_read", {})
        if (
            parent.get("url") != q.source(r)["hints"]["parent_url"]
            or parent.get("account_id") != via
            or not parent.get("read_id")
            or assess_read(r["platform"], parent["url"], parent).get("evidence_issue")
        ):
            raise ValueError("Check native parent discussion")
    obs = assess_read(r["platform"], url, raw)
    original = obs["exact_original"]
    # X returns Unix seconds. Preserve the native value and compare at ledger precision.
    published = strategy.timestamp(original.get("published"))
    if (
        obs.get("evidence_issue")
        or not all(original.get(k) for k in ("body", "author", "published"))
        or not published
        or not 0 < published <= time.time()
    ):
        raise ValueError("Verify original body, author and publication time")
    q.db.execute(
        "UPDATE q SET state='manual', reason='editor_required', evidence=?, "
        "published=?, updated=unixepoch() WHERE root=?",
        (dump(obs), int(published), r["root"]),
    )
    q.log(r["root"], "manual", "editor_required", raw["read_id"])
    return dict(root=r["root"], reviewed=False)


def close_plan(q, plan):
    if (
        value(q, "delivery", {}).get("state") in ("running", "paused", "interrupted")
        or q.db.execute("SELECT 1 FROM work WHERE day=?", (q.day,)).fetchone()
        or q.db.execute("SELECT 1 FROM q WHERE token IS NOT NULL").fetchone()
        or q.db.execute(
            "SELECT 1 FROM task_receipts WHERE day=? AND state NOT IN "
            "('confirmed','cancelled','skipped')",
            (q.day,),
        ).fetchone()
        or q.db.execute("SELECT 1 FROM settings WHERE k LIKE 'staged:%'").fetchone()
    ):
        raise ValueError("Resolve pending work and receipts before closing research")
    plan.update(active=False, generation=uuid.uuid4().hex)
    put(q, "plan", plan)
    q.db.execute("UPDATE plans SET selected=0 WHERE day=?", (q.day,))
    return dict(closed=q.day)


def execute(args):
    day = checked_day(args.round)
    if not CONFIG:
        raise ValueError("Set AP_DESKTOP_DELIVERY_CONFIG to a private role mapping")
    if DATABASE.exists():
        with closing(sqlite3.connect(DATABASE.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA user_version").fetchone()[0] != 1:
                raise ValueError("Unexpected ledger schema")
            if args.op != "init" and current(db) != day:
                raise ValueError("Select the existing plan day")
    elif args.op != "init":
        raise ValueError("Use init for a new ledger")
    if args.op == "init":
        return initialize(DATABASE, day, args.roles)
    q = Queue(round_folder(day), day, database=DATABASE)
    with closing(q.db), q.db:
        q.db.execute("BEGIN IMMEDIATE")
        plan = selected(q)
        if args.op == "close":
            return close_plan(q, plan)
        if args.op == "reserve-grok":
            return reserve(q, plan, args.role)
        data = json.loads(args.file.read_text("utf-8-sig"))
        if data["planning_date"] != day:
            raise ValueError("Round mismatch")
        if args.op == "intake":
            return intake(q, plan, data)
        if args.op == "observe":
            return observe(q, data)
        entry = data["decision"]
        if entry["decision"] not in ("drafts", "qualified", "held", "rejected"):
            raise ValueError("Unsupported decision")
        if entry["decision"] in ("drafts", "qualified"):
            row = q.db.execute("SELECT * FROM q WHERE root=?", (entry["root"],)).fetchone()
            if not row or row["state"] != "manual" or row["reader"] not in plan["accounts"]:
                raise ValueError("Record a native observation first")
            original = json.loads(row["evidence"])["exact_original"]
            if (
                epoch(entry["published_at"]) != int(strategy.timestamp(original["published"]) or 0)
                or entry["author"].lstrip("@").casefold()
                != original["author"].lstrip("@").casefold()
            ):
                raise ValueError("Author or publication time mismatch")
        return q.decide(entry, preview=args.op == "preview", transaction=True) or dict(
            root=entry["root"], decision=entry["decision"], started=False
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    subs = parser.add_subparsers(dest="op", required=True)
    for op in ("init", "reserve-grok", "intake", "observe", "preview", "decide", "close"):
        p = subs.add_parser(op, allow_abbrev=False)
        p.add_argument("--round", required=True)
        if op == "init":
            p.add_argument("--roles", nargs="+", required=True)
        elif op == "reserve-grok":
            p.add_argument("--role", choices=READERS, required=True)
        elif op != "close":
            p.add_argument("--file", type=Path, required=True)
    try:
        print(dump(execute(parser.parse_args())))
    except (ValueError, TypeError, KeyError, sqlite3.Error, OSError) as exc:
        parser.error(str(exc))

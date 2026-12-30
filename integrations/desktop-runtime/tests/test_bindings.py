"""Differential tests against the deployed code, using only synthetic in-memory SQLite data."""

import json
import random
import sqlite3
import time
import unittest
from contextlib import contextmanager
from types import SimpleNamespace

from auto_promotion.promotion_board import discussion_bindings as patched
from auto_promotion.promotion_board import root_key


# Reference semantics of the previous query. Keep it off the hot path.
def original(engine, requested):
    """Bounded read-only intersection, preserving explicitly retired discussions."""
    if len(requested) > 1000 or any(not isinstance(s, str) or len(s) > 512 for s in requested):
        raise ValueError("InvalidDiscussionFilter")
    wanted = set(requested)
    found = set()
    rows = engine.store.rows(
        "SELECT json_extract(i.payload,'$.target') url FROM items i JOIN tasks t "
        "ON t.id=i.task_id WHERE t.mode='live' AND (t.state<>'cancelled' OR i.attempt_id IS NOT NULL "
        "OR EXISTS(SELECT 1 FROM audit a WHERE a.task_id=t.id AND a.kind='task.retired_stale')) "
        "AND json_extract(i.payload,'$.action') IN ('comment','reply')"
    )
    for row in rows:
        host, ident = root_key(row["url"] or "")
        key = {"twitter.com": "x.com"}.get(host, host.removeprefix("m.")) + "#" + str(ident)
        if key in wanted:
            found.add(key)
    return {"bound": sorted(found)}


class Store:
    def __init__(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE tasks(id TEXT PRIMARY KEY,mode TEXT NOT NULL,state TEXT NOT NULL);
            CREATE TABLE items(id TEXT PRIMARY KEY,task_id TEXT NOT NULL,position INTEGER NOT NULL,
                payload TEXT NOT NULL,attempt_id TEXT,UNIQUE(task_id,position));
            CREATE TABLE audit(id INTEGER PRIMARY KEY,at REAL NOT NULL,task_id TEXT,kind TEXT NOT NULL,details TEXT NOT NULL);
            CREATE INDEX audit_execution_stages ON audit(task_id,id)
                WHERE kind IN ('execution.stage_started','execution.stage_finished');
        """)
        self.traces = []

    @contextmanager
    def connect(self):
        db = self.db
        db.execute("PRAGMA query_only=ON")
        db.set_trace_callback(self.traces.append)
        try:
            yield db
        finally:
            db.rollback()
            db.set_trace_callback(None)
            db.execute("PRAGMA query_only=OFF")

    def rows(self, sql):
        with self.connect() as db:
            return list(db.execute(sql))

    def insert(
        self, name, urls, state="cancelled", mode="live", action="reply", attempted=None, retired=0
    ):
        self.db.execute("INSERT INTO tasks VALUES(?,?,?)", (name, mode, state))
        for i, url in enumerate(urls):
            self.db.execute(
                "INSERT INTO items VALUES(?,?,?,?,?)",
                (f"{name}-{i}", name, i, json.dumps(dict(action=action, target=url)), attempted),
            )
        for _ in range(retired):
            self.db.execute("INSERT INTO audit VALUES(NULL,0,?,'task.retired_stale','{}')", (name,))


def compare(store, keys):
    results = []
    engine = SimpleNamespace(store=store)
    for fn in (original, patched):
        try:
            result = fn(engine, keys)
        except ValueError as exc:
            result = type(exc).__name__, str(exc)
        results.append(result)
    assert results[0] == results[1], (keys, results)
    return results[1]


def tests():
    store = Store()

    def url(i):
        return f"https://x.com/a/status/{i}"

    store.insert("cancel", [url(1)])
    store.insert("retired", [url(2), "https://twitter.com/b/status/3"], retired=2)
    store.insert("attempted", [url(4)], attempted="")
    store.insert(
        "active",
        ["https://m.facebook.com/story.php?story_fbid=5&id=6"],
        state="active",
        action="comment",
    )
    store.insert(
        "draft", ["https://www.instagram.com/reel/Abc_X/"], state="draft", action="comment"
    )
    store.insert("rejected", [url(6)], state="active", mode="test")
    store.insert("post", [url(7)], action="post", retired=1)
    store.insert("duplicate", [url(1), url(4)], state="completed")
    store.insert("unbound", [url(8)])
    store.insert("mixed", [url(9), url(10)])
    store.db.execute("UPDATE items SET attempt_id='abc' WHERE task_id='mixed' AND position=0")
    store.db.execute("INSERT INTO audit VALUES(NULL,0,NULL,'task.retired_stale','{}')")
    store.db.execute("INSERT INTO audit VALUES(NULL,0,'unbound','execution.stage_started','{}')")
    xs = [f"x.com#{n}" for n in range(12)]
    keys = xs + ["facebook.com#5", "instagram.com#Abc_X"]
    expected = ["facebook.com#5", "instagram.com#Abc_X", *xs[1:5], xs[9]]
    assert compare(store, keys)["bound"] == sorted(expected)
    cases = [
        [],
        ["a" * 513],
        ["x"] * 1001,
        ["x"] * 1000,
        [None],
        keys[::-1] * 2,
        *[[s] for s in keys],
    ]
    for batch in cases:
        compare(store, batch)
    rng = random.Random(731)
    for n in range(140):
        store.insert(
            f"t{n}",
            [url(rng.randrange(30)) for _ in range(3)],
            state=rng.choice(["draft", "cancelled", "active", "cancelled", "complete"]),
            mode=rng.choice(["live", "test", "live"]),
            action=rng.choice(["comment", "reply", "post"]),
            attempted=rng.choice([None, None, "", str(n)]),
            retired=rng.choice([0, 0, 1, 2]),
        )
    for _ in range(70):
        compare(store, [f"x.com#{rng.randrange(36)}" for _ in range(rng.randrange(1, 24))])
    store.db.close()
    return 1 + len(cases) + 70


def benchmark():
    store = Store()
    engine = SimpleNamespace(store=store)
    n, audits = 280, 40000
    for i in range(n):
        store.insert(f"cancel-{i}", [f"https://x.com/user/status/{i}"])
    store.insert("live-unique", ["https://x.com/user/status/5517"], state="active")
    store.db.executemany(
        "INSERT INTO audit VALUES(NULL,0,?,'task.completed',?)",
        ((f"task-{i}", "x" * 160) for i in range(audits)),
    )
    store.insert("retired-only", ["https://x.com/user/status/5518"], retired=1)
    result = dict(sqlite=sqlite3.sqlite_version, cancelled=n, audit=audits + 1, cases={})
    for name, keys in [
        ("new", ["x.com#99999"]),
        ("live", ["x.com#5517"]),
        ("retired_cancelled", ["x.com#5518", "x.com#2"]),
    ]:
        records = {}
        for fn, label in [(original, "before"), (patched, "after")]:
            store.traces.clear()
            start = time.perf_counter()
            bound = fn(engine, keys)
            elapsed = (time.perf_counter() - start) * 1000
            queries = [q for q in store.traces if q.startswith("SELECT")]
            plans = [
                row["detail"]
                for q in queries
                for row in store.db.execute("EXPLAIN QUERY PLAN " + q)
            ]
            records[label] = dict(ms=round(elapsed, 3), plan=plans, bound=bound["bound"])
        assert records["before"]["bound"] == records["after"]["bound"]
        assert not any("CORRELATED" in s for s in records["after"]["plan"])
        assert sum("SCAN audit" in s for s in records["after"]["plan"]) == int(
            name == "retired_cancelled"
        )
        result["cases"][name] = records
    store.db.close()
    return result


class Bindings(unittest.TestCase):
    def test_matches_reference(self):
        self.assertGreaterEqual(tests(), 90)

    def test_no_correlated_retirement_scan(self):
        self.assertEqual(len(benchmark()["cases"]), 3)

    def test_empty_filter_does_not_open_store(self):
        self.assertEqual(patched(None, []), {"bound": []})

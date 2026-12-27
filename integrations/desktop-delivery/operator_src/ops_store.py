"""One operations ledger. The local MCP remains authoritative for actual submissions."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta, timezone

from site_config import DATA_ROOT as ROOT

DATABASE = ROOT / "var" / "research" / "operations.sqlite3"

TABLES = {
    "q": ("root",),
    "settings": ("k",),
    "duplicate": ("root", "url", "brand"),
    "bindings": ("root",),
    "event": ("id",),
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS plans(day TEXT PRIMARY KEY, imported_hash TEXT, selected INTEGER
    NOT NULL DEFAULT 0 CHECK(selected IN (0,1)), created_at INTEGER DEFAULT (unixepoch()));
CREATE UNIQUE INDEX IF NOT EXISTS one_current_plan ON plans(selected) WHERE selected=1;
CREATE TABLE IF NOT EXISTS ops_q(
    day TEXT REFERENCES plans(day),root TEXT NOT NULL,url TEXT NOT NULL,platform TEXT,brand TEXT,
    idx INTEGER,reader TEXT,segment TEXT,country TEXT,published INTEGER,state TEXT,reason TEXT,
    source TEXT,bound INTEGER DEFAULT 0,tries INTEGER DEFAULT 0,due INTEGER DEFAULT 0,token TEXT,
    lease INTEGER DEFAULT 0,evidence TEXT,decision TEXT,updated INTEGER,
    PRIMARY KEY(day,root), UNIQUE(day,url));
CREATE INDEX IF NOT EXISTS q_work ON ops_q(day,platform,reader,state,due);
CREATE TABLE IF NOT EXISTS ops_event(day TEXT REFERENCES plans(day),id INTEGER,root TEXT,
    stamp INTEGER,state TEXT,note TEXT,detail TEXT,PRIMARY KEY(day,id));
CREATE TABLE IF NOT EXISTS ops_duplicate(day TEXT REFERENCES plans(day),root TEXT,url TEXT,
    brand TEXT,source TEXT,PRIMARY KEY(day,root,url,brand));
CREATE TABLE IF NOT EXISTS ops_bindings(day TEXT REFERENCES plans(day),root TEXT,
    PRIMARY KEY(day,root));
CREATE INDEX IF NOT EXISTS known_bindings ON ops_bindings(root);
CREATE TABLE IF NOT EXISTS ops_settings(day TEXT REFERENCES plans(day),k TEXT,v TEXT,
    PRIMARY KEY(day,k));
CREATE TABLE IF NOT EXISTS task_receipts(
    day TEXT REFERENCES plans(day),task TEXT,item TEXT,account TEXT,root TEXT,brand TEXT,
    state TEXT,attempt TEXT,receipt TEXT,verified INTEGER,observed REAL,manifest TEXT,
    PRIMARY KEY(day,task,item));
CREATE TABLE IF NOT EXISTS work(
    day TEXT REFERENCES plans(day),kind TEXT,owner TEXT,detail TEXT,changed INTEGER,
    PRIMARY KEY(day,kind,owner));
CREATE TABLE IF NOT EXISTS authorizations(
    day TEXT REFERENCES plans(day), task TEXT,manifest TEXT,requested REAL,
    state TEXT,PRIMARY KEY(day,task));
CREATE TABLE IF NOT EXISTS supervisor(
    day TEXT PRIMARY KEY REFERENCES plans(day),owner TEXT,expires REAL,heartbeat REAL);
"""


def checked_day(day):
    if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day:
        raise ValueError("Expected YYYY-MM-DD")
    return day


def planning_window(day, now=None):
    """Display the selected Beijing accounting day without changing the active plan."""
    beijing = timezone(timedelta(hours=8))
    start = datetime.fromisoformat(checked_day(day)).replace(hour=23, tzinfo=beijing)
    end = start + timedelta(days=1)
    clock = datetime.now(beijing) if now is None else now
    return {
        "start": start.isoformat(),
        "end_exclusive": end.isoformat(),
        "period": "upcoming" if clock < start else "previous" if clock >= end else "current",
    }


def connect(path=DATABASE):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=25)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, 1):
        db.close()
        raise ValueError("Unsupported operations schema")
    if not version:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("BEGIN IMMEDIATE;" + SCHEMA + "PRAGMA user_version=1; COMMIT;")
    return db


def current(db):
    r = db.execute("SELECT day FROM plans WHERE selected=1").fetchone()
    return r[0] if r else None


def scoped(path, day):
    """Legacy queue queries see only their day. Views live on this connection only."""
    checked_day(day)
    db = connect(path)
    if not db.execute("SELECT 1 FROM plans WHERE day=?", (day,)).fetchone():
        with db:
            db.execute("INSERT OR IGNORE INTO plans(day) VALUES(?)", (day,))
    for table, keys in TABLES.items():
        cols = [
            r["name"] for r in db.execute(f"PRAGMA table_info(ops_{table})") if r["name"] != "day"
        ]
        new = ["NEW." + c for c in cols]
        if table == "q":
            for c in ("bound", "tries", "due", "lease"):
                new[cols.index(c)] = f"COALESCE(NEW.{c},0)"
        if table == "event":
            new[0] = (
                f"COALESCE(NEW.id,(SELECT COALESCE(MAX(id),0)+1 FROM ops_event WHERE day='{day}'))"
            )
        cond = " AND ".join(f"{k}=OLD.{k}" for k in keys)
        names = ",".join(cols)
        assignments = ",".join(c + "=NEW." + c for c in cols)
        # Identifiers come only from the fixed schema. day uses strict ISO validation above.
        db.executescript(f"""
          CREATE TEMP VIEW {table} AS SELECT {names} FROM ops_{table} WHERE day='{day}';
          CREATE TEMP TRIGGER ins_{table} INSTEAD OF INSERT ON {table} BEGIN
            INSERT INTO ops_{table}(day,{names}) VALUES('{day}',{",".join(new)});
          END;
          CREATE TEMP TRIGGER upd_{table} INSTEAD OF UPDATE ON {table} BEGIN
            UPDATE ops_{table} SET {assignments} WHERE day='{day}' AND {cond};
          END;
          CREATE TEMP TRIGGER del_{table} INSTEAD OF DELETE ON {table} BEGIN
            DELETE FROM ops_{table} WHERE day='{day}' AND {cond};
          END;
        """)
    return db

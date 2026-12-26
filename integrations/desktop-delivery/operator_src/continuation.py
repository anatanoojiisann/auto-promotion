"""Only the plan and hold records needed by delivery."""

import json

from review_queue import dump


def value(q, key, fallback=None):
    row = q.db.execute("SELECT v FROM settings WHERE k=?", ("continuation:" + key,)).fetchone()
    return json.loads(row[0]) if row else fallback


def put(q, key, obj):
    q.db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", ("continuation:" + key, dump(obj)))


def active(q, generation):
    p = value(q, "plan", {})
    return p.get("active") and p["generation"] == generation


def isolated(q):
    return {
        k.split(":", 2)[2]: json.loads(v)
        for k, v in q.db.execute("SELECT k,v FROM settings WHERE k LIKE 'continuation:blocked:%'")
        if v != "null"
    }

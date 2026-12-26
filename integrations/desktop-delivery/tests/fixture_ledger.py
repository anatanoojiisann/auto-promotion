"""Synthetic round builder for tests. Production only opens a pre-existing review ledger."""

import json
import re
import time
import uuid
from contextlib import nullcontext
from urllib.parse import urlsplit

import reach_strategy as strategy
from continuation import put, value
from permalinks import group_home, normalize
from read_public import request
from review_queue import Queue as Ledger
from review_queue import dump, epoch, key
from site_config import NS_CAP, POOL, X_BRAND, X


def begin(q, owners, *, goal):
    """Create one selected plan in the private test database."""
    with q.db:
        q.db.execute("UPDATE plans SET selected=1 WHERE day=?", (q.day,))
        put(
            q,
            "plan",
            dict(
                day=q.day,
                accounts=sorted(set(owners)),
                brand="both",
                active=True,
                generation=uuid.uuid4().hex,
                draft_goal=goal,
            ),
        )


def enable(q, active):
    with q.db:
        q.db.execute("BEGIN IMMEDIATE")
        p = value(q, "plan")
        if not p:
            raise ValueError("No research plan")
        if (
            active
            and not q.db.execute(
                "SELECT 1 FROM plans WHERE selected=1 AND day=?", (q.day,)
            ).fetchone()
        ):
            raise ValueError("Another plan is selected")
        p.update(active=active, generation=uuid.uuid4().hex)
        if not active:
            q.db.execute("DELETE FROM work WHERE day=?", (q.day,))
        put(q, "plan", p)


STATES = "waiting retry held manual drafts rejected qualified".split()

SAFE = {"US", "CA", "AU", "NZ", "Canada", "United States", "Australia", "New Zealand"}


def parse_round(data, day):
    if data.get("planning_date") != day or not isinstance(data.get("candidates"), list):
        raise ValueError("Round mismatch")
    result = []
    reach_first = (
        data.get("search_strategy", strategy.VERSION if day >= "2026-12-17" else "legacy")
        == strategy.VERSION
    )
    for n, item in enumerate(data["candidates"], 1):
        url = item.get("url") or item["target_url"]
        u = urlsplit(url)
        platform = {
            "x.com": "x",
            "www.x.com": "x",
            "www.facebook.com": "facebook",
            "www.instagram.com": "instagram",
        }.get(u.netloc)
        brand = item["brand"]
        reader = item["account_id"]
        if (
            u.scheme != "https"
            or platform not in POOL
            or reader not in POOL[platform]
            or brand not in ("aurax", "nscandy")
            or (NS_CAP.get(reader) == 0 and brand != "aurax")
            or not item.get("source")
            or not u.path.strip("/")
        ):
            raise ValueError("Invalid source or assignment at row " + str(n))
        try:
            url = normalize(platform, url)
        except ValueError:
            pass  # an unresolved target stays held
        # Date-only or unzoned search times remain unverified source hints.
        stamp = int(strategy.timestamp(item.get("published_at")) or 0)
        via = item.get("public_reader_id", reader)
        if via != reader and (platform != "x" or via not in X):
            raise ValueError("Unexpected public reader")

        state = "waiting"
        reason = "topic_reserve"
        parent = item.get("parent_url") or item.get("post_url")
        if parent and (urlsplit(parent).scheme != "https" or urlsplit(parent).netloc != u.netloc):
            raise ValueError("Parent platform mismatch")
        try:
            request(platform, via, url)
        except ValueError:
            state = "held"
            reason = (
                "group_review_required"
                if group_home(url)
                else "existing_connection_or_context_required"
            )
        if (item.get("is_reply") or item.get("target_type") == "comment") and (
            not parent or parent == url
        ):
            state = "held"
            reason = "parent_required"
        result.append(
            dict(
                root=key(parent or url),
                url=url,
                platform=platform,
                reader=reader,
                brand=brand,
                idx=n,
                segment=item.get("audience_segment", ""),
                country=item.get("country", ""),
                published=stamp,
                state=state,
                reason=reason,
                source=item["source"],
                public_reader=via,
                hints={
                    k: item[k]
                    for k in (
                        "summary",
                        "contribution",
                        "discussion",
                        "time_evidence",
                        "published_at",
                        "main_published_at",
                        "activity_at",
                        "activity_evidence",
                        "parent_url",
                        "author",
                        "post_detail",
                    )
                    if k in item
                },
                reach_meta=strategy.signals(item) if reach_first else None,
            )
        )
    return result, data.get("website_target") is True


class Queue(Ledger):
    def seed(self, inputs, *, transaction=False):
        if transaction and not self.db.in_transaction:
            raise ValueError("Transaction required")
        with nullcontext(self.db) if transaction else self.db as db:
            if not transaction:
                db.execute("BEGIN IMMEDIATE")
            for r in inputs:
                if r["reader"] not in POOL[r["platform"]] or (
                    r["brand"] == "nscandy" and r["reader"] == X_BRAND
                ):
                    raise ValueError("Invalid reader")
                if r["state"] not in STATES:
                    raise ValueError("Invalid state")
                old = db.execute(
                    "SELECT * FROM q WHERE root=? OR url=?", (r["root"], r["url"])
                ).fetchone()
                if old:
                    if old["brand"] != r["brand"] or old["url"] != r["url"]:
                        db.execute(
                            "INSERT OR IGNORE INTO duplicate VALUES(?,?,?,?)",
                            (old["root"], r["url"], r["brand"], r["source"]),
                        )
                    continue
                db.execute(
                    """INSERT INTO q(root,url,platform,brand,idx,reader,segment,country,published,state,
                              reason,source,updated) VALUES(:root,:url,:platform,:brand,:idx,:reader,:segment,:country,
                              :published,:state,:reason,:source,unixepoch())""",
                    r,
                )
                if r.get("hints") or r.get("public_reader"):
                    db.execute(
                        "INSERT INTO settings(k,v) VALUES(?,?)",
                        (
                            "source:" + r["root"],
                            dump(
                                dict(
                                    hints=r.get("hints", {}),
                                    via=r.get("public_reader", r["reader"]),
                                )
                            ),
                        ),
                    )
                if r.get("reach_meta"):
                    db.execute(
                        "INSERT INTO settings(k,v) VALUES(?,?)",
                        ("reach:" + r["root"], dump(r["reach_meta"])),
                    )
                self.log(r["root"], r["state"], r["reason"], r["source"])
                if db.execute(
                    "SELECT 1 FROM ops_bindings WHERE root IN (?,?)", (r["root"], key(r["url"]))
                ).fetchone():
                    db.execute(
                        "UPDATE q SET bound=1,state='held',reason='historical_binding' WHERE root=?",
                        (r["root"],),
                    )
                    self.log(r["root"], "bound", "historical_binding")

    def available(self, reader, now=None):
        from slot_inventory import draft_issue

        now = time.time() if now is None else now
        return sum(
            not draft_issue(self, row, now)
            for row in self.db.execute(
                "SELECT * FROM q WHERE reader=? AND bound=0 AND state IN ('qualified','drafts')",
                (reader,),
            )
        )

    def decide(self, entry, catalog=None, *, preview=False):
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            r = db.execute("SELECT * FROM q WHERE root=?", (entry["root"],)).fetchone()
            if (
                not r
                or r["bound"]
                or r["token"]
                or not (
                    r["state"] in ("held", "manual", "retry")
                    or (r["state"] in ("drafts", "qualified") and entry.get("decision") == "held")
                )
            ):
                raise ValueError("Not open for review")
            if (
                r["url"] != entry["url"]
                or entry["brand"] != r["brand"]
                or not entry.get("note", "").strip()
            ):
                raise ValueError("Wrong source or missing review note")
            state = entry["decision"]
            if state not in ["held", "rejected", "drafts", "qualified", "waiting"]:
                raise ValueError("Invalid decision")
            if state == "rejected" and self.reach_meta(r["root"]):
                from review_standard import check_skip

                check_skip(entry)
            if state == "waiting":
                from evidence_flow import group_ok

                request(
                    r["platform"],
                    self.source(r)["via"],
                    r["url"],
                    permitted_group=group_ok(self, r["reader"], r["url"]),
                )
            if state in ("drafts", "qualified"):
                from evidence_flow import group_ok

                if not group_ok(self, r["reader"], r["url"]):
                    raise ValueError("Check group permission")
                if json.loads(r["evidence"] or "{}").get("interaction_skip"):
                    raise ValueError("Restricted target")
                meta = self.reach_meta(r["root"])
                from review_standard import check

                check(self, r, entry)
                if (not meta and state == "qualified" and entry["country"] not in SAFE) or entry[
                    "priority"
                ] not in ["P0", "P1", "P2", "P3"]:
                    raise ValueError("Check location and priority")
                aid = entry["account_id"]
                if (
                    aid not in POOL[r["platform"]]
                    or aid != r["reader"]
                    or (r["brand"] == "nscandy" and NS_CAP.get(aid) == 0)
                ):
                    raise ValueError("Account mismatch")
                from continuation import value
                from round_scope import account_goal

                plan = value(self, "plan", {})
                if (
                    plan.get("active")
                    and plan.get("draft_goal")
                    and self.available(aid) >= account_goal(plan, aid)
                ):
                    raise ValueError("Account draft goal reached, keep this discussion in reserve")
                age = time.time() - epoch(entry.get("published_at"))
                if not 0 <= age <= (168 if meta else 72) * 3600:
                    raise ValueError("Recheck time window")
                if meta:
                    self.check_review_time(entry, r["published"])
                body = entry["draft"]
                if re.search(
                    r"(?i)https?://|www\.|(?<![\w@])(?:[\w-]+\.)+(?:com|net|org|io|co|one|ai|app|me|xyz|dev|ly|link|site|cn|us|uk|ca)\b",
                    body,
                ):
                    raise ValueError("InteractionLinkNotAllowed")
                mentions = {
                    k
                    for k, rex in [
                        ("aurax", r"aura\s*x|aurax\.one|com\.insvideo\.app|6779545792"),
                        ("nscandy", r"ns\s*candy|candy\s*yoga"),
                    ]
                    if re.search(rex, body, re.I)
                }
                if state == "drafts":
                    if (
                        mentions
                        or re.search(r"https?://|www\.", body, re.I)
                        or entry.get("kind") != "conversation"
                    ):
                        raise ValueError("Conversation only")
                else:
                    if mentions != {r["brand"]} or entry.get("kind") != "recommendation":
                        raise ValueError("Check brand and affiliation")
                    if r["brand"] == "nscandy":
                        checked = (catalog or {"evidence": {}})["evidence"]
                        proof = checked.get(entry.get("product_source"), {})
                        if not (
                            proof.get("verified") is True
                            and proof.get("source")
                            and proof.get("scope")
                            and proof.get("checked_at")
                        ):
                            raise ValueError("Missing verified NSCandy source")
            if preview:
                from review_standard import guidance

                return dict(
                    root=r["root"],
                    preview=True,
                    decision=state,
                    recorded=False,
                    checklist=guidance(self, r, entry)
                    if state in ("drafts", "qualified")
                    else None,
                )
            db.execute(
                """UPDATE q SET state=?,reason=?,updated=unixepoch(),decision=?,
                        tries=CASE WHEN ?='waiting' THEN 0 ELSE tries END,due=0 WHERE root=?""",
                (state, entry["note"], dump(entry), state, r["root"]),
            )
            self.log(r["root"], state, entry["note"], dump(entry))

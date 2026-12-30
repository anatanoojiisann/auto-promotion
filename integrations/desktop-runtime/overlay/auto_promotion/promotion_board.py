"""Local, read-only planning board. No platform receipts or content returned."""

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from . import desktop_site as site
from .desktop_executor import DesktopExecutor

TZ = ZoneInfo("Asia/Shanghai")
PLAN = {aid: (role, 0) for role, aid in site.ROLES.items()}


def root_key(url):
    u = urlsplit(url)
    m = re.search(r"/(?:status|reels?|posts|permalink|videos|p)/([\w-]+)", u.path)
    return (
        u.netloc.removeprefix("www."),
        m[1] if m else parse_qs(u.query).get("story_fbid", [u.path.rstrip("/")])[0],
    )


def round_state(engine, day):
    """Show private-ledger counts only. Never return comments, decisions or review notes."""
    path = Path(engine.store.path).resolve().parents[2] / "var/research/operations.sqlite3"
    if not path.is_file():
        return {}, set(), False
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        if db.execute("PRAGMA user_version").fetchone()[0] != 1:
            raise ValueError("ExpectedReviewLedgerV1")
        db.execute("BEGIN")
        counts = dict(
            db.execute("SELECT state,count(*) FROM ops_q WHERE day=? GROUP BY state", (day,))
        )
        summary = {
            k: counts.get(k, 0)
            for k in (
                "waiting",
                "retry",
                "manual",
                "held",
                "drafts",
                "rejected",
                "qualified",
                "reading",
            )
        }
        summary["total"] = sum(counts.values())
        summary["bound"] = db.execute(
            "SELECT count(*) FROM ops_q WHERE day=? AND bound=1", (day,)
        ).fetchone()[0]
        # Conservative board estimate. Older work needs the operator's activity evidence.
        now = int(engine.clock())
        summary["fresh_by_account"] = dict(
            db.execute(
                """SELECT reader,count(*) FROM ops_q q JOIN plans USING(day)
               WHERE day=? AND selected=1 AND bound=0 AND token IS NULL
               AND state IN ('drafts','qualified') AND published BETWEEN ? AND ?
               AND decision IS NOT NULL AND evidence IS NOT NULL
               AND NOT EXISTS (SELECT 1 FROM ops_bindings b WHERE b.root=q.root)
               GROUP BY reader""",
                (day, now - 86400, now),
            )
        )
    return summary, set(), False


def discussion_bindings(engine, requested):
    """Bounded read-only intersection, preserving explicitly retired discussions."""
    if len(requested) > 1000 or any(not isinstance(s, str) or len(s) > 512 for s in requested):
        raise ValueError("InvalidDiscussionFilter")
    wanted = set(requested)
    found = set()
    if not wanted:
        return {"bound": []}
    # Keep both reads on one SQLite snapshot. The execution-stage partial index
    # cannot answer a correlated retirement lookup for each cancelled item.
    pending = {}
    with engine.store.connect() as db:
        db.execute("BEGIN")
        rows = db.execute(
            "SELECT json_extract(i.payload,'$.target') url, t.id task_id, "
            "(t.state='cancelled' AND i.attempt_id IS NULL) check_retirement "
            "FROM items i JOIN tasks t ON t.id=i.task_id WHERE t.mode='live' "
            "AND json_extract(i.payload,'$.action') IN ('comment','reply')"
        )
        for row in rows:
            host, ident = root_key(row["url"] or "")
            key = {"twitter.com": "x.com"}.get(host, host.removeprefix("m.")) + "#" + str(ident)
            if key not in wanted or key in found:
                continue
            if row["check_retirement"]:
                pending.setdefault(row["task_id"], set()).add(key)
            else:
                found.add(key)
                if len(found) == len(wanted):
                    break
        if any(keys - found for keys in pending.values()):
            for row in db.execute("SELECT task_id FROM audit WHERE kind='task.retired_stale'"):
                found.update(pending.pop(row["task_id"], ()))
                if not pending or len(found) == len(wanted):
                    break
    return {"bound": sorted(found)}


def plan_targets(engine, day):
    """Use the named accounts and their explicit targets on this planning day."""
    path = Path(engine.store.path).resolve().parents[2] / "var/research/operations.sqlite3"
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        row = db.execute(
            "SELECT v FROM ops_settings WHERE day=? AND k='continuation:plan'", (day,)
        ).fetchone()
    if not row:
        return {}
    plan = json.loads(row[0])
    goal = plan.get("draft_goal", 8)
    accounts = plan.get("accounts")
    overrides = plan.get("account_goals", {})
    if (
        plan.get("day") != day
        or type(goal) is not int
        or goal not in (8, 9)
        or not isinstance(accounts, list)
        or not all(isinstance(a, str) and re.fullmatch(r"acc-[a-z0-9]{12}", a) for a in accounts)
        or not isinstance(overrides, dict)
        or any(
            a not in accounts or type(n) is not int or n not in (5, 8, 9)
            for a, n in overrides.items()
        )
    ):
        raise ValueError("InvalidPlanningTarget")
    return {aid: overrides.get(aid, goal) for aid in accounts}


def board(engine, planning_date=None, carry_items=None):
    extra = sorted(set(carry_items or []))
    if extra and (
        not planning_date
        or len(extra) > 512
        or not all(re.fullmatch("item-[a-z0-9]{12,48}", i) for i in extra)
    ):
        raise ValueError("InvalidRoundScope")
    now = datetime.fromtimestamp(engine.clock(), TZ)
    day = planning_date or (now - timedelta(hours=23)).date().isoformat()
    start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=TZ, hour=23)
    end = start + timedelta(days=1)
    review, approved, website_plan = round_state(engine, day)
    targets = plan_targets(engine, day)
    executors = {
        v["account_id"]: v for v in DesktopExecutor(engine).status() if v["state"] != "revoked"
    }
    all_accounts = {a["id"]: a for a in engine.accounts()}
    extras = {
        aid: (all_accounts[aid]["label"], 0)
        for aid in targets
        if aid not in PLAN
        and aid in all_accounts
        and all_accounts[aid].get("platform") == "x"
        and all_accounts[aid].get("mode") == "live"
    }
    plan_accounts = {**PLAN, **extras}
    selected = {aid: all_accounts[aid] for aid in plan_accounts if aid in all_accounts}
    rows = {}
    for aid, (name, n) in plan_accounts.items():
        if aid not in selected:
            continue
        alerts = []
        a = selected[aid]
        if a.get("disabled") or a.get("outbound_block"):
            alerts.append("已停用或受限")
        if a.get("connection_state") != "healthy":
            alerts.append("身份待核")
        if a["platform"] != "x":
            status = executors.get(aid, {}).get("build_state")
            last = executors.get(aid, {}).get("content_last_verified_at")
            if status == "awaiting_content" and last and 0 <= now.timestamp() - last <= 3600:
                alerts.append("上次页面核验通过，下一页重新核验")
            elif status != "verified":
                alerts.append(
                    {
                        "offline": "执行器离线",
                        "upgrade_required": "需重载扩展",
                        "awaiting_content": "待核实页面脚本",
                    }.get(status, "无执行器")
                )
        else:
            alerts.append("回复权限单独核验")
        rows[aid] = dict(
            account=aid,
            label=a["label"],
            target=targets.get(aid, 8),
            ns_target=n if website_plan else None,
            confirmed=0,
            unknown=0,
            failed_known=0,
            confirmed_website_mentions=0,
            confirmed_recommendations=0,
            view_samples=0,
            confirmed_conversation=0,
            reply_views=None,
            views_1h=None,
            views_24h=None,
            samples_1h=0,
            samples_24h=0,
            draft=0,
            queued=0,
            paused=0,
            held=0,
            attempted=0,
            ns_project=0,
            aurax_project=0,
            ns_mention=0,
            aurax_mention=0,
            conversation=0,
            alerts=alerts,
        )
    records = engine.store.rows(
        "SELECT i.id,i.account_id,i.attempt_id IS NOT NULL attempted,i.status='not_attempted' waiting,"
        "i.status,i.external_reference,json_extract(i.result,'$.verified') verified,"
        "json_extract(i.payload,'$.target') target,json_extract(i.payload,'$.text') body,"
        "json_extract(t.policy,'$.project_id') project,t.state,"
        "EXISTS(SELECT 1 FROM meta h WHERE h.key='desktop.preflight.hold:'||i.id) held "
        "FROM items i JOIN tasks t ON t.id=i.task_id "
        "WHERE t.mode='live' AND ((t.created_at>=? AND t.created_at<?) "
        "OR (i.id IN (SELECT value FROM json_each(?)) AND (i.claimed_at IS NULL OR i.claimed_at>=?))) "
        "AND json_extract(t.policy,'$.project_id') IN ('aurax','nscandy') "
        "AND json_extract(i.payload,'$.action') IN ('comment','reply') ORDER BY i.status='confirmed' DESC,"
        "i.status='unknown' DESC,attempted DESC,t.created_at,i.position",
        (start.timestamp(), end.timestamp(), json.dumps(extra), start.timestamp()),
    )
    views = {}
    ids = [item["id"] for item in records if item["status"] == "confirmed"]
    for sample in engine.store.rows(
        "SELECT item_id,external_reference,source,json_extract(metrics,'$.views') n FROM engagement_snapshots "
        "WHERE item_id IN (SELECT value FROM json_each(?)) AND status IN ('complete','partial') "
        "AND json_type(metrics,'$.views') IN ('integer','real') ORDER BY observed_at,id",
        (json.dumps(ids),),
    ):
        counts = views.setdefault((sample["item_id"], sample["external_reference"]), {})
        counts["latest"] = sample["n"]
        if sample["source"] in ("fxembed_1h", "fxembed_24h"):
            counts[sample["source"].split("_")[1]] = sample["n"]
    seen = set()
    for item in records:
        row = rows.get(item["account_id"])
        if row is None:
            continue
        state = (
            "attempted"
            if item["attempted"]
            else "held"
            if item["held"]
            else {"active": "queued", "paused": "paused", "draft": "draft"}.get(item["state"])
            if item["waiting"]
            else None
        )
        if not state:
            continue
        key = root_key(item["target"] or "")
        if key in seen:
            if "重复目标" not in row["alerts"]:
                row["alerts"].append("重复目标")
            continue
        seen.add(key)
        row[state] += 1
        row["ns_project" if item["project"] == "nscandy" else "aurax_project"] += 1
        body = item["body"] or ""
        kind = (
            "ns_mention"
            if re.search(r"(?<![a-z])(?:ns\s*candy|candy\s*yoga)(?![a-z])", body, re.I)
            else "aurax_mention"
            if re.search(r"aura\s*x|6779545792|com\.insvideo\.app", body, re.I)
            else "conversation"
        )
        row[kind] += 1
        if item["status"] == "confirmed" and item["verified"] == 1 and item["external_reference"]:
            row["confirmed"] += 1
            counts = views.get((item["id"], item["external_reference"]), {})
            for key, field, samples in (
                ("latest", "reply_views", "view_samples"),
                ("1h", "views_1h", "samples_1h"),
                ("24h", "views_24h", "samples_24h"),
            ):
                if key in counts:
                    row[field] = (row[field] or 0) + counts[key]
                    row[samples] += 1
            if kind == "conversation":
                row["confirmed_conversation"] += 1
            if kind == "ns_mention":
                row["confirmed_website_mentions"] += 1
                key = hashlib.sha256(
                    "\n".join([item["account_id"], item["target"], body]).encode()
                ).hexdigest()
                if item["project"] == "nscandy" and key in approved:
                    row["confirmed_recommendations"] += 1
        elif item["status"] == "failed_known":
            row["failed_known"] += 1
        elif item["status"] in ("unknown", "confirmed"):
            row["unknown"] += 1
    for row in rows.values():
        occupied = row["ns_project"] + row["aurax_project"]
        row["unassigned"] = max(0, row["target"] - occupied)
        row["confirmed_gap"] = max(0, row["target"] - row["confirmed"])
        # Draft tasks need time/permission review. Unknown receipts remain reserved,
        # never treated as successes. Only unbound vetted drafts count here.
        row["review_gap"] = max(0, row["confirmed_gap"] - row["queued"] - row["unknown"])
        row["drafts_to_recheck"] = row["draft"]
        row["fresh_unbound"] = review.get("fresh_by_account", {}).get(row["account"], 0)
        row["prepare_gap"] = max(0, row["review_gap"] - row["fresh_unbound"])
        row["views_missing"] = row["confirmed"] - row["view_samples"]
        if row["unknown"]:
            row["alerts"].append("核对原回执，勿重发")
        if row["unassigned"]:
            row["alerts"].append(f"未分配 {row['unassigned']}")
        if occupied > row["target"]:
            row["alerts"].append("超出目标，请复核")
        if row["ns_target"] and row["confirmed_recommendations"] < row["ns_target"]:
            row["alerts"].append("网站推荐未达计划")
        if row["paused"] or row["held"]:
            row["alerts"].append("需排查暂停项")
    if extra:
        return dict(
            start=start.isoformat(),
            end=end.isoformat(),
            day=day,
            accounts=list(rows.values()),
            review=review,
            carry_items=extra,
            basis="本计划日新建项加明确接续条目，排除计划日前的尝试，逐讨论核实回执。",
        )
    return dict(
        start=start.isoformat(),
        end=end.isoformat(),
        day=day,
        accounts=list(rows.values()),
        review=review,
        basis="按北京时间 23 点起新建的任务统计，每个讨论计一次。已发需有核验回执，网站推荐还需匹配通过复核的账号、目标和正文。观看样本缺失单列。",
    )

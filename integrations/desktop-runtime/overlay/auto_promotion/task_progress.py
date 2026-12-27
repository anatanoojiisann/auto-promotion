"""Task-scoped operational progress, distinct from service process availability."""

import json
from collections import Counter

from .delivery_policy import item_deadline
from .health_checks import AUTH, RESTRICTED, VERIFICATION
from .models import epoch


def progress(engine, task):
    now = engine.clock()
    items = task.get("items")
    if items is None:
        items = engine.store.rows(
            "SELECT * FROM items WHERE task_id=? ORDER BY position", (task["id"],)
        )
    policy = task["policy"]
    if isinstance(policy, str):
        policy = json.loads(policy)
    counts = Counter(i["status"] for i in items)
    manual = sum(
        (json.loads(i["payload"]) if isinstance(i["payload"], str) else i["payload"]).get(
            "execution_mode"
        )
        == "manual"
        for i in items
    )
    attempted = sum(bool(i.get("attempt_id")) for i in items)
    pending = counts["unknown"] + counts["scheduled"] + counts["manual_attention"]
    last = engine.store.one(
        "SELECT at,kind,details FROM audit WHERE task_id=? ORDER BY at DESC,id DESC LIMIT 1",
        (task["id"],),
    )
    pause = engine.store.one(
        "SELECT at,details FROM audit WHERE task_id=? AND kind='task.paused' ORDER BY id DESC LIMIT 1",
        (task["id"],),
    )
    jobs = engine.store.rows(
        "SELECT state,available_at,expires_at,result FROM execution_jobs WHERE task_id=? AND state IN ('pending','leased')",
        (task["id"],),
    )
    reasons = []
    next_times = []
    for job in jobs:
        wait = json.loads(job["result"]).get("control_wait") or {}
        if wait.get("reason"):
            reasons.append(wait["reason"])
            if (wait.get("retry_at") or 0) > now:
                next_times.append(wait["retry_at"])
        if job["available_at"] > now:
            next_times.append(job["available_at"])
    outstanding = [i for i in items if i["status"] == "not_attempted"]
    preflight = engine.store.rows(
        "SELECT e.item_id,i.account_id,i.status,e.stage,e.reason,e.observed_at,b.failures,b.retry_at "
        "FROM desktop_executor_preflight_errors e JOIN items i ON i.id=e.item_id "
        "LEFT JOIN desktop_preflight_backoff b ON b.item_id=i.id WHERE i.task_id=? ORDER BY e.observed_at DESC",
        (task["id"],),
    )
    for failure in preflight:
        if engine.store.one(
            "SELECT 1 FROM meta WHERE key=?", ("desktop.preflight.hold:" + failure["item_id"],)
        ):
            failure.update(held=True, retry_at=None)
            reasons.append("DesktopPreflightHeld")
    if task["state"] == "active":
        for failure in preflight:
            if failure["status"] == "not_attempted":
                reasons.append(failure["reason"])
                if (failure["retry_at"] or 0) > now:
                    next_times.append(failure["retry_at"])
    eligible = []
    senders = {
        a["id"]: a
        for a in engine.store.rows("SELECT id,platform,next_at,cooldown_until FROM accounts")
    }
    for item in outstanding:
        sender = senders.get(item["account_id"])
        earliest = max(
            item["due_at"],
            epoch(policy["starts_at"]),
            (sender or {}).get("next_at", 0),
            (sender or {}).get("cooldown_until", 0),
            task.get("next_at", 0) if policy.get("pacing_scope", "task") == "task" else 0,
        )
        eligible.append(earliest)
    if eligible and not reasons:
        next_times.append(max(now, min(eligible)))
    all_confirmed = bool(items) and counts["confirmed"] == len(items)
    outcome = (
        "confirmed"
        if all_confirmed
        else "pending_verification"
        if pending
        else "partial"
        if counts["confirmed"]
        else "zero_confirmed"
    )
    state = task["state"]
    if state == "draft":
        state, label = "awaiting_start", "待启动"
    elif state == "paused":
        label = "已暂停"
    elif state == "cancelled":
        label = "已取消"
    elif state == "completed":
        label = {
            "confirmed": "全部确认",
            "partial": "部分交付",
            "zero_confirmed": "执行结束 · 零确认",
            "pending_verification": "执行结束 · 待核验",
        }[outcome]
    elif counts["executing"]:
        state, label = "executing", "正在处理本任务"
    elif reasons:
        state, label = "blocked", "等待恢复"
    elif eligible and min(eligible) > now:
        state, label = "scheduled", "等待计划时间"
    elif outstanding:
        state, label = "awaiting_executor", "等待执行端领取"
        reasons.append("executor_not_claimed")
        if any(
            engine.store.one(
                "SELECT 1 FROM meta_browser_accounts WHERE account_id=?", (i["account_id"],)
            )
            for i in outstanding
        ):
            online = engine.store.one(
                "SELECT 1 FROM desktop_executors WHERE heartbeat_at>? AND state='online' "
                "AND account_id IN (SELECT account_id FROM items WHERE task_id=?)",
                (now - 70, task["id"]),
            )
            if not online:
                reasons.append("desktop_executor_offline")
    elif counts["manual_attention"]:
        state, label = "manual_attention", "等待人工提交"
    else:
        state, label = (
            "pending_verification" if pending else "active",
            "等待回执" if pending else "准备执行",
        )
    if task["state"] == "active" and outstanding:
        checks = task.get("account_checks", [])
        reasons.extend(c["reason"] for c in checks if not c.get("ready") and c.get("reason"))
        if state != "executing" and any(not c.get("ready") for c in checks):
            state, label = "blocked", "等待恢复"
        next_times.extend(
            c["retry_at"] for c in checks if not c.get("ready") and (c.get("retry_at") or 0) > now
        )
    if task["state"] == "active" and reasons:
        # A due item is not evidence that its blocked executor can check immediately.
        next_times = [at for at in next_times if at > now]
        if not next_times:
            next_times.append(now + 30)
    deadlines = [
        item_deadline(
            policy,
            i["due_at"],
            json.loads(i["payload"])["action"]
            if isinstance(i["payload"], str)
            else i["payload"]["action"],
        )
        for i in outstanding
    ]
    if (
        task["state"] == "active"
        and eligible
        and not counts["executing"]
        and policy.get("dispatch_policy") == "desktop_window_v1"
    ):
        if any(
            at >= end
            and senders.get(i["account_id"], {}).get("platform") in ("facebook", "instagram")
            for at, end, i in zip(eligible, deadlines, outstanding)
        ):
            reasons.append("interaction_schedule_pacing_blocked")
            state, label = "blocked", "账号间隔超出执行窗口"
        if next_times and min(eligible) > now:
            next_times = [max(min(eligible), t) for t in next_times]
    from .readiness import REASONS

    messages = {
        **REASONS,
        "executor_not_claimed": "到点后尚未领取",
        "LocalPrimaryAccountNotAuthorized": "本机主控登记缺失或失效，执行端无法领取",
        "ExecutorRequestUnavailable": "执行端预检请求被拒绝，请核对账号间隔及服务端审计",
        "desktop_executor_offline": "桌面执行端尚未连接",
        "DesktopLoginRequired": "浏览器需要重新登录",
        "DesktopPlatformVerification": "平台要求账号核验",
        "DesktopIdentityMismatch": "当前浏览器账号与登记账号不同",
        "DesktopIdentityUnverified": "尚未读到能确认登记账号的页面证据",
        "UniqueReplyControlsRequired": "原帖内未能定位唯一的评论控件",
        "FacebookOriginalPostNotReady": "尚未看到匹配作者和链接的 Facebook 原帖",
        "FacebookOriginalPostAmbiguous": "发现多个匹配的 Facebook 原帖容器",
        "FacebookCommentEditorNotReady": "Facebook 原帖已确认，评论框尚未加载",
        "FacebookCommentEditorAmbiguous": "Facebook 原帖区域内有多个评论框",
        "ExactTargetRequired": "当前页面与冻结的目标不一致",
        "PossibleDuplicateReply": "原帖中已出现相同回复",
        "ExistingDraft": "评论框已有其他草稿",
        "SubmitControlDisabled": "发布按钮尚不可用",
        "SubmitControlUnavailable": "尚未出现发布按钮",
        "BrowserContextClosed": "浏览器会话关闭，等待重新连接",
        "x_challenge": "存在发送限制记录，请查看记录时间与最新连接检查",
    }
    action_names = {
        "items.saved": "保存草稿",
        "task.created": "创建任务",
        "task.started": "启动任务",
        "task.paused": "暂停任务",
        "task.execution_finished": "本批执行结束",
        "attempt.claimed": "领取条目",
        "attempt.confirmed": "确认回执",
        "attempt.unknown": "等待回执核验",
    }
    return {
        "manual_items": manual,
        "manual_attention": counts["manual_attention"],
        "manual_note": "人工条目需要本人提交并核实回执，启动任务不会自动发布这些条目。"
        if manual
        else None,
        "earliest_execution_at": min(eligible) if eligible else None,
        "desktop_preflight_errors": preflight,
        "blocker_details": [
            {"reason": code, "message": messages.get(code, code)} for code in dict.fromkeys(reasons)
        ],
        "state": state,
        "label": label,
        "outcome": outcome,
        "planned": len(items),
        "attempted": attempted,
        "confirmed": counts["confirmed"],
        "unknown": counts["unknown"],
        "missed": counts["missed"],
        "failed_known": counts["failed_known"],
        "not_attempted": counts["not_attempted"],
        "pending_verification": pending,
        "blockers": list(dict.fromkeys(reasons)),
        "next_check_at": min(next_times) if task["state"] == "active" and next_times else None,
        "deadline": min(deadlines) if deadlines else epoch(policy["ends_at"]),
        "can_self_recover": (
            False
            if any(
                code in AUTH | RESTRICTED | VERIFICATION
                or code
                in {
                    "x_challenge",
                    "x_login_required",
                    "x_account_restricted",
                    "global_stop",
                    "live_writes_disabled",
                    "DesktopLoginRequired",
                    "DesktopPlatformVerification",
                    "DesktopIdentityMismatch",
                    "LocalPrimaryAccountNotAuthorized",
                    "interaction_schedule_pacing_blocked",
                }
                for code in reasons
            )
            else True
            if reasons
            else None
        ),
        "last_action": {
            "at": last["at"],
            "kind": last["kind"],
            "label": action_names.get(last["kind"], last["kind"]),
        }
        if last
        else None,
        "pause": {"at": pause["at"], **json.loads(pause["details"])} if pause else None,
    }


def list_tasks(engine, limit=100, *, monitor_since=None):
    from .store import decode

    if monitor_since is None:
        rows = engine.store.rows("SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,))
    else:
        rows = engine.store.rows(
            "SELECT * FROM tasks WHERE state='active' OR "
            "(state IN ('completed','paused') AND updated_at>=?)",
            (monitor_since,),
        )
    result = []
    for row in rows:
        task = decode(row, "policy", "account_ids", "account_snapshot", "manifest")
        items = engine.store.rows("SELECT * FROM items WHERE task_id=?", (row["id"],))
        task["items"] = items
        task["account_checks"] = (
            [engine.account_readiness(task, engine.account(aid)) for aid in task["account_ids"]]
            if task["state"] == "active"
            else []
        )
        view = progress(engine, task)
        result.append(
            {
                k: task[k]
                for k in (
                    "id",
                    "name",
                    "mode",
                    "state",
                    "phase",
                    "created_at",
                    "updated_at",
                    "account_snapshot",
                )
            }
        )
        result[-1].update(summary=dict(Counter(i["status"] for i in items)), progress=view)
    return result


def monitor(engine):
    now = engine.clock()
    active = list_tasks(engine, monitor_since=now - 86400)
    incidents = {}
    for task in active:
        p = task["progress"]
        if (
            task["state"] == "completed"
            and p["outcome"] != "confirmed"
            and task["updated_at"] >= now - 86400
        ):
            incidents[(task["id"], "delivery_incomplete")] = p
        if task["state"] == "paused" and task["updated_at"] >= now - 86400:
            incidents[(task["id"], "task_paused")] = p
        if task["state"] == "active":
            if p["manual_attention"]:
                incidents[(task["id"], "manual_publication_required")] = p
            for reason in p["blockers"]:
                incidents[(task["id"], reason)] = p
            if p["not_attempted"] and 0 < p["deadline"] - now <= 900:
                incidents[(task["id"], "delivery_deadline_approaching")] = p
    # A discovery goal is a durable request to prepare work. Plain drafts are not monitored.
    from .discovery_service import status

    for row in engine.store.rows("SELECT batch_id FROM discovery_settings WHERE enabled=1"):
        s = status(engine, row["batch_id"])
        if s["state"] in {"blocked", "exhausted"}:
            incidents[(row["batch_id"], "discovery_" + s["state"])] = s
    from .local_wake import review_alerts

    with engine.store.connect() as db:
        for task_id, alert in review_alerts(db, now).items():
            incidents[(task_id, alert["reason"])] = alert
    with engine.store.connect(write=True) as db:
        for (identifier, reason), details in incidents.items():
            db.execute(
                "INSERT INTO local_notices VALUES(?,?,?,?,?,NULL) ON CONFLICT(object_id,reason) "
                "DO UPDATE SET details=excluded.details,last_seen=excluded.last_seen,resolved_at=NULL",
                (identifier, reason, json.dumps(details, ensure_ascii=False), now, now),
            )
        for row in db.execute(
            "SELECT object_id,reason FROM local_notices WHERE resolved_at IS NULL"
        ).fetchall():
            if (row["object_id"], row["reason"]) not in incidents:
                db.execute(
                    "UPDATE local_notices SET resolved_at=? WHERE object_id=? AND reason=?",
                    (now, row["object_id"], row["reason"]),
                )
    return {"active": len(incidents)}


def notices(engine):
    return [
        {**row, "details": json.loads(row["details"])}
        for row in engine.store.rows(
            "SELECT * FROM local_notices ORDER BY resolved_at IS NULL DESC,last_seen DESC LIMIT 100"
        )
    ]

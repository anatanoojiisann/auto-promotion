"""Resident desktop round coordinator for the first, simulation-only rollout."""

import json
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Literal

from .alert_store import AlertStore
from .aurax_round_schedule import BEIJING, round_window
from .content_queue import Assignment, ContentBatch, ContentDraft, ContentQueue
from .core import Conflict
from .models import Policy, TaskInput, canonical, digest

MINIMUM = 7
PLATFORMS = {"x", "instagram", "facebook"}
PENDING = {None, "not_attempted", "claimed", "executing"}
REVIEW_WINDOW = 90


def required_high(total):
    return (2 * total + 4) // 5


def local_iso(timestamp):
    return datetime.fromtimestamp(timestamp, BEIJING).isoformat()


def hourly_spacing(account):
    return max(
        account["min_interval"],
        (3600 + account["hourly_limit"] - 1) // account["hourly_limit"],
    )


@dataclass(frozen=True)
class SimulatedCandidate:
    account_id: str
    discussion_id: str
    target: str
    reply: str
    priority: Literal["P0", "P1", "P2"]
    region: str
    region_evidence: str
    available_at: float
    readable_at: float
    expires_at: float
    resolved_at: float | None = None


def is_high(candidate):
    return (
        candidate["priority"] in {"P0", "P1"}
        and candidate["region"] in {"US", "CA"}
        and bool(candidate["region_evidence"].strip())
    )


class LocalRounds:
    def __init__(self, engine):
        self.engine = engine
        self.store = engine.store
        self.clock = engine.clock
        self.content = ContentQueue(engine)

    def register_simulation(self, day: date, account_ids, candidates):
        ids = list(account_ids)
        if not ids or len(ids) != len(set(ids)):
            raise ValueError("RoundRequiresDistinctAccounts")
        accounts = {identifier: self.engine.account(identifier) for identifier in ids}
        if any(
            a["mode"] != "simulation" or a["platform"] not in PLATFORMS
            for a in accounts.values()
        ):
            raise Conflict("RoundSimulationRequiresSimulationAccounts")
        identifier = "aurax-simulation-" + day.isoformat()
        with self.store.connect(write=True) as db:
            db.execute(
                "INSERT INTO aurax_rounds VALUES(?,?,?,NULL,NULL)",
                (identifier, day.isoformat(), canonical(ids)),
            )
            for candidate in candidates:
                if (
                    candidate.account_id not in accounts
                    or candidate.priority not in {"P0", "P1", "P2"}
                    or not candidate.discussion_id
                    or not candidate.reply.strip()
                    or not candidate.available_at
                    <= candidate.readable_at
                    < candidate.expires_at
                ):
                    raise ValueError("InvalidSimulatedCandidate")
                db.execute(
                    "INSERT INTO aurax_round_candidates(round_id,platform,discussion_id,account_id,"
                    "target,reply,priority,region,region_evidence,available_at,readable_at,expires_at,"
                    "resolved_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        identifier,
                        accounts[candidate.account_id]["platform"],
                        candidate.discussion_id,
                        candidate.account_id,
                        candidate.target,
                        candidate.reply,
                        candidate.priority,
                        candidate.region,
                        candidate.region_evidence,
                        candidate.available_at,
                        candidate.readable_at,
                        candidate.expires_at,
                        candidate.resolved_at,
                    ),
                )
        return identifier

    @staticmethod
    def _event(db, identifier, kind, now, details):
        db.execute(
            "INSERT OR IGNORE INTO aurax_round_events VALUES(?,?,?,?,NULL)",
            (identifier, kind, now, canonical(details)),
        )

    @staticmethod
    def _rows(db, identifier):
        return [
            dict(row)
            for row in db.execute(
                "SELECT c.*,i.status AS receipt_status,i.external_reference,t.state AS task_state "
                "FROM aurax_round_candidates c LEFT JOIN items i ON i.task_id=c.task_id "
                "LEFT JOIN tasks t ON t.id=c.task_id WHERE c.round_id=? "
                "ORDER BY c.priority,c.available_at,c.discussion_id",
                (identifier,),
            )
        ]

    @staticmethod
    def _account_plan(account, attempts, now, close):
        if account["disabled"] or account["outbound_block"] or not account["writable"]:
            return now, 0
        spacing = hourly_spacing(account)
        after_latest = attempts[-1] + spacing if attempts else now
        cursor = max(now, after_latest, account["next_at"], account["cooldown_until"])
        counts = Counter(int(t // 86400) for t in attempts)
        earliest, slots = close, 0
        while cursor < close:
            day = int(cursor // 86400)
            if counts[day] >= account["daily_limit"]:
                cursor = (day + 1) * 86400
                continue
            earliest = min(earliest, cursor)
            slots += 1
            counts[day] += 1
            cursor += spacing
        return earliest, slots

    @staticmethod
    def _confirmed(rows):
        return [
            r
            for r in rows
            if r["receipt_status"] == "confirmed"
            and (r["external_reference"] or "").startswith("simulation://")
        ]

    def _reconcile(self, rows, accounts):
        confirmed = self._confirmed(rows)
        count = Counter(row["account_id"] for row in confirmed)
        high = sum(is_high(row) for row in confirmed)
        minimum = MINIMUM * len(accounts)
        high_minimum = required_high(max(minimum, len(confirmed)))
        per_account = {
            key: {
                "label": value["label"],
                "platform": value["platform"],
                "confirmed": count[key],
                "missing": max(0, MINIMUM - count[key]),
            }
            for key, value in accounts.items()
        }
        return {
            "mode": "simulation",
            "confirmed": len(confirmed),
            "minimum": minimum,
            "high_intent": high,
            "high_intent_required": high_minimum,
            "high_intent_percent": round(100 * high / len(confirmed), 2)
            if confirmed
            else 0,
            "pending_receipts": sum(row["receipt_status"] == "unknown" for row in rows),
            "accounts": per_account,
            "complete": all(not a["missing"] for a in per_account.values())
            and high >= high_minimum,
        }

    def _advance(self, run, accounts):
        bounds = round_window(date.fromisoformat(run["day"]))
        now = self.clock()
        start, close = bounds.start.timestamp(), bounds.close.timestamp()
        identifier = run["id"]
        with self.store.connect(write=True) as db:
            if (
                db.execute(
                    "SELECT closed_at FROM aurax_rounds WHERE id=?", (identifier,)
                ).fetchone()[0]
                is not None
            ):
                return []
            rows = self._rows(db, identifier)
            histories = {key: [] for key in accounts}
            for key in accounts:
                histories[key] = [
                    r[0]
                    for r in db.execute(
                        "SELECT started_at FROM attempts WHERE account_id=? AND started_at>=? "
                        "ORDER BY started_at",
                        (key, now - 86400),
                    )
                ]
            plans = {
                key: self._account_plan(account, histories[key], max(now, start), close)
                for key, account in accounts.items()
            }
            if (
                db.execute(
                    "SELECT initialized_at FROM aurax_rounds WHERE id=?", (identifier,)
                ).fetchone()[0]
                is None
            ):
                visible = [
                    r
                    for r in rows
                    if r["readable_at"] <= now
                    and r["expires_at"] > start
                    and (r["resolved_at"] is None or r["resolved_at"] > start)
                ]
                reachable = Counter(r["account_id"] for r in visible)
                problems = {
                    a["label"]: {
                        "account_id": key,
                        "capacity": plans[key][1],
                        "reason": "account_unready"
                        if not a["writable"]
                        else "insufficient_window_capacity",
                    }
                    for key, a in accounts.items()
                    if plans[key][1] < MINIMUM
                }
                self._event(
                    db,
                    identifier,
                    "initialized",
                    now,
                    {
                        "late": now >= bounds.initialize.timestamp() + 60,
                        "problems": problems,
                        "can_start": now < close
                        and any(capacity > 0 for _, capacity in plans.values()),
                        "visible_candidates": sum(reachable.values()),
                        "missing_source_candidates": sum(
                            max(0, MINIMUM - reachable[key]) for key in accounts
                        ),
                        "missing_high_intent": max(
                            0,
                            required_high(MINIMUM * len(accounts))
                            - sum(is_high(r) for r in visible),
                        ),
                    },
                )
                db.execute(
                    "UPDATE aurax_rounds SET initialized_at=? WHERE id=?",
                    (now, identifier),
                )
            if now >= close:
                self._event(
                    db, identifier, "closed", now, self._reconcile(rows, accounts)
                )
                db.execute(
                    "UPDATE aurax_rounds SET closed_at=? WHERE id=?", (now, identifier)
                )
                return []
            if now < start:
                return []
            self._event(db, identifier, "started", now, {"scheduled_at": start})
            confirmed = self._confirmed(rows)
            sent = Counter(r["account_id"] for r in confirmed)
            pending = [
                r
                for r in rows
                if r["state"] == "reserved" and r["receipt_status"] in PENDING
            ]
            committed = Counter(r["account_id"] for r in pending)
            if now >= bounds.refill.timestamp():
                # An existing task only covers an outstanding slot if it can run before silence.
                ready_counts = {
                    key: min(committed[key], plans[key][1]) for key in accounts
                }
                missing = {
                    key: max(0, MINIMUM - sent[key] - ready_counts[key])
                    for key in accounts
                }
                projected = sum(
                    max(MINIMUM, sent[key] + ready_counts[key]) for key in accounts
                )
                pending_high = Counter(r["account_id"] for r in pending if is_high(r))
                high_covered = sum(is_high(r) for r in confirmed) + sum(
                    min(ready_counts[key], pending_high[key]) for key in accounts
                )
                self._event(
                    db,
                    identifier,
                    "refill",
                    now,
                    {
                        "scheduled_at": bounds.refill.timestamp(),
                        "missing": missing,
                        "to_find": sum(missing.values()),
                        "high_intent_missing": max(
                            0, required_high(projected) - high_covered
                        ),
                    },
                )
            chosen = []
            ordinary = sum(not is_high(r) for r in confirmed + pending)
            high = len(confirmed) + len(pending) - ordinary
            target = sum(max(MINIMUM, sent[key] + committed[key]) for key in accounts)
            for key, (earliest, capacity) in plans.items():
                if committed[key] or not capacity or earliest > now:
                    continue
                for candidate in sorted(rows, key=lambda row: not is_high(row)):
                    if (
                        candidate["account_id"] != key
                        or candidate["state"] != "waiting"
                        or candidate["available_at"] > now
                    ):
                        continue
                    if (
                        candidate["expires_at"] <= now
                        or candidate["resolved_at"] is not None
                        and candidate["resolved_at"] <= now
                    ):
                        self._set_candidate(db, candidate, "no_longer_eligible")
                        continue
                    if candidate["readable_at"] > now:
                        continue
                    if sent[key] >= MINIMUM and (
                        not is_high(candidate) or high >= required_high(target)
                    ):
                        continue
                    if not is_high(candidate) and ordinary >= target - required_high(
                        target
                    ):
                        continue
                    self._set_candidate(db, candidate, "reserved", now)
                    candidate["scheduled_at"] = now
                    chosen.append(candidate)
                    if is_high(candidate):
                        high += 1
                        if sent[key] >= MINIMUM:
                            target += 1
                    else:
                        ordinary += 1
                    break
            return [
                r for r in pending if not r["task_id"] or r["task_state"] == "draft"
            ] + chosen

    @staticmethod
    def _set_candidate(db, candidate, state, scheduled_at=None):
        db.execute(
            "UPDATE aurax_round_candidates SET state=?,scheduled_at=? "
            "WHERE round_id=? AND platform=? AND discussion_id=?",
            (
                state,
                scheduled_at,
                candidate["round_id"],
                candidate["platform"],
                candidate["discussion_id"],
            ),
        )

    def _handoff(self, run, candidate, account):
        bounds = round_window(date.fromisoformat(run["day"]))
        now = self.clock()
        if now >= bounds.close.timestamp():
            return
        expires = min(
            candidate["expires_at"],
            candidate["scheduled_at"] + REVIEW_WINDOW,
            bounds.close.timestamp(),
        )
        # A process may have stopped between reserving a candidate and creating its task.
        if (
            now >= expires
            or candidate["resolved_at"] is not None
            and now >= candidate["resolved_at"]
        ):
            with self.store.connect(write=True) as db:
                self._set_candidate(db, candidate, "no_longer_eligible")
            return
        stable = digest([run["id"], candidate["platform"], candidate["discussion_id"]])
        entry = self.content.put(
            ContentDraft(
                idempotency_key=stable,
                platform=candidate["platform"],
                action="reply" if candidate["platform"] == "x" else "comment",
                target=candidate["target"],
                text=candidate["reply"],
                context={"is_test": True},
            )
        )
        task = self.content.materialize(
            ContentBatch(
                idempotency_key=stable,
                task=TaskInput(
                    name="AuraX round · simulation",
                    account_ids=[account["id"]],
                    policy=Policy(
                        project_id="aurax",
                        aurax_round_date=bounds.start.date(),
                        pacing_scope="account",
                        starts_at=bounds.start.isoformat(),
                        ends_at=local_iso(expires),
                        min_interval=hourly_spacing(account),
                        daily_limit=account["daily_limit"],
                    ),
                ),
                assignments=[
                    Assignment(
                        content_id=entry["id"],
                        account_id=account["id"],
                        scheduled_at=local_iso(candidate["scheduled_at"]),
                    )
                ],
            )
        )
        task_id = task["task_id"]
        with self.store.connect(write=True) as db:
            db.execute(
                "UPDATE aurax_round_candidates SET task_id=? "
                "WHERE round_id=? AND platform=? AND discussion_id=?",
                (task_id, run["id"], candidate["platform"], candidate["discussion_id"]),
            )
        if self.engine.task(task_id)["state"] == "draft":
            self.engine.start_task(task_id, source="aurax_round_simulation")

    def _publish_notices(self):
        events = self.store.rows(
            "SELECT * FROM aurax_round_events WHERE kind IN ('initialized','closed') AND notice_id IS NULL"
        )
        if not events:
            return
        alerts = AlertStore(
            Path(self.store.path).parent / "aurax-simulation-alerts.db",
            clock=self.clock,
        )
        for event in events:
            details = json.loads(event["details"])
            if event["kind"] == "initialized":
                problem = (
                    "有问题：" + "、".join(details["problems"])
                    if details["problems"]
                    else "未发现账号问题"
                )
                words = (
                    f"{problem}。候选待补 {details['missing_source_candidates']} 条，"
                    f"高意向待补 {details['missing_high_intent']} 条。"
                )
                words += "可开跑。" if details["can_start"] else "本轮无法开跑。"
                if details["late"]:
                    words += "午夜初始化漏跑，已补检。"
                title = "AuraX 轮次初始化"
            else:
                title = "AuraX 轮次截止"
                words = (
                    f"确认 {details['confirmed']}/{details['minimum']} 条，"
                    f"高意向 {details['high_intent']}/{details['high_intent_required']} 条。"
                )
            with alerts.connect(write=True) as db:
                key = event["round_id"] + ":" + event["kind"]
                notice = alerts.enqueue(
                    db, key, "aurax_simulation", f"[模拟] {title}。{words}"
                )
            with self.store.connect(write=True) as db:
                db.execute(
                    "UPDATE aurax_round_events SET notice_id=? WHERE round_id=? AND kind=?",
                    (notice, event["round_id"], event["kind"]),
                )

    def tick(self):
        for run in self.store.rows(
            "SELECT * FROM aurax_rounds WHERE closed_at IS NULL"
        ):
            if (
                self.clock()
                < round_window(date.fromisoformat(run["day"])).initialize.timestamp()
            ):
                continue
            accounts = {
                key: self.engine.account(key) for key in json.loads(run["account_ids"])
            }
            if any(a["mode"] != "simulation" for a in accounts.values()):
                raise Conflict("RoundSimulationRequiresSimulationAccounts")
            for candidate in self._advance(run, accounts):
                try:
                    self._handoff(run, candidate, accounts[candidate["account_id"]])
                except Conflict as exc:
                    # Preserve the reservation and idempotency key for the next tick.
                    self.store.audit_best_effort(
                        "aurax_round.handoff_wait",
                        {
                            "round_id": run["id"],
                            "account_id": candidate["account_id"],
                            "reason": str(exc),
                        },
                    )
        self._publish_notices()

    def events(self, identifier):
        return [
            {**row, "details": json.loads(row["details"])}
            for row in self.store.rows(
                "SELECT * FROM aurax_round_events WHERE round_id=? ORDER BY at,rowid",
                (identifier,),
            )
        ]

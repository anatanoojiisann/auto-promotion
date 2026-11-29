"""Run one AuraX round against the original local queue with a synthetic clock."""

import argparse
import json
from datetime import date, timedelta
from pathlib import Path

from .alert_store import AlertStore
from .aurax_round_schedule import round_window
from .aurax_rounds import LocalRounds, SimulatedCandidate, local_iso
from .core import Engine
from .interaction_simulation import OfflineRegistry
from .models import AccountInput
from .queue_store import JobQueue, job_scope
from .store import Store


class RoundSimulationRegistry(OfflineRegistry):
    def call(self, account, operation, payload):
        if account["mode"] != "simulation":
            raise AssertionError("LivePlatformCallInRoundSimulation")
        return super().call(account, operation, payload)


def simulation_candidates(day, accounts):
    bounds = round_window(day)
    platforms = {
        "x": "https://x.com/ap_synthetic/status/{}",
        "instagram": "https://www.instagram.com/p/APsim_{}/",
        "facebook": "https://www.facebook.com/groups/12345678/posts/{}/",
    }
    for index, account in enumerate(accounts):
        platform = account["platform"]
        for slot in range(8):
            identity = str(30100001 + 100 * index + slot)
            meta = platform != "x"
            available = bounds.refill if meta and slot >= 6 else bounds.initialize
            readable = (
                bounds.close - timedelta(minutes=50)
                if platform == "facebook" and slot == 6
                else available
            )
            is_high = slot < 3 if platform != "facebook" else slot in {0, 6, 7}
            yield SimulatedCandidate(
                account_id=account["id"],
                discussion_id=identity,
                target=platforms[platform].format(identity),
                reply=f"Test the label edge against the first frame in synthetic scene {identity}.",
                priority="P0" if is_high else "P2",
                region="US" if is_high else "",
                region_evidence="Synthetic public US location" if is_high else "",
                available_at=available.timestamp(),
                readable_at=readable.timestamp(),
                expires_at=(bounds.close + timedelta(hours=1)).timestamp(),
                resolved_at=available.timestamp() if slot == 7 else None,
            )


def sender_step(engine):
    queue = JobQueue(engine)
    queue.sync()
    for platform in ("x", "instagram", "facebook"):
        for _ in range(7):
            job = queue.claim("simulation." + platform, "aurax-round-acceptance")
            if not job:
                break
            with job_scope(job), engine.adapters.execution_job(job):
                engine.run_reference_job(job)
            queue.settle(job)


def notice_step(alerts):
    for _ in range(2):
        notice = alerts.claim()
        if not notice:
            break
        # Settle through the real local outbox, with a fake recipient acknowledgement.
        alerts.settle(notice, {"state": "sent", "reason": "simulation"})


def simulate(day, directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=False)
    bounds = round_window(day)
    mark = [bounds.initialize.timestamp() - 1]
    engine = Engine(
        Store(directory / "round.db"),
        RoundSimulationRegistry(directory),
        clock=lambda: mark[0],
        live_enabled=False,
    )
    accounts = []
    for platform, label, hourly, interval in [
        ("x", name, 3, 480) for name in ("AuraX", "Creator A", "Creator B", "Creator C", "Creator D")
    ] + [
        ("instagram", "Instagram", 2, 1800),
        ("facebook", "Facebook", 1, 3600),
    ]:
        account = engine.add_account(
            AccountInput(
                platform=platform,
                label=label,
                backend_label="sim-" + label,
                mode="simulation",
                hourly_limit=hourly,
                min_interval=interval,
                daily_limit=33,
            )
        )
        engine.check_account(account["id"])
        accounts.append(engine.account(account["id"]))
    engine.set_stop(False)
    runner = LocalRounds(engine)
    identifier = runner.register_simulation(
        day, [a["id"] for a in accounts], list(simulation_candidates(day, accounts))
    )
    alerts = AlertStore(directory / "aurax-simulation-alerts.db", clock=lambda: mark[0])
    close = int(bounds.close.timestamp())
    points = sorted(
        {
            int(bounds.initialize.timestamp()),
            int(bounds.refill.timestamp()),
            close - 50 * 60,
            close,
            close + 60,
            *range(int(bounds.start.timestamp()), int(bounds.start.timestamp()) + 6 * 3600, 600),
        }
    )
    for no, point in enumerate(points):
        mark[0] = point
        if no == 13:
            runner = LocalRounds(
                engine
            )  # Resume from the same database and checkpoints.
        runner.tick()
        sender_step(engine)
        notice_step(alerts)
    events = {
        event["kind"]: {**event, "time": local_iso(event["at"])}
        for event in runner.events(identifier)
    }
    attempts = engine.store.rows(
        "SELECT a.mode,a.started_at,i.external_reference,c.platform,c.account_id "
        "FROM aurax_round_candidates c JOIN items i ON i.task_id=c.task_id "
        "JOIN attempts a ON a.id=i.attempt_id ORDER BY a.started_at,a.id"
    )
    with alerts.connect() as db:
        notices = [
            dict(n)
            for n in db.execute(
                "SELECT id,kind,text,created_at,finished_at,state FROM alert_outbox ORDER BY created_at"
            )
        ]
    excluded = engine.store.one(
        "SELECT COUNT(*) AS excluded FROM aurax_round_candidates WHERE state='no_longer_eligible'"
    )["excluded"]
    expected = events.get("closed", {}).get("details", {})
    checks = {
        "midnight_initialization": events.get("initialized", {}).get("at")
        == bounds.initialize.timestamp(),
        "midnight_notification": len(notices) == 2
        and notices[0]["state"] == "sent"
        and notices[0]["finished_at"] == bounds.initialize.timestamp()
        and "未发现账号问题" in notices[0]["text"],
        "02_start_with_receipt": events.get("started", {}).get("at")
        == bounds.start.timestamp()
        and bool(attempts)
        and attempts[0]["started_at"] == bounds.start.timestamp(),
        "refill_two_hours_before_close": events.get("refill", {}).get("at")
        == bounds.refill.timestamp()
        and events["refill"]["details"]["to_find"] == 2
        and events["refill"]["details"]["high_intent_missing"] == 1,
        "west_coast_23_close": events.get("closed", {}).get("at") == close
        and all(a["started_at"] < close for a in attempts)
        and any(a["started_at"] >= close - 3600 for a in attempts),
        "seven_each": len(expected.get("accounts", {})) == 7
        and all(a["confirmed"] >= 7 for a in expected["accounts"].values()),
        "high_intent_40_percent": expected.get("complete") is True
        and expected["high_intent"] * 5 >= expected["confirmed"] * 2,
        "simulation_only": bool(attempts)
        and all(
            a["mode"] == "simulation"
            and (a["external_reference"] or "").startswith("simulation://")
            for a in attempts
        ),
        "final_review_skips_resolved_target": excluded >= 1,
    }
    result = {
        "mode": "simulation",
        "round_id": identifier,
        "date": day.isoformat(),
        "events": events,
        "notices": notices,
        "checks": checks,
        "outcome": expected,
        "attempts": [{**a, "time": local_iso(a["started_at"])} for a in attempts],
    }
    (directory / "acceptance.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return result


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--date", type=date.fromisoformat, required=True)
    args.add_argument("--output", type=Path, required=True)
    options = args.parse_args()
    result = simulate(options.date, options.output)
    print(
        json.dumps(
            {"checks": result["checks"], "outcome": result["outcome"]},
            ensure_ascii=False,
        )
    )
    return 0 if all(result["checks"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())

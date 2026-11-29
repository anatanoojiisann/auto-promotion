"""Offline checks for the automated desktop round and the resident startup path."""

import tempfile
import time
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from auto_promotion.api import create_app
from auto_promotion.aurax_hours import dispatch_blocker, next_publish_at
from auto_promotion.aurax_round_schedule import LOS_ANGELES, round_window
from auto_promotion.aurax_round_simulation import RoundSimulationRegistry
from auto_promotion.aurax_rounds import LocalRounds, SimulatedCandidate, required_high
from auto_promotion.core import Conflict
from auto_promotion.models import AccountInput, Policy, TaskInput
from fastapi.testclient import TestClient


class ScheduleTests(unittest.TestCase):
    def test_resident_worker_starts_normal_queue_without_interactive_dispatch(self):
        day = date(2026, 11, 30)
        bounds = round_window(day)
        now = [bounds.initialize.timestamp()]
        with tempfile.TemporaryDirectory() as folder:
            app = create_app(
                db_path=Path(folder) / "test.db",
                registry=RoundSimulationRegistry(folder),
                clock=lambda: now[0],
                token="unit-test",
                worker=True,
                pooled_worker=False,
                report_worker=False,
                disable_live_writes=True,
            )
            engine = app.state.engine
            account = engine.add_account(
                AccountInput(
                    platform="x",
                    label="Isolated test",
                    backend_label="round-resident-test",
                    mode="simulation",
                    min_interval=480,
                    daily_limit=20,
                    hourly_limit=3,
                )
            )
            engine.check_account(account["id"])
            engine.set_stop(False)
            identifier = LocalRounds(engine).register_simulation(
                day,
                [account["id"]],
                [
                    SimulatedCandidate(
                        account["id"],
                        "test-thread",
                        "https://x.com/ap_synthetic/status/12345678",
                        "Try comparing the first and last frames before rendering the full test clip.",
                        "P1",
                        "US",
                        "Synthetic region evidence",
                        now[0],
                        now[0],
                        bounds.close.timestamp(),
                    )
                ],
            )
            with (
                patch("auto_promotion.api.WORKER_INTERVAL_SECONDS", 0.4),
                TestClient(app) as client,
            ):
                self._await_notice(client, identifier, "initialized", now[0])
                self.assertFalse(engine.store.rows("SELECT * FROM attempts"))
                now[0] = bounds.start.timestamp()
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    receipt = engine.store.one(
                        "SELECT external_reference FROM items WHERE status='confirmed'"
                    )
                    if receipt:
                        break
                    time.sleep(0.05)
                else:
                    evidence = {
                        "items": engine.store.rows("SELECT status,result FROM items"),
                        "audit": engine.store.rows(
                            "SELECT kind,details FROM audit WHERE kind LIKE 'worker.%' "
                            "OR kind LIKE 'task.%' OR kind LIKE 'aurax_round.%' "
                            "OR kind LIKE 'statistics.error' ORDER BY id DESC LIMIT 20"
                        ),
                        "jobs": engine.store.rows("SELECT pool,state FROM execution_jobs"),
                    }
                    self.fail(f"Resident sender never settled the simulated item: {evidence}")
                self.assertTrue(
                    receipt["external_reference"].startswith("simulation://x/")
                )
                attempt = engine.store.one("SELECT mode,started_at FROM attempts")
                self.assertEqual(
                    dict(attempt), {"mode": "simulation", "started_at": now[0]}
                )

    def test_west_coast_close_and_refill_survive_dst(self):
        for day, close_hour in ((date(2026, 11, 30), 15), (date(2026, 7, 8), 14)):
            with self.subTest(day=day):
                bounds = round_window(day)
                self.assertEqual(bounds.initialize.hour, 0)
                self.assertEqual(bounds.start.hour, 2)
                self.assertEqual(bounds.close.hour, close_hour)
                self.assertEqual(bounds.close.astimezone(LOS_ANGELES).hour, 23)
                self.assertEqual(bounds.refill, bounds.close - timedelta(hours=2))
                policy = Policy(
                    project_id="aurax",
                    aurax_round_date=day,
                    execution_channel="local",
                    execution_channel_source="test",
                    starts_at=bounds.start.isoformat(),
                    ends_at=bounds.close.isoformat(),
                ).model_dump()
                self.assertNotEqual(
                    next_publish_at(bounds.start.timestamp() - 1, policy),
                    bounds.start.timestamp() - 1,
                )
                last_second = bounds.close.timestamp() - 1
                self.assertIsNone(
                    dispatch_blocker(policy, "", last_second, last_second)
                )
                self.assertIsNotNone(
                    dispatch_blocker(policy, "", bounds.close.timestamp(), last_second)
                )
                self.assertIsNotNone(
                    dispatch_blocker(
                        policy, "", bounds.close.timestamp(), last_second, native=True
                    )
                )
                self.assertNotEqual(
                    next_publish_at(last_second, {"project_id": "aurax"}), last_second
                )

    def test_rounded_up_high_intent_uses_actual_total(self):
        self.assertEqual(
            [required_high(total) for total in (7, 49, 50, 51)], [3, 20, 20, 21]
        )

    def test_capacity_survives_utc_quota_reset(self):
        bounds = round_window(date(2026, 11, 30))
        account = {
            "disabled": False,
            "outbound_block": None,
            "writable": True,
            "hourly_limit": 1,
            "daily_limit": 4,
            "min_interval": 3600,
            "next_at": 0,
            "cooldown_until": 0,
        }
        start, capacity = LocalRounds._account_plan(
            account, [], bounds.start.timestamp(), bounds.close.timestamp()
        )
        self.assertEqual(start, bounds.start.timestamp())
        self.assertEqual(capacity, 8)

    def test_resident_worker_notifies_once_and_rejects_live_simulation_accounts(self):
        day = date(2026, 11, 30)
        bounds = round_window(day)
        now = [bounds.initialize.timestamp() - 1]
        with tempfile.TemporaryDirectory() as folder:
            app = create_app(
                db_path=Path(folder) / "test.db",
                registry=RoundSimulationRegistry(folder),
                clock=lambda: now[0],
                token="unit-test",
                worker=True,
                pooled_worker=False,
                report_worker=False,
                disable_live_writes=True,
            )
            engine = app.state.engine
            live = engine.add_account(
                AccountInput(
                    platform="x",
                    label="Should never execute",
                    backend_label="round-live-forbidden",
                    mode="live",
                )
            )
            with self.assertRaises(Conflict):
                LocalRounds(engine).register_simulation(day, [live["id"]], [])
            with self.assertRaises(Conflict):
                engine.create_task(
                    TaskInput(
                        name="live scope mismatch",
                        account_ids=[live["id"]],
                        policy=Policy(
                            project_id="aurax",
                            aurax_round_date=day,
                            starts_at=bounds.start.isoformat(),
                            ends_at=bounds.close.isoformat(),
                        ),
                    )
                )
            # A pace of three hours cannot provide seven sends during this window.
            simulated = engine.add_account(
                AccountInput(
                    platform="facebook",
                    label="Capacity blocked",
                    backend_label="round-capacity-test",
                    mode="simulation",
                    min_interval=10800,
                    daily_limit=20,
                    hourly_limit=1,
                )
            )
            engine.check_account(simulated["id"])
            identifier = LocalRounds(engine).register_simulation(
                day, [simulated["id"]], []
            )
            with (
                patch("auto_promotion.api.WORKER_INTERVAL_SECONDS", 0.02),
                TestClient(app) as client,
            ):
                now[0] = bounds.initialize.timestamp()
                self._await_notice(
                    client, identifier, "initialized", bounds.initialize.timestamp()
                )
                now[0] = bounds.close.timestamp()
                events = self._await_notice(
                    client, identifier, "closed", bounds.close.timestamp()
                )
            self.assertEqual([e["kind"] for e in events], ["initialized", "closed"])
            self.assertTrue(events[0]["details"]["problems"])
            self.assertFalse(events[-1]["details"]["complete"])
            self.assertEqual(events[-1]["details"]["confirmed"], 0)

    def _await_notice(self, client, identifier, kind, timestamp):
        deadline = time.monotonic() + 10
        events = []
        while time.monotonic() < deadline:
            response = client.get(
                "/api/local/aurax-rounds/" + identifier,
                headers={"Authorization": "Bearer unit-test"},
            )
            self.assertEqual(response.status_code, 200, response.text)
            events = response.json()["events"]
            for event in events:
                if event["kind"] == kind and event["notice_id"]:
                    self.assertEqual(event["at"], timestamp)
                    return events
            time.sleep(0.05)
        self.fail(f"Background worker did not settle {kind}: {events}")

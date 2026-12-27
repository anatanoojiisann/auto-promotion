"""Workbench and MCP entry points for local operational work."""

import json
from pathlib import Path

from pydantic import Field

from . import discovery_service, task_progress
from .desktop_executor import DesktopExecutor
from .local_recovery import RecoveryInput, prepare_recovery
from .local_wake import WakeInput, WakeUpdate
from .models import Model
from .promotion_experiments import DemandEvidence, ExperimentInput, Experiments, ReplyReview
from .promotion_links import backfill


class DiscoveryGoal(Model):
    batch_id: str
    target_count: int = Field(default=25, ge=1, le=10000)
    enabled: bool = True


def overview(engine):
    from .promotion_board import board
    from .runtime_identity import capture_runtime

    if not hasattr(engine, "local_runtime"):
        engine.local_runtime = capture_runtime("local_operations")
    return {
        "runtime": engine.local_runtime,
        "promotion_board": board(engine),
        "tasks": task_progress.list_tasks(engine),
        "notices": task_progress.notices(engine),
        "read_contention": [
            {**json.loads(row["details"]), "observed_at": row["at"]}
            for row in engine.store.rows(
                "SELECT at,details FROM (SELECT at,kind,details FROM audit ORDER BY id DESC LIMIT 1000) "
                "WHERE kind='execution.read_contention' ORDER BY at DESC LIMIT 20"
            )
        ],
        "executors": DesktopExecutor(engine).status(),
        "accounts": [
            {
                "id": a["id"],
                "label": a["label"],
                "platform": a["platform"],
                "connection_state": a.get("connection_state"),
                "checked_at": a.get("checked_at"),
                "last_verified_at": a["health"].get("last_verified_at"),
                "reason": a["health"].get("reason"),
                "stage": a["health"].get("execution_step"),
                "browser_connection": a.get("browser_connection"),
                "outbound_block": a.get("outbound_block"),
            }
            for a in engine.accounts()
            if a["mode"] == "live" and a.get("execution_backend") != "retired_phone"
        ],
        "discovery": [
            discovery_service.status(engine, row["batch_id"])
            for row in engine.store.rows("SELECT batch_id FROM discovery_settings")
        ],
        "experiments": Experiments(engine).list(),
    }


def install(app, engine, *, wake):
    @app.get("/api/local/overview")
    def local_overview():
        return overview(engine)

    @app.get("/api/local/notices")
    def local_notices():
        return task_progress.notices(engine)

    @app.get("/api/local/wakes")
    def wake_list():
        return {"jobs": wake.list()}

    @app.post("/api/local/wakes", status_code=201)
    def wake_schedule(value: WakeInput):
        return wake.schedule(value)

    @app.post("/api/local/wakes/{wake_id}")
    def wake_update(wake_id: str, value: WakeUpdate):
        return wake.update(wake_id, value)

    @app.post("/api/local/discovery/goals")
    def discovery_goal(value: DiscoveryGoal):
        return discovery_service.configure(engine, **value.model_dump())

    @app.get("/api/local/discovery/{batch_id}")
    def discovery_progress(batch_id: str):
        return discovery_service.status(engine, batch_id)

    @app.post("/api/local/history/index")
    def history_index():
        return backfill(engine)

    @app.post("/api/local/desktop/{account_id}/enroll")
    def executor_enroll(account_id: str):
        directory = Path(engine.store.path).parent / "desktop-executor-extensions" / account_id
        return DesktopExecutor(engine).enroll(account_id, directory)

    @app.get("/api/local/experiments")
    def experiments():
        return Experiments(engine).list()

    @app.post("/api/local/experiments")
    def create_experiment(value: ExperimentInput):
        return Experiments(engine).create(value)

    @app.get("/api/local/experiments/{experiment_id}")
    def experiment_report(experiment_id: str):
        return Experiments(engine).report(experiment_id)

    @app.put("/api/local/evidence")
    def evidence(value: DemandEvidence):
        return Experiments(engine).evidence(value)

    @app.put("/api/local/reply-review")
    def reply_review(value: ReplyReview):
        return Experiments(engine).review_reply(value)

    @app.post("/api/local/recovery-drafts")
    def recovery_draft(value: RecoveryInput):
        return prepare_recovery(engine, value)

    @app.get("/api/local/statistics")
    def local_statistics(
        project_id: str = "",
        platform: str = "",
        account_id: str = "",
        campaign_id: str = "",
        experiment_id: str = "",
    ):
        from .local_reporting import report

        return report(
            engine,
            project_id=project_id,
            platform=platform,
            account_id=account_id,
            campaign_id=campaign_id,
            experiment_id=experiment_id,
        )

    @app.post("/api/local/desktop/{account_id}/revoke")
    def executor_revoke(account_id: str):
        return DesktopExecutor(engine).revoke(account_id)

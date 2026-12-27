from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import ExitStack, asynccontextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import ClientDisconnect

from . import __version__
from .adapters import AdapterRegistry
from .backends.common import BackendError
from .campaigns import Campaigns
from .config import database_path, workspace_path
from .connections import ConnectionInput, ConnectionManager
from .content_production import ContentProduction, ProductionInput
from .content_queue import ContentBatch, ContentDraft, ContentQueue, publication_status
from .content_workflow import ContentWorkflow, WorkflowDraftRequest
from .core import Conflict, Engine, NotFound
from .desktop_identity import API_PATH as LOCAL_IDENTITY_PATH
from .desktop_identity import DesktopIdentity
from .dispatcher import AccountBusy
from .engagement import Engagement
from .engagement_effects import EngagementEffects
from .execution_diagnostics import exception_details
from .growth import Growth
from .growth_models import (
    ContentReview,
    ConversionImport,
    FeedInput,
    GrowthChannel,
    GrowthGoal,
    InboxUpdate,
    StoreMetricImport,
)
from .interaction_models import (
    CandidateAction,
    ConfigSave,
    ScheduleChange,
    SourceImport,
    joint_defaults,
)
from .interactions import Interactions
from .legacy import inventory
from .local_authorization import authorize_local_channel
from .meta_browser import MetaBrowser
from .models import (
    AccountInput,
    AccountProfile,
    AccountUpdate,
    AssignmentUpdate,
    CampaignInput,
    CandidateInput,
    ContentCollectInput,
    DraftItemInput,
    ExecutionSettings,
    GenerateDraftsInput,
    ManualOutcome,
    OpportunityImport,
    PlanInput,
    PoolInput,
    TaskInput,
    TaskStateChangeInput,
    TaskStateInput,
    TelegramReadPolicy,
)
from .pools import Pools
from .runtime_identity import capture_runtime
from .statistics import ZONE, Statistics
from .store import Store, decode
from .task_tool_models import TemplateSave, TemplateTask
from .task_tools import TaskTools
from .tiktok import (
    TikTokAppInput,
    TikTokAuthorizeInput,
    TikTokCompleteInput,
    TikTokManager,
    TikTokReadInput,
    TikTokWebhookInput,
)
from .tiktok_browser import (
    TikTokBrowser,
    TikTokBrowserConnect,
    TikTokBrowserGuard,
    TikTokBrowserResult,
)
from .workers import WorkerRun, Workers

WORKER_INTERVAL_SECONDS = 10


class Toggle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


class DiscoverInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str


class XSearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str
    query: str
    lookback_hours: float = 12
    timeout_seconds: int = 30
    max_results: int = 100


class ResumeAccountBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")
    generation: int = Field(strict=True, gt=0)


class LocalChannelAuthorizationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=120)
    coordinate_once: bool = Field(strict=True)
    source: str = Field(min_length=1, max_length=500)


class XHistoryAcknowledgementInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=120)
    source: str = Field(min_length=1, max_length=500)


def create_app(
    *,
    db_path=None,
    registry=None,
    clock=time.time,
    worker=False,
    report_worker=None,
    token=None,
    pooled_worker=None,
    statistics_only=False,
    phone_fleet_config=None,
    phone_reddit_config=None,
    phone_social_config=None,
    phone_rounds_enabled=False,
    disable_live_writes=False,
):
    if (
        phone_fleet_config is not None
        or phone_reddit_config is not None
        or phone_social_config is not None
        or phone_rounds_enabled
    ):
        raise ValueError("PhonePromotionMigrated")
    if statistics_only:
        worker, report_worker = False, True
    workspace = registry.workspace if registry is not None else workspace_path()
    store = Store(db_path or database_path())
    registry = registry or AdapterRegistry(workspace)
    engine = Engine(
        store,
        registry,
        clock=clock,
        live_enabled=not statistics_only
        and not disable_live_writes
        and os.getenv("AUTO_PROMOTION_LIVE_WRITES") == "1",
    )
    connections = ConnectionManager(engine)
    statistics = Statistics(store, clock=clock)
    engagement = Engagement(engine)
    pools, campaigns = Pools(engine), Campaigns(engine)
    growth = Growth(engine)
    task_tools = TaskTools(engine)
    content_queue = ContentQueue(engine)
    content_workflow = ContentWorkflow(engine)
    from .local_wake import LocalWake

    wake = LocalWake(engine)
    tiktok = TikTokManager(engine)
    meta_browser = MetaBrowser(engine)
    desktop_identity = DesktopIdentity(store, engine.clock)
    tiktok_browser = TikTokBrowser(engine)
    phone_preparations = phone_social = None
    interactions = Interactions(
        engine,
        worker_available=lambda: (
            bool(worker)
            and all(
                kind in background_tasks and not background_tasks[kind].done()
                for kind in ("sender", "hf_schedule", *["hf_" + s for s in Interactions.stages])
            )
        ),
    )
    report_worker = worker if report_worker is None else report_worker
    operator_token = token or os.getenv("AP_API_TOKEN")
    if not operator_token:
        secret_path = Path(store.path).parent / "operator.key"
        try:
            fd = os.open(secret_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "w") as f:
                f.write(secrets.token_urlsafe(32))
        operator_token = secret_path.read_text().strip()
    session_token = secrets.token_urlsafe(32)
    stop = asyncio.Event()
    first_sender_cycle = asyncio.Event()
    sender = None
    runtime = capture_runtime("api")
    engine.local_runtime = runtime
    background_tasks = {}
    background_errors = {}
    background_error_at = {}
    background_success_at = {}
    background_error_details = {}
    from .pool_runtime import PoolScheduler
    from .queue_store import JobQueue

    pooled_worker = (
        os.getenv("AP_EXECUTION_MODE", "legacy") == "pooled"
        if pooled_worker is None
        else pooled_worker
    )
    pool_scheduler = PoolScheduler(engine) if worker and pooled_worker else None

    phone_rounds = None

    async def rounds_loop():
        while not stop.is_set():
            try:
                await asyncio.to_thread(phone_rounds.tick)
                background_success_at["phone_rounds"] = time.time()
            except Exception as exc:
                background_errors["phone_rounds"] = type(exc).__name__
                background_error_at["phone_rounds"] = time.time()
                background_error_details["phone_rounds"] = exception_details(exc)
            try:
                await asyncio.wait_for(stop.wait(), timeout=1)
            except TimeoutError:
                pass

    async def work_loop():
        nonlocal pool_scheduler
        while not stop.is_set():
            try:
                from .task_channels import pending_managed

                if pool_scheduler is None and await asyncio.to_thread(pending_managed, engine):
                    scheduler = await asyncio.to_thread(PoolScheduler, engine)
                    await asyncio.to_thread(scheduler.enable)
                    pool_scheduler = scheduler
                await asyncio.to_thread(sender.phase, "executing")
                await asyncio.to_thread(pool_scheduler.tick if pool_scheduler else engine.run_cycle)
                background_success_at["sender"] = time.time()
                first_sender_cycle.set()
            except Exception as exc:
                background_errors["sender"] = type(exc).__name__
                background_error_at["sender"] = time.time()
                background_error_details["sender"] = exception_details(exc)
                await asyncio.to_thread(
                    store.audit_best_effort,
                    "worker.error",
                    {"reason": "worker_cycle_failed", **exception_details(exc)},
                )
            try:
                await asyncio.to_thread(sender.phase, "waiting")
            except Exception as exc:
                background_errors["sender"] = type(exc).__name__
                background_error_at["sender"] = time.time()
                background_error_details["sender"] = exception_details(exc)
                await asyncio.to_thread(
                    store.audit_best_effort,
                    "worker.error",
                    {"reason": "worker_phase_failed", **exception_details(exc)},
                )
            try:
                await asyncio.wait_for(stop.wait(), timeout=WORKER_INTERVAL_SECONDS)
            except TimeoutError:
                pass

    reports_ready = asyncio.Event()

    async def wait_for_activation():
        # Let the supervisor commit the healthy sender before report writers
        # compete for SQLite. The real work loop and /health stay independent.
        from .local_release_control import state

        def activated():
            with store.connect() as db:
                current = state(db)
            return not current or (
                current["phase"] == "idle" and current["active"] == os.environ["AP_MANAGED_RELEASE"]
            )

        await first_sender_cycle.wait()
        while not stop.is_set():
            try:
                if await asyncio.to_thread(activated):
                    reports_ready.set()
                    return
            except sqlite3.OperationalError:
                pass
            try:
                await asyncio.wait_for(stop.wait(), timeout=0.5)
            except TimeoutError:
                pass

    async def report_loop(callback, kind):
        if worker and os.getenv("AP_MANAGED_RELEASE"):
            await reports_ready.wait()
        while not stop.is_set():
            delay = WORKER_INTERVAL_SECONDS
            try:
                result = await asyncio.to_thread(callback)
                if kind == "fx_exposure" and result:
                    delay = 2
                background_success_at[kind] = time.time()
            except Exception as exc:
                background_errors[kind] = type(exc).__name__
                background_error_at[kind] = time.time()
                background_error_details[kind] = exception_details(exc)
                await asyncio.to_thread(
                    store.audit_best_effort,
                    "statistics.error",
                    {
                        "reason": "report_cycle_failed",
                        "kind": kind,
                        "error_type": type(exc).__name__,
                        **background_error_details[kind],
                    },
                )
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
            except TimeoutError:
                pass

    @asynccontextmanager
    async def lifespan(app):
        nonlocal sender
        stop.clear()
        first_sender_cycle.clear()
        reports_ready.clear()
        with ExitStack() as stack:
            jobs = []
            if worker:
                if pool_scheduler:
                    pool_scheduler.enable()
                sender = stack.enter_context(WorkerRun(store, live_enabled=engine.live_enabled))
                background_tasks["sender"] = asyncio.create_task(work_loop())
                jobs.append(background_tasks["sender"])
                if os.getenv("AP_MANAGED_RELEASE"):
                    jobs.append(asyncio.create_task(wait_for_activation()))
                if phone_rounds is not None:
                    background_tasks["phone_rounds"] = asyncio.create_task(rounds_loop())
                    jobs.append(background_tasks["phone_rounds"])
                from .discovery_service import tick as discovery_tick
                from .task_progress import monitor as local_monitor

                callbacks = [
                    (interactions.schedule, "hf_schedule"),
                    (lambda: local_monitor(engine), "local_monitor"),
                    (lambda: discovery_tick(engine), "local_discovery"),
                    (wake.tick, "local_wake"),
                    (meta_browser.sync, "meta_browser_sync"),
                ]
                if os.getenv("AP_MANAGED_RELEASE") and os.getenv("AP_MANAGED_ISOLATED") != "1":
                    from .instagram_reconnect import tick as reconnect_tick
                    from .local_browser_checks import LocalBrowserChecks

                    callbacks.append((LocalBrowserChecks(engine).tick, "local_browser_checks"))
                    callbacks.append((lambda: reconnect_tick(engine), "instagram_reconnect"))
                    from .local_control_check import tick as controls_tick

                    callbacks.append((lambda: controls_tick(engine), "local_control_check"))
                if phone_social is not None:
                    callbacks.append((phone_social.reconcile_receipts_due, "phone_receipts"))
                callbacks.extend(
                    (lambda stage=stage: interactions.run_stage(stage, max_jobs=3), "hf_" + stage)
                    for stage in interactions.stages
                )
                for callback, kind in callbacks:
                    background_tasks[kind] = asyncio.create_task(report_loop(callback, kind))
                    jobs.append(background_tasks[kind])
            if report_worker:
                background_tasks["engagement"] = asyncio.create_task(
                    report_loop(engagement.run_due, "engagement")
                )
                jobs.append(background_tasks["engagement"])
                if (
                    worker
                    and os.getenv("AP_MANAGED_RELEASE")
                    and os.getenv("AP_MANAGED_ISOLATED") != "1"
                ):
                    background_tasks["fx_exposure"] = asyncio.create_task(
                        report_loop(engagement.run_fx_due, "fx_exposure")
                    )
                    jobs.append(background_tasks["fx_exposure"])
                callbacks = (
                    (
                        (engine.collect_statistics, "statistics"),
                        (statistics.run_due, "reports"),
                    )
                    if statistics_only
                    else (
                        (tiktok.reconcile_due, "verify"),
                        (engine.collect_statistics, "statistics"),
                        (statistics.run_due, "reports"),
                        (growth.sync_inbox, "inbox"),
                        (growth.poll_feeds, "feeds"),
                    )
                )
                for callback, kind in callbacks:
                    background_tasks[kind] = asyncio.create_task(report_loop(callback, kind))
                    jobs.append(background_tasks[kind])
            try:
                yield
            finally:
                connections.close()
                stop.set()
                first_sender_cycle.set()
                reports_ready.set()
                # Wait for a submitted operation to settle before recording sender exit.
                for job in jobs:
                    await job
                if pool_scheduler:
                    await asyncio.to_thread(pool_scheduler.close)
                if sender:
                    sender.reason = "service_shutdown"

    app = FastAPI(
        title="Auto Promotion API",
        version=__version__,
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url=None,
    )
    # Stop new cycles as soon as the managed listener drains. The lifespan
    # still awaits every worker and closes the scheduler normally.
    app.state.signal_managed_shutdown = stop.set
    app.state.engine = engine

    app.state.phone_preparations = phone_preparations
    app.state.store = store
    app.state.connections = connections
    app.state.statistics = statistics
    app.state.engagement = engagement
    app.state.pools, app.state.campaigns = pools, campaigns
    app.state.tiktok = tiktok
    app.state.interactions = interactions

    from .local_api import install as install_local

    install_local(app, engine, wake=wake)

    @app.middleware("http")
    async def boundary(request: Request, call_next):
        host = request.url.hostname
        if host not in {"127.0.0.1", "localhost", "::1", "testserver"}:
            return JSONResponse({"error": "host_not_allowed"}, status_code=400)
        # This route has its own per-account observer credential. It cannot use
        # the workbench session and that credential cannot call other routes.
        if (
            request.url.path in {LOCAL_IDENTITY_PATH, "/api/meta-browser/local-executor"}
            and request.method == "POST"
        ):
            if stop.is_set():
                return JSONResponse({"error": "managed_service_draining"}, status_code=503)
            if statistics_only:
                return JSONResponse({"error": "statistics_service_read_only"}, status_code=403)
            return await call_next(request)
        if request.url.path.startswith("/api/"):
            origin = request.headers.get("origin")
            if origin and urlparse(origin).netloc != request.url.netloc:
                return JSONResponse({"error": "cross_origin_denied"}, status_code=403)
            bearer = request.headers.get("authorization", "").removeprefix("Bearer ")
            operator_authenticated = hmac.compare_digest(bearer, operator_token)
            request.state.task_control_source = (
                "local_api" if operator_authenticated else "workbench_session"
            )
            authenticated = operator_authenticated or hmac.compare_digest(
                request.cookies.get("ap_session", ""), session_token
            )
            bootstrap = request.url.path == "/api/session" and request.method == "POST"
            if bootstrap:
                peer = request.client.host if request.client else ""
                if (
                    peer not in {"127.0.0.1", "::1", "testclient"}
                    or request.headers.get("x-ap-client") != "local-ui"
                ):
                    return JSONResponse({"error": "local_session_only"}, status_code=403)
            elif not authenticated:
                return JSONResponse({"error": "authentication_required"}, status_code=401)
            if (
                statistics_only
                and request.method not in {"GET", "HEAD", "OPTIONS"}
                and not bootstrap
            ):
                return JSONResponse({"error": "statistics_service_read_only"}, status_code=403)
            if (
                request.method not in {"GET", "HEAD", "OPTIONS"}
                and not bearer
                and request.headers.get("x-ap-client") != "local-ui"
            ):
                return JSONResponse({"error": "csrf_header_required"}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Cache-Control"] = "no-store"
        if request.url.path != "/docs":
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
            )
        return response

    @app.exception_handler(Conflict)
    async def workflow_error(request, exc):
        return JSONResponse(
            {"error": str(exc)}, status_code=404 if isinstance(exc, NotFound) else 409
        )

    @app.exception_handler(AccountBusy)
    async def account_busy(request, exc):
        return JSONResponse({"error": "账号正被其他操作使用，请稍后重试"}, status_code=409)

    @app.exception_handler(ValueError)
    async def invalid_local_input(request, exc):
        return JSONResponse({"error": "请求信息或当前浏览器核验不符合要求"}, status_code=400)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        if request.url.path in {
            "/api/connections",
            "/api/phone-current-accounts/discover",
        } or request.url.path.startswith("/api/tiktok/"):
            # Pydantic errors can echo the full submitted token or extra sensitive fields.
            return JSONResponse({"error": "连接信息不完整或格式错误，请核对表单"}, status_code=422)
        return await request_validation_exception_handler(request, exc)

    from .cloud_control import CloudUnavailable

    @app.exception_handler(CloudUnavailable)
    async def cloud_control_error(request, exc):
        from .execution_diagnostics import admission_failure_reason

        return JSONResponse({"error": admission_failure_reason(exc)}, status_code=409)

    @app.exception_handler(BackendError)
    async def backend_error(request, exc):
        return JSONResponse({"error": exc.safe_code}, status_code=409)

    @app.get("/api/interactions")
    def interaction_policies():
        return interactions.list()

    @app.get("/api/interactions/defaults")
    def interaction_defaults(profile: str = "legacy"):
        from .interaction_models import InteractionConfig

        if profile not in {"legacy", "joint_p0_p1"}:
            raise Conflict("未知策略模板")
        return (joint_defaults() if profile == "joint_p0_p1" else InteractionConfig()).model_dump()

    @app.get("/api/interactions/accounts")
    def interaction_accounts():
        return interactions.account_options()

    @app.post("/api/interactions")
    def interaction_save(value: ConfigSave):
        return interactions.save(value)

    @app.post("/api/interactions/readiness")
    def interaction_readiness(value: ConfigSave):
        return interactions.readiness(value.config)

    @app.get("/api/interactions/{policy_id}/import-options")
    def interaction_import_options(policy_id: str):
        return interactions.import_options(policy_id)

    @app.post("/api/interactions/{policy_id}/imports")
    def interaction_import(policy_id: str, value: SourceImport):
        return interactions.import_sources(policy_id, value)

    @app.post("/api/interactions/simulate")
    def interaction_simulate():
        from .interaction_simulation import simulate

        return simulate()

    @app.get("/api/interactions/{policy_id}")
    def interaction_status(policy_id: str):
        return interactions.status(policy_id)

    @app.get("/api/interactions/{policy_id}/candidates")
    def interaction_candidates(policy_id: str, offset: int = 0, limit: int = 100):
        return interactions.candidates(policy_id, offset=offset, limit=limit)

    @app.post("/api/interactions/{policy_id}/scan")
    def interaction_trigger(policy_id: str, request: Request):
        return interactions.trigger(
            policy_id, manual=True, request_key=request.headers.get("Idempotency-Key")
        )

    @app.post("/api/interactions/{policy_id}/reschedule")
    def interaction_reschedule(policy_id: str, value: ScheduleChange):
        return interactions.reschedule(policy_id, value.expected_version)

    @app.get("/api/interactions/{policy_id}/processing-tasks")
    def interaction_processing_tasks(policy_id: str, offset: int = 0, limit: int = 100):
        return interactions.processing_tasks(policy_id, offset=offset, limit=limit)

    @app.get("/api/interactions/processing-tasks/{task_id}")
    def interaction_processing_task(task_id: str):
        return interactions.processing_task(task_id)

    @app.post("/api/interactions/actions")
    def interaction_action(value: CandidateAction):
        return interactions.action(value)

    @app.get("/api/meta-browser/status")
    def meta_browser_status():
        return meta_browser.status()

    @app.post("/api/meta-browser/local-executor")
    async def desktop_executor_exchange(request: Request):
        from .desktop_executor import DesktopExecutor

        body = bytearray()
        try:
            async for block in request.stream():
                body.extend(block)
                if len(body) > 32768:
                    return JSONResponse({"error": "executor_body_too_large"}, status_code=413)
            value = json.loads(body)
            if not isinstance(value, dict):
                raise ValueError("InvalidExecutorInput")
            result = await asyncio.to_thread(DesktopExecutor(engine).exchange, request, value)
            return JSONResponse(result, headers={"Cache-Control": "no-store"})
        except ClientDisconnect:
            # Incomplete extension bodies carry no usable identity or action.
            return Response(status_code=499)
        except PermissionError:
            return JSONResponse({"error": "executor_authentication_required"}, status_code=401)
        except (ValueError, Conflict):
            return JSONResponse({"error": "executor_request_unavailable"}, status_code=409)

    @app.post(LOCAL_IDENTITY_PATH)
    async def read_local_browser_identity(request: Request):
        body = bytearray()
        try:
            async for block in request.stream():
                body.extend(block)
                if len(body) > 4096:
                    return JSONResponse({"error": "observer_body_too_large"}, status_code=413)
            value = json.loads(body)
            if not isinstance(value, dict):
                raise ValueError
            result = await asyncio.to_thread(desktop_identity.exchange, request, value)
        except ClientDisconnect:
            # Incomplete extension bodies carry no usable identity or action.
            return Response(status_code=499)
        except PermissionError:
            return JSONResponse({"error": "observer_authentication_required"}, status_code=401)
        except ValueError:
            return JSONResponse({"error": "invalid_or_expired_observation"}, status_code=409)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/api/tasks/{task_id}/acknowledge-unrelated-x-history")
    def acknowledge_unrelated_x_history(task_id: str, value: XHistoryAcknowledgementInput):
        from .x_history_ack import record_ack

        try:
            return record_ack(engine, task_id, value.account_id, source=value.source)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)

    @app.post("/api/tasks/{task_id}/authorize-local-channel")
    def authorize_task_local_channel(task_id: str, value: LocalChannelAuthorizationInput):
        from .cloud_control import CloudUnavailable

        try:
            return authorize_local_channel(engine, task_id, **value.model_dump())
        except CloudUnavailable as exc:
            return JSONResponse({"error": str(exc), "authorization_only": True}, status_code=409)
        except sqlite3.OperationalError as exc:
            try:
                locked = Store.locked(exc)
            except (AttributeError, TypeError, ValueError):
                locked = False
            if locked:
                return JSONResponse(
                    {"error": "LocalDatabaseUnavailable", "authorization_only": True},
                    status_code=409,
                )
            raise

    @app.post("/api/meta-browser/import-existing")
    def meta_browser_import():
        from .meta_migration import import_existing

        return import_existing(meta_browser)

    @app.get("/api/meta-browser/jobs")
    def meta_browser_jobs():
        return meta_browser.pending()

    @app.post("/api/meta-browser/accounts/{account_id}/observe")
    def meta_browser_observe(account_id: str, proof: dict):
        return meta_browser.observe(account_id, proof)

    @app.post("/api/meta-browser/items/{item_id}/begin")
    def meta_browser_begin(item_id: str, proof: dict):
        return meta_browser.begin(item_id, proof)

    @app.post("/api/meta-browser/items/{item_id}/guard")
    def meta_browser_guard(item_id: str, value: dict):
        return meta_browser.guard(item_id, value["owner"])

    @app.post("/api/meta-browser/items/{item_id}/result")
    def meta_browser_result(item_id: str, value: dict):
        return meta_browser.result(item_id, value["receipt"], value.get("owner"))

    @app.post("/api/meta-browser/items/{item_id}/feedback")
    def meta_browser_feedback(item_id: str, evidence: dict):
        return meta_browser.feedback(item_id, evidence)

    @app.get("/api/tiktok-browser/status")
    def tiktok_browser_status():
        return tiktok_browser.status()

    @app.post("/api/tiktok-browser/connect")
    def tiktok_browser_connect(value: TikTokBrowserConnect):
        return tiktok_browser.connect(value)

    @app.get("/api/tiktok-browser/jobs")
    def tiktok_browser_jobs():
        return tiktok_browser.pending()

    @app.post("/api/tiktok-browser/accounts/{account_id}/dm/collect")
    def tiktok_dm_collect(account_id: str, snapshot: dict):
        return tiktok_browser.messages.collect(account_id, snapshot)

    @app.get("/api/tiktok-browser/accounts/{account_id}/dm/inbox")
    def tiktok_dm_inbox(account_id: str):
        return tiktok_browser.messages.inbox(account_id)

    @app.get("/api/tiktok-browser/accounts/{account_id}/dm/messages")
    def tiktok_dm_messages(account_id: str, conversation_id: str, limit: int = 100):
        return tiktok_browser.messages.messages(account_id, conversation_id, limit)

    @app.post("/api/tiktok-browser/accounts/{account_id}/dm/enable")
    def tiktok_dm_enable(account_id: str, value: Toggle):
        return tiktok_browser.messages.enable(account_id, value.enabled)

    @app.post("/api/tiktok-browser/accounts/{account_id}/observe")
    def tiktok_browser_observe(account_id: str, proof: dict):
        return tiktok_browser.observe(account_id, proof)

    @app.post("/api/tiktok-browser/items/{item_id}/begin")
    def tiktok_browser_begin(item_id: str, proof: dict):
        return tiktok_browser.begin(item_id, proof)

    @app.post("/api/tiktok-browser/items/{item_id}/guard")
    def tiktok_browser_guard(item_id: str, value: TikTokBrowserGuard):
        return tiktok_browser.guard(item_id, value.owner, value.proof)

    @app.post("/api/tiktok-browser/items/{item_id}/result")
    def tiktok_browser_result(item_id: str, value: TikTokBrowserResult):
        return tiktok_browser.result(item_id, value.receipt, value.owner)

    @app.post("/api/tiktok-browser/items/{item_id}/feedback")
    def tiktok_browser_feedback(item_id: str, evidence: dict):
        return tiktok_browser.feedback(item_id, evidence)

    @app.get("/api/tiktok/app")
    def tiktok_app_status():
        return tiktok.status()

    @app.put("/api/tiktok/app")
    def tiktok_app_save(value: TikTokAppInput):
        return tiktok.save_app(value)

    @app.post("/api/tiktok/authorize")
    def tiktok_authorize(value: TikTokAuthorizeInput):
        return tiktok.authorize(value)

    @app.post("/api/tiktok/webhooks")
    def tiktok_webhook_configure(value: TikTokWebhookInput):
        return tiktok.configure_webhook(value)

    @app.post("/api/tiktok/authorize/complete")
    def tiktok_complete(value: TikTokCompleteInput):
        return tiktok.complete(value.callback_url.get_secret_value())

    @app.post("/api/tiktok/accounts/{account_id}/{kind}")
    def tiktok_read(account_id: str, kind: str, value: TikTokReadInput):
        if kind not in {"videos", "comments", "insights"}:
            raise HTTPException(status_code=404)
        return tiktok.read(account_id, kind, value)

    @app.get("/health")
    async def health():
        task = background_tasks.get("sender")
        alive = task is not None and not task.done()
        return {
            "status": "degraded" if worker and not alive else "ok",
            "version": __version__,
            "worker": worker,
            "live_writes": engine.live_enabled,
            "report_worker": report_worker,
            "execution_mode": "pooled" if pooled_worker else "legacy",
            "statistics_only": statistics_only,
            "runtime": runtime,
            "managed_release": os.getenv("AP_MANAGED_RELEASE"),
            "background": {
                "sender": {
                    "enabled": worker,
                    "alive": alive,
                    "last_error": background_errors.get("sender"),
                    **(
                        {
                            "last_error_at": background_error_at["sender"],
                            "last_error_details": background_error_details["sender"],
                        }
                        if "sender" in background_error_at
                        else {}
                    ),
                    **(
                        {"last_success_at": background_success_at["sender"]}
                        if "sender" in background_success_at
                        else {}
                    ),
                },
                "reports": {
                    kind: {
                        "alive": not job.done(),
                        "last_error": background_errors.get(kind),
                        **(
                            {
                                "last_error_at": background_error_at[kind],
                                "last_error_details": background_error_details.get(kind, {}),
                            }
                            if kind in background_error_at
                            else {}
                        ),
                        **(
                            {"last_success_at": background_success_at[kind]}
                            if kind in background_success_at
                            else {}
                        ),
                    }
                    for kind, job in background_tasks.items()
                    if kind != "sender"
                },
            },
        }

    @app.get("/api/statistics/feedback-issues")
    def feedback_issues():
        return {"issues": statistics.feedback_issues()}

    @app.get("/api/alerts/status")
    def alerts_status():
        from .alert_store import read_alert_status

        return read_alert_status(Path(store.path).parent / "alerts.db", clock=clock)

    @app.post("/api/session")
    def session():
        response = JSONResponse({"ok": True})
        response.set_cookie(
            "ap_session", session_token, httponly=True, samesite="strict", max_age=86400
        )
        return response

    @app.post("/api/content-queue", status_code=201)
    def save_content(value: ContentDraft):
        return content_queue.put(value)

    @app.get("/api/content-workflow/packages")
    def content_workflow_packages():
        return content_workflow.packages()

    @app.get("/api/content-workflow/status")
    def content_workflow_status():
        return content_workflow.status()

    @app.post("/api/content-workflow/drafts")
    def content_workflow_draft(value: WorkflowDraftRequest):
        return content_workflow.prepare(value)

    @app.post("/api/content-workflow/connect")
    def content_workflow_connect():
        return content_workflow.connect()

    @app.post("/api/content-workflow/{content_id}/bind")
    def content_workflow_bind(content_id: str):
        return content_workflow.bind(content_id)

    @app.get("/api/content-queue")
    def list_content(limit: int = Query(100, ge=1, le=500)):
        return content_queue.list(limit)

    @app.post("/api/content-queue/batches")
    def materialize_content(value: ContentBatch):
        return content_queue.materialize(value)

    @app.get("/api/content-queue/tasks/{task_id}/status")
    def content_task_status(task_id: str):
        task = engine.task(task_id)
        return {
            "task_id": task_id,
            "control_state": task["state"],
            "items": [publication_status(i) for i in task["items"]],
        }

    @app.get("/api/content-queue/{content_id}")
    def read_content(content_id: str):
        return content_queue.get(content_id)

    @app.get("/api/overview")
    def overview():
        return {
            "accounts": len(engine.accounts()),
            "tasks": store.rows("SELECT state,count(*) AS count FROM tasks GROUP BY state"),
            "items": store.rows("SELECT status,count(*) AS count FROM items GROUP BY status"),
            "global_stop": store.one("SELECT value FROM meta WHERE key='global_stop'")["value"]
            == "1",
            "live_writes": engine.live_enabled,
            "worker": worker,
            "storage": "SQLite · WAL / FULL",
            "timezone": "Asia/Shanghai",
            "report_worker": report_worker,
            "sender": Workers(store, clock).snapshot(live=engine.live_enabled),
            "execution_pools": JobQueue(engine).pools(),
        }

    @app.get("/api/accounts")
    def accounts():
        return engine.accounts()

    @app.get("/api/local-release")
    def local_release_status(release: str | None = None):
        from .local_release_control import preflight, state

        with store.connect() as db:
            result = {"release": state(db), "loaded_release": os.getenv("AP_MANAGED_RELEASE")}
            if release is not None:
                result["preflight"] = preflight(db, store.path, release)
            return result

    @app.post("/api/local-release/{action}")
    def local_release_request(action: str, value: dict):
        from .local_release_control import request

        try:
            with store.connect(write=True) as db:
                return request(db, store.path, action, value.get("release"))
        except ValueError as exc:
            raise Conflict(str(exc)) from None

    @app.get("/api/execution/settings")
    def execution_settings():
        return engine.execution_settings()

    @app.put("/api/execution/settings")
    def configure_execution(value: ExecutionSettings):
        return engine.configure_execution(value)

    @app.get("/api/accounts/{account_id}/control-status")
    def account_control_status(account_id: str, task_id: str | None = None):
        from .account_control_state import snapshot

        return snapshot(engine, account_id, task_id=task_id)

    @app.get("/api/accounts/{account_id}/profile")
    def account_profile(account_id: str):
        return pools.profile(account_id)

    @app.put("/api/accounts/{account_id}/profile")
    def update_profile(account_id: str, value: AccountProfile):
        return pools.set_profile(account_id, value)

    @app.get("/api/pools")
    def pool_list():
        return pools.list()

    @app.post("/api/pools", status_code=201)
    def create_pool(value: PoolInput):
        return pools.save(value)

    @app.put("/api/pools/{pool_id}")
    def update_pool(pool_id: str, value: PoolInput):
        return pools.save(value, pool_id)

    @app.get("/api/opportunities")
    def opportunity_list(offset: int = 0, limit: int = 100, platform: str | None = None):
        return campaigns.content(offset=offset, limit=limit, platform=platform)

    @app.post("/api/content-production")
    def produce_content(value: ProductionInput):
        return ContentProduction(engine).produce(value)

    @app.get("/api/content-production/{run_id}")
    def content_production_status(run_id: str):
        return ContentProduction(engine).get(run_id)

    @app.post("/api/opportunities/import")
    def import_opportunities(value: OpportunityImport):
        return campaigns.import_content(value.items)

    @app.post("/api/accounts/{account_id}/content")
    def collect_content(account_id: str, value: ContentCollectInput):
        return campaigns.collect_telegram_content(account_id, value.target, value.limit)

    @app.get("/api/campaigns")
    def campaign_list():
        return campaigns.list()

    @app.get("/api/drafts/status")
    def draft_status():
        from .drafts import DraftService

        return DraftService().status()

    @app.post("/api/campaigns/{campaign_id}/drafts")
    def generate_drafts(campaign_id: str, value: GenerateDraftsInput):
        return campaigns.generate_drafts(campaign_id, value.assignment_ids)

    @app.post("/api/campaigns", status_code=201)
    def create_campaign(value: CampaignInput):
        return campaigns.create(value)

    @app.get("/api/campaigns/{campaign_id}")
    def get_campaign(campaign_id: str, offset: int = 0, limit: int = 100):
        return campaigns.get(campaign_id, offset=offset, limit=limit)

    @app.post("/api/campaigns/{campaign_id}/plan")
    def plan_campaign(campaign_id: str, value: PlanInput):
        return campaigns.plan(campaign_id, value.expected_revision)

    @app.post("/api/campaigns/{campaign_id}/materialize")
    def materialize_campaign(campaign_id: str):
        return campaigns.materialize(campaign_id)

    @app.post("/api/campaigns/{campaign_id}/state")
    def campaign_state(campaign_id: str, value: TaskStateInput):
        return campaigns.change_state(campaign_id, value.state)

    @app.patch("/api/assignments/{assignment_id}")
    def edit_assignment(assignment_id: str, value: AssignmentUpdate):
        return campaigns.edit_assignment(assignment_id, value)

    @app.post("/api/tasks/{task_id}/populate")
    def populate_batch(task_id: str):
        return campaigns.populate(task_id)

    @app.get("/api/statistics")
    def statistics_snapshot(day: str | None = None):
        try:
            return statistics.snapshot(day=day or datetime.fromtimestamp(clock(), ZONE).date())
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get("/api/growth/readiness")
    def growth_readiness():
        return growth.readiness(worker=worker, report_worker=report_worker)

    @app.get("/api/growth/goals")
    def growth_goals():
        return growth.goals()

    @app.post("/api/growth/goals", status_code=201)
    def create_growth_goal(value: GrowthGoal):
        return growth.save_goal(value)

    @app.put("/api/growth/goals/{goal_id}")
    def update_growth_goal(goal_id: str, value: GrowthGoal):
        return growth.save_goal(value, goal_id)

    @app.get("/api/growth/goals/{goal_id}")
    def growth_report(goal_id: str):
        return growth.report(goal_id)

    @app.post("/api/growth/goals/{goal_id}/channels", status_code=201)
    def create_growth_channel(goal_id: str, value: GrowthChannel):
        return growth.add_channel(goal_id, value)

    @app.post("/api/growth/goals/{goal_id}/events")
    def growth_events(goal_id: str, value: ConversionImport):
        return growth.import_events(goal_id, value.items)

    @app.post("/api/growth/goals/{goal_id}/store-metrics")
    def growth_metrics(goal_id: str, value: StoreMetricImport):
        return growth.import_metrics(goal_id, value.items)

    @app.get("/api/growth/inbox")
    def growth_inbox(offset: int = 0, limit: int = 100):
        return growth.inbox(offset, limit)

    @app.patch("/api/growth/inbox/{reply_id}")
    def update_growth_reply(reply_id: str, value: InboxUpdate):
        return growth.update_reply(reply_id, value)

    @app.post("/api/growth/inbox/{reply_id}/followup", status_code=201)
    def create_reply_followup(reply_id: str, value: TaskInput):
        return growth.create_followup(reply_id, value)

    @app.get("/api/growth/feeds")
    def growth_feeds():
        return growth.feeds()

    @app.post("/api/growth/feeds", status_code=201)
    def create_growth_feed(value: FeedInput):
        return growth.save_feed(value)

    @app.put("/api/growth/feeds/{feed_id}")
    def update_growth_feed(feed_id: str, value: FeedInput):
        if not any(f["id"] == feed_id for f in growth.feeds()):
            raise NotFound("采集来源不存在")
        return growth.save_feed(value, feed_id)

    @app.post("/api/growth/feeds/poll")
    def poll_growth_feeds():
        return growth.poll_feeds()

    @app.put("/api/opportunities/{opportunity_id}")
    def review_opportunity(opportunity_id: str, value: ContentReview):
        return growth.review_content(opportunity_id, value.payload, value.expected_revision)

    @app.get("/api/statistics/reports")
    def statistics_reports(limit: int = 30):
        try:
            return {"reports": statistics.reports(limit), "scheduler_running": report_worker}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    def engagement_filters(
        platform: str = "",
        account_id: str = "",
        task_id: str = "",
        q: str = "",
        date_from: str = "",
        date_to: str = "",
        publication_time: str = "all",
        status: str = "",
        sort: str = "published_at",
        direction: str = "desc",
    ):
        return {
            "platform": platform,
            "account_id": account_id,
            "task_id": task_id,
            "q": q,
            "date_from": date_from,
            "date_to": date_to,
            "publication_time": publication_time,
            "status": status,
            "sort": sort,
            "direction": direction,
        }

    @app.get("/api/engagement/effects")
    def engagement_effects(
        limit: int = 50,
        offset: int = 0,
        filters: dict = Depends(engagement_filters),
    ):
        try:
            job = background_tasks.get("engagement")
            return {
                **EngagementEffects(engagement).snapshot(limit=limit, offset=offset, **filters),
                "scheduler_running": bool(job and not job.done()),
            }
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get("/api/engagement/export")
    def export_engagement(filters: dict = Depends(engagement_filters)):
        try:
            content = EngagementEffects(engagement).export(**filters)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return Response(
            content,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="interaction-effects.csv"'},
        )

    @app.get("/api/engagement/items/{item_id}")
    def engagement_detail(item_id: str, limit: int = 100):
        try:
            detail = EngagementEffects(engagement).detail(item_id, limit=limit)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        if detail is None:
            raise HTTPException(404, "EngagementPublicationNotFound")
        return detail

    @app.get("/api/engagement")
    def engagement_snapshot(limit: int = 50, offset: int = 0):
        try:
            job = background_tasks.get("engagement")
            return {
                **engagement.snapshot(limit=limit, offset=offset),
                "scheduler_running": bool(job and not job.done()),
            }
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get("/api/items/{item_id}/engagement")
    def engagement_history(item_id: str, limit: int = 100):
        try:
            return {"item_id": item_id, "samples": engagement.history(item_id, limit=limit)}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post("/api/statistics/run")
    def statistics_run():
        return statistics.run_due()

    @app.post("/api/items/{item_id}/feedback")
    def item_feedback(item_id: str):
        return engine.collect_feedback(item_id)

    @app.post("/api/accounts/x/local-daily-limit/unlimited")
    def remove_x_local_account_daily_limits():
        from .account_daily_local import enable

        return enable(engine)

    @app.post("/api/accounts", status_code=201)
    def add_account(value: AccountInput):
        return engine.add_account(value)

    @app.patch("/api/accounts/{account_id}")
    def update_account(account_id: str, value: AccountUpdate):
        return engine.update_account(account_id, value)

    @app.get("/api/connections")
    def connection_list():
        return connections.list()

    @app.post("/api/connections", status_code=202)
    def connect(value: ConnectionInput):
        return connections.start(value)

    @app.get("/api/connections/{connection_id}")
    def connection_status(connection_id: str):
        return connections.get(connection_id)

    @app.post("/api/connections/{connection_id}/cancel")
    def cancel_connection(connection_id: str):
        return connections.cancel(connection_id)

    @app.post("/api/accounts/{account_id}/check")
    def check(account_id: str):
        return engine.check_account(account_id)

    @app.post("/api/accounts/{account_id}/outbound-block/check")
    def check_account_block(account_id: str):
        return engine.check_account_block(account_id)

    @app.post("/api/accounts/{account_id}/outbound-block/resume")
    def resume_account_block(account_id: str, value: ResumeAccountBlock):
        return engine.resume_account_block(account_id, value.generation)

    def telegram_read_response(value):
        return {
            "account_id": value["account_id"],
            "policy": {key: value["policy"][key] for key in TelegramReadPolicy.model_fields},
            "revision": value["revision"],
        }

    @app.get("/api/accounts/{account_id}/telegram-reads")
    def telegram_reads(account_id: str):
        return telegram_read_response(engine.telegram_read_policy(account_id))

    @app.put("/api/accounts/{account_id}/telegram-reads")
    def configure_telegram_reads(account_id: str, value: TelegramReadPolicy, request: Request):
        revision = request.headers.get("if-match")
        if revision is not None and (
            not re.fullmatch(r"(?:0|[1-9][0-9]*)", revision)
            or len(revision) > 19
            or int(revision) > 2**63 - 1
        ):
            raise HTTPException(422, "InvalidReadPolicyRevision")
        return telegram_read_response(
            engine.configure_telegram_reads(
                account_id,
                value,
                expected_revision=int(revision) if revision is not None else None,
            )
        )

    @app.get("/api/accounts/{account_id}/targets")
    def account_targets(account_id: str):
        return engine.account_targets(account_id)

    @app.post("/api/accounts/{account_id}/enabled")
    def account_enabled(account_id: str, value: Toggle):
        return engine.disable_account(account_id, not value.enabled)

    @app.get("/api/execution/pools")
    def execution_pools():
        return JobQueue(engine).pools()

    @app.get("/api/tasks")
    def tasks():
        from .task_progress import list_tasks

        return list_tasks(engine, 200)

    @app.post("/api/tasks", status_code=201)
    def create_task(value: TaskInput):
        return engine.create_task(value)

    @app.get("/api/task-templates")
    def task_templates():
        return {"templates": task_tools.templates()}

    @app.post("/api/task-templates", status_code=201)
    def save_task_template(value: TemplateSave):
        return task_tools.save_template(value)

    @app.post("/api/task-templates/{template_id}/tasks", status_code=201)
    def task_from_template(template_id: str, value: TemplateTask):
        return task_tools.create_from_template(template_id, value)

    @app.get("/api/tasks/{task_id}/evidence")
    def task_evidence(task_id: str):
        return task_tools.evidence(task_id)

    @app.get("/api/tasks/{task_id}/export")
    def export_task(task_id: str, format: str = "zip"):
        data = task_tools.export(task_id, format)
        types = {"zip": "application/zip", "json": "application/json", "html": "text/html"}
        filename = "".join(c for c in task_id if c.isascii() and (c.isalnum() or c in "-_"))
        return Response(
            data,
            media_type=types[format],
            headers={
                "Content-Disposition": f'attachment; filename="{filename}.{format}"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/api/tasks/{task_id}")
    def task(task_id: str):
        return engine.task(task_id)

    @app.post("/api/tasks/{task_id}/start")
    def start(task_id: str):
        return engine.start_and_run(task_id, source="client")

    @app.put("/api/tasks/{task_id}/items")
    def items(task_id: str, values: list[DraftItemInput]):
        return engine.set_items(task_id, values)

    @app.post("/api/tasks/{task_id}/prepare")
    def prepare(task_id: str):
        return engine.prepare(task_id)

    @app.post("/api/tasks/{task_id}/state")
    def state(task_id: str, value: TaskStateChangeInput, request: Request):
        return engine.change_state(
            task_id, value.state, source=request.state.task_control_source, reason=value.reason
        )

    @app.post("/api/tasks/{task_id}/run")
    def run(task_id: str):
        engine.task(task_id)
        with WorkerRun(store, task_id, live_enabled=engine.live_enabled) as sender:
            sender.phase("executing")
            return engine.run_once(task_id)

    @app.post("/api/tasks/{task_id}/discover")
    def discover(task_id: str, value: DiscoverInput):
        return engine.discover(task_id, value.account_id)

    @app.post("/api/x/search")
    def search_x_content(value: XSearchInput):
        return engine.search_x_content(**value.model_dump())

    @app.post("/api/tasks/{task_id}/candidates")
    def candidate(task_id: str, value: CandidateInput):
        return engine.candidate(task_id, value)

    @app.post("/api/tasks/{task_id}/join")
    def join(task_id: str):
        engine.start_task(task_id, source="client", sending=False)
        return engine.run_joins(task_id)

    @app.post("/api/candidates/{candidate_id}/reconcile")
    def reconcile_join(candidate_id: str):
        return engine.reconcile_join(candidate_id)

    @app.post("/api/items/{item_id}/reconcile")
    def reconcile(item_id: str, resume_receipt: bool = False):
        return engine.reconcile(
            item_id, phone_receipt_lookup=True, resume_phone_receipt=resume_receipt
        )

    @app.post("/api/items/{item_id}/manual-outcome")
    def manual(item_id: str, value: ManualOutcome):
        return engine.manual_outcome(item_id, value)

    @app.post("/api/control/stop")
    def stopped(value: Toggle):
        return engine.set_stop(value.enabled)

    @app.get("/api/services")
    def services():
        return registry.services()

    @app.get("/api/calls")
    def calls():
        return store.rows("SELECT * FROM calls ORDER BY id DESC LIMIT 100")

    @app.get("/api/audit")
    def audit(task_id: str | None = None):
        return [
            decode(r, "details")
            for r in store.rows(
                "SELECT * FROM audit"
                + (" WHERE task_id=?" if task_id else "")
                + " ORDER BY id DESC LIMIT 150",
                (task_id,) if task_id else (),
            )
        ]

    @app.get("/api/legacy/tasks")
    def legacy():
        return inventory(workspace)

    @app.post("/api/media")
    async def media(request: Request):
        filename = unquote(request.headers.get("x-filename", "upload.bin"))
        if Path(filename).name != filename or len(filename) > 160 or not filename.strip():
            raise Conflict("文件名无效")
        parts = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > 50 * 1024 * 1024:
                raise Conflict("单个媒体最大 50 MB")
            parts.append(chunk)
        data = b"".join(parts)
        if not data:
            raise Conflict("文件不能为空")
        sha = hashlib.sha256(data).hexdigest()
        path = engine.media_root / (sha + "-" + filename)
        if not path.exists():
            path.write_bytes(data)
            path.chmod(0o600)
        return {
            "filename": filename,
            "path": str(path),
            "sha256": sha,
            "mime_type": request.headers.get("content-type", "application/octet-stream"),
            "source_url": "",
            "media_type": "",
            "is_ai_generated": False,
        }

    web = Path(__file__).with_name("web")
    app.mount("/assets", StaticFiles(directory=web), name="assets")

    @app.get("/")
    def index():
        return FileResponse(web / "index.html")

    return app

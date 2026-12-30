"""Local stdio MCP server for the six bundled platform backends."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import ValidationError

from . import desktop_site as site
from .adapters import AdapterRegistry
from .campaigns import Campaigns
from .cloud_control import CloudUnavailable
from .config import database_path, load_environment, workspace_path
from .core import Conflict, Engine
from .growth import Growth
from .growth_models import ConversionImport, GrowthGoal, StoreMetricImport
from .models import (
    AccountProfile,
    AssignmentUpdate,
    CampaignInput,
    CandidateInput,
    DraftItemInput,
    OpportunityInput,
    PoolInput,
    TaskInput,
    TaskStateReason,
)
from .pools import Pools
from .statistics import ZONE, Statistics
from .store import Store
from .task_tool_models import TemplateSave, TemplateTask
from .task_tools import TaskTools
from .text_integrity import configure_utf8_stdio
from .tiktok import TikTokInteractionInput, TikTokManager, TikTokReadInput
from .tiktok_browser import TikTokBrowser, TikTokBrowserConnect

Platform = Literal["telegram", "reddit", "instagram", "facebook", "x", "discord", "tiktok"]


def client_config(
    project_dir,
    python=None,
    *,
    db=None,
    phone_social_config=None,
    phone_reddit_config=None,
    phone_rounds=False,
):
    """Return a credential-free configuration for stdio MCP clients."""
    if phone_social_config is not None or phone_reddit_config is not None or phone_rounds:
        raise ValueError("PhonePromotionMigrated")
    arguments = [
        "-m",
        "auto_promotion.mcp_server",
        "--project-dir",
        str(Path(project_dir).resolve()),
    ]
    for flag, path in (
        ("--db", db),
        ("--phone-social-config", phone_social_config),
        ("--phone-reddit-config", phone_reddit_config),
    ):
        if path is not None:
            arguments.extend((flag, str(Path(path).resolve())))
    if phone_rounds:
        arguments.append("--phone-rounds")
    return {
        "mcpServers": {
            "auto-promotion": {
                "command": str(python or sys.executable),
                "env": {"PYTHONIOENCODING": "utf-8:strict", "PYTHONUTF8": "1"},
                "args": arguments,
            }
        }
    }


PhonePlatform = Literal["telegram", "reddit", "instagram", "facebook", "x", "tiktok"]


def create_server(
    engine=None, *, phone_rounds_enabled=False, phone_social_config=None, phone_reddit_config=None
):
    from .runtime_identity import capture_runtime

    runtime = capture_runtime("mcp")
    managed_stdio = engine is None and bool(os.getenv("AP_MANAGED_RELEASE"))
    engine = engine or Engine(
        Store(database_path()),
        AdapterRegistry(workspace_path()),
        live_enabled=os.getenv("AUTO_PROMOTION_LIVE_WRITES") == "1",
    )
    engine.local_runtime = runtime
    if managed_stdio and os.getenv("AP_MANAGED_ISOLATED") != "1":
        from .local_browser_checks import LocalBrowserChecks

        engine.local_browser_checks = LocalBrowserChecks(engine)
    if phone_social_config is not None or phone_reddit_config is not None or phone_rounds_enabled:
        raise ValueError("PhonePromotionMigrated")
    server = FastMCP(
        "Auto Promotion",
        instructions=(
            "For X discovery inspect the registered in-account Grok entry first. Do not infer availability from API keys. Research and drafts do not authorize publication. Manage Telegram, Reddit, Instagram, Facebook, X, Discord and TikTok through persistent tasks. "
            "When the user explicitly instructs you to start sending, replying or joining, "
            "call start_task or start_joins for the specified task without asking for approval phrases. "
            "Creating, editing, planning or previewing a task never starts execution. "
            "Tools do not enable live writes or release the global stop. "
            "Account health and tool availability do not prove publication permission."
            " For a local Instagram task, handle any desktop_identity_check through the "
            "existing Edge connection. Read the registered profile in the signed-in browser and "
            "verify the current username and owner-only profile controls. Save that observation "
            "with meta_browser_observe or include it as identity_observation in meta_browser_begin "
            "after separately checking the exact target. If start_task returned "
            "desktop_identity_check_required with started=false, finish verification and continue "
            "the same explicitly authorized start. Browser verification alone never starts a task."
            " Before preparing TikTok video interactions, call tiktok_check_interaction_input. "
            "It checks input only and never authorizes sending. Phone tasks use the configured phone "
            "service and phone-origin evidence; never open a desktop browser as a phone fallback. "
            "Other integrations keep their own provider and independently verified receipt requirements. "
            "For TikTok ID-only drafts, omit target in set_task_items so the Engine resolves "
            "and freezes account-scoped source evidence; resolved_target is a preview only."
        ),
        log_level="WARNING",
    )
    read = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    local = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
    remote_read = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
    outbound = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
    pools, campaigns = Pools(engine), Campaigns(engine)
    growth = Growth(engine)

    task_tools = TaskTools(engine)
    tiktok = TikTokManager(engine)
    from .desktop_identity import DesktopIdentity
    from .meta_browser import MetaBrowser

    desktop_identity = DesktopIdentity(engine.store, engine.clock)
    meta_browser = MetaBrowser(engine)
    tiktok_browser = TikTokBrowser(engine)

    @server.tool(annotations=read)
    def tiktok_configuration_status() -> dict:
        """Read TikTok application setup without secrets; connect accounts in the local workbench."""
        return invoke(tiktok.status)

    @server.tool(annotations=remote_read)
    def tiktok_list_videos(account_id: str, cursor: int = 0, limit: int = 20) -> dict:
        """Read one page of owned TikTok posts; never publishes."""
        return invoke(
            lambda: tiktok.read(account_id, "videos", TikTokReadInput(cursor=cursor, limit=limit))
        )

    @server.tool(annotations=remote_read)
    def tiktok_read_comments(
        account_id: str,
        video_id: str,
        cursor: int = 0,
        limit: int = 20,
        import_to_pool: bool = False,
        comment_id: str = "",
        comment_url: str = "",
    ) -> dict:
        """Read owned-video comments; optionally import into the shared pool; never replies."""
        return invoke(
            lambda: tiktok.read(
                account_id,
                "comments",
                TikTokReadInput(
                    video_id=video_id,
                    cursor=cursor,
                    limit=limit,
                    import_to_pool=import_to_pool,
                    comment_id=comment_id,
                    comment_url=comment_url,
                ),
            )
        )

    @server.tool(annotations=remote_read)
    def tiktok_account_insights(account_id: str) -> dict:
        """Read permitted TikTok account metrics; absent values remain unknown."""
        return invoke(lambda: tiktok.read(account_id, "insights", TikTokReadInput()))

    @server.tool(annotations=read)
    def tiktok_check_interaction_input(
        account_id: str,
        action: str,
        video_id: str = "",
        parent_comment_id: str = "",
        comment_url: str = "",
        target_owned: bool = False,
        task_id: str = "",
        opportunity_id: str = "",
    ) -> dict:
        """Resolve ID from account-scoped candidate evidence and check native video/parent binding locally before preparation; never grants send permission."""
        return invoke(
            lambda: tiktok.check_interaction(
                account_id,
                TikTokInteractionInput(
                    action=action,
                    video_id=video_id,
                    parent_comment_id=parent_comment_id,
                    comment_url=comment_url,
                    target_owned=target_owned,
                    task_id=task_id,
                    opportunity_id=opportunity_id,
                ),
            )
        )

    @server.tool(annotations=read)
    def list_task_templates() -> dict:
        """List reusable discovery and pacing settings; templates never start execution."""
        return invoke(lambda: {"templates": task_tools.templates()})

    @server.tool(annotations=local)
    def save_task_template(source_task_id: str, name: str, description: str = "") -> dict:
        """Save a task's reusable settings, excluding dates, targets, items and approvals."""
        return invoke(
            lambda: task_tools.save_template(
                TemplateSave(source_task_id=source_task_id, name=name, description=description)
            )
        )

    @server.tool(annotations=local)
    def create_task_from_template(template_id: str, task: dict) -> dict:
        """Create a fresh draft with explicit accounts and dates; never starts execution."""
        return invoke(
            lambda: task_tools.create_from_template(template_id, TemplateTask.model_validate(task))
        )

    @server.tool(annotations=read)
    def task_evidence(task_id: str) -> dict:
        """Read all task-scoped results, historical approvals and sanitized audit evidence in one snapshot."""
        return invoke(task_tools.evidence, task_id)

    @server.tool(annotations=read)
    def task_review(task_id: str) -> dict:
        """Read an HTML review of exact task content and timing; never starts execution."""
        return invoke(lambda: {"task_id": task_id, "html": task_tools.review(task_id)})

    @server.tool(annotations=read)
    def list_business_goals() -> dict:
        """Read business targets and measurement windows; never publishes."""
        return invoke(lambda: {"goals": growth.goals()})

    @server.tool(annotations=read)
    def business_growth_report(goal_id: str) -> dict:
        """Read imported download cohorts, mature trials, charges and refunds with data gaps."""
        return invoke(growth.report, goal_id)

    @server.tool(annotations=local)
    def save_business_goal(goal: dict, goal_id: str | None = None) -> dict:
        """Save a local business target; does not configure accounts or start tasks."""
        return invoke(lambda: growth.save_goal(GrowthGoal.model_validate(goal), goal_id))

    @server.tool(annotations=local)
    def import_conversion_events(goal_id: str, items: list[dict]) -> dict:
        """Import evidenced anonymous app events; deduplicates and never sends messages."""
        return invoke(lambda: growth.import_events(goal_id, ConversionImport(items=items).items))

    @server.tool(annotations=local)
    def import_store_metrics(goal_id: str, items: list[dict]) -> dict:
        """Import channel/day App Store reports; absent metrics remain unknown."""
        return invoke(lambda: growth.import_metrics(goal_id, StoreMetricImport(items=items).items))

    @server.tool(annotations=local)
    def list_reply_inbox(offset: int = 0, limit: int = 100) -> dict:
        """Synchronize read-only feedback into a local review queue; never replies."""
        return invoke(growth.inbox, offset, limit)

    def invoke(function, *args):
        try:
            return function(*args)
        except CloudUnavailable as exc:
            from .execution_diagnostics import admission_failure_reason

            raise ToolError(admission_failure_reason(exc)) from None
        except Conflict as exc:
            raise ToolError(str(exc)) from None
        except sqlite3.OperationalError as exc:
            # A lock is infrastructure contention. Never replay the tool or
            # represent an ambiguous write as an unsubmitted item.
            raise ToolError(
                "TemporaryDatabaseBusy" if Store.locked(exc) else "OperationalError"
            ) from None
        except ValidationError:
            raise ToolError("Invalid task, candidate or item input") from None
        except Exception as exc:
            # Provider exceptions can contain login data or configuration values.
            code = getattr(exc, "safe_code", type(exc).__name__)
            if not isinstance(code, str) or not code.isidentifier() or len(code) > 80:
                code = "BackendError"
            raise ToolError(code) from None

    @server.tool(annotations=local)
    def meta_browser_status() -> dict:
        """Synchronize existing Meta workflow states without starting any task."""
        return invoke(meta_browser.status)

    @server.tool(annotations=local)
    def acknowledge_skipped_instagram_phone_unknowns(
        task_id: str, account_id: str, old_item_ids: list[str], source: str
    ) -> dict:
        """On explicit user instruction, acknowledge the named, closed phone attempts
        with unknown outcomes for one frozen Instagram browser task. Preserves outcomes,
        target deduplication and all submission permissions. Does not start a task.
        """
        from .meta_phone_unknown_ack import record_ack

        return invoke(lambda: record_ack(engine, task_id, account_id, old_item_ids, source=source))

    @server.tool(annotations=local)
    def acknowledge_unrelated_x_history(task_id: str, account_id: str, source: str) -> dict:
        """Only on an explicit user instruction: acknowledge unrelated old X unknowns
        for this exact frozen local task and account. Never alter old outcomes, permit
        old targets, grant account ownership, start a task, or send a message.
        """
        from .x_history_ack import record_ack

        return invoke(lambda: record_ack(engine, task_id, account_id, source=source))

    @server.tool(annotations=remote_read)
    def authorize_local_channel(
        task_id: str, account_id: str, coordinate_once: bool, source: str
    ) -> dict:
        """Only on an explicit human request: coordinate this account/task with cloud
        control once to establish local ownership. Does not start a task, operate
        a browser, create an outbound attempt or submit. Preserve global offline
        scopes. source must identify the human instruction; coordinate_once=true
        explicitly permits this narrow control handshake. No credentials created.
        """
        from .cloud_control import CloudUnavailable
        from .local_authorization import authorize_local_channel as authorize
        from .task_channels import safe_channel_code

        try:
            return authorize(
                engine, task_id, account_id, coordinate_once=coordinate_once, source=source
            )
        except CloudUnavailable as exc:
            raise ToolError(safe_channel_code(str(exc))) from None
        except ValueError:
            raise ToolError("ExplicitLocalCoordinationRequired") from None
        except sqlite3.OperationalError as exc:
            try:
                locked = Store.locked(exc)
            except (AttributeError, TypeError, ValueError):
                locked = False
            if locked:
                raise ToolError("LocalDatabaseUnavailable") from None
            raise ToolError("LocalAuthorizationUnavailable") from None
        except Exception:
            raise ToolError("LocalAuthorizationUnavailable") from None

    @server.tool(annotations=local)
    def meta_browser_jobs() -> dict:
        """Read due desktop jobs and unknown receipts. Facebook pending_review entries
        are informational only. Skip them and restricted groups and continue with eligible jobs.
        Before claiming an IG job,
        handle any desktop_identity_check in the existing Edge profile.
        """
        return invoke(meta_browser.pending)

    @server.tool(annotations=read)
    def meta_browser_receipt_job(item_id: str) -> dict:
        """Read one unknown submitted Facebook item's owner for receipt reconciliation."""
        return invoke(lambda: meta_browser.receipt_job(item_id))

    @server.tool(annotations=local)
    def meta_browser_observe(account_id: str, proof: dict) -> dict:
        """Save a fresh identity observation made through the account's existing browser."""
        return invoke(lambda: meta_browser.observe(account_id, proof))

    @server.tool(annotations=local)
    def meta_browser_begin(item_id: str, proof: dict) -> dict:
        """Claim one due item of an explicitly started task before any submission.

        For Instagram on the existing Edge connection, identity_observation may
        contain the same fresh profile evidence accepted by meta_browser_observe.
        Target context and all submission checks remain required.
        """
        return invoke(lambda: meta_browser.begin(item_id, proof))

    @server.tool(annotations=local)
    def meta_browser_guard(item_id: str, owner: str) -> dict:
        """Immediately before clicking Submit, recheck all stops and use its one submission permit."""
        return invoke(lambda: meta_browser.guard(item_id, owner))

    @server.tool(annotations=local)
    def meta_browser_result(item_id: str, receipt: dict, owner: str | None = None) -> dict:
        """Save independent browser receipt evidence; an unknown item can never be resent.

        For an unknown submitted Facebook Chrome profile-post comment, supply its owner
        and only status=confirmed and facebook_read_id from a fresh exact target read.
        The server verifies the nested comment, full text, identities, link and timing.
        """
        return invoke(lambda: meta_browser.result(item_id, receipt, owner))

    @server.tool(annotations=local)
    def meta_browser_feedback(item_id: str, evidence: dict) -> dict:
        """Save observed direct replies with honest thread coverage; never send a reply."""
        return invoke(lambda: meta_browser.feedback(item_id, evidence))

    @server.tool(annotations=local)
    def tiktok_browser_status() -> dict:
        """Read enrolled TikTok browser connections; never start or submit."""
        return invoke(tiktok_browser.status)

    @server.tool(annotations=local)
    def tiktok_browser_connect(connection: dict) -> dict:
        """Enroll TikTok browser metadata without logging in or enabling writes."""
        return invoke(
            lambda: tiktok_browser.connect(TikTokBrowserConnect.model_validate(connection))
        )

    @server.tool(annotations=local)
    def tiktok_browser_jobs() -> dict:
        """Read due TikTok desktop jobs and unresolved receipts without submitting."""
        return invoke(tiktok_browser.pending)

    @server.tool(annotations=local)
    def tiktok_browser_observe(account_id: str, proof: dict) -> dict:
        """Save current TikTok authenticated-menu and profile evidence, or a blocker."""
        return invoke(lambda: tiktok_browser.observe(account_id, proof))

    @server.tool(annotations=local)
    def tiktok_browser_begin(item_id: str, proof: dict) -> dict:
        """Claim one explicitly started TikTok comment/reply with current UI evidence."""
        return invoke(lambda: tiktok_browser.begin(item_id, proof))

    @server.tool(annotations=local)
    def tiktok_browser_guard(item_id: str, owner: str, proof: dict) -> dict:
        """Immediately before clicking, recheck fresh TikTok UI proof and consume one permit."""
        return invoke(lambda: tiktok_browser.guard(item_id, owner, proof))

    @server.tool(annotations=local)
    def tiktok_browser_result(item_id: str, receipt: dict, owner: str | None = None) -> dict:
        """Record an independently observed TikTok comment receipt; never resend."""
        return invoke(lambda: tiktok_browser.result(item_id, receipt, owner))

    @server.tool(annotations=local)
    def tiktok_browser_feedback(item_id: str, evidence: dict) -> dict:
        """Record observed direct replies and coverage without sending follow-ups."""
        return invoke(lambda: tiktok_browser.feedback(item_id, evidence))

    @server.tool(annotations=local)
    def tiktok_dm_collect(account_id: str, snapshot: dict) -> dict:
        """Save observed private inbox data locally; never start, accept a request, or send."""
        return invoke(lambda: tiktok_browser.messages.collect(account_id, snapshot))

    @server.tool(annotations=read)
    def tiktok_dm_inbox(account_id: str) -> dict:
        """Read this account's collected private conversations, outside the shared pool."""
        return invoke(lambda: tiktok_browser.messages.inbox(account_id))

    @server.tool(annotations=read)
    def tiktok_dm_messages(account_id: str, conversation_id: str, limit: int = 100) -> dict:
        """Read at most 200 locally collected private messages for a verified conversation."""
        return invoke(lambda: tiktok_browser.messages.messages(account_id, conversation_id, limit))

    @server.tool(annotations=local)
    def tiktok_dm_enable(account_id: str, enabled: bool = True) -> dict:
        """Configure DM task capability after inbox observation; never enable live writer or send."""
        return invoke(lambda: tiktok_browser.messages.enable(account_id, enabled))

    @server.tool(annotations=read)
    def get_aurax_promotion_policy(platform: Platform | None = None, at: str | None = None) -> dict:
        """Preview all AuraX search settings and audience-local publishing windows without creating a task."""
        from .aurax_hours import preview
        from .models import epoch

        return invoke(lambda: preview(epoch(at) if at is not None else engine.clock(), platform))

    @server.tool(annotations=read)
    def system_status() -> dict:
        """Read MCP/platform readiness and execution switches without contacting platforms."""
        from .queue_store import JobQueue
        from .workflow_health import status as workflow_worker_status

        return invoke(
            lambda: {
                "workflow_worker": workflow_worker_status(engine),
                "mcp_server": "auto-promotion",
                "transport": "stdio",
                "runtime": runtime,
                "platforms": engine.adapters.services(),
                "global_stop": engine.store.one("SELECT value FROM meta WHERE key='global_stop'")[
                    "value"
                ]
                != "0",
                "live_writes_enabled": engine.live_enabled,
                "execution_control": "explicit_chat_instruction_or_client_start",
                "execution_pools": JobQueue(engine).pools(),
            }
        )

    @server.tool(annotations=read)
    def local_release_status(release: str | None = None) -> dict:
        """Read upgrade and rollback status, or preflight a named local release."""
        from .local_release_control import preflight, state

        with engine.store.connect() as db:
            result = {
                "release": state(db),
                "loaded_release": os.getenv("AP_MANAGED_RELEASE"),
                "runtime": runtime,
                "facebook_post_context": "native_story_v1",
                "facebook_controls": "fb-composer-v1",
                "facebook_search": "fb-search-v2",
                "facebook_link_reader": "settled-links-v2",
                "grok_brands": ["aurax", "nscandy", "both"],
                "planning_goals": [8, 9],
                "individual_account_goals": [5, 8, 9],
                "facebook_reel_review": "v1",
                "reel_clock_read": True,
                "grok_receipt_checkpoint": True,
                "tabbit_bound_read": True,
                "instagram_owner_links": True,
            }
            if release is not None:
                result["preflight"] = preflight(db, engine.store.path, release)
            return result

    @server.tool(annotations=local)
    def local_release_request(
        action: Literal["activate", "rollback"], release: str | None = None
    ) -> dict:
        """Request activation of a sealed local release or rollback to the previous release."""
        from .local_release_control import request

        def run():
            with engine.store.connect(write=True) as db:
                return request(db, engine.store.path, action, release)

        return invoke(run)

    @server.tool(annotations=read)
    def list_accounts(platform: Platform | None = None, include_archived: bool = False) -> dict:
        """List local accounts without credentials. Archived X accounts are omitted unless requested."""

        def read_accounts():
            from .desktop_executor import DesktopExecutor

            accounts = (
                engine.accounts(include_archived=True) if include_archived else engine.accounts()
            )
            accounts = [a for a in accounts if platform is None or a["platform"] == platform]
            executors = {}
            if any(
                a["mode"] == "live" and a["platform"] in {"instagram", "facebook"} for a in accounts
            ):
                executors = {
                    e["account_id"]: e
                    for e in DesktopExecutor(engine).status()
                    if e["state"] != "revoked"
                }
            for account in accounts:
                if account["mode"] != "live" or account["platform"] not in {
                    "x",
                    "instagram",
                    "facebook",
                }:
                    continue
                if account.get("execution_backend") == "retired_phone":
                    continue
                if account["platform"] == "x" or account["id"] in executors:
                    from .local_primary import x_dispatch_status

                    with engine.store.connect() as db:
                        account["local_dispatch"] = x_dispatch_status(db, account["id"])
                status = desktop_identity.status(account["id"])
                from .scoped_identity import DEDICATED, view

                status = view(engine, account, status)
                if (
                    account["id"] in DEDICATED
                    or status["paired"]
                    or account.get("execution_backend") == "desktop"
                ):
                    account["local_identity"] = status
                if account["id"] in executors:
                    executor = executors[account["id"]]
                    account["local_executor"] = {
                        k: executor[k]
                        for k in (
                            "online",
                            "heartbeat_at",
                            "reported_version",
                            "expected_version",
                            "matches_release",
                            "expected_build",
                            "build_state",
                            "content_last_verified_at",
                        )
                    }
                if account["platform"] == "x" and engine.local_browser_checks:
                    if browser_check := engine.local_browser_checks.status(account["id"]):
                        account["local_browser_check"] = browser_check
            return {"accounts": accounts}

        return invoke(read_accounts)

    @server.tool(annotations=remote_read)
    def request_local_account_identity(account_id: str, force: bool = False) -> dict:
        """Refresh signed-in identity without starting a task. Force requests fresh evidence despite a valid cache."""

        def request_identity():
            account = engine.account(account_id)
            from .scoped_identity import DEDICATED, refresh

            if account_id in DEDICATED:
                return refresh(engine, account, desktop_identity.status(account_id))
            requested = desktop_identity.request(account_id, force=force)
            return {
                "account_id": account_id,
                "account_label": account["label"],
                "requested": requested is not None,
                "requested_at": requested,
                "local_identity": desktop_identity.status(account_id),
            }

        return invoke(request_identity)

    @server.tool(annotations=local)
    def remove_x_local_account_daily_limits() -> dict:
        """Remove X account-daily limits for local execution on explicit instruction.

        All hourly, task, platform and global limits remain. Does not change cloud settings.
        """
        from .account_daily_local import enable

        return invoke(lambda: enable(engine))

    @server.tool(annotations=local)
    def remove_facebook_local_account_daily_limit(account_id: str) -> dict:
        """Remove one Facebook account's local daily cap on explicit instruction.

        Hourly, task, target, platform, global and cloud limits remain in force.
        """
        from .account_daily_local import enable_facebook_account

        return invoke(lambda: enable_facebook_account(engine, account_id))

    @server.tool(annotations=read)
    def list_account_pools() -> dict:
        """Read reusable account pools and their quotas, without credentials."""
        return invoke(lambda: {"pools": pools.list()})

    @server.tool(annotations=read)
    def get_account_profile(account_id: str) -> dict:
        """Read the versioned operational persona used for campaign drafts."""
        return invoke(pools.profile, account_id)

    @server.tool(annotations=local)
    def save_account_profile(account_id: str, profile: dict) -> dict:
        """Save a new persona version for future drafts; never changes frozen text."""
        return invoke(lambda: pools.set_profile(account_id, AccountProfile.model_validate(profile)))

    @server.tool(annotations=local)
    def save_account_pool(pool: dict, pool_id: str | None = None) -> dict:
        """Create or edit a local account pool; does not authorize any interaction."""
        return invoke(lambda: pools.save(PoolInput.model_validate(pool), pool_id))

    @server.tool(annotations=read)
    def list_opportunities(offset: int = 0, limit: int = 100) -> dict:
        """Page through the shared content pool, with at most 500 rows per request."""
        return invoke(lambda: campaigns.content(offset=offset, limit=limit))

    @server.tool(annotations=local)
    def import_opportunities(items: list[dict]) -> dict:
        """Import and deduplicate reviewed content. X opportunities can use P0, P1, P2 or P3."""
        if not 1 <= len(items) <= 5000:
            raise ToolError("Import requires 1–5000 records")
        return invoke(
            lambda: campaigns.import_content([OpportunityInput.model_validate(i) for i in items])
        )

    @server.tool(annotations=remote_read)
    def collect_telegram_content(account_id: str, target: str, limit: int = 200) -> dict:
        """Read up to 1000 messages from a public Telegram group into the shared pool; never joins or replies."""
        return invoke(campaigns.collect_telegram_content, account_id, target, limit)

    @server.tool(annotations=read)
    def list_campaigns() -> dict:
        """Read campaign plans, execution-batch counts and verified outcome summaries."""
        return invoke(lambda: {"campaigns": campaigns.list()})

    @server.tool(annotations=read)
    def get_campaign(campaign_id: str, offset: int = 0, limit: int = 100) -> dict:
        """Read a campaign and paginated assignment reasons, exact drafts and schedules."""
        return invoke(lambda: campaigns.get(campaign_id, offset=offset, limit=limit))

    @server.tool(annotations=local)
    def create_campaign(campaign: dict) -> dict:
        """Create a campaign draft from a pool and explicit shared-content IDs."""
        return invoke(lambda: campaigns.create(CampaignInput.model_validate(campaign)))

    @server.tool(annotations=local)
    def plan_campaign(campaign_id: str) -> dict:
        """Preview persona matching and quota-aware scheduling; never starts execution."""
        return invoke(campaigns.plan, campaign_id)

    @server.tool(annotations=local)
    def create_campaign_batches(campaign_id: str) -> dict:
        """Create idempotent draft Tasks for a plan; execution requires an explicit start."""
        return invoke(campaigns.materialize, campaign_id)

    @server.tool(annotations=local)
    def edit_campaign_draft(assignment_id: str, text: str, title: str = "") -> dict:
        """Save a reviewed or AI-written exact draft before batches are created; never publishes."""
        return invoke(
            lambda: campaigns.edit_assignment(
                assignment_id, AssignmentUpdate(text=text, title=title)
            )
        )

    @server.tool(annotations=local)
    def populate_campaign_batch(task_id: str) -> dict:
        """Load planned content into a draft without starting execution."""
        return invoke(campaigns.populate, task_id)

    @server.tool(annotations=remote_read)
    def check_account(account_id: str) -> dict:
        """Check identity or return a stored outbound block. For a fresh read of an account with an outbound block, use check_account_block."""
        return invoke(engine.check_account, account_id)

    @server.tool(annotations=remote_read)
    def check_account_block(account_id: str) -> dict:
        """Recheck the registered session for the current outbound block generation. Records evidence only; the outbound block stays active."""
        return invoke(engine.check_account_block, account_id)

    @server.tool(annotations=local)
    def resume_x_account_outbound(account_id: str, generation: int) -> dict:
        """On explicit user instruction, resume future outbound work for one live X account.

        Use the generation from a fresh successful check_account_block for this account.
        This does not start, reschedule or retry any task and does not grant local ownership.
        """

        def resume():
            account = engine.account(account_id)
            if account["platform"] != "x" or account["mode"] != "live":
                raise Conflict("LiveXAccountRequired")
            return engine.resume_account_block(account_id, generation)

        return invoke(resume)

    @server.tool(annotations=remote_read)
    def discord_list_channels(account_id: str) -> dict:
        """Read public channels of servers where the configured Discord bot is authorized."""
        return invoke(engine.account_targets, account_id)

    @server.tool(annotations=read)
    def list_tasks(limit: int = 20) -> dict:
        """List the most recent task summaries, with a limit from 1 to 100."""
        if not 1 <= limit <= 100:
            raise ToolError("Limit must be between 1 and 100")
        from .task_progress import list_tasks as task_list

        return invoke(lambda: {"tasks": task_list(engine, limit)})

    @server.tool(annotations=read)
    def get_task(task_id: str) -> dict:
        """Read policy, exact outbound manifest, historical approvals, candidates and task results."""
        result = invoke(engine.task, task_id)
        items = result.get("items", [])
        if (
            len(items) == 1
            and items[0].get("status") == "unknown"
            and result.get("state") in ("paused", "completed")
            and result.get("mode") == "live"
            and result.get("manifest_hash")
            and not result["policy"].get("aurax_r73")
            and result["policy"].get("project_id") == "aurax"
            and result["policy"].get("execution_channel") == "local"
            and result["policy"].get("execution_method") == "browser"
            and len(result.get("account_snapshot", [])) == 1
        ):
            from .r73_receipts import history_check

            with engine.store.connect() as db:
                detail = history_check(db, items[0]["id"], engine.clock())
            result["r73_history_check"] = detail
            result["r73_history_only"] = detail.get("state") == "history_only"

        if (
            len(result.get("account_ids", [])) == 1
            and any(
                a.get("platform") in ("facebook", "instagram") and a.get("mode") == "live"
                for a in result.get("account_snapshot", [])
            )
            and result.get("policy", {}).get("execution_channel") == "local"
        ):
            from .local_primary import x_dispatch_status
            from .queue_store import executor_task_ids

            def read_dispatch():
                aid = result["account_ids"][0]
                now = engine.clock()
                scope = executor_task_ids()
                with engine.store.connect() as db:
                    status = x_dispatch_status(db, aid)
                    status["checked_at"] = now
                    status["mcp_task_in_scope"] = scope is None or task_id in scope
                    status["queue"] = [
                        dict(row)
                        for row in db.execute(
                            """SELECT j.reference_id, j.state, j.available_at, j.expires_at, j.pool,
                        (SELECT count(*) FROM execution_jobs b WHERE b.pool=j.pool AND b.state='leased'
                         AND b.lease_until>:now) AS pool_busy,
                        EXISTS(SELECT 1 FROM account_lanes l WHERE l.account_id=j.account_id
                         AND l.expires_at>:now) AS account_busy,
                        EXISTS(SELECT 1 FROM execution_resources r WHERE r.resource=json_extract(j.route,'$.resource')
                         AND r.expires_at>:now) AS resource_busy,
                        EXISTS(SELECT 1 FROM execution_jobs b WHERE b.state='leased' AND b.lease_until>:now
                         AND b.kind IN ('send','join') AND (b.account_id=j.account_id
                         OR json_extract(b.route,'$.identity')=json_extract(j.route,'$.identity'))) AS identity_busy,
                        EXISTS(SELECT 1 FROM channel_authorization_requests ar WHERE ar.state IN ('leased','pending')
                         AND ar.until_at>:now AND ar.identity_key=json_extract(j.route,'$.identity')) AS channel_pending
                        FROM execution_jobs j WHERE j.task_id=:tid AND j.account_id=:aid
                         AND j.pool IN ('facebook.desktop','instagram.desktop')
                         AND j.kind='send' AND j.state IN ('pending','leased')""",
                            dict(now=now, tid=task_id, aid=aid),
                        )
                    ]
                    from .meta_browser import claim_blocker

                    account = dict(
                        db.execute("SELECT * FROM accounts WHERE id=?", (aid,)).fetchone()
                    )
                    status["item_blockers"] = {}
                    for entry in result.get("items", []):
                        payload = entry["payload"]
                        if (
                            entry["status"] != "not_attempted"
                            or entry.get("attempt_id")
                            or payload.get("execution_mode") == "manual"
                            or payload.get("action") not in ("comment", "reply")
                        ):
                            continue
                        try:
                            reason = claim_blocker(db, account, payload, entry["id"], now)
                        except ValueError:
                            reason = "MetaTargetInvalid"
                        if reason:
                            status["item_blockers"][entry["id"]] = reason
                    return status

            result["local_dispatch"] = invoke(read_dispatch)
        return result

    @server.tool(annotations=read)
    def interaction_statistics(day: str | None = None, all_dates: bool = False) -> dict:
        """Read all live tasks: verified publications, pending outcomes and reply data coverage."""
        return invoke(
            lambda: Statistics(engine.store, clock=engine.clock).snapshot(
                day=None
                if all_dates
                else day or datetime.fromtimestamp(engine.clock(), ZONE).date()
            )
        )

    @server.tool(annotations=read)
    def statistical_reports(limit: int = 30) -> dict:
        """Read saved UTC+8 3-hour, 20:00 and full-day reports, including later revisions."""
        return invoke(lambda: {"reports": Statistics(engine.store).reports(limit)})

    @server.tool(annotations=read)
    def engagement_statistics(limit: int = 50, offset: int = 0) -> dict:
        """Read saved views, likes and replies for our verified publications, with coverage and changes."""
        from .engagement import Engagement

        return invoke(lambda: Engagement(engine).snapshot(limit=limit, offset=offset))

    @server.tool(annotations=read)
    def engagement_history(item_id: str, limit: int = 100) -> dict:
        """Read the saved metric samples for one publication; never opens or sends to a platform."""
        from .engagement import Engagement

        return invoke(lambda: {"samples": Engagement(engine).history(item_id, limit=limit)})

    @server.tool(annotations=local)
    def create_task(name: str, account_ids: list[str], policy: dict) -> dict:
        """Create a draft without execution; preserve the user's explicit channel choice.

        For NSCandy personal text drafts use project_id=nscandy, local browser, pacing_scope=account.
        Never set either rolling flag directly. The official AuraX account is excluded from NSCandy.
        For AuraX, set project_id=aurax and promotion_track to realtime or high_relevance
        (default). get_aurax_promotion_policy returns the discovery and publishing windows.
        Use policy.execution_channel=cloud/local for an explicit instruction and record
        its reference in execution_channel_source. Never silently leave that instruction
        as inherit or switch channels after an error. Cloud authorization and the actual
        browser execution node are separate. Creation never starts a task.
        """
        return invoke(
            lambda: engine.create_task(TaskInput(name=name, account_ids=account_ids, policy=policy))
        )

    @server.tool(annotations=remote_read)
    def x_grok_supplement(
        account_id: str, ticket: str, mode: Literal["new", "read"], exclusions: list[str]
    ) -> dict:
        """Use the reserved plan's brand template in signed-in Grok or read its own result. No social posting."""
        from .grok_supplement import run

        return invoke(run, engine, account_id, ticket, mode, exclusions)

    @server.tool(annotations=remote_read)
    def inspect_x_grok_entry(account_id: str) -> dict:
        """Check the fresh Grok input inside the enrolled X session, without querying or accessing history."""
        from .grok_session import run

        return invoke(run, engine, account_id)

    @server.tool(annotations=remote_read)
    def search_x_content(
        account_id: str,
        query: str,
        lookback_hours: float = 12,
        timeout_seconds: int = 30,
        max_results: int = 100,
    ) -> dict:
        """Read one bounded X search page through the unified reader; never interact.

        Returns exact source times and observations pending context/priority review.
        Use this entry for live X discovery instead of temporary browser scripts.
        Rate limits and verification blocks persist; incomplete coverage stays explicit.
        """
        return invoke(
            lambda: engine.search_x_content(
                account_id,
                query,
                lookback_hours=lookback_hours,
                timeout_seconds=timeout_seconds,
                max_results=max_results,
            )
        )

    @server.tool(annotations=local)
    def create_x_discovery_batch(
        name: str,
        queries: list[dict],
        roles: dict,
        promotion_track: Literal["realtime", "high_relevance"] | None = None,
        target_count: int | None = None,
    ) -> dict:
        """Save a research batch. An AuraX track enables ranked selection and its lookback."""
        from .x_discovery_batches import create

        return invoke(
            lambda: create(
                engine,
                name,
                queries,
                roles,
                promotion_track=promotion_track,
                target_count=target_count,
            )
        )

    @server.tool(annotations=local)
    def create_aurax_x_discovery_batch(
        official_account_id: str,
        personal_account_ids: list[str] | None = None,
        promotion_track: Literal["realtime", "high_relevance"] = "high_relevance",
        target_count: int | None = None,
        grok_candidates: list[dict] | None = None,
    ) -> dict:
        """Prepare a read-only Grok request for 100 discussions or import up to 20 leads per call.

        Supply target_url, published_at (ISO 8601 with offset), summary, parent_url for a reply,
        lead_source (grok or for_you), and any unverified post_detail, contribution and aurax_fit.
        Grade locally. Import never activates discovery or sends a reply.
        """
        from .x_discovery_batches import aurax_grok

        return invoke(
            lambda: aurax_grok(
                engine,
                official_account_id,
                personal_account_ids or [],
                promotion_track=promotion_track,
                target_count=target_count,
                candidates=grok_candidates,
            )
        )

    @server.tool(annotations=local)
    def extend_aurax_x_discovery_batch(
        batch_id: str, queries: list[dict], replace_query_id: str | None = None
    ) -> dict:
        """Append variants, optionally using the first to replace a queued, unattempted query."""
        from .x_discovery_batches import extend

        return invoke(lambda: extend(engine, batch_id, queries, replace_query_id=replace_query_id))

    @server.tool(annotations=local)
    def close_x_discovery_batch(batch_id: str) -> dict:
        """Withdraw remaining search work while retaining its evidence. This is a local operation."""
        from .x_discovery_batches import close

        return invoke(lambda: close(engine, batch_id))

    @server.tool(annotations=remote_read)
    def step_x_discovery_batch(
        batch_id: str, timeout_seconds: int | None = None, query_id: str | None = None
    ) -> dict:
        """Read one due query. Its state is per query; shortlist gives batch progress. Standard AuraX batches expand when short."""
        from .x_discovery_batches import step

        return invoke(
            lambda: step(engine, batch_id, timeout_seconds=timeout_seconds, query_id=query_id)
        )

    @server.tool(annotations=local)
    def get_x_discovery_batch(batch_id: str, summary_only: bool = False) -> dict:
        """Read query coverage, observations, history and the AuraX shortlist, including P3 for Grok batches."""
        from .x_discovery_batches import get

        return invoke(lambda: get(engine, batch_id, summary_only=summary_only))

    @server.tool(annotations=remote_read)
    def read_x_discovery_context(
        batch_id: str, post_id: str, account_id: str, timeout_seconds: int = 45
    ) -> dict:
        """Read the exact post and nearby visible thread without sending or claiming full coverage."""
        from .x_discovery_batches import read_context

        return invoke(
            lambda: read_context(
                engine, batch_id, post_id, account_id, timeout_seconds=timeout_seconds
            )
        )

    @server.tool(annotations=remote_read)
    def inspect_x_reply_controls(task_id: str, item_id: str) -> dict:
        """Read-only control diagnosis for an existing, unsent local X reply. Never type, approve or submit."""
        from .local_control_check import inspect_x

        return invoke(inspect_x, engine, task_id, item_id)

    @server.tool(annotations=remote_read)
    def inspect_x_candidate_controls(account_id: str, target: str, author: str) -> dict:
        """Inspect an exact candidate and empty reply control; never approve or submit."""
        from .x_candidate_inspection import inspect

        return invoke(inspect, engine, account_id, target, author)

    @server.tool(annotations=remote_read)
    def inspect_local_account_controls(task_id: str, item_id: str) -> dict:
        """Check controls for a confirmed unsent X reply or a held Facebook Reel
        in the registered local browser. Returns diagnostics only. No text entry,
        release of holds, task approval or submission.
        """
        from .local_control_check import request

        return invoke(request, engine, task_id, item_id)

    @server.tool(annotations=local)
    def configure_x_fxembed(enabled: bool, planning_date: str) -> dict:
        """Opt into public X reads and 1h/24h verified reply samples from a recent Beijing plan day.
        Never authorizes publishing. Disable to revert to the native path."""
        from .fx_exposure import configure

        return invoke(configure, engine, enabled, planning_date)

    @server.tool(annotations=remote_read)
    def read_x_fxembed_context(
        account_id: str, post_id: str, source_author: str = "", pages: int = 3
    ) -> dict:
        """Public ID preview only. No account session, native authorization, receipt or full coverage."""
        from .fx_public import context

        return invoke(context, engine, account_id, post_id, source_author, pages)

    @server.tool(annotations=remote_read)
    def check_x_fxembed_reply(item_id: str) -> dict:
        """Compare the saved public reply ID, author, direct parent, timestamp and exact visible body.
        Supplementary evidence only. No submission, retry or receipt change."""
        from .fx_exposure import check_reply

        return invoke(check_reply, engine, item_id)

    @server.tool(annotations=remote_read)
    def read_x_public_post(
        account_id: str, post_id: str, timeout_seconds: int = 45, source_author: str = ""
    ) -> dict:
        """Read a post, optionally using its exact public @handle. Never send or claim complete coverage."""
        import re

        from .x_reading import context

        if source_author and not re.fullmatch(r"@?[A-Za-z0-9_]{1,15}", source_author):
            raise ValueError("InvalidXPublicPostAuthor")
        return invoke(
            lambda: context(
                engine,
                account_id,
                post_id,
                source_author=source_author,
                timeout_seconds=timeout_seconds,
            )
        )

    @server.tool(annotations=local)
    def review_x_discovery_candidate(
        batch_id: str,
        post_id: str,
        decision: str,
        note: str,
        context: str = "",
        context_source: str = "",
        account_id: str = "",
        priority: Literal["P0", "P1", "P2", "P3"] | None = None,
        reply_review: dict | None = None,
    ) -> dict:
        """Review the exact target. P3 can be a specific work or viewer comment without a question.

        For Grok/For You leads, qualified requires reply_review with kind (conversation or
        recommendation), post_detail, contribution and aurax_fit. State why a product is unnecessary
        for plain conversation. Keep observed text in context and the URL in context_source.
        Use rejected for a skip (optional kind=skip with the same fields), needs_context if unreadable.
        No assignment to flagged accounts. Review never grants automated contact permission.
        """
        from .x_discovery_batches import review

        return invoke(
            lambda: review(
                engine,
                batch_id,
                post_id,
                decision=decision,
                note=note,
                context=context,
                context_source=context_source,
                account_id=account_id,
                priority=priority,
                reply_review=reply_review,
            )
        )

    @server.tool(annotations=remote_read)
    def instagram_read(
        account_id: str, query: str = "", target: str = "", timeout_seconds: int = 75
    ) -> dict:
        """Read a public Instagram search or exact post in the enrolled browser; never submit."""
        from .instagram_reading import read

        return invoke(
            lambda: read(
                engine, account_id, query=query, target=target, timeout_seconds=timeout_seconds
            )
        )

    @server.tool(annotations=local)
    def record_instagram_outbound_review(item_id: str, read_id: str, note: str) -> dict:
        """After reviewing the visible latest comments, mark this exact pending item suitable using its fresh enrolled-browser read. Never starts or submits."""
        from .instagram_reading import record_outbound_review

        return invoke(record_outbound_review, engine, item_id, read_id, note)

    @server.tool(annotations=read)
    def public_context_status() -> dict:
        """Report installed parser integrity and public reader cooldowns without a network request."""
        from .reel_metadata import status

        return invoke(status, engine)

    @server.tool(annotations=remote_read)
    def read_facebook_post_context(account_id: str, instance: str, target: str) -> dict:
        """Research only. Bind the visible post and comments using a native story and independent public permalink."""
        from .facebook_visible import discussion_evidence
        from .post_binding import context

        return invoke(
            lambda: discussion_evidence(target, context(engine, account_id, instance, target))
        )

    @server.tool(annotations=remote_read)
    def read_facebook_post_native(account_id: str, instance: str, target: str) -> dict:
        """Read a single enrolled public profile post for attribution checks. Never a submission or permission."""
        from .facebook_reading import read

        return invoke(lambda: read(engine, account_id, instance, target=target, post_context=True))

    @server.tool(annotations=remote_read)
    def read_facebook_post_metadata(account_id: str, target: str) -> dict:
        """Read a single public Facebook post with yt-dlp. Research evidence only."""
        from .reel_metadata import context

        return invoke(lambda: context(engine, account_id, target, post=True))

    @server.tool(annotations=remote_read)
    def read_facebook_reel_metadata(account_id: str, target: str) -> dict:
        """Read public Reel author, caption and time with field provenance. No login, media download, permission or receipt."""
        from .reel_metadata import context

        return invoke(context, engine, account_id, target)

    @server.tool(annotations=remote_read)
    def review_facebook_reel_receipt(
        item_id: str,
        comment_id: str = "",
        include_activity: bool = False,
        reconcile: bool = False,
        clock_read_id: str = "",
    ) -> dict:
        """Read one previously submitted unresolved Facebook Reel comment in its enrolled browser.
        Optional numeric comment_id is a locator only. Optional owner activity is scoped to the same comment.
        An optional recent facebook_read ID may supply the same directly linked comment's native minute.
        Reconcile only if explicitly requested and freshly verified. Never starts a task or sends.
        """
        from .facebook_reel_review import review

        return invoke(
            review, engine, item_id, comment_id, include_activity, reconcile, clock_read_id
        )

    @server.tool(annotations=remote_read)
    def facebook_read(
        account_id: str, instance: str, query: str = "", target: str = "", group: str = ""
    ) -> dict:
        """Read via the same enrolled Tabbit extension when available, otherwise its original CLI,
        or instance='chrome' for the enrolled Facebook Chrome executor.
        Honor interaction_skip and move to the next
        eligible discussion. Group restrictions apply across that group's posts. Never send."""
        from .facebook_visible import discussion_evidence, read_bound_post

        def observe(url, pending):
            if instance == "chrome":
                from .facebook_chrome_reading import read

                return read(
                    engine, account_id, query=query, target=url, group=group, pending=pending
                )
            from .facebook_reading import read

            return read(
                engine, account_id, instance, query=query, target=url, group=group, pending=pending
            )

        return invoke(lambda: discussion_evidence(target, read_bound_post(target, observe)))

    @server.tool(annotations=remote_read)
    def inspect_facebook_profile_diagnostic_tabs(
        account_id: str, instance: str, target: str
    ) -> dict:
        """List exact profile-post tabs only; no identity, permission or publication proof."""
        from .facebook_profile_composer_diagnostic import tabs

        return invoke(lambda: tabs(engine, account_id, instance, target))

    @server.tool(annotations=remote_read)
    def inspect_facebook_profile_composer(
        account_id: str, instance: str, target: str, author: str, tab_id: int
    ) -> dict:
        """Read structural control facts from one existing exact profile post; never type or send."""
        from .facebook_profile_composer_diagnostic import inspect

        return invoke(lambda: inspect(engine, account_id, instance, target, author, tab_id))

    @server.tool(annotations=remote_read)
    def inspect_existing_facebook_composer(
        account_id: str, instance: str, target: str, author: str
    ) -> dict:
        """Inspect the known unsent diagnostic draft in an existing tab; never type or send."""
        from .facebook_existing_composer import inspect

        return invoke(lambda: inspect(engine, account_id, instance, target, author))

    @server.tool(annotations=local)
    def inspect_facebook_composer_once(
        account_id: str, instance: str, target: str, author: str
    ) -> dict:
        """Inspect a scratch composer once; clear the exact diagnostic draft and never submit."""
        from .facebook_atomic_probe import inspect

        return invoke(lambda: inspect(engine, account_id, instance, target, author))

    @server.tool(annotations=remote_read)
    def inspect_facebook_probe_tasks(account_id: str, instance: str) -> dict:
        """Read metadata for unfinished diagnostic tasks without editing or sending."""
        from .facebook_atomic_probe import inspect_pending_probe_tasks

        return invoke(lambda: inspect_pending_probe_tasks(engine, account_id, instance))

    @server.tool(annotations=remote_read)
    def inspect_facebook_target_tabs(account_id: str, instance: str, target: str) -> dict:
        """List tabs matching one exact Facebook post, without opening or editing them."""
        from .facebook_atomic_probe import inspect_target_tabs

        return invoke(lambda: inspect_target_tabs(engine, account_id, instance, target))

    @server.tool(annotations=local)
    def clean_facebook_diagnostic_draft(
        account_id: str, instance: str, target: str, author: str, tab_id: int
    ) -> dict:
        """Inspect and remove only the exact known diagnostic draft; never submit or close the tab."""
        from .facebook_probe_tab_fill import clean

        return invoke(lambda: clean(engine, account_id, instance, target, author, tab_id))

    @server.tool(annotations=local)
    def inspect_facebook_readiness_timing(
        account_id: str, instance: str, target: str, author: str, tab_id: int
    ) -> dict:
        """Measure a scratch composer's readiness and clear the exact test text; never submit."""
        from .facebook_timing_probe import inspect

        return invoke(lambda: inspect(engine, account_id, instance, target, author, tab_id))

    @server.tool(annotations=local)
    def clear_desktop_preflight_hold(
        task_id: str, item_id: str, expected_payload_hash: str, repair_note: str
    ) -> dict:
        """Clear one repaired, paused and unattempted item hold. No start."""
        from .preflight_hold import clear_after_repair

        return invoke(
            clear_after_repair, engine, task_id, item_id, expected_payload_hash, repair_note
        )

    @server.tool(annotations=read)
    def inspect_paused_meta_resume(task_id: str) -> dict:
        """Inspect one maintenance-paused, untouched, frozen Meta comment; never submit."""
        from .paused_meta_resume import snapshot

        return invoke(lambda: snapshot(engine, task_id))

    @server.tool(annotations=local)
    def retire_stale_unattempted_instagram(
        task_id: str,
        item_id: str,
        manifest_hash: str,
        payload_hash: str,
        read_id: str,
        approval: str,
    ) -> dict:
        """Retire exactly one stale paused untouched Instagram item after explicit user approval."""
        from .retire_stale_meta import retire

        return invoke(
            lambda: retire(engine, task_id, item_id, manifest_hash, payload_hash, read_id, approval)
        )

    @server.tool(annotations=read)
    def inspect_retired_stale_instagram(task_id: str) -> dict:
        """Read the exact retirement audit and unchanged item; never start a task."""
        from .retire_stale_meta import proof

        return invoke(lambda: proof(engine, task_id))

    @server.tool(annotations=outbound)
    async def resume_paused_meta_task(
        task_id: str,
        expected_manifest_hash: str,
        expected_pause_revision: int,
        root: str,
        expected_digest: str,
        signature: str,
    ) -> dict:
        """Resume the exact authorized original after fresh bound review; never replay an attempt."""
        from .paused_meta_resume import resume

        return await asyncio.to_thread(
            invoke,
            lambda: resume(
                engine,
                task_id,
                expected_manifest_hash,
                expected_pause_revision,
                root,
                expected_digest,
                signature,
            ),
        )

    @server.tool(annotations=read)
    def daily_promotion_board(
        planning_date: str | None = None, carry_items: list[str] | None = None
    ) -> dict:
        """Aggregate receipt, sample and queue coverage by creation day starting 23:00 Asia/Shanghai."""
        from .promotion_board import board

        return invoke(board, engine, planning_date, carry_items)

    @server.tool(annotations=read)
    def promotion_discussion_bindings(keys: list[str]) -> dict:
        """Check up to 1000 public host#thread identifiers against all live task bindings."""
        from .promotion_board import discussion_bindings

        return invoke(discussion_bindings, engine, keys)

    @server.tool(annotations=read)
    def promotion_readiness() -> dict:
        """Current route assignments and separate promotion draft defaults, without external action."""

        def snapshot():
            from .desktop_executor import DesktopExecutor
            from .routing import route_for
            from .scoped_identity import DEDICATED

            executors = {
                r["account_id"]: r
                for r in DesktopExecutor(engine).status()
                if r["state"] != "revoked"
            }
            out = []
            for a in engine.accounts():
                if a["id"] not in executors and a["platform"] != "x":
                    continue
                out.append(
                    dict(
                        id=a["id"],
                        platform=a["platform"],
                        resource=route_for(a).resource,
                        identity_source="dedicated_profile"
                        if a["id"] in DEDICATED
                        else "registered",
                        executor=executors.get(a["id"], {}).get("build_state"),
                    )
                )
            return {
                "accounts": out,
                "projects": ["nscandy", "aurax"],
                "new_comment_defaults": {
                    "platforms": ["facebook", "instagram", "x"],
                    "actions": {"x": "reply", "facebook": "comment", "instagram": "comment"},
                    "local_browser": True,
                    "single_account": True,
                    "interval_seconds": [1200, 4200],
                    "quiet_zones": ["America/New_York", "America/Los_Angeles"],
                    "explicit_start": True,
                    "bounded_rolling": True,
                    "nscandy_flag": "local_nscandy_rolling",
                    "aurax_flag": "local_aurax_rolling",
                    "nscandy_meta_window": True,
                    "nscandy_x": "explicit_start",
                    "nscandy_excludes": site.AURAX_ONLY,
                },
            }

        return invoke(snapshot)

    @server.tool(annotations=local)
    def prepare_desktop_executor(account_id: str, r73: bool = False) -> dict:
        """Prepare an executor extension for a registered desktop account; does not install or start it."""
        from pathlib import Path

        from .desktop_executor import DesktopExecutor

        def prepare():
            executor = DesktopExecutor(engine)
            if any(
                row["account_id"] == account_id and row["state"] != "revoked"
                for row in executor.status()
            ):
                raise Conflict("DesktopExecutorAlreadyEnrolled")
            directory = Path(engine.store.path).parent / "desktop-executor-extensions" / account_id
            return executor.enroll(account_id, directory, r73=r73)

        return invoke(prepare)

    @server.tool(annotations=remote_read)
    def discover_candidates(task_id: str, account_id: str) -> dict:
        """Search Telegram/Reddit/X within the task discovery policy; never join or send."""
        return invoke(engine.discover, task_id, account_id)

    @server.tool(annotations=local)
    def record_candidate(task_id: str, candidate: dict) -> dict:
        """Apply deterministic task qualification rules to a candidate."""
        return invoke(lambda: engine.candidate(task_id, CandidateInput(**candidate)))

    @server.tool(annotations=remote_read)
    def produce_interaction_content(production: dict) -> dict:
        """Generate into durable content using stored sources and an independent profile. Model mode calls the configured draft provider; no phone, task start or send occurs."""
        from .content_production import ContentProduction, ProductionInput

        return invoke(lambda: ContentProduction(engine).produce(ProductionInput(**production)))

    @server.tool(annotations=read)
    def get_content_production(run_id: str) -> dict:
        """Read saved production progress without regenerating or publishing."""
        from .content_production import ContentProduction

        return invoke(lambda: ContentProduction(engine).get(run_id))

    @server.tool(annotations=local)
    def save_interaction_content(content: dict) -> dict:
        """Save immutable target-bound content without an account, device, model call or send."""
        from .content_queue import ContentDraft, ContentQueue

        return invoke(lambda: ContentQueue(engine).put(ContentDraft(**content)))

    @server.tool(annotations=read)
    def list_interaction_content(limit: int = 100) -> dict:
        """Read persisted content and its draft-task binding; never start execution."""
        from .content_queue import ContentQueue

        if not 1 <= limit <= 500:
            raise ToolError("ContentLimitOutOfRange")
        return invoke(lambda: {"items": ContentQueue(engine).list(limit)})

    @server.tool(annotations=local)
    def materialize_content_batch(batch: dict) -> dict:
        """Bind saved content to a phone draft idempotently; explicit start_task is still required."""
        from .content_queue import ContentBatch, ContentQueue

        return invoke(lambda: ContentQueue(engine).materialize(ContentBatch(**batch)))

    @server.tool(annotations=local)
    def retime_aurax_draft(
        task_id: str, expected_policy_hash: str, expected_items: dict[str, str]
    ) -> dict:
        """Explicit local Meta timing change only. Bind the reviewed item IDs and hashes.
        No submission or start. Keep quiet hours and draw 20 to 70 minutes after each claim."""
        from .aurax_rolling import retime

        return invoke(retime, engine, task_id, expected_policy_hash, expected_items)

    @server.tool(annotations=local)
    async def set_task_items(task_id: str, items: list[dict]) -> dict:
        """Save drafts only. For independent single-account local browser X replies and Meta comments omit scheduled_at for automatic rolling delivery at 20–70 minute intervals outside quiet hours. Rolling keeps task starts_at as a lower bound and ends_at as an exclusive deadline. Explicit schedules retain their policy. TikTok desktop comment/reply may omit target when tiktok_video_id has task/account evidence."""
        return await asyncio.to_thread(
            invoke,
            lambda: engine.set_items(
                task_id, [DraftItemInput(**i) for i in items], apply_aurax_default=True
            ),
        )

    @server.tool(annotations=local)
    def authorize_deleted_x_reply_replacement(
        old_item_id: str, new_item_id: str, source: str, deletion_evidence: dict
    ) -> dict:
        """Only on explicit user instruction: authorize one corrected reply after verified deletion of the exact garbled old X reply. Preserve old attempts/outcomes; never starts a task or sends."""
        from .deleted_reply_replacement import authorize_replacement

        return invoke(
            lambda: authorize_replacement(
                engine, old_item_id, new_item_id, source=source, deletion_evidence=deletion_evidence
            )
        )

    @server.tool(annotations=local)
    def continue_unsubmitted_x_reply_replacement(
        previous_item_id: str, new_item_id: str, source: str
    ) -> dict:
        """Continue an explicitly approved deleted-reply correction only with an independently validated native final receipt proving no submission. Never reset attempts, restart unknowns or send."""
        from .deleted_reply_replacement import authorize_no_submit_retry

        return invoke(
            lambda: authorize_no_submit_retry(engine, previous_item_id, new_item_id, source=source)
        )

    @server.tool(annotations=local)
    async def prepare_task(
        task_id: str, phone_comment_target: dict[str, str] | None = None
    ) -> dict:
        """Freeze the browser promotion manifest without starting execution."""
        if phone_comment_target is not None:
            raise Conflict("PhonePromotionMigrated")

        def prepare():
            task = engine.prepare(task_id)
            checks = meta_browser.task_local_identity_checks(task_id)
            if checks:
                task["desktop_identity_checks"] = checks
            return task

        return await asyncio.to_thread(invoke, prepare)

    @server.tool(annotations=outbound)
    def start_joins(task_id: str) -> dict:
        """Start qualified Telegram joins after an explicit user instruction; honor all stops."""

        def run():
            engine.start_task(task_id, source="codex", sending=False)
            return engine.run_joins(task_id)

        return invoke(run)

    @server.tool(annotations=outbound)
    async def start_task(task_id: str, expected_manifest_hash: str | None = None) -> dict:
        """On an explicit user instruction, start sending/interacting with this task now.

        Automatically load campaign items and freeze the exact manifest. No approval
        phrases are needed. Honor global stops, account cooldowns, quotas and schedules.
        For an explicitly authorized frozen round, pass its exact manifest hash.
        A changed manifest or paused task then requires review.
        Never call merely because the user asked to draft, analyze, plan or preview.

        For a local IG task, desktop_identity_check_required means it has not
        started. Check the registered identity in the existing Edge profile,
        save the observation, then continue this same explicitly requested start.
        """

        def start():
            checks = meta_browser.refresh_task_identity(task_id)
            if checks:
                return {
                    "task_id": task_id,
                    "status": "desktop_identity_check_required",
                    "started": False,
                    "desktop_identity_checks": checks,
                }
            return engine.start_and_run(
                task_id, source="codex", expected_manifest_hash=expected_manifest_hash
            )

        return await asyncio.to_thread(invoke, start)

    @server.tool(annotations=remote_read)
    def inspect_paused_x_resume(task_id: str) -> dict:
        """Inspect the exact paused X manifest, pause revision and remaining replies; never send."""
        from .paused_x_resume import snapshot

        return invoke(lambda: snapshot(engine, task_id))

    @server.tool(annotations=outbound)
    async def resume_paused_x_task(
        task_id: str, expected_manifest_hash: str, expected_pause_revision: int
    ) -> dict:
        """Resume an explicitly authorized paused X task only after its exact snapshot is reviewed.

        Requires the unchanged frozen manifest and pause revision from inspect_paused_x_resume.
        Unknown or unresolved items, concurrent pauses and changed manifests fail closed.
        Honors the existing account, delivery, pacing, global-stop and receipt protections.
        """
        from .paused_x_resume import resume

        return await asyncio.to_thread(
            invoke, lambda: resume(engine, task_id, expected_manifest_hash, expected_pause_revision)
        )

    @server.tool(annotations=remote_read)
    async def verify_task_item(
        item_id: str, resume_receipt: bool = False, x_public_reader_id: str = ""
    ) -> dict:
        """Read the original receipt; optional registered X reader confirms an exact direct parent. Never resend."""
        return await asyncio.to_thread(
            invoke,
            lambda: engine.reconcile(
                item_id,
                phone_receipt_lookup=True,
                **({"resume_phone_receipt": True} if resume_receipt else {}),
                **({"x_public_reader_id": x_public_reader_id} if x_public_reader_id else {}),
            ),
        )

    @server.tool(annotations=remote_read)
    def verify_telegram_membership(candidate_id: str) -> dict:
        """Read-only check of an attempted Telegram join or existing member's current permissions."""
        return invoke(engine.reconcile_join, candidate_id)

    @server.tool(annotations=local)
    def r73_retime(
        task_ids: list[str], starts_at: str, ends_at: str, apply_digest: str | None = None
    ) -> dict:
        """Preview times for exact active R73 jobs. Apply only the explicitly authorized unchanged preview."""
        from .r73_schedule import retime

        return invoke(
            lambda: retime(engine, task_ids, starts_at, ends_at, apply_digest=apply_digest)
        )

    @server.tool(annotations=remote_read)
    async def r73_reconcile_once(item_id: str) -> dict:
        """Use one idle-window read for a submitted R73 original. Never resend."""
        from .r73_receipts import reconcile_once

        return await asyncio.to_thread(invoke, reconcile_once, engine, item_id)

    @server.tool(annotations=local)
    def r73_mark_manual(item_id: str, attempt_id: str, evidence: str) -> dict:
        """Record explicit human confirmation of the original R73 reply. Never set platform verification."""
        from .r73_receipts import mark_manual

        return invoke(mark_manual, engine, item_id, attempt_id, evidence)

    @server.tool(annotations=local)
    def pause_task(task_id: str, reason: TaskStateReason | None = None) -> dict:
        """Pause a local task and record the reason when known. Reconcile native schedules separately."""
        return invoke(lambda: engine.change_state(task_id, "paused", source="mcp", reason=reason))

    @server.tool(annotations=local)
    def archive_x_accounts(
        account_ids: list[str], action: Literal["archive", "restore_disabled"]
    ) -> dict:
        """On explicit instruction only, remove exact X IDs from the local roster and pools.

        Preserves history, restrictions and browser data. Includes simulation only if its ID is supplied.
        Restore returns accounts disabled, without restoring pools, enabling or starting anything.
        """
        return invoke(
            lambda: engine.archive_x_accounts(
                account_ids, restore_disabled=action == "restore_disabled"
            )
        )

    @server.tool(annotations=local)
    def pause_x_account(account_id: str) -> dict:
        """Stop local interactions for one existing live X account on explicit instruction."""

        def pause():
            account = engine.account(account_id)
            if account["platform"] != "x" or account["mode"] != "live":
                raise Conflict("LiveXAccountRequired")
            if not account["disabled"]:
                account = engine.disable_account(account_id, True)
            return {
                "account_id": account_id,
                "disabled": bool(account["disabled"]),
                "writable": account["writable"],
            }

        return invoke(pause)

    @server.tool(annotations=local)
    def enable_x_account(account_id: str) -> dict:
        """Enable one live X account on explicit instruction; never start a task or clear a block."""

        def enable():
            account = engine.account(account_id)
            if account["platform"] != "x" or account["mode"] != "live":
                raise Conflict("LiveXAccountRequired")
            if account["disabled"]:
                account = engine.disable_account(account_id, False)
            return {
                "account_id": account_id,
                "disabled": bool(account["disabled"]),
                "writable": account["writable"],
                "outbound_block": account.get("outbound_block"),
            }

        return invoke(enable)

    @server.tool(annotations=local)
    def reconnect_facebook_tabbit_executor(account_id: str) -> dict:
        """Wake Facebook's offline, enrolled Tabbit profile once. No new profile, login or send."""
        from .instagram_reconnect import reconnect_tabbit

        return invoke(reconnect_tabbit, engine, account_id)

    @server.tool(annotations=local)
    def reconnect_facebook_chrome_executor(account_id: str) -> dict:
        """Wake Facebook's offline, enrolled Chrome profile once. No new profile, login or send."""
        from .instagram_reconnect import reconnect_chrome

        return invoke(reconnect_chrome, engine, account_id)

    @server.tool(annotations=local)
    def reconnect_instagram_executor(account_id: str) -> dict:
        """Open the enrolled Edge profile for offline Instagram executor repair only.
        No new profile or login, no task starts. Verify heartbeat separately.
        """
        from .instagram_reconnect import reconnect

        return invoke(reconnect, engine, account_id)

    @server.tool(annotations=read)
    def local_operations_status() -> dict:
        """Read task progress, local notices, desktop executors and discovery goals."""
        from .local_api import overview

        return invoke(overview, engine)

    @server.tool(annotations=read)
    def list_local_wakes() -> dict:
        """Read native workbench wake-ups and due work without waking a chat."""
        from .local_wake import LocalWake

        return {"jobs": invoke(LocalWake(engine).list)}

    @server.tool(annotations=local)
    def schedule_local_wake(
        action: Literal["review_task", "step_x_discovery", "read_x_context"],
        target_id: str,
        due_at: str,
        query_id: str = "",
    ) -> dict:
        """Schedule a draft review, an X search, or a read-only X context observation."""
        from .local_wake import LocalWake, WakeInput

        return invoke(
            lambda: LocalWake(engine).schedule(
                WakeInput(action=action, target_id=target_id, due_at=due_at, query_id=query_id)
            )
        )

    @server.tool(annotations=local)
    def update_local_wake(
        wake_id: str, action: Literal["pause", "resume", "acknowledge"], due_at: str | None = None
    ) -> dict:
        """Pause, resume or acknowledge a native workbench wake-up."""
        from .local_wake import LocalWake, WakeUpdate

        return invoke(
            lambda: LocalWake(engine).update(wake_id, WakeUpdate(action=action, due_at=due_at))
        )

    @server.tool(annotations=local)
    def save_discovery_goal(batch_id: str, target_count: int = 25, enabled: bool = True) -> dict:
        """Persist and continue a read-only discovery goal; never starts sending."""
        from .discovery_service import configure

        return invoke(configure, engine, batch_id, target_count, enabled)

    @server.tool(annotations=local)
    def create_promotion_experiment(
        name: str,
        project_id: str,
        campaign_id: str = "",
        product_kind: str = "app",
        growth_goal_id: str = "",
    ) -> dict:
        """Create a local experiment with product and campaign provenance."""
        from .promotion_experiments import ExperimentInput, Experiments

        return invoke(
            lambda: Experiments(engine).create(
                ExperimentInput(
                    name=name,
                    project_id=project_id,
                    campaign_id=campaign_id,
                    product_kind=product_kind,
                    growth_goal_id=growth_goal_id,
                )
            )
        )

    @server.tool(annotations=local)
    def save_promotion_evidence(evidence: dict) -> dict:
        """Save versioned source, demand and value evidence against an existing item."""
        from .promotion_experiments import DemandEvidence, Experiments

        return invoke(lambda: Experiments(engine).evidence(DemandEvidence(**evidence)))

    @server.tool(annotations=read)
    def promotion_experiment_report(experiment_id: str) -> dict:
        """Read unique targets, verified delivery and observed feedback coverage."""
        from .promotion_experiments import Experiments

        return invoke(Experiments(engine).report, experiment_id)

    @server.tool(annotations=local)
    def index_local_history() -> dict:
        """Link exact event IDs to existing items without changing frozen payloads."""
        from .promotion_links import backfill

        return invoke(backfill, engine)

    @server.tool(annotations=local)
    def transfer_revised_reservation(
        old_item_id: str,
        new_item_id: str,
        old_manifest_hash: str,
        new_manifest_hash: str,
        source: str,
    ) -> dict:
        """Only on an explicit human request, transfer one never-attempted reservation to its reviewed text revision. Never starts or sends."""
        from .revised_reservation import transfer

        return invoke(
            lambda: transfer(
                engine, old_item_id, new_item_id, old_manifest_hash, new_manifest_hash, source
            )
        )

    @server.tool(annotations=local)
    def transfer_cross_account_reservation(
        old_item_id: str,
        new_item_id: str,
        old_manifest_hash: str,
        new_manifest_hash: str,
        source: str,
    ) -> dict:
        """On explicit user request, transfer one never-attempted X reply to a reviewed other account. Never starts or sends."""
        from .cross_account_reservation import transfer

        return invoke(
            lambda: transfer(
                engine, old_item_id, new_item_id, old_manifest_hash, new_manifest_hash, source
            )
        )

    @server.tool(annotations=read)
    async def inspect_x_tabbit_switcher(
        account_id: str, target_account_id: str | None = None
    ) -> dict:
        """Read the currently verified Tabbit X identity and visible switcher options; never changes account or sends."""
        from .tabbit_switcher_inspection import inspect

        return await asyncio.to_thread(invoke, inspect, engine, account_id, target_account_id)

    @server.tool(annotations=local)
    async def bind_x_tabbit_instance(account_id: str, instance_id: str) -> dict:
        """Bind an existing X account to a dedicated Tabbit instance after verifying its signed-in identity."""
        from .x_tabbit_binding import bind

        return await asyncio.to_thread(invoke, bind, engine, account_id, instance_id)

    @server.tool(annotations=outbound)
    async def connect_x_chrome_account(
        username: str, step: Literal["open_login", "register_reader", "register_reply"]
    ) -> dict:
        """After explicit setup consent, open dedicated Chrome sign-in and close after manual login. Use register_reader for research only. register_reply requires separate explicit enrollment. Never sends."""
        from .x_chrome_registration import connect

        return await asyncio.to_thread(invoke, connect, engine, username, step)

    @server.tool(annotations=outbound)
    async def connect_x_edge_account(
        username: str, step: Literal["open_login", "register_reply"]
    ) -> dict:
        """Open an isolated Edge sign-in or enroll the requested X reply account after identity verification. Never sends."""
        from .x_edge_registration import connect

        return await asyncio.to_thread(invoke, connect, engine, username, step)

    @server.tool(annotations=local)
    async def register_x_tabbit_account(username: str, instance_id: str) -> dict:
        """Enroll one explicitly requested X reply account after verifying its dedicated Tabbit login."""
        from .x_tabbit_binding import register

        return await asyncio.to_thread(invoke, register, engine, username, instance_id)

    @server.tool(annotations=local)
    def authorize_known_unsent_x_reply_retry(
        old_item_id: str, new_item_id: str, source: str
    ) -> dict:
        """On explicit user instruction, authorize an exact-copy retry only when independently proven not submitted.

        Preserves the original attempt; does not start the replacement or send.
        """
        from .interaction_intents import authorize_known_unsent_retry

        def authorize():
            with engine.store.connect(write=True) as db:
                return authorize_known_unsent_retry(
                    db, old_item_id, new_item_id, engine.clock(), source=source
                )

        return invoke(authorize)

    @server.tool(annotations=local)
    def prepare_local_recovery(
        task_id: str,
        item_ids: list[str],
        starts_at: str,
        ends_at: str,
        local_ig_window_override_until: str | None = None,
        local_x_window_override_until: str | None = None,
    ) -> dict:
        """Prepare an exact never-submitted local recovery draft; never starts execution.

        Set local_ig_window_override_until only on explicit request to change the time
        of this AuraX high-relevance Instagram batch. Set local_x_window_override_until
        only on explicit request to change the time of this AuraX X reply batch.
        Both coastal quiet hours apply.
        """
        from .local_recovery import RecoveryInput, prepare_recovery

        return invoke(
            lambda: prepare_recovery(
                engine,
                RecoveryInput(
                    task_id=task_id,
                    item_ids=item_ids,
                    starts_at=starts_at,
                    ends_at=ends_at,
                    local_ig_window_override_until=local_ig_window_override_until,
                    local_x_window_override_until=local_x_window_override_until,
                ),
            )
        )

    @server.tool(annotations=read)
    def local_delivery_report(
        project_id: str = "",
        platform: str = "",
        account_id: str = "",
        campaign_id: str = "",
        experiment_id: str = "",
    ) -> dict:
        """Read local-only delivery and feedback coverage with product/account filters."""
        from .local_reporting import report

        return invoke(
            report,
            engine,
            project_id=project_id,
            platform=platform,
            account_id=account_id,
            campaign_id=campaign_id,
            experiment_id=experiment_id,
        )

    @server.tool(annotations=local)
    def review_promotion_reply(
        item_id: str, event_id: str, useful_question: bool, evidence: str
    ) -> dict:
        """Record an evidence-backed review of an already observed reply."""
        from .promotion_experiments import Experiments, ReplyReview

        return invoke(
            lambda: Experiments(engine).review_reply(
                ReplyReview(
                    item_id=item_id,
                    event_id=event_id,
                    useful_question=useful_question,
                    evidence=evidence,
                )
            )
        )

    return server


def main():
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Auto Promotion MCP (stdio)")
    parser.add_argument("--project-dir", type=Path, default=Path.cwd())
    parser.add_argument("--db", type=Path)
    parser.add_argument("--print-config", action="store_true")
    parser.add_argument("--phone-rounds", action="store_true")
    parser.add_argument("--phone-social-config", type=Path)
    parser.add_argument("--phone-reddit-config", type=Path)
    parser.add_argument("--no-env", action="store_true", help="Do not load the project .env")
    args = parser.parse_args()
    project = args.project_dir.resolve()
    if not project.is_dir():
        parser.error("Project directory does not exist")
    if args.print_config:
        print(
            json.dumps(
                client_config(
                    project,
                    db=args.db,
                    phone_social_config=args.phone_social_config,
                    phone_reddit_config=args.phone_reddit_config,
                    phone_rounds=args.phone_rounds,
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    os.chdir(project)
    if not args.no_env:
        load_environment(project / ".env")
    if args.db:
        os.environ["AP_DB"] = str(args.db.resolve())
    if not args.no_env:
        load_environment(database_path().parent / "cloud-node.env")
    if (
        args.phone_rounds
        or args.phone_social_config is not None
        or args.phone_reddit_config is not None
    ):
        parser.error("手机推广已迁入群控，请使用 phone-promotion-mcp")
    social = reddit = None
    create_server(
        phone_rounds_enabled=args.phone_rounds,
        phone_social_config=social,
        phone_reddit_config=reddit,
    ).run(transport="stdio")


if __name__ == "__main__":
    main()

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
            "Manage Telegram, Reddit, Instagram, Facebook, X, Discord and TikTok through persistent tasks. "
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
        """Read due desktop jobs and unknown receipts. Before claiming an IG job,
        handle any desktop_identity_check in the existing Edge profile.
        """
        return invoke(meta_browser.pending)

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
        """Save independent browser receipt evidence; an unknown item can never be resent."""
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
            }
            if os.environ.get("AP_FACEBOOK_READER_ACCOUNT", "").strip():
                result["facebook_post_context"] = "native_story_v1"
            if release is not None:
                result["preflight"] = preflight(db, engine.store.path, release)
            return result

    @server.tool(annotations=local)
    def local_release_request(action: Literal["activate", "rollback"], release: str | None = None) -> dict:
        """Request activation of a sealed local release or rollback to the previous release."""
        from .local_release_control import request

        def run():
            with engine.store.connect(write=True) as db:
                return request(db, engine.store.path, action, release)

        return invoke(run)

    @server.tool(annotations=read)
    def list_accounts(platform: Platform | None = None) -> dict:
        """List configured accounts and local browser identity evidence without credentials."""
        def read_accounts():
            accounts = [a for a in engine.accounts() if platform is None or a["platform"] == platform]
            for account in accounts:
                if account["mode"] != "live" or account["platform"] not in {"x", "instagram", "facebook"}:
                    continue
                if account.get("execution_backend") == "retired_phone":
                    continue
                status = desktop_identity.status(account["id"])
                if status["paired"] or account.get("execution_backend") == "desktop":
                    account["local_identity"] = status
                if account["platform"] == "x" and engine.local_browser_checks:
                    if browser_check := engine.local_browser_checks.status(account["id"]):
                        account["local_browser_check"] = browser_check
            return {"accounts": accounts}

        return invoke(read_accounts)

    @server.tool(annotations=remote_read)
    def request_local_account_identity(account_id: str) -> dict:
        """Ask the paired local browser to refresh signed-in identity without starting a task."""
        def request_identity():
            account = engine.account(account_id)
            requested = desktop_identity.request(account_id)
            return {
                "account_id": account_id,
                "account_label": account["label"],
                "requested": requested is not None,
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
        """Import and deduplicate content. Set reviewed AuraX interaction priority to P0, P1 or P2 for planning."""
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
        return invoke(engine.task, task_id)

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
    def create_x_discovery_batch(name: str, queries: list[dict], roles: dict,
                                 promotion_track: Literal["realtime", "high_relevance"] | None = None,
                                 target_count: int | None = None) -> dict:
        """Save a research batch. An AuraX track enables ranked selection and its lookback."""
        from .x_discovery_batches import create
        return invoke(lambda: create(engine, name, queries, roles, promotion_track=promotion_track, target_count=target_count))

    @server.tool(annotations=local)
    def create_aurax_x_discovery_batch(official_account_id: str, personal_account_ids: list[str],
                                      promotion_track: Literal["realtime", "high_relevance"] = "high_relevance",
                                      target_count: int | None = None) -> dict:
        """Save a varied AuraX search plan and the requested number of reviewed targets."""
        from .x_discovery_batches import aurax
        return invoke(lambda: aurax(engine, official_account_id, personal_account_ids, promotion_track=promotion_track,
                                    target_count=target_count))

    @server.tool(annotations=local)
    def extend_aurax_x_discovery_batch(batch_id: str, queries: list[dict]) -> dict:
        """Append fresh query variants to the same AuraX batch, preserving observations and review history."""
        from .x_discovery_batches import extend
        return invoke(lambda: extend(engine, batch_id, queries))

    @server.tool(annotations=local)
    def close_x_discovery_batch(batch_id: str) -> dict:
        """Withdraw remaining search work while retaining its evidence. This is a local operation."""
        from .x_discovery_batches import close
        return invoke(lambda: close(engine, batch_id))

    @server.tool(annotations=remote_read)
    def step_x_discovery_batch(batch_id: str, timeout_seconds: int | None = None, query_id: str | None = None) -> dict:
        """Read one due query. Its state is per query; shortlist gives batch progress. Standard AuraX batches expand when short."""
        from .x_discovery_batches import step
        return invoke(lambda: step(engine, batch_id, timeout_seconds=timeout_seconds, query_id=query_id))

    @server.tool(annotations=local)
    def get_x_discovery_batch(batch_id: str, summary_only: bool = False) -> dict:
        """Read query coverage, observations, history and the current P0/P1/P2 AuraX shortlist and shortfall."""
        from .x_discovery_batches import get
        return invoke(lambda: get(engine, batch_id, summary_only=summary_only))

    @server.tool(annotations=remote_read)
    def read_x_discovery_context(batch_id: str, post_id: str, account_id: str, timeout_seconds: int = 45) -> dict:
        """Read the exact post and nearby visible thread without sending or claiming full coverage."""
        from .x_discovery_batches import read_context
        return invoke(lambda: read_context(engine,batch_id,post_id,account_id,timeout_seconds=timeout_seconds))

    @server.tool(annotations=local)
    def review_x_discovery_candidate(batch_id: str, post_id: str, decision: str, note: str,
                                     context: str = "", context_source: str = "", account_id: str = "",
                                     priority: Literal["P0", "P1", "P2"] | None = None) -> dict:
        """Review an exact post; assign P0 to open asks, P1 to concrete needs or P2 to useful related discussions."""
        from .x_discovery_batches import review
        return invoke(lambda: review(engine, batch_id, post_id, decision=decision, note=note,
                                     context=context, context_source=context_source, account_id=account_id, priority=priority))

    @server.tool(annotations=remote_read)
    def read_x_fxembed_context(
        account_id: str, post_id: str, source_author: str = "", pages: int = 3
    ) -> dict:
        """Public ID preview only. No account session, native authorization, receipt or full coverage."""
        from .fx_public import context

        return invoke(context, engine, account_id, post_id, source_author, pages)

    @server.tool(annotations=read)
    def public_context_status() -> dict:
        """Report installed parser integrity and public reader cooldowns without a network request."""
        from .reel_metadata import status

        return invoke(status, engine)

    @server.tool(annotations=remote_read)
    def read_facebook_post_context(account_id: str, instance: str, target: str) -> dict:
        """Research only. Bind the visible post and comments using a native story and independent public permalink."""
        from .post_binding import context

        return invoke(context, engine, account_id, instance, target)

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
    def facebook_read(
        account_id: str, instance: str, query: str = "", target: str = "", group: str = ""
    ) -> dict:
        """Observe a registered Facebook page, group, profile post or Reel."""
        from .facebook_reading import read
        from .facebook_visible import read_bound_post

        def observe(url, pending):
            return read(
                engine, account_id, instance, query=query, target=url, group=group, pending=pending
            )

        return invoke(lambda: read_bound_post(target, observe))

    @server.tool(annotations=local)
    def prepare_desktop_executor(account_id: str) -> dict:
        """Prepare an executor extension for a registered desktop account; does not install or start it."""
        from pathlib import Path

        from .desktop_executor import DesktopExecutor

        def prepare():
            executor = DesktopExecutor(engine)
            if any(row["account_id"] == account_id and row["state"] != "revoked" for row in executor.status()):
                raise Conflict("DesktopExecutorAlreadyEnrolled")
            directory = Path(engine.store.path).parent / "desktop-executor-extensions" / account_id
            return executor.enroll(account_id, directory)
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
    async def set_task_items(task_id: str, items: list[dict]) -> dict:
        """Save drafts. For interactions omit scheduled_at to draw 30–70 minute gaps, or set explicit times. Set policy.interaction_interval_seconds to override the range. For a human-submitted discussion draft use execution_mode=manual. TikTok desktop comment/reply may omit target when tiktok_video_id has task/account evidence."""
        return await asyncio.to_thread(
            invoke, lambda: engine.set_items(task_id, [DraftItemInput(**i) for i in items])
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
    async def start_task(task_id: str) -> dict:
        """On an explicit user instruction, start sending/interacting with this task now.

        Automatically load campaign items and freeze the exact manifest. No approval
        phrases are needed. Honor global stops, account cooldowns, quotas and schedules.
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
            return engine.start_and_run(task_id, source="codex")

        return await asyncio.to_thread(invoke, start)

    @server.tool(annotations=remote_read)
    async def verify_task_item(item_id: str, resume_receipt: bool = False) -> dict:
        """Read platform receipts for unknown or scheduled results; never resend an item."""
        return await asyncio.to_thread(
            invoke,
            lambda: engine.reconcile(
                item_id,
                phone_receipt_lookup=True,
                **({"resume_phone_receipt": True} if resume_receipt else {}),
            ),
        )

    @server.tool(annotations=remote_read)
    def verify_telegram_membership(candidate_id: str) -> dict:
        """Read-only check of an attempted Telegram join or existing member's current permissions."""
        return invoke(engine.reconcile_join, candidate_id)

    @server.tool(annotations=local)
    def pause_task(task_id: str, reason: TaskStateReason | None = None) -> dict:
        """Pause a local task and record the reason when known. Reconcile native schedules separately."""
        return invoke(lambda: engine.change_state(task_id, "paused", source="mcp", reason=reason))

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
    def schedule_local_wake(action: Literal["review_task", "step_x_discovery"],
                            target_id: str, due_at: str, query_id: str = "") -> dict:
        """At a timestamp with timezone, flag a draft for review or continue one existing read-only X search."""
        from .local_wake import LocalWake, WakeInput

        return invoke(lambda: LocalWake(engine).schedule(WakeInput(
            action=action, target_id=target_id, due_at=due_at, query_id=query_id)))

    @server.tool(annotations=local)
    def update_local_wake(wake_id: str, action: Literal["pause", "resume", "acknowledge"],
                          due_at: str | None = None) -> dict:
        """Pause, resume or acknowledge a native workbench wake-up."""
        from .local_wake import LocalWake, WakeUpdate

        return invoke(lambda: LocalWake(engine).update(wake_id, WakeUpdate(action=action, due_at=due_at)))

    @server.tool(annotations=local)
    def save_discovery_goal(batch_id: str, target_count: int = 25, enabled: bool = True) -> dict:
        """Persist and continue a read-only discovery goal; never starts sending."""
        from .discovery_service import configure
        return invoke(configure, engine, batch_id, target_count, enabled)

    @server.tool(annotations=local)
    def create_promotion_experiment(name: str, project_id: str, campaign_id: str = "",
                                    product_kind: str = "app", growth_goal_id: str = "") -> dict:
        """Create a local experiment with product and campaign provenance."""
        from .promotion_experiments import ExperimentInput, Experiments
        return invoke(lambda: Experiments(engine).create(ExperimentInput(
            name=name, project_id=project_id, campaign_id=campaign_id, product_kind=product_kind,
            growth_goal_id=growth_goal_id)))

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
    def prepare_local_recovery(task_id: str, item_ids: list[str], starts_at: str, ends_at: str,
                               local_ig_window_override_until: str | None = None) -> dict:
        """Prepare an exact never-submitted local recovery draft; never starts execution.

        Set local_ig_window_override_until only on explicit request to change the time
        of this AuraX high-relevance Instagram batch. Both coastal quiet hours apply.
        """
        from .local_recovery import RecoveryInput, prepare_recovery
        return invoke(lambda: prepare_recovery(engine, RecoveryInput(
            task_id=task_id, item_ids=item_ids, starts_at=starts_at, ends_at=ends_at,
            local_ig_window_override_until=local_ig_window_override_until)))

    @server.tool(annotations=read)
    def local_delivery_report(project_id: str = "", platform: str = "", account_id: str = "",
                              campaign_id: str = "", experiment_id: str = "") -> dict:
        """Read local-only delivery and feedback coverage with product/account filters."""
        from .local_reporting import report
        return invoke(report, engine, project_id=project_id, platform=platform, account_id=account_id,
                      campaign_id=campaign_id, experiment_id=experiment_id)

    @server.tool(annotations=local)
    def review_promotion_reply(item_id: str, event_id: str, useful_question: bool, evidence: str) -> dict:
        """Record an evidence-backed review of an already observed reply."""
        from .promotion_experiments import Experiments, ReplyReview
        return invoke(lambda: Experiments(engine).review_reply(ReplyReview(
            item_id=item_id, event_id=event_id, useful_question=useful_question, evidence=evidence)))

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

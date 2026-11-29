"""Capture safe startup evidence once, never infer running code from a later HEAD."""

import hashlib
import os
import subprocess
import sys
import time
from pathlib import Path

FINGERPRINT_FILES = ('__init__.py', 'account_blocks.py', 'account_checks.py', 'account_control_state.py', 'account_daily_local.py', 'adapters.py', 'alert_plan_queues.py', 'alert_relay.py', 'alert_rules.py', 'alert_service.py', 'alert_sources.py', 'alert_store.py', 'alert_summary.py', 'alert_templates.py', 'api.py', 'backends/__init__.py', 'backends/browser.py', 'backends/browser_status.py', 'backends/browser_use.py', 'backends/common.py', 'backends/discord.py', 'backends/engagement.py', 'backends/instagram.py', 'backends/tabbit.py', 'backends/telegram.py', 'backends/telegram_reads.py', 'backends/tiktok.py', 'backends/tiktok_desktop.py', 'backends/x_api.py', 'backends/x_text.py', 'background_desktop.py', 'browser_receipts/__init__.py', 'browser_receipts/data/facebook_comment_reader.js', 'browser_receipts/data/instagram_comment_reader.js', 'browser_receipts/data/x_reply_reader.js', 'browser_receipts/reader.py', 'campaign_content_queue.py', 'campaigns.py', 'channel_decisions.py', 'cli.py', 'cloud_admin.py', 'cloud_control.py', 'completion_cycles.py', 'completion_sources.py', 'config.py', 'connections.py', 'content_origins.py', 'content_production.py', 'content_queue.py', 'content_schema.py', 'content_workflow.py', 'continuation_preflight.py', 'core.py', 'deleted_reply_replacement.py', 'desktop_reply_style.py', 'delivery_policy.py', 'delivery_summary.py', 'device_control.py', 'device_ui.py', 'diagnostics.py', 'dispatcher.py', 'drafts.py', 'effects_sync.py', 'engagement.py', 'engagement_effects.py', 'execution_channels.py', 'execution_diagnostics.py', 'execution_timing.py', 'execution_waits.py', 'explicit_missed_recovery.py', 'final_receipts.py', 'growth.py', 'growth_models.py', 'health_checks.py', 'interaction_connectors.py', 'interaction_intents.py', 'interaction_joint.py', 'interaction_models.py', 'interaction_observer.py', 'interaction_queue.py', 'interaction_schedule.py', 'interaction_schema.py', 'interaction_simulation.py', 'interactions.py', 'legacy.py', 'local_authorization.py', 'local_primary.py', 'mcp_server.py', 'meta_browser.py', 'meta_coordination.py', 'meta_legacy_skip.py', 'meta_migration.py', 'meta_requeue.py', 'meta_schema.py', 'meta_skip.py', 'models.py', 'native_bridge.py', 'planner.py', 'platform_reads/__init__.py', 'platform_reads/reddit.py', 'pool_runtime.py', 'pools.py', 'provider_bridge.py', 'publication_receipts.py', 'queue_store.py', 'quotas.py', 'read_cooldowns.py', 'readiness.py', 'retired_phone.py', 'routing.py', 'runtime_identity.py', 'runtime_release.py', 'service_host.py', 'statistics.py', 'statistics_retries.py', 'store.py', 'target_checks.py', 'task_channels.py', 'task_dependencies.py', 'task_lifecycle.py', 'task_tool_models.py', 'task_tools.py', 'telegram_reading.py', 'text_integrity.py', 'tiktok.py', 'tiktok_browser.py', 'tiktok_gateway.py', 'tiktok_messages.py', 'tiktok_targets.py', 'web/app.js', 'web/content-workflow.js', 'web/effects.js', 'web/engagement.js', 'web/index.html', 'web/interactions.js', 'web/style.css', 'web/tiktok-browser.js', 'web/tiktok-desktop.js', 'web/tiktok-messages-desktop.js', 'web/tiktok.js', 'workers.py', 'workflow_health.py', 'x_history_ack.py', 'x_reading.py')


FINGERPRINT_FILES = (
    *FINGERPRINT_FILES,
    "meta_phone_unknown_ack.py",
    "x_discovery_batches.py",
    "desktop_identity.py",
    "local_release_control.py",
    "managed_sender.py",
    "aurax_hours.py",
    "aurax_x_discovery.py",
    "local_wake.py",
    "aurax_promotion.json",
    "local_browser_checks.py",
    "execution_diagnostics.py",
    "facebook_reading.py",
    "alert_instagram_executor.py",
    "alert_x_verification.py",
    "aurax_round_schedule.py",
    "aurax_round_simulation.py",
    "aurax_rounds.py",
    "edge_identity.py",
    "web/campaigns.js",
    "web/growth.js",
    "web/task-tools.js",
)


FINGERPRINT_FILES = tuple(dict.fromkeys((*FINGERPRINT_FILES, "local_schema.py", "task_progress.py",
    "promotion_links.py", "promotion_experiments.py", "discovery_service.py", "desktop_executor.py",
    "local_api.py", "local_reporting.py", "local_recovery.py", "web/local-operations.js",
    "web/desktop-executor/worker.js", "web/desktop-executor/executor.js",
    "web/desktop-executor/profile.js", "web/desktop-executor/manifest.json")))


def capture_runtime(component):
    root = Path(__file__).resolve().parents[2]
    digest = hashlib.sha256()
    for name in FINGERPRINT_FILES:
        path = Path(__file__).parent / name
        digest.update(name.encode())
        digest.update(path.read_bytes())
    commit = None
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode == 0 and len(result.stdout.strip()) == 40:
            commit = result.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return {
        "component": component,
        "release_id": os.environ.get("AP_MANAGED_RELEASE", "local-source"),
        "desktop_protocol": 1,
        "source_root": str(Path(__file__).resolve().parent),
        "pid": os.getpid(),
        "started_at": time.time(),
        "python": sys.version.split()[0],
        "git_commit_at_start": commit,
        "source_fingerprint": digest.hexdigest(),
    }


def result_runtime(component):
    observed = capture_runtime(component)
    return {
        "runtime_git_commit_at_start": observed["git_commit_at_start"],
        "runtime_source_fingerprint": observed["source_fingerprint"],
        "runtime_started_at": observed["started_at"],
    }

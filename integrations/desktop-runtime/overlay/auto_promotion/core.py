from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from . import desktop_site as site
from . import quotas
from .account_blocks import FIELDS as BLOCK_FIELDS
from .aurax_hours import RULES as AURAX_RULES
from .aurax_hours import configured_policy, dispatch_blocker, draft_blocker, next_publish_at
from .aurax_hours import rolling as is_rolling
from .backends.common import (
    BackendError,
    automatic_action_allowed,
    automatic_actions,
    owned_x_target,
    read_profile,
    x_post_weight,
)
from .delivery_policy import durable, interaction_delay, late, pacing_floor
from .desktop_reply_style import pending_issues as desktop_reply_issues
from .dispatcher import AccountBusy, AccountLanes
from .execution_diagnostics import FIELDS, admission_failure_reason, safe_code
from .models import (
    CAPABILITIES,
    INTERACTION_ACTIONS,
    AccountInput,
    AccountUpdate,
    CandidateInput,
    DraftItemInput,
    ExecutionSettings,
    ItemInput,
    TaskInput,
    canonical,
    digest,
    epoch,
    target_allowed,
    telegram_public_handle,
)
from .readiness import REASONS, task_workflow, telegram_blocker
from .routing import route_for, task_route
from .runtime_identity import result_runtime
from .statistics import ZONE, Statistics, publication_time, record_publication
from .store import Store, decode
from .task_dependencies import publication_schedule
from .telegram_reading import read_diagnostics
from .text_integrity import TextIntegrityError, validate_outbound_payload
from .workers import Workers

RUNTIME = result_runtime("engine")


class Conflict(Exception):
    """An explicit, safe-to-display workflow failure."""


class NotFound(Conflict):
    pass


X_ARCHIVE_PREFIX = "x_account_archived:"


def require_unarchived(db, account_ids):
    for account_id in account_ids:
        if db.execute(
            "SELECT 1 FROM meta WHERE key=?", (X_ARCHIVE_PREFIX + account_id,)
        ).fetchone():
            raise Conflict("XAccountArchived")


class InvalidOutboundText(Conflict):
    reason = "outbound_text_encoding_invalid"


class DesktopReplyStyleConflict(Conflict):
    def __init__(self, item, reason):
        self.reason = reason
        super().__init__(f"{REASONS[reason]}（{item}）")


def validate_desktop_reply_style(db, task, entries=None):
    issues = desktop_reply_issues(db, task, entries)
    if issues:
        raise DesktopReplyStyleConflict(*next(iter(issues.items())))


TERMINAL = {
    "confirmed",
    "scheduled",
    "failed_known",
    "unknown",
    "manual_attention",
    "missed",
    "cancelled",
}
RISK = re.compile(
    r"\b(?:escort|dating|casino|gambling|scam)\b|赌博|博彩|约炮|诈骗",
    re.I,
)
NON_ADULT = re.compile(r"(?<![\w-])non-adult(?![\w-])", re.I)


class Engine:
    def __init__(
        self, store: Store, adapters, *, clock=time.time, live_enabled=False, media_root=None
    ):
        self.store = store
        self.adapters = adapters
        self.adapters.database = store.path
        self.clock = clock
        self.live_enabled = live_enabled
        self.media_root = Path(media_root or Path(store.path).parent / "media").resolve()
        self.media_root.mkdir(parents=True, exist_ok=True)
        self.lanes = AccountLanes(store)
        self.local_browser_checks = None

    def execution_settings(self):
        with self.store.connect() as db:
            return quotas.settings(db)

    def configure_execution(self, value: ExecutionSettings):
        with self.store.connect(write=True) as db:
            db.execute(
                "UPDATE meta SET value=? WHERE key='execution_settings'",
                (canonical(value.model_dump()),),
            )
            Store.audit(db, "execution.settings", value.model_dump(), now=self.clock())
        from .cloud_control import queue_settings

        queue_settings(
            self,
            {
                k: v
                for k, v in value.model_dump().items()
                if k
                in {
                    "global_limit",
                    "max_workers",
                    "platform_workers",
                    "platform_limits",
                    "pool_workers",
                }
            },
        )
        return self.execution_settings()

    def account(self, account_id):
        row = self.store.one("SELECT * FROM accounts WHERE id=?", (account_id,))
        if not row:
            raise NotFound("账号不存在")
        from .account_blocks import recover_private_stop

        recover_private_stop(self.store, row, now=self.clock())
        value = decode(row, "health")
        from .account_daily_local import enabled as local_daily_unlimited

        with self.store.connect() as db:
            value["daily_limit_unlimited_locally"] = local_daily_unlimited(
                db, value["platform"], value["id"]
            )
        from .health_checks import probe_key, state

        value["connection_state"] = state(value, self.clock())
        if (
            value["mode"] == "live"
            and value["connection_state"] == "healthy"
            and value["health"].get("probe_key")
            and value["health"]["probe_key"] != probe_key(value, self.store.path)
        ):
            value["connection_state"] = "unverified"
        value["capabilities"] = sorted(CAPABILITIES[value["platform"]])
        from .retired_phone import account_retired

        if account_retired(value):
            value.update(
                execution_backend="retired_phone",
                capabilities=[],
                automatic_actions=[],
                writable=False,
                outbound_block=None,
                connection_state="migrated",
                migration_reason="PhonePromotionMigrated",
            )
            return value
        value["automatic_actions"] = automatic_actions(value)
        if value["platform"] in {"facebook", "instagram", "tiktok"}:
            connection = self.store.one(
                "SELECT connector,browser,profile_url,observation FROM meta_browser_accounts WHERE account_id=?",
                (account_id,),
            )
            if connection:
                from .meta_browser import fresh

                value["browser_connection"] = {
                    k: connection[k] for k in ("connector", "browser", "profile_url")
                }
                value["execution_backend"] = "desktop"
                value["capabilities"] = ["comment", "reply"]
                if value["platform"] == "tiktok":
                    value["capabilities"] = value["automatic_actions"]
                if not fresh(json.loads(connection["observation"]), self.clock()):
                    value["connection_state"] = "unverified"
            elif value["platform"] == "instagram" and value["mode"] == "live":
                value["capabilities"] = ["manual_comment", "publish"]
        if value["platform"] == "x":
            try:
                identity = (
                    read_profile(
                        "x",
                        value["backend_label"],
                        accounts_dir=os.getenv(
                            "AP_ACCOUNTS_DIR", Path(self.store.path).parent / "accounts"
                        ),
                    )["identity"]
                    if value["mode"] == "live"
                    else "simulation"
                )
                value["owned_target_url"] = (
                    "https://x.com/" + identity
                    if isinstance(identity, str) and re.fullmatch(r"[A-Za-z0-9_]{1,15}", identity)
                    else ""
                )
            except BackendError:
                value["owned_target_url"] = ""
        if value["platform"] == "tiktok":
            if value.get("execution_backend") != "desktop":
                value["capabilities"] = [
                    a
                    for a in value["capabilities"]
                    if a not in {"send_direct_message", "reply_direct_message"}
                ]
            value["tiktok_transport"] = route_for(value).transport
            if value["tiktok_transport"] == "tabbit":
                value["capabilities"] = ["comment", "reply"]
            from .backends.tiktok_desktop import desktop_profile, tabbit_candidate_enabled

            try:
                settings = read_profile("tiktok", value["backend_label"])
            except BackendError:
                settings = {}
            if (
                desktop_profile(settings)
                and settings.get("connection_type") != "tiktok_desktop"
                and not tabbit_candidate_enabled(settings)
            ):
                value["capabilities"] = []
                value["tiktok_candidate_disabled"] = True
            try:
                value["owned_target_id"] = (
                    read_profile(
                        "tiktok",
                        value["backend_label"],
                        accounts_dir=os.getenv(
                            "AP_ACCOUNTS_DIR", Path(self.store.path).parent / "accounts"
                        ),
                    )["identity"]
                    if value["mode"] == "live"
                    else "simulation-tiktok"
                )
            except BackendError:
                value["owned_target_id"] = ""
        from .backends.common import social_phone_actions

        phone_actions = social_phone_actions(value)
        if phone_actions:
            value["execution_backend"] = "phone"
            value["capabilities"] = phone_actions
        from .account_blocks import active_block

        with self.store.connect() as db:
            value["outbound_block"] = active_block(db, account_id, self.clock())
        value["writable"] = bool(
            not value["outbound_block"]
            and value["connection_state"] == "healthy"
            and not value["disabled"]
            and value["cooldown_until"] <= self.clock()
            and (value["mode"] == "simulation" or self.live_enabled)
            and self.adapters.commissioned(value)
            and (
                value["platform"] != "tiktok"
                or value["mode"] == "simulation"
                or value["health"].get("permissions")
            )
        )
        if value.get("execution_backend") == "desktop" and value["platform"] != "tiktok":
            from .meta_browser import MetaBrowser

            if MetaBrowser(store=self.store).release_pending():
                value["writable"] = False
        return value

    def accounts(self, *, include_archived=False):
        rows = self.store.rows(
            "SELECT a.id, m.key IS NOT NULL AS archived FROM accounts a "
            "LEFT JOIN meta m ON m.key=? || a.id WHERE ? OR m.key IS NULL ORDER BY a.platform,a.label",
            (X_ARCHIVE_PREFIX, include_archived),
        )
        return [
            {**self.account(r["id"]), "archived": True} if r["archived"] else self.account(r["id"])
            for r in rows
        ]

    def archive_x_accounts(self, account_ids, *, restore_disabled=False):
        """Retain account IDs for historical tasks, receipts, blocks and identity deduplication."""
        from .local_release_control import outbound_blocker

        if not account_ids or len(set(account_ids)) != len(account_ids):
            raise Conflict("ExplicitDistinctXAccountIdsRequired")
        changed, affected_pools = [], set()
        with self.store.connect(write=True) as db:
            if reason := outbound_blocker(db):
                raise Conflict(reason)
            now = self.clock()
            for account_id in account_ids:
                account = db.execute(
                    "SELECT id,disabled,mode FROM accounts WHERE id=? AND platform='x'",
                    (account_id,),
                ).fetchone()
                if not account:
                    raise Conflict("XAccountRequired")
                key = X_ARCHIVE_PREFIX + account_id
                archived = db.execute("SELECT 1 FROM meta WHERE key=?", (key,)).fetchone()
                if bool(archived) != restore_disabled:
                    continue
                if restore_disabled:
                    db.execute("UPDATE accounts SET disabled=1 WHERE id=?", (account_id,))
                    db.execute("DELETE FROM meta WHERE key=?", (key,))
                    Store.audit(
                        db, "account.restored_disabled", {"account_id": account_id}, now=now
                    )
                else:
                    if db.execute(
                        "SELECT 1 FROM account_lanes WHERE account_id=? AND expires_at>? "
                        "UNION ALL SELECT 1 FROM execution_jobs WHERE account_id=? AND state IN ('leased','claimed','executing') "
                        "UNION ALL SELECT 1 FROM items WHERE account_id=? AND status IN ('executing','claimed','submitting') "
                        "UNION ALL SELECT 1 FROM attempts WHERE account_id=? AND finished_at IS NULL LIMIT 1",
                        (account_id, now, account_id, account_id, account_id),
                    ).fetchone():
                        raise Conflict("XAccountBusy")
                    pools = [
                        r[0]
                        for r in db.execute(
                            "SELECT pool_id FROM pool_members WHERE account_id=? ORDER BY pool_id",
                            (account_id,),
                        )
                    ]
                    record = {
                        "account_id": account_id,
                        "mode": account["mode"],
                        "archived_at": now,
                        "previously_disabled": bool(account["disabled"]),
                        "previous_pools": pools,
                    }
                    db.execute("UPDATE accounts SET disabled=1 WHERE id=?", (account_id,))
                    db.execute("INSERT INTO meta(key,value) VALUES(?,?)", (key, canonical(record)))
                    db.execute("DELETE FROM pool_members WHERE account_id=?", (account_id,))
                    affected_pools.update(pools)
                    Store.audit(db, "account.archived", record, now=now)
                changed.append(account_id)
            db.executemany(
                "UPDATE account_pools SET revision=revision+1, updated_at=? WHERE id=?",
                [(now, pool) for pool in sorted(affected_pools)],
            )
        return {
            "archived": not restore_disabled,
            "changed_ids": changed,
            "updated_pool_ids": sorted(affected_pools),
        }

    def add_account(self, value: AccountInput):
        if value.mode == "live" and value.min_interval < 120:
            raise Conflict("真实账号最小发送间隔为 120 秒")
        account_id = "acc-" + uuid.uuid4().hex[:12]
        with self.store.connect(write=True) as db:
            existing = db.execute(
                "SELECT id FROM accounts WHERE platform=? AND backend_label=? AND mode=?",
                (value.platform, value.backend_label, value.mode),
            ).fetchone()
            if existing:
                raise Conflict("该平台账号已存在")
            db.execute(
                "INSERT INTO accounts(id,platform,label,backend_label,mode,daily_limit,hourly_limit,min_interval) VALUES(?,?,?,?,?,?,?,?)",
                (
                    account_id,
                    value.platform,
                    value.label,
                    value.backend_label,
                    value.mode,
                    value.daily_limit,
                    value.hourly_limit,
                    value.min_interval,
                ),
            )
            Store.audit(
                db, "account.created", {"account_id": account_id, "platform": value.platform}
            )
        return self.account(account_id)

    def update_account(self, account_id, value: AccountUpdate):
        account = self.account(account_id)
        if account["mode"] == "live" and value.min_interval < 120:
            raise Conflict("真实账号最小发送间隔为 120 秒")
        changes = value.model_dump()
        if all(account[key] == val for key, val in changes.items()):
            return account
        daily_only = all(
            account[key] == val for key, val in changes.items() if key != "daily_limit"
        )
        with self.store.connect(write=True) as db:
            for task in db.execute(
                "SELECT id,account_ids,state,policy FROM tasks WHERE state NOT IN ('cancelled','completed')"
            ):
                if account_id in json.loads(task["account_ids"]):
                    # Old snapshots stay immutable; resuming them still requires
                    # a new task after this explicit account-budget change.
                    if daily_only and (
                        task["state"] == "paused"
                        or epoch(json.loads(task["policy"])["ends_at"]) <= self.clock()
                    ):
                        continue
                    raise Conflict("账号已被未结束任务使用；请先结束该任务并创建新任务")
            db.execute(
                "UPDATE accounts SET label=?,daily_limit=?,hourly_limit=?,min_interval=? WHERE id=?",
                (
                    value.label,
                    value.daily_limit,
                    value.hourly_limit,
                    value.min_interval,
                    account_id,
                ),
            )
            Store.audit(
                db,
                "account.updated",
                {
                    "account_id": account_id,
                    "before": {k: account[k] for k in changes},
                    "after": changes,
                },
            )
        return self.account(account_id)

    def _execution_method(self, task_id):
        if not task_id:
            return None
        row = self.store.one(
            "SELECT json_extract(policy,'$.execution_method') AS method FROM tasks WHERE id=?",
            (task_id,),
        )
        return row["method"] if row else None

    def call(self, account, operation, payload=None, task_id=None):
        from .target_checks import TargetChecks

        account = self.account(account["id"])
        method = (
            self._execution_method(task_id)
            if operation in {"health", "preflight", "execute", "join", "verify", "verify_join"}
            else None
        )
        route = task_route(account, (payload or {}).get("payload", {}), method, self.adapters)
        with self.lanes.acquire(account["id"], resource=route.resource):
            # Another caller can record a FloodWait/disable while this caller is
            # acquiring its lane. Never authorize a read with a stale account.
            account = self.account(account["id"])
            if (
                task_route(account, (payload or {}).get("payload", {}), method, self.adapters)
                != route
            ):
                raise Conflict("账号连接已变化，请重新核验")
            if account["platform"] == "x":
                from .read_cooldowns import x_read_until

                with self.store.connect() as db:
                    retry_at = x_read_until(db, account)
                if retry_at > self.clock():
                    return self._observe_telegram_read(
                        account,
                        operation,
                        task_id,
                        {
                            "healthy": False,
                            "service_ready": False,
                            "identity_verified": False,
                            "allowed": False,
                            "verified": False,
                            "coverage_complete": False,
                            "candidates": [],
                            "reason": "XReadCooldown",
                            "rate_limited": True,
                            "read_state": "rate_limited",
                            "retry_after_seconds": max(1, int(retry_at - self.clock())),
                            "account_retry_at": retry_at,
                            "cooldown_source": "persisted_x_read_cooldown",
                            "read_primary_request_count": 0,
                            "read_primary_response_count": 0,
                            "read_observation_source": "local_cooldown_no_request",
                        },
                    )
            if (
                account["platform"] == "tiktok"
                and account["cooldown_until"] > self.clock()
                and operation in {"health", "preflight", "verify", "targets", "content", "insights"}
            ):
                return {
                    "status": "unknown",
                    "verified": False,
                    "healthy": False,
                    "allowed": False,
                    "reason": "TikTokAccountCooldown",
                    "failure_class": "cooldown",
                    "account_retry_at": account["cooldown_until"],
                    "retry_after_seconds": max(1, int(account["cooldown_until"] - self.clock())),
                    "execution_step": "tiktok_api_cooldown",
                }
            if (
                account["platform"] == "telegram"
                and account["mode"] == "live"
                and (account["disabled"] or account["cooldown_until"] > self.clock())
            ):
                return self._observe_telegram_read(
                    account,
                    operation,
                    task_id,
                    {
                        "allowed": False,
                        "verified": False,
                        "reason": "AccountDisabled" if account["disabled"] else "AccountCooldown",
                        "account_retry_at": account["cooldown_until"],
                        "cooldown_source": "persisted_account_cooldown",
                        "read_state": "cooldown",
                        "read_rpc_used": 0,
                        "read_rpc_count_source": "local_cooldown_no_rpc",
                        "read_rpc_wire_attempts": None,
                        "read_rpc_internal_retries": None,
                    },
                )
            if operation in {"execute", "join"} and account["outbound_block"]:
                return {
                    "status": "failed_known",
                    "verified": False,
                    "confirmed_not_submitted": True,
                    "reason": "AccountOutboundBlocked",
                    "account_block_reason": account["outbound_block"]["reason"],
                }
            if account["platform"] == "telegram" and operation not in {"execute", "join"}:
                from .health_checks import probe_revision

                policy = self.telegram_read_policy(account["id"])
                payload = {
                    **(payload or {}),
                    "read_policy": policy["policy"],
                    "read_policy_context": {
                        "database": self.store.path,
                        "account_id": account["id"],
                    },
                    "read_connection_revision": probe_revision(account, self.store.path),
                }
            checks = TargetChecks(self, account, operation, payload or {})
            cached = checks.read()
            if cached is not None:
                return self._observe_telegram_read(account, operation, task_id, cached)
            try:
                if method == "phone" and account["mode"] == "live":
                    result = self._call_unlocked(account, operation, payload, task_id, phone=True)
                else:
                    result = self._call_unlocked(account, operation, payload, task_id)
            except Conflict as exc:
                if not checks.enabled:
                    raise
                result = checks.failure(getattr(exc, "safe_code", "TargetCheckUnavailable"))
            if account["platform"] == "telegram" and (
                result.get("rate_limited") or result.get("risk_warning")
            ):
                result = {
                    **result,
                    "account_retry_at": self.clock()
                    + max(1, int(result.get("retry_after_seconds") or 3600)),
                }
                self.apply_cooldown(account["id"], result)
            if account["platform"] == "x" and result.get("rate_limited"):
                from .read_cooldowns import record_x_read_cooldown

                with self.store.connect(write=True) as db:
                    retry_at = record_x_read_cooldown(db, account, result, self.clock())
                result = {
                    **result,
                    "account_retry_at": retry_at,
                    "cooldown_source": "x_read_rate_limit",
                }
            from .account_blocks import normalize_evidence, observe

            normalize_evidence(result, account["platform"])
            if account["platform"] == "tiktok" and result.get("reason") == "TikTokAccessDenied":
                result["account_retry_at"] = self.clock() + max(
                    1, int(result.get("retry_after_seconds") or 60)
                )
                self.apply_cooldown(account["id"], result)
            if any(key in result for key in BLOCK_FIELDS) or operation == "execute":
                with self.store.connect(write=True) as db:
                    observe(
                        db,
                        account["id"],
                        result,
                        now=self.clock(),
                        operation=operation,
                        payload=payload,
                        task_id=task_id,
                    )
            checks.save(result)
            return self._observe_telegram_read(account, operation, task_id, result)

    def _observe_telegram_read(self, account, operation, task_id, result):
        if account["platform"] == "x":
            from .read_cooldowns import observe_x_read

            try:
                observe_x_read(self.store, account["id"], task_id, operation, result, self.clock())
            except (sqlite3.Error, TypeError, ValueError, OverflowError):
                logging.getLogger(__name__).warning("Read diagnostics unavailable")
            return result
        if account["platform"] != "telegram":
            return result
        if "read_rpc_used" not in result:
            result = {
                **result,
                "read_rpc_used": None,
                "read_rpc_wire_attempts": None,
                "read_rpc_internal_retries": None,
                "read_rpc_count_source": "unavailable_legacy"
                if os.getenv("AP_TELEGRAM_BACKEND") == "legacy"
                else "unavailable",
            }
        from .telegram_reading import read_diagnostics

        observed = {
            **read_diagnostics(result),
            **{key: result[key] for key in BLOCK_FIELDS if key in result},
            **({"reason": safe_code(result["reason"])} if result.get("reason") else {}),
        }
        # Consumer tokens remain in their private durable stores, never in the
        # diagnostic stream. Only aggregate categories and safe scalar evidence.
        observed.pop("read_cursor_next", None)
        try:
            with self.store.connect(write=True) as db:
                db.execute(
                    "INSERT INTO telegram_read_observations(account_id,task_id,operation,observed_at,result) VALUES(?,?,?,?,?)",
                    (account["id"], task_id, operation, self.clock(), canonical(observed)),
                )
                db.execute(
                    "DELETE FROM telegram_read_observations WHERE account_id=? AND id NOT IN "
                    "(SELECT id FROM telegram_read_observations WHERE account_id=? ORDER BY id DESC LIMIT 1000)",
                    (account["id"], account["id"]),
                )
        except sqlite3.Error:
            logging.getLogger(__name__).warning("Telegram read diagnostics unavailable")
        return result

    def _call_unlocked(self, account, operation, payload=None, task_id=None, *, phone=False):
        started = time.monotonic()
        provider_invoked = False
        try:
            if operation in {"execute", "join"} and not (
                account["mode"] == "simulation"
                and getattr(self.adapters, "offline_simulation", False)
            ):
                from .cloud_control import CloudControl

                context = getattr(self.adapters.context, "job", None)
                from .execution_channels import independent_active

                if context and context.get("task_channel"):
                    from .task_channels import guard_context

                    guard_context(self, context)
                local_independent = bool(
                    context
                    and context.get("channel") == "local"
                    and (context.get("task_channel") or independent_active(self))
                )
                cloud = None if local_independent else CloudControl.configured()
                required = self.store.one(
                    "SELECT value FROM meta WHERE key='cloud_control_required'"
                )
                if not cloud and required and required["value"] == "1" and not local_independent:
                    from .cloud_control import CloudUnavailable

                    raise CloudUnavailable("CloudControlConfigurationMissing")
                if context and context.get("channel") == "local":
                    from .execution_channels import guard_local

                    guard_local(self, context, cloud)
                elif cloud:
                    attempt_id = (payload or {}).get("attempt_id")
                    if operation == "join":
                        attempt = self.store.one(
                            "SELECT id FROM join_attempts WHERE candidate_id=?",
                            ((payload or {}).get("candidate_id"),),
                        )
                        attempt_id = attempt["id"] if attempt else None
                    cloud.guard(getattr(self.adapters.context, "job", None), attempt_id)
            provider_invoked = True
            call = self.adapters.call_phone if phone else self.adapters.call
            result = {**RUNTIME, **call(account, operation, payload or {})}
        except Exception as exc:
            # Never expose provider exceptions: they may include tokens, URLs or browser state.
            outbound = (payload or {}).get("payload", {})
            owned_post_admission_failed = (
                not provider_invoked
                and operation == "execute"
                and account["platform"] == "x"
                and isinstance(outbound, dict)
                and outbound.get("action") == "post"
                and outbound.get("target_owned") is True
            )
            error_code = (
                admission_failure_reason(exc)
                if owned_post_admission_failed
                else getattr(exc, "safe_code", type(exc).__name__)
            )
            self._log_call(
                account["platform"],
                operation,
                "error",
                started,
                task_id,
                error_code,
                "execution_admission" if owned_post_admission_failed else None,
            )
            if owned_post_admission_failed:
                # Authorization cannot submit a post. No adapter was invoked, so
                # this new attempt has conclusive negative submission evidence.
                # Keep it terminal and counted; never retry it automatically.
                return {
                    "status": "failed_known",
                    "verified": False,
                    "reason": error_code,
                    "execution_step": "execution_admission",
                    "submission_started": False,
                    "confirmed_not_submitted": True,
                }
            error = Conflict("平台调用未完成；请查看 API 中心的错误类型并核验连接")
            error.safe_code = safe_code(
                getattr(exc, "safe_code", type(exc).__name__), "BackendError"
            )
            from .execution_diagnostics import exception_details

            details = exception_details(exc)
            error.read_diagnostics = details
            error.rpc_counts = details.get("rpc_counts")
            error.rpc_count_source = details.get("rpc_count_source")
            self._observe_telegram_read(
                account, operation, task_id, {"reason": error.safe_code, **details}
            )
            raise error from None
        outcome = result.get("status")
        status = outcome if outcome in {"unknown", "failed_known", "manual_attention"} else "ok"
        if (
            result.get("healthy") is False
            or result.get("allowed") is False
            or (operation == "discover" and result.get("coverage_complete") is False)
            or (operation == "feedback" and result.get("verified") is not True)
        ):
            status = "error"
        self._log_call(
            account["platform"],
            operation,
            status,
            started,
            task_id,
            safe_code(result.get("reason"), None) if status != "ok" else None,
            safe_code(result.get("execution_step"), None),
        )
        return result

    def _log_call(self, *args):
        # Diagnostic persistence must never discard an accepted provider result
        # or replace the original provider error. Do not repeat the platform call.
        try:
            self.store.log_call(*args)
        except sqlite3.Error as exc:
            logging.getLogger(__name__).warning("call audit unavailable: %s", type(exc).__name__)

    def check_account(self, account_id, *, force=False, recovery=False, task_id=None):
        from .health_checks import cached, probe_key

        account = self.account(account_id)
        if not recovery and account.get("outbound_block"):
            from .account_blocks import blocked_health
            from .health_checks import category

            stopped = blocked_health(account["outbound_block"])
            return {
                **account,
                "status": "unavailable",
                "connection_state": category(stopped["reason"]),
                "writable": False,
                "block_recheck_available": not account["disabled"]
                and account["cooldown_until"] <= self.clock(),
                "health": {**account["health"], **stopped, "probe_cached": True},
            }
        if account["disabled"] or account["cooldown_until"] > self.clock():
            return account
        if (
            not recovery
            and cached(account, self.clock(), probe_key(account, self.store.path), force=force)
            and account["health"].get("execution_method", "inherit")
            == (self._execution_method(task_id) if task_id else "inherit")
        ):
            return {**account, "health": {**account["health"], "probe_cached": True}}
        try:
            if self.local_browser_checks and not recovery and task_id is None:
                hosted = self.local_browser_checks.check(account, force=force)
                if hosted is not None:
                    return hosted
            method = self._execution_method(task_id) if task_id else "inherit"
            route = task_route(account, {}, method, self.adapters)
            with self.lanes.acquire(account_id, resource=route.resource):
                if task_id:
                    return self._check_account_locked(
                        account_id, force=force, recovery=recovery, task_id=task_id
                    )
                return self._check_account_locked(account_id, force=force, recovery=recovery)
        except AccountBusy:
            current = self.account(account_id)
            return {
                **current,
                "writable": False,
                "connection_state": "busy",
                "health": {**current["health"], "reason": "AccountBusy"},
            }
        except sqlite3.Error:
            # A local database preparation failure is not an authorization loss.
            # No retry of a provider call, and no attempt to write into a busy DB.
            return {
                **account,
                "writable": False,
                "connection_state": "temporary_unavailable",
                "health": {**account["health"], "reason": "LocalDatabaseUnavailable"},
            }

    def _check_account_locked(self, account_id, *, force=False, recovery=False, task_id=None):
        from .account_checks import normalize_health
        from .health_checks import cached, category, probe_key, probe_revision

        account = self.account(account_id)
        now = self.clock()
        if account["disabled"] or account["cooldown_until"] > now:
            return account
        revision = probe_revision(account, self.store.path)
        key = probe_key(account, self.store.path, revision=revision)
        original_key = key
        previous = account["health"]
        method = self._execution_method(task_id) if task_id else "inherit"
        if (
            not recovery
            and cached(account, now, key, force=force)
            and account["health"].get("execution_method", "inherit") == method
        ):
            return {**account, "health": {**previous, "probe_cached": True}}
        try:
            payload = None
            if recovery and account.get("outbound_block"):
                payload = {
                    "account_block_recovery_generation": account["outbound_block"]["generation"]
                }
            result = (
                self.call(account, "health", payload, task_id=task_id)
                if task_id
                else self.call(account, "health", payload)
                if payload
                else self.call(account, "health")
            )
        except AccountBusy:
            return {**account, "writable": False, "connection_state": "busy"}
        except Conflict as exc:
            details = getattr(exc, "read_diagnostics", {})
            result = {
                "healthy": False,
                "reason": safe_code(getattr(exc, "safe_code", None), "connection_unavailable"),
                **{
                    key: details[key]
                    for key in (
                        "exception_type",
                        "execution_step",
                        "browser_diagnostic",
                        "process_exit_code",
                    )
                    if key in details
                },
            }
        if result.get("reason") == "AccountBusy":
            return {
                **account,
                "writable": False,
                "connection_state": "busy",
                "health": {**account["health"], "reason": "AccountBusy"},
            }
        result = normalize_health(result)
        # Health results are an allowlist; raw provider responses are not persisted.
        health = {
            key: result[key]
            for key in (
                "healthy",
                "service_ready",
                "identity_verified",
                "permissions",
                "reason",
                "execution_step",
                "exception_type",
                "browser_diagnostic",
                "process_exit_code",
            )
            if key in result
            and (
                key != "process_exit_code"
                or (type(result[key]) is int and -(2**31) <= result[key] < 2**32)
            )
        }
        for field in ("reason", "execution_step", "exception_type", "browser_diagnostic"):
            if field in health:
                health[field] = safe_code(health[field], "unverified")
        observed_identity = result.get("account_identity")
        with self.store.connect(write=True) as db:
            current = db.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
            if (
                not current
                or (current["disabled"] and not result.get("risk_warning"))
                or (current["cooldown_until"] > self.clock() and not result.get("account_retry_at"))
                or probe_key(dict(current), self.store.path) != original_key
            ):
                # An old result cannot verify a changed connection/configuration.
                observed = self.account(account_id)
                return {
                    **observed,
                    "writable": False,
                    "connection_state": "unverified",
                    "health": {**observed["health"], "reason": "AccountConfigurationChanged"},
                }
            identity_hash = current["identity_hash"]
            if health.get("identity_verified") and observed_identity:
                observed_hash = digest([account["platform"], str(observed_identity)])
                if identity_hash and identity_hash != observed_hash:
                    health.update(
                        healthy=False, identity_verified=False, reason="AccountIdentityChanged"
                    )
                elif not identity_hash:
                    other = db.execute(
                        "SELECT id FROM accounts WHERE platform=? AND mode=? AND identity_hash=? AND id<>?",
                        (account["platform"], account["mode"], observed_hash, account_id),
                    ).fetchone()
                    if other:
                        health.update(
                            healthy=False,
                            identity_verified=False,
                            reason="DuplicatePlatformIdentity",
                        )
                    else:
                        identity_hash = observed_hash
            elif identity_hash and health.get("identity_verified"):
                health.update(
                    healthy=False, identity_verified=False, reason="AccountIdentityUnavailable"
                )
            status = (
                "healthy"
                if health.get("healthy") and health.get("identity_verified")
                else "unavailable"
            )
            failures = (
                0
                if status == "healthy"
                else min(5, int(previous.get("consecutive_failures", 0)) + 1)
            )
            health.update(
                probe_state="healthy" if status == "healthy" else category(health.get("reason")),
                consecutive_failures=failures,
                next_check_at=now
                + (15 if status == "healthy" else min(300, 30 * 2 ** (failures - 1))),
                # Bind the returned identity to the ORIGINAL connection revision,
                # never relabel an old result with freshly read metadata.
                probe_key=probe_key(
                    {**account, "identity_hash": identity_hash}, self.store.path, revision=revision
                ),
            )
            health["execution_method"] = method
            if status == "healthy":
                health["last_verified_at"] = now
            elif previous.get("last_verified_at"):
                health["last_verified_at"] = previous["last_verified_at"]
            if probe_revision(account, self.store.path) != revision:
                return {
                    **self.account(account_id),
                    "writable": False,
                    "connection_state": "unverified",
                    "health": {**previous, "reason": "AccountConfigurationChanged"},
                }
            db.execute(
                "UPDATE accounts SET status=?,health=?,checked_at=?,identity_hash=? WHERE id=?",
                (status, canonical(health), self.clock(), identity_hash, account_id),
            )
            if result.get("rate_limited") or result.get("risk_warning"):
                db.execute(
                    "UPDATE accounts SET cooldown_until=max(cooldown_until,?),disabled=max(disabled,?) WHERE id=?",
                    (
                        result.get("account_retry_at")
                        or self.clock() + max(1, int(result.get("retry_after_seconds") or 3600)),
                        int(bool(result.get("risk_warning"))),
                        account_id,
                    ),
                )
            Store.audit(
                db,
                "account.checked",
                {
                    "account_id": account_id,
                    "status": status,
                    "connection_key": health["probe_key"],
                    "probe": "performed",
                    "reason": safe_code(health.get("reason"), "unverified"),
                    "probe_state": health["probe_state"],
                    "next_check_at": health["next_check_at"],
                },
            )
        return self.account(account_id)

    def telegram_read_policy(self, account_id):
        from .telegram_reading import read_policy_context

        account = self.account(account_id)
        if account["platform"] != "telegram":
            raise Conflict("读取设置仅适用于 Telegram 账号")
        return {
            "account_id": account_id,
            **read_policy_context({"database": self.store.path, "account_id": account_id}),
        }

    def configure_telegram_reads(self, account_id, value, *, expected_revision=None):
        self.telegram_read_policy(account_id)
        with self.store.connect(write=True) as db:
            row = db.execute(
                "SELECT revision FROM telegram_read_settings WHERE account_id=?", (account_id,)
            ).fetchone()
            revision = row[0] if row else 0
            if expected_revision != revision and not (expected_revision is None and revision == 0):
                raise Conflict("读取设置已变化，请刷新后重试")
            db.execute(
                "INSERT INTO telegram_read_settings VALUES(?,?,?,?) ON CONFLICT(account_id) DO UPDATE SET "
                "payload=excluded.payload,revision=excluded.revision,updated_at=excluded.updated_at",
                (account_id, canonical(value.model_dump()), revision + 1, self.clock()),
            )
            Store.audit(
                db,
                "telegram.read_settings_updated",
                {"account_id": account_id, "revision": revision + 1},
                now=self.clock(),
            )
        return self.telegram_read_policy(account_id)

    def check_account_block(self, account_id):
        """Explicit read-only probe; does not clear a stop or modify any item."""
        from .account_blocks import active_block

        account = self.account(account_id)
        if self.local_browser_checks and account.get("outbound_block"):
            hosted = self.local_browser_checks.check(account, recovery=True)
            if hosted is not None:
                return hosted
        with self.lanes.acquire(account_id, resource=route_for(account, {}).resource):
            with self.store.connect() as db:
                block = active_block(db, account_id, self.clock())
            if not block:
                raise Conflict("账号没有待处理的外发暂停")
            account = self.account(account_id)
            original_identity = account["identity_hash"]
            checked = self.check_account(account_id, force=True, recovery=True)
            healthy = bool(
                original_identity
                and checked["identity_hash"] == original_identity
                and checked["connection_state"] == "healthy"
                and checked["health"].get("identity_verified")
                and not checked["disabled"]
                and checked["cooldown_until"] <= self.clock()
            )
            with self.store.connect(write=True) as db:
                db.execute(
                    "UPDATE account_blocks SET health_checked_at=?,health_ok=?,health_identity_hash=? "
                    "WHERE account_id=? AND state='active' AND generation=?",
                    (
                        self.clock(),
                        int(healthy),
                        original_identity,
                        account_id,
                        block["generation"],
                    ),
                )
        return self.account(account_id)

    def resume_account_block(self, account_id, generation):
        """A fresh matching probe and explicit generation are mandatory."""
        from .account_blocks import active_block
        from .health_checks import probe_key

        account = self.account(account_id)
        with self.lanes.acquire(account_id, resource=route_for(account, {}).resource):
            now = self.clock()
            with self.store.connect(write=True) as db:
                block = active_block(db, account_id, now)
                row = db.execute(
                    "SELECT * FROM account_blocks WHERE account_id=?", (account_id,)
                ).fetchone()
                current = db.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
                if (
                    not block
                    or str(block["generation"]) != str(generation)
                    or not row["health_ok"]
                    or row["health_checked_at"] is None
                    or not 0 <= now - row["health_checked_at"] <= 300
                    or not row["health_identity_hash"]
                    or row["health_identity_hash"] != current["identity_hash"]
                    or current["disabled"]
                    or current["cooldown_until"] > now
                    or current["status"] != "healthy"
                    or json.loads(current["health"]).get("probe_key")
                    != probe_key(dict(current), self.store.path)
                ):
                    raise Conflict("请先完成当前账号身份健康检查，再显式恢复")
                db.execute(
                    "UPDATE account_blocks SET state='cleared',generation=generation+1,updated_at=? WHERE account_id=?",
                    (now, account_id),
                )
                db.execute("DELETE FROM account_block_events WHERE account_id=?", (account_id,))
                Store.audit(
                    db,
                    "account.outbound_resumed",
                    {"account_id": account_id, "generation": row["generation"] + 1},
                    now=now,
                )
        return self.account(account_id)

    def disable_account(self, account_id, disabled):
        self.account(account_id)
        with self.store.connect(write=True) as db:
            if not disabled:
                require_unarchived(db, [account_id])
            db.execute("UPDATE accounts SET disabled=? WHERE id=?", (int(disabled), account_id))
            Store.audit(db, "account.disabled", {"account_id": account_id, "disabled": disabled})
        return self.account(account_id)

    def account_targets(self, account_id):
        account = self.account(account_id)
        if account["platform"] != "discord":
            raise Conflict("此平台暂不提供频道目录")
        if account["cooldown_until"] > self.clock():
            raise Conflict("账号仍在冷却，请稍后读取频道")
        result = self.call(account, "targets")
        self.apply_cooldown(account_id, result)
        if result.get("rate_limited"):
            raise Conflict("Discord 请求受到限流，已记录冷却时间")
        return {"targets": result.get("targets", []), "truncated": bool(result.get("truncated"))}

    def apply_cooldown(self, account_id, result):
        if (
            result.get("rate_limited")
            or result.get("risk_warning")
            or (
                result.get("reason") == "TikTokAccessDenied"
                and self.account(account_id)["platform"] == "tiktok"
            )
        ):
            until = result.get("account_retry_at") or self.clock() + max(
                1, int(result.get("retry_after_seconds") or 60)
            )
            with self.store.connect(write=True) as db:
                db.execute(
                    "UPDATE accounts SET cooldown_until=max(cooldown_until,?) WHERE id=?",
                    (until, account_id),
                )
                if result.get("risk_warning"):
                    db.execute("UPDATE accounts SET disabled=1 WHERE id=?", (account_id,))
                Store.audit(db, "account.cooldown", {"account_id": account_id, "until": until})

    def validate_x_original_channel(self, accounts, policy):
        """Apply the same ownership rules before preparing or creating a task."""
        if policy.allow_owned_x_posts and any(a["platform"] != "x" for a in accounts):
            raise Conflict("自有 X 原创发布任务只能选择 X 账号")
        if (
            policy.allow_owned_x_posts
            and accounts[0]["mode"] == "live"
            and policy.execution_channel != "cloud"
        ):
            if not (
                policy.execution_channel == "local"
                and policy.allow_local_owned_x_posts
                and len(accounts) == 1
            ):
                raise Conflict("X 原创发布需要在线队列或明确授权的本机独占账号")
            from .local_primary import configured, valid

            with self.store.connect() as db:
                if not configured(db) or not valid(db, accounts[0]["id"]):
                    raise Conflict("本机 X 原创发布缺少当前账号的有效独占授权")

    def create_task(self, value: TaskInput, *, interaction_claim=None, content_claim=None):
        if value.policy.local_aurax_rolling or value.policy.local_nscandy_rolling:
            raise Conflict("UseRetimeAuraXDraft")
        value = value.model_copy(update={"policy": configured_policy(value.policy, value.name)})
        if (
            value.policy.execution_method == "phone"
            or value.policy.dispatch_policy == "phone_queue_v1"
        ):
            raise Conflict("PhonePromotionMigrated")
        if len(set(value.account_ids)) != len(value.account_ids):
            raise Conflict("任务账号不能重复")
        accounts = [self.account(a) for a in value.account_ids]
        if value.policy.aurax_r73 and (
            len(accounts) != 1
            or accounts[0]["platform"] != value.policy.aurax_r73_root.split(".")[0]
        ):
            raise Conflict("R73AccountPlatformMismatch")
        if value.policy.project_id == "nscandy":
            if any(
                a["platform"] not in ("facebook", "instagram", "x")
                or a["id"] in site.AURAX_ONLY
                or a.get("backend_label") == "x-auraxailab"
                or (a.get("owned_target_url") or "").lower().rstrip("/")
                == "https://x.com/auraxailab"
                for a in accounts
            ):
                raise Conflict("NSCandyPersonalAccountRequired")
            if (
                value.policy.execution_channel != "local"
                or value.policy.execution_method != "browser"
            ):
                raise Conflict("NSCandyLocalBrowserRequired")
        if value.policy.local_ig_window_override_until and (
            len(accounts) != 1 or accounts[0]["platform"] != "instagram"
        ):
            raise Conflict("LocalInstagramWindowOverrideRequiresOneInstagramAccount")
        if value.policy.local_facebook_window_override_until and (
            len(accounts) != 1
            or accounts[0]["platform"] != "facebook"
            or accounts[0]["mode"] != "live"
        ):
            raise Conflict("LocalFacebookWindowOverrideRequiresOneLiveFacebookAccount")
        if value.policy.local_x_window_override_until and (
            len(accounts) != 1 or accounts[0]["platform"] != "x" or accounts[0]["mode"] != "live"
        ):
            raise Conflict("LocalXWindowOverrideRequiresOneLiveXAccount")
        if any(a["health"].get("reason") == "DuplicatePlatformIdentity" for a in accounts):
            raise Conflict("任务包含重复绑定的平台身份，请使用已核验的原账号")
        if len({a["mode"] for a in accounts}) != 1:
            raise Conflict("模拟账号和真实账号必须分开创建任务")
        if accounts[0]["mode"] == "live" and value.policy.min_interval < 120:
            raise Conflict("真实任务最小发送间隔为 120 秒")
        if value.policy.max_joins and not any(a["platform"] == "telegram" for a in accounts):
            raise Conflict("只有 Telegram 支持入群")
        self.validate_x_original_channel(accounts, value.policy)
        if value.policy.outbound_after_task_ids:
            if len(accounts) != 1 or not value.policy.allow_owned_x_posts:
                raise Conflict("完成互动后发布需要一个账号及自有 X 原创发布选项")
            for source_id in value.policy.outbound_after_task_ids:
                source = self.store.one("SELECT * FROM tasks WHERE id=?", (source_id,))
                if (
                    not source
                    or source["mode"] != accounts[0]["mode"]
                    or accounts[0]["id"] not in json.loads(source["account_ids"])
                ):
                    raise Conflict("前置互动任务不存在、账号不匹配或混用了模拟与真实任务")
        snapshot = [
            {
                k: a[k]
                for k in (
                    "id",
                    "platform",
                    "label",
                    "backend_label",
                    "mode",
                    "daily_limit",
                    "hourly_limit",
                    "min_interval",
                )
            }
            for a in accounts
        ]
        policy = value.policy.model_dump()
        # Only the server can capture limits; callers cannot pre-authorize a future increase.
        policy["quota_snapshot"] = {
            "execution": self.execution_settings(),
            "interaction_counts_removed": True,
        }
        envelope = {"accounts": snapshot, "policy": policy}
        task_id = "AP-" + uuid.uuid4().hex[:14].upper()
        now = self.clock()
        with self.store.connect(write=True) as db:
            require_unarchived(db, value.account_ids)
            if content_claim:
                batch = db.execute(
                    "SELECT * FROM content_queue_batches WHERE id=?", (content_claim[0],)
                ).fetchone()
                if not batch or batch["request_hash"] != content_claim[1]:
                    raise Conflict("ContentBatchClaimMismatch")
                if batch["task_id"]:
                    return self.task(batch["task_id"])
            if interaction_claim:
                candidate = db.execute(
                    "SELECT * FROM hf_candidates WHERE id=?", (interaction_claim["candidate_id"],)
                ).fetchone()
                lease = db.execute(
                    "SELECT 1 FROM execution_jobs WHERE id=? AND owner=? AND state='leased' AND lease_until>?",
                    (interaction_claim["job_id"], interaction_claim["job_owner"], now),
                ).fetchone()
                if (
                    not lease
                    or not candidate
                    or candidate["version"] != interaction_claim["version"]
                    or candidate["state"] != "READY"
                ):
                    raise Conflict("interaction_sender_claim_stale")
                if candidate["task_id"]:
                    return self.task(candidate["task_id"])
            db.execute(
                "INSERT INTO tasks(id,name,mode,account_ids,account_snapshot,policy,policy_hash,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    task_id,
                    value.name,
                    accounts[0]["mode"],
                    canonical(value.account_ids),
                    canonical(snapshot),
                    canonical(policy),
                    digest(envelope),
                    now,
                    now,
                ),
            )
            if interaction_claim:
                db.execute(
                    "UPDATE hf_candidates SET task_id=? WHERE id=?",
                    (task_id, interaction_claim["candidate_id"]),
                )
            if content_claim:
                db.execute(
                    "UPDATE content_queue_batches SET task_id=? WHERE id=? AND task_id IS NULL",
                    (task_id, content_claim[0]),
                )
            Store.audit(db, "task.created", {"policy_hash": digest(envelope)}, task_id, now)
        return self.task(task_id)

    def task(self, task_id):
        row = self.store.one("SELECT * FROM tasks WHERE id=?", (task_id,))
        if not row:
            raise NotFound("任务不存在")
        result = decode(row, "policy", "account_ids", "account_snapshot", "manifest")
        result["approvals"] = self.store.rows(
            "SELECT stage,hash,phrase,actor,approved_at FROM approvals WHERE task_id=? ORDER BY approved_at",
            (task_id,),
        )
        result["items"] = [
            decode(r, "payload", "result")
            for r in self.store.rows(
                "SELECT * FROM items WHERE task_id=? ORDER BY position", (task_id,)
            )
        ]
        for item in result["items"]:
            if item["result"].get("reconciliation_source") == "instagram_enrolled_visible_comment":
                item["result"].setdefault("reference_kind", "post_with_visible_comment")
        if durable(result["policy"]):
            from .content_queue import publication_status

            result["publication_items"] = [publication_status(i) for i in result["items"]]
        result["candidates"] = [
            decode(r, "payload", "reasons", "result")
            for r in self.store.rows(
                "SELECT * FROM candidates WHERE task_id=? ORDER BY id", (task_id,)
            )
        ]
        result["summary"] = {
            s: sum(i["status"] == s for i in result["items"])
            for s in {i["status"] for i in result["items"]}
        }
        history = self.store.one(
            "SELECT s.path,s.state,s.details FROM meta_browser_sources s WHERE s.task_id=? "
            "UNION SELECT s.path,s.state,s.details FROM meta_browser_history h "
            "JOIN meta_browser_sources s ON s.id=h.source_id JOIN items i ON i.id=h.item_id "
            "WHERE i.task_id=? LIMIT 1",
            (task_id, task_id),
        )
        result["legacy_source"] = (
            {**history, "details": json.loads(history["details"])} if history else None
        )
        from .retired_phone import task_retired

        migrated = task_retired(self, result)
        result["phone_promotion_migrated"] = migrated
        result["desktop_execution"] = (
            False
            if migrated
            else any(
                route_for(self.account(a)).transport == "desktop" for a in result["account_ids"]
            )
        )
        from .delivery_summary import summarize

        result["delivery_summary"] = summarize(result["items"], result["mode"])
        result["execution"] = Workers(self.store, self.clock).snapshot(
            task_id, live=result["mode"] == "live"
        )
        from .queue_store import JobQueue

        result["execution"]["pools"] = JobQueue(self).pools(task_id)
        from .task_channels import snapshot
        from .task_lifecycle import receipt_summary

        result["channel"] = (
            {"state": "migrated", "blocking_reason": "PhonePromotionMigrated", "accounts": []}
            if migrated
            else snapshot(self, result)
        )
        result["receipt_summary"] = receipt_summary(result["items"])
        result["readiness"] = self.readiness(result)
        from .task_progress import progress

        result["progress"] = progress(self, result)
        reply = self.store.one(
            "SELECT r.event_id,r.platform,r.account_id,i.payload FROM reply_inbox r "
            "JOIN items i ON i.id=r.item_id WHERE r.followup_task_id=? LIMIT 1",
            (task_id,),
        )
        if reply:
            message_id = reply["event_id"].rsplit(":", 1)[-1]
            result["reply_context"] = {
                "target": json.loads(reply["payload"])["target"],
                "account_id": reply["account_id"],
                "reply_to": int(message_id)
                if reply["platform"] == "telegram" and message_id.isdigit()
                else None,
                "discord_reply_to": message_id if reply["platform"] == "discord" else "",
            }
        return result

    def account_readiness(self, task, account):
        from .account_control_state import account_check

        return account_check(self, dict(task), account)

    def _phone_account_ready(self, task_id, account):
        row = self.store.one("SELECT id,policy FROM tasks WHERE id=?", (task_id,))
        if not row or json.loads(row["policy"]).get("execution_method") != "phone":
            return False
        return self.account_readiness(row, account)["ready"]

    def readiness(self, task):
        """Report every local prerequisite without checking a real account or sending."""

        from .retired_phone import task_retired

        if task_retired(self, task):
            task["account_checks"] = []
            return {
                "ready": False,
                "blockers": ["PhonePromotionMigrated"],
                "item_blockers": [],
                "owner": "phone-agent-platform",
            }
        accounts = [self.account_readiness(task, self.account(a)) for a in task["account_ids"]]
        blockers = []
        if task["state"] != "active":
            blockers.append("task_not_active")
        if task["phase"] != "ready":
            blockers.append("task_not_started")
        if self.store.one("SELECT value FROM meta WHERE key='global_stop'")["value"] != "0":
            blockers.append("global_stop")
        if task["mode"] == "live" and not self.live_enabled:
            blockers.append("live_writes_disabled")
        if self.clock() >= epoch(task["policy"]["ends_at"]):
            blockers.append("delivery_window_elapsed")
        items = []
        with self.store.connect() as db:
            raw_task = db.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
            _, dependency_reason = publication_schedule(db, raw_task, self.clock())
            reply_issues = desktop_reply_issues(db, raw_task)
            for item in task["items"]:
                if item["status"] != "not_attempted":
                    continue
                try:
                    validate_outbound_payload(item["payload"])
                except TextIntegrityError:
                    items.append(
                        {
                            "item_id": item["id"],
                            "reason": InvalidOutboundText.reason,
                            "message": REASONS[InvalidOutboundText.reason],
                        }
                    )
                    continue
                if reason := reply_issues.get(item["id"]):
                    items.append(
                        {"item_id": item["id"], "reason": reason, "message": REASONS[reason]}
                    )
                    continue
                from .interaction_intents import intent_blocker

                sender = db.execute(
                    "SELECT * FROM accounts WHERE id=?", (item["account_id"],)
                ).fetchone()
                blocked = (
                    intent_blocker(db, sender, raw_task, item["payload"], item["id"])
                    if sender
                    else None
                )
                from .account_blocks import active_block

                account_reason = None
                if sender:
                    if sender["disabled"]:
                        account_reason = "account_disabled"
                    elif active_block(db, sender["id"], self.clock()):
                        account_reason = "account_outbound_blocked"
                    elif sender["cooldown_until"] > self.clock():
                        account_reason = "account_cooldown"
                    elif sender["status"] != "healthy" and not self._phone_account_ready(
                        task["id"], sender
                    ):
                        account_reason = "account_unhealthy"
                reason = (
                    account_reason
                    or dependency_reason
                    or (blocked["reason"] if blocked else None)
                    or telegram_blocker(db, raw_task, item["payload"], item["due_at"])
                )
                if reason:
                    items.append(
                        {
                            "item_id": item["id"],
                            "reason": reason,
                            "message": REASONS[reason],
                            **(blocked if blocked and reason == blocked["reason"] else {}),
                        }
                    )
        task["account_checks"] = accounts
        return {
            "accounts": accounts,
            "accounts_ready": all(a["ready"] for a in accounts),
            "blockers": [{"reason": r, "message": REASONS[r]} for r in blockers],
            "items": items,
            "workflow": task_workflow(task, blockers, items, self.clock()),
            "sender_status": task["execution"]["status"],
            "live_writes_enabled": self.live_enabled,
        }

    def _integrity(self, db, task, stage):
        policy = json.loads(task["policy"])
        snapshot = json.loads(task["account_snapshot"])
        if digest({"accounts": snapshot, "policy": policy}) != task["policy_hash"]:
            raise Conflict("发现政策已发生变化，请创建新任务")
        for saved in snapshot:
            row = db.execute("SELECT * FROM accounts WHERE id=?", (saved["id"],)).fetchone()
            if row is None or any(row[k] != v for k, v in saved.items()):
                raise Conflict("账号配置已变化，请创建新任务")
        if stage == "outbound":
            expected = task["manifest_hash"]
            if not task["manifest"] or digest(json.loads(task["manifest"])) != expected:
                raise Conflict("外发清单哈希不匹配")
            rows = db.execute(
                "SELECT id,payload,payload_hash FROM items WHERE task_id=? ORDER BY position",
                (task["id"],),
            ).fetchall()
            payloads = [json.loads(r["payload"]) for r in rows]
            # Old frozen tasks can predate input validation. Check before any
            # quota/attempt claim; matching hashes do not prove readable text.
            try:
                for payload in payloads:
                    validate_outbound_payload(payload)
            except TextIntegrityError as exc:
                raise InvalidOutboundText(str(exc)) from None
            from .deleted_reply_replacement import validate_replacement_claim

            try:
                for row in rows:
                    validate_replacement_claim(db, row["id"], self.clock() if self else time.time())
            except ValueError as exc:
                raise Conflict(str(exc)) from None
            manifest = json.loads(task["manifest"])
            if payloads != manifest["items"] or any(
                digest(p) != r["payload_hash"] for p, r in zip(payloads, rows)
            ):
                raise Conflict("执行项与已启动清单不一致")
            validate_desktop_reply_style(db, task)
        return policy

    def _check_start_accounts(self, task, *, refresh=True):
        """Check before taking the task's write transaction or reserving any work."""

        if durable(task["policy"]):
            # Explicit start authorizes the frozen queue; fresh device evidence is
            # obtained by the existing execution gates when work is actually due.
            for account_id in task["account_ids"]:
                account = self.account(account_id)
                if account["disabled"]:
                    raise Conflict("AccountDisabled")
                if (
                    account["mode"] == "live"
                    and not task_route(account, {}, "phone", self.adapters).resource
                ):
                    raise Conflict("PhoneAccountBindingRequired")
            with self.store.connect(write=True) as db:
                Store.audit(
                    db,
                    "task.phone_preflight_deferred",
                    {"reason": "fresh_observation_at_execution"},
                    task["id"],
                    self.clock(),
                )
            return
        if (
            task["policy"].get("ordering_mode") == "independent_accounts"
            and task["policy"].get("execution_channel") == "local"
            and task["policy"].get("execution_method") != "phone"
        ):
            checks = [
                self.account_readiness(task, self.account(aid)) for aid in task["account_ids"]
            ]
            with self.store.connect(write=True) as db:
                Store.audit(
                    db,
                    "task.account_check",
                    {"accounts": checks, "reason": "fresh_observation_at_execution"},
                    task["id"],
                    self.clock(),
                )
            return
        checks = []
        for account_id in task["account_ids"]:
            account = self.account(account_id)
            phone = getattr(self.adapters, "phone_social", None)
            method = task["policy"].get("execution_method")
            if (
                method == "phone"
                and account["mode"] == "live"
                and not task_route(account, {}, method, self.adapters).resource
            ):
                raise Conflict("PhoneAccountBindingRequired")
            if (
                refresh
                and phone is not None
                and account_id in phone.config.bindings
                and (method == "phone" or route_for(account).transport == "phone")
            ):
                phone.ensure_identity(account_id, task_id=task["id"])
            selected_phone = bool(
                method == "phone"
                and phone is not None
                and account_id in phone.config.bindings
                and account["mode"] == "live"
            )
            if selected_phone:
                # The native proof was refreshed above. A desktop health lane
                # does not grant or deny a place in the phone queue.
                account = self.account(account_id)
            elif account["mode"] == "live" or account["status"] == "unchecked":
                # Explicit starts refresh positive observations. Failed probes
                # retain their bounded backoff; cooldowns never trigger a probe.
                account = (
                    self.check_account(account_id, force=refresh, task_id=task["id"])
                    if method == "phone"
                    else self.check_account(account_id, force=refresh)
                )
            checks.append(self.account_readiness(task, account))
        with self.store.connect(write=True) as db:
            Store.audit(db, "task.account_check", {"accounts": checks}, task["id"], self.clock())
        blocked = [c for c in checks if not c["ready"]]
        if blocked:
            raise Conflict(
                "启动前账号检查未通过："
                + "；".join(c["label"] + "：" + c["message"] for c in blocked)
            )

    def _validate_start_accounts(self, task):
        if durable(json.loads(task["policy"])):
            for account_id in json.loads(task["account_ids"]):
                if self.account(account_id)["disabled"]:
                    raise Conflict("AccountDisabled")
            return
        if (
            json.loads(task["policy"]).get("ordering_mode") == "independent_accounts"
            and json.loads(task["policy"]).get("execution_channel") == "local"
            and json.loads(task["policy"]).get("execution_method") != "phone"
        ):
            return
        for account_id in json.loads(task["account_ids"]):
            check = self.account_readiness(dict(task), self.account(account_id))
            if not check["ready"]:
                raise Conflict("启动前账号状态已变化：" + check["label"] + "：" + check["message"])

    def _already_active_start(
        self, task_id, *, sending=True, source="client", include_starting=False
    ):
        """Idempotency is local state, never a cached platform authorization."""
        if source == "scheduler":
            return False
        with self.store.connect() as db:
            task = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not task:
                raise NotFound("任务不存在")
            if task["state"] != "active" or not (
                task["phase"] == "ready"
                or include_starting
                and task["phase"] == "starting"
                or not sending
                and task["phase"] in {"discovered", "starting"}
            ):
                return False
            self._integrity(db, task, "outbound" if task["phase"] == "ready" else "discovery_join")
            from .health_checks import AUTH, probe_key

            local_task = {
                "id": task_id,
                "account_ids": json.loads(task["account_ids"]),
                "policy": json.loads(task["policy"]),
            }
            for row in db.execute("SELECT payload FROM items WHERE task_id=?", (task_id,)):
                payload = {
                    key: value
                    for key, value in json.loads(row["payload"]).items()
                    if key not in {"position", "platform", "account_label"}
                }
                account = self.account(payload["account_id"])
                if account["health"].get("reason") in AUTH or (
                    account["mode"] == "live"
                    and account["health"].get("probe_key")
                    and account["health"]["probe_key"] != probe_key(account, self.store.path)
                ):
                    raise Conflict("账号身份或连接已变化，请重新核验")
                self.validate_item(local_task, ItemInput(**payload), account=account)
            if self.clock() >= epoch(json.loads(task["policy"])["ends_at"]):
                raise Conflict("任务执行窗口已过期，请创建新任务")
            if task["campaign_id"]:
                campaign = db.execute(
                    "SELECT state FROM campaigns WHERE id=?", (task["campaign_id"],)
                ).fetchone()
                if not campaign or campaign[0] in {"paused", "cancelled", "completed"}:
                    raise Conflict("活动已暂停或结束，请先恢复活动")
            return True

    def _duplicate_start_response(self, task_id):
        task = self.task(task_id)
        runtime = self.store.one("SELECT value FROM meta WHERE key='execution_runtime'")
        task["execution_result"] = {
            "joins": [],
            "processed": [],
            "already_started": True,
            "queued": bool(runtime and runtime["value"] == "pooled"),
        }
        return task

    def _start_stop_revision(self, task_id, db=None):
        query = "SELECT COALESCE(MAX(id),0) n FROM audit WHERE task_id=? AND kind IN ('task.paused','task.cancelled')"
        row = (
            db.execute(query, (task_id,)).fetchone()
            if db is not None
            else self.store.one(query, (task_id,))
        )
        return row[0] if db is not None else row["n"]

    def start_task(
        self,
        task_id,
        *,
        source="client",
        actor="operator",
        sending=True,
        _transition=None,
        _expected_stop_revision=None,
        _expected_manifest_hash=None,
        _expected_paused_revision=None,
    ):
        """Persist an explicit start; no approval phrases or approval rows are required."""
        from .local_release_control import outbound_blocker

        if _expected_paused_revision is not None and (
            source != "codex"
            or not isinstance(_expected_paused_revision, int)
            or isinstance(_expected_paused_revision, bool)
            or _expected_paused_revision <= 0
            or not isinstance(_expected_manifest_hash, str)
        ):
            raise Conflict("FrozenResumeSnapshotChanged")
        with self.store.connect() as db:
            if reason := outbound_blocker(db):
                raise Conflict(reason)
        if self.store.one(
            "SELECT 1 FROM meta_browser_history h JOIN items i ON i.id=h.item_id WHERE i.task_id=? "
            "UNION SELECT 1 FROM meta_browser_sources WHERE task_id=? LIMIT 1",
            (task_id, task_id),
        ):
            raise Conflict("迁入的旧任务只同步历史状态，不能重新启动；请创建新任务")
        stop_revision = (
            self._start_stop_revision(task_id)
            if _expected_stop_revision is None
            else _expected_stop_revision
        )
        if self._already_active_start(task_id, sending=sending, source=source):
            if _transition is not None:
                _transition["changed"] = False
            return self.task(task_id)
        task = self.task(task_id)
        from .retired_phone import submission_blocker

        with self.store.connect() as db:
            reason = submission_blocker(db, task_id, self.clock())
            if reason:
                raise Conflict(reason)
            round_start = (
                source == "phone_round"
                and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='phone_round_members'"
                ).fetchone()
                and db.execute(
                    "SELECT 1 FROM phone_round_members WHERE task_id=?", (task_id,)
                ).fetchone()
            )
        if task["state"] in {"cancelled", "completed"}:
            raise Conflict("任务已结束")
        if self.clock() >= epoch(task["policy"]["ends_at"]):
            raise Conflict("任务执行窗口已过期，请创建新任务")
        if sending:
            from .local_primary import check_x_start

            with self.store.connect() as db:
                check_x_start(db, task_id)
        initial_items = [
            (item["id"], item["payload_hash"], digest(item["payload"])) for item in task["items"]
        ]
        initial_policy = task["policy_hash"]
        initial_manifest = task["manifest_hash"]
        for item in task["items"]:
            payload = {
                k: v
                for k, v in item["payload"].items()
                if k not in {"position", "platform", "account_label"}
            }
            self.validate_item(task, ItemInput(**payload))
        initial_state = task["state"]
        self._check_start_accounts(task, refresh=source != "scheduler" and not round_start)
        with self.store.connect(write=True) as db:
            task = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            allowed_manifest_states = (
                {"paused"} if _expected_paused_revision is not None else {"draft", "active"}
            )
            if _expected_manifest_hash is not None and (
                task["manifest_hash"] != _expected_manifest_hash
                or task["state"] not in allowed_manifest_states
                or (
                    _expected_paused_revision is not None
                    and (
                        initial_state != "paused"
                        or self._start_stop_revision(task_id, db) != _expected_paused_revision
                    )
                )
            ):
                raise Conflict("FrozenTaskChangedOrPaused")
            if self._start_stop_revision(task_id, db) != stop_revision or (
                task["state"] == "paused" and initial_state != "paused"
            ):
                raise Conflict("任务在开始请求期间已暂停或结束，请刷新后再操作")
            if source == "scheduler" and (task["state"] != "active" or task["phase"] != "starting"):
                raise Conflict("任务已暂停或启动状态已变化")
            if task["state"] in {"cancelled", "completed"}:
                raise Conflict("任务已结束")
            from .retired_phone import submission_blocker

            reason = submission_blocker(db, task_id, self.clock())
            if reason:
                raise Conflict(reason)
            self._integrity(db, task, "discovery_join")
            current_items = [
                (row["id"], row["payload_hash"], digest(json.loads(row["payload"])))
                for row in db.execute(
                    "SELECT id,payload_hash,payload FROM items WHERE task_id=? ORDER BY position",
                    (task_id,),
                )
            ]
            if _expected_paused_revision is not None:
                resume_states = [
                    r[0]
                    for r in db.execute(
                        "SELECT status FROM items WHERE task_id=? ORDER BY position", (task_id,)
                    )
                ]
                if (
                    not resume_states
                    or "not_attempted" not in resume_states
                    or any(state not in {"confirmed", "not_attempted"} for state in resume_states)
                ):
                    raise Conflict("FrozenResumeRequiresResolvedTextReplies")
            if (
                current_items != initial_items
                or task["policy_hash"] != initial_policy
                or (initial_manifest and task["manifest_hash"] != initial_manifest)
            ):
                raise Conflict("开始请求期间清单或配置已变化，请刷新后再开始")
            self._validate_start_accounts(task)
            if sending:
                check_x_start(db, task_id)
                validate_desktop_reply_style(db, task)
            from .channel_decisions import freeze

            freeze(db, task, self.clock(), source=source, actor=actor)
            from .interaction_intents import reserve_task_intents

            reserve_task_intents(db, task, self.clock())
            if task["campaign_id"]:
                campaign = db.execute(
                    "SELECT state FROM campaigns WHERE id=?", (task["campaign_id"],)
                ).fetchone()
                if not campaign or campaign[0] in {"paused", "cancelled", "completed"}:
                    raise Conflict("活动已暂停或结束，请先恢复活动")
            if task["state"] == "active" and (
                task["phase"] == "ready"
                or (
                    task["phase"] == "starting"
                    and (not sending or _transition is not None and source != "scheduler")
                )
            ):
                if _transition is not None:
                    _transition["changed"] = False
                if task["phase"] == "ready":
                    self._integrity(db, task, "outbound")
            else:
                if _transition is not None:
                    _transition["changed"] = True
                if self.clock() >= epoch(json.loads(task["policy"])["ends_at"]):
                    raise Conflict("任务执行窗口已过期，请创建新任务")
                rows = db.execute(
                    "SELECT * FROM items WHERE task_id=? ORDER BY position", (task_id,)
                ).fetchall()
                phase = "discovered"
                dependency_missed = False
                if rows and sending:
                    _, dependency_reason = publication_schedule(db, task, self.clock())
                    if dependency_reason in {
                        "interaction_schedule_elapsed",
                        "interaction_schedule_outside_window",
                        "interaction_dependencies_failed",
                        "interaction_dependency_deadline_elapsed",
                    }:
                        db.execute(
                            "UPDATE items SET status='missed',result=? WHERE task_id=? "
                            "AND status='not_attempted' AND attempt_id IS NULL",
                            (canonical({"reason": dependency_reason, "verified": False}), task_id),
                        )
                        phase, dependency_missed = "starting", True
                    elif dependency_reason or not self._execution_service_ready(db, task):
                        phase = "starting"
                    else:
                        self._resolve_task_schedule(db, task)
                        self._resolve_membership_schedule(db, task)
                        rows = db.execute(
                            "SELECT * FROM items WHERE task_id=? ORDER BY position", (task_id,)
                        ).fetchall()
                        resume_frozen_x = bool(
                            task["state"] == "paused"
                            and task["phase"] == "ready"
                            and task["manifest_hash"]
                            and all(
                                (p := json.loads(r["payload"])).get("platform") == "x"
                                and p.get("action") == "reply"
                                and p.get("execution_mode") == "automatic"
                                and not p.get("media")
                                for r in rows
                            )
                        )
                        self._validate_outbound_readiness(
                            db, task, check_membership=False, resume_frozen_x=resume_frozen_x
                        )
                        waiting = any(
                            telegram_blocker(db, task, json.loads(r["payload"]), r["due_at"])
                            for r in rows
                        )
                        if waiting:
                            phase = "starting"
                        else:
                            self._freeze_manifest(db, task)
                            phase = "ready"
                if reason := outbound_blocker(db):
                    raise Conflict(reason)
                db.execute(
                    "UPDATE tasks SET state='active',phase=?,updated_at=? WHERE id=?",
                    (phase, self.clock(), task_id),
                )
                if dependency_missed:
                    db.execute("UPDATE tasks SET phase='ready' WHERE id=?", (task_id,))
                    self._mark_completed(db, task_id)
                if task["state"] != "active" or task["phase"] != phase:
                    current = db.execute(
                        "SELECT manifest_hash FROM tasks WHERE id=?", (task_id,)
                    ).fetchone()
                    Store.audit(
                        db,
                        "task.started",
                        {
                            "source": source,
                            "actor": actor,
                            "phase": phase,
                            "policy_hash": task["policy_hash"],
                            "manifest_hash": current[0],
                        },
                        task_id,
                        self.clock(),
                    )
            from .retired_phone import request_registered

            request_registered(self, db, task_id)
        return self.task(task_id)

    def _resolve_task_schedule(self, db, task):
        policy = json.loads(task["policy"])
        if not policy.get("outbound_after_task_ids") or task["manifest_hash"]:
            return
        due, reason = publication_schedule(db, task, self.clock())
        if reason:
            raise Conflict(REASONS[reason])
        rows = db.execute("SELECT * FROM items WHERE task_id=?", (task["id"],)).fetchall()
        if len(rows) != 1 or json.loads(rows[0]["payload"])["action"] != "post":
            raise Conflict("完成互动后发布的任务需要且只允许一条原创推文")
        row = rows[0]
        if row["attempt_id"] or row["status"] != "not_attempted":
            raise Conflict("已尝试的项目不能重新计算发布时间")
        allowed = next_publish_at(due, policy, task["name"])
        if allowed != due and allowed >= epoch(policy["ends_at"]):
            raise Conflict("依赖完成后，任务有效期内没有可用的发布时段")
        due = allowed
        if row["due_at"] == due:
            return
        payload = json.loads(row["payload"])
        payload["scheduled_at"] = datetime.fromtimestamp(due, timezone.utc).isoformat()
        db.execute(
            "UPDATE items SET payload=?,payload_hash=?,due_at=? WHERE id=?",
            (canonical(payload), digest(payload), due, row["id"]),
        )
        Store.audit(
            db,
            "item.interaction_schedule_resolved",
            {
                "item_id": row["id"],
                "source_task_ids": policy["outbound_after_task_ids"],
                "completed_at": due - policy["outbound_after_tasks_seconds"],
                "due_at": due,
            },
            task["id"],
            self.clock(),
        )

    def _execution_service_ready(self, db, task):
        policy = json.loads(task["policy"])
        if policy.get("outbound_after_service_recovery_seconds") is None:
            return True
        required = db.execute(
            "SELECT value FROM meta WHERE key='cloud_control_required'"
        ).fetchone()
        if not required or required[0] != "1":
            return True
        health = db.execute("SELECT value FROM meta WHERE key='cloud_control_health'").fetchone()
        return bool(health and json.loads(health[0]).get("state") == "connected")

    def _resolve_membership_schedule(self, db, task):
        """Resolve an explicitly requested relative time before freezing the manifest."""
        policy = json.loads(task["policy"])
        delay = policy.get("outbound_after_membership_seconds")
        if delay is None or task["manifest_hash"]:
            return
        previous_due = None
        last_by_account = {}
        for item in db.execute(
            "SELECT * FROM items WHERE task_id=? ORDER BY position", (task["id"],)
        ).fetchall():
            payload = json.loads(item["payload"])
            if payload["platform"] != "telegram" or item["attempt_id"]:
                continue
            candidate = db.execute(
                "SELECT * FROM candidates WHERE task_id=? AND account_id=? AND lower(target)=lower(?) "
                "ORDER BY CASE WHEN decision='qualified' THEN 1 ELSE 0 END,rowid DESC LIMIT 1",
                (task["id"], payload["account_id"], payload["target"]),
            ).fetchone()
            if not candidate and not policy["max_joins"]:
                candidate = db.execute(
                    "SELECT * FROM candidates WHERE account_id=? AND lower(target)=lower(?) "
                    "ORDER BY rowid DESC LIMIT 1",
                    (payload["account_id"], payload["target"]),
                ).fetchone()
            if not candidate or candidate["state"] not in {"joined", "already_joined"}:
                continue
            receipt = json.loads(candidate["result"])
            if (
                receipt.get("verified") is not True
                or not receipt.get("external_reference")
                or receipt.get("can_send") is not True
            ):
                continue
            try:
                # Backend receipts include the legacy default of 3600 seconds.
                eligible = epoch(receipt["outbound_eligible_at_utc"]) + delay - 3600
            except (KeyError, TypeError, ValueError):
                continue
            due = max(item["due_at"], eligible, epoch(policy["starts_at"]), self.clock() + 30)
            account = db.execute(
                "SELECT min_interval,cooldown_until,next_at FROM accounts WHERE id=?",
                (item["account_id"],),
            ).fetchone()
            recovery_delay = policy.get("outbound_after_service_recovery_seconds")
            if recovery_delay is not None:
                base = max(
                    self.clock(),
                    epoch(policy["starts_at"]),
                    account["cooldown_until"],
                    account["next_at"],
                )
                due = max(due, base + recovery_delay)
            gap = max(policy["min_interval"], account["min_interval"])
            if previous_due is not None:
                due = max(
                    due, previous_due + (gap if policy.get("pacing_scope", "task") == "task" else 0)
                )
            if item["account_id"] in last_by_account:
                due = max(due, last_by_account[item["account_id"]] + gap)
            allowed = next_publish_at(due, policy, task["name"])
            if allowed != due and allowed >= epoch(policy["ends_at"]):
                raise Conflict("入群等待结束后，任务有效期内没有可用的发布时段")
            due = allowed
            previous_due, last_by_account[item["account_id"]] = due, due
            if due == item["due_at"]:
                continue
            payload["scheduled_at"] = datetime.fromtimestamp(due, timezone.utc).isoformat()
            db.execute(
                "UPDATE items SET payload=?,payload_hash=?,due_at=? WHERE id=? AND status='not_attempted' AND attempt_id IS NULL",
                (canonical(payload), digest(payload), due, item["id"]),
            )
            Store.audit(
                db,
                "item.membership_schedule_resolved",
                {
                    "item_id": item["id"],
                    "candidate_id": candidate["id"],
                    "previous_due_at": item["due_at"],
                    "due_at": due,
                    "delay_seconds": delay,
                },
                task["id"],
                self.clock(),
            )

    def _resume_membership_dependents(self, account_id, target):
        """Continue separately started groups without waiting for the rest of a batch."""
        tasks = self.store.rows(
            "SELECT DISTINCT t.id FROM tasks t JOIN items i ON i.task_id=t.id "
            "WHERE t.state='active' AND t.phase='starting' AND i.account_id=? "
            "AND lower(json_extract(i.payload,'$.target'))=lower(?) "
            "AND json_extract(t.policy,'$.outbound_after_membership_seconds') IS NOT NULL",
            (account_id, target),
        )
        for task in tasks:
            try:
                self.start_task(task["id"], source="scheduler")
            except Conflict:
                # Write permissions, stop and timing gates remain in force.
                pass

    def start_and_run(
        self,
        task_id,
        *,
        source="client",
        expected_manifest_hash=None,
        _expected_paused_revision=None,
    ):
        """Shared client/Codex entry point for an explicit user execution instruction."""
        from .campaigns import Campaigns
        from .workers import WorkerRun

        if _expected_paused_revision is not None and (
            source != "codex"
            or not isinstance(_expected_paused_revision, int)
            or isinstance(_expected_paused_revision, bool)
            or _expected_paused_revision <= 0
            or not isinstance(expected_manifest_hash, str)
        ):
            raise Conflict("FrozenResumeSnapshotChanged")
        stop_revision = self._start_stop_revision(task_id)
        if expected_manifest_hash is not None:
            row = self.store.one("SELECT state,manifest_hash FROM tasks WHERE id=?", (task_id,))
            allowed_states = (
                {"paused"} if _expected_paused_revision is not None else {"draft", "active"}
            )
            if (
                not isinstance(expected_manifest_hash, str)
                or not re.fullmatch("[a-f0-9]{64}", expected_manifest_hash)
                or not row
                or row["manifest_hash"] != expected_manifest_hash
                or row["state"] not in allowed_states
                or (
                    _expected_paused_revision is not None
                    and stop_revision != _expected_paused_revision
                )
            ):
                raise Conflict("FrozenTaskChangedOrPaused")
        if self._already_active_start(task_id, source=source, include_starting=True):
            return self._duplicate_start_response(task_id)
        task = self.task(task_id)
        if task.get("campaign_id") and expected_manifest_hash is None:
            Campaigns(self).populate(task_id)
        transition = {}
        self.start_task(
            task_id,
            source=source,
            _transition=transition,
            _expected_stop_revision=stop_revision,
            _expected_manifest_hash=expected_manifest_hash,
            _expected_paused_revision=_expected_paused_revision,
        )
        if transition.get("changed") is False:
            return self._duplicate_start_response(task_id)
        runtime = self.store.one("SELECT value FROM meta WHERE key='execution_runtime'")
        if runtime and runtime["value"] == "pooled":
            from .queue_store import JobQueue

            JobQueue(self).sync(task_id)
            task = self.task(task_id)
            task["execution_result"] = {"joins": [], "processed": [], "queued": True}
            return task
        with WorkerRun(self.store, task_id, live_enabled=self.live_enabled) as sender:
            sender.phase("executing")
            joined = self.run_joins(task_id)
            current = self.task(task_id)
            if current["phase"] == "starting" and current["state"] == "active":
                self.start_task(task_id, source="scheduler")
            result = self.run_once(task_id)
        task = self.task(task_id)
        task["execution_result"] = {"joins": joined["processed"], **result}
        return task

    def validate_item(self, task, value: ItemInput, *, account=None, opportunity=None):
        try:
            validate_outbound_payload({"text": value.text, "title": value.title})
        except TextIntegrityError as exc:
            raise InvalidOutboundText(str(exc)) from None
        if value.account_id not in task["account_ids"]:
            raise Conflict("账号不在该任务范围内")
        if task["policy"].get("local_facebook_window_override_until") and value.action != "comment":
            raise Conflict("LocalFacebookWindowOverrideRequiresComment")
        if task["policy"].get("local_x_window_override_until") and value.action != "reply":
            raise Conflict("LocalXWindowOverrideRequiresReply")
        account = account or self.account(value.account_id)
        if (
            account["mode"] == "live"
            and account["platform"] != "reddit"
            and (
                account.get("execution_backend") == "phone"
                or task["policy"].get("execution_method") == "phone"
            )
        ):
            from .retired_phone import validate_item as validate_phone_item

            try:
                validate_phone_item(account, value.model_dump())
            except (BackendError, ValueError) as exc:
                raise Conflict(getattr(exc, "safe_code", str(exc))) from None
        if (
            account["mode"] == "live"
            and (
                (
                    account["platform"] == "reddit"
                    and not automatic_action_allowed(account, value.action, task["policy"])
                )
                or (
                    account["platform"] == "x"
                    and not automatic_action_allowed(account, value.action, task["policy"])
                )
            )
            and value.execution_mode != "manual"
        ):
            raise Conflict("此平台当前仅开放人工互动清单，请选择人工执行方式")
        if value.tiktok_target_evidence:
            from .tiktok_targets import validate_target_evidence

            try:
                with self.store.connect() as evidence_db:
                    validate_target_evidence(
                        evidence_db, account, value.model_dump(), task["id"], self.clock()
                    )
            except BackendError as exc:
                raise Conflict(exc.safe_code) from None
        if value.opportunity_id:
            from .planner import content_key, execution_mode

            source = opportunity or self.store.one(
                "SELECT * FROM opportunities WHERE id=?", (value.opportunity_id,)
            )
            if not source or source["platform"] != account["platform"]:
                raise Conflict("共享内容不存在或平台不匹配")
            original = (
                source["payload"]
                if isinstance(source["payload"], dict)
                else json.loads(source["payload"])
            )
            if (
                account["platform"] in {"telegram", "discord"}
                and value.target != original["target"]
            ):
                raise Conflict("执行目标与共享内容不一致")
            observed = {
                **original,
                "target": value.target,
                "reply_to": value.reply_to,
                "discord_reply_to": value.discord_reply_to,
                "tiktok_video_id": value.tiktok_video_id,
                "tiktok_comment_id": value.tiktok_comment_id,
            }
            if (
                value.content_key != source["content_key"]
                or content_key(observed) != value.content_key
            ):
                raise Conflict("执行目标与共享内容不一致")
            mode, reason = execution_mode(account, original)
            if mode == "disabled" or value.execution_mode != mode:
                raise Conflict(reason)
        if value.action not in CAPABILITIES[account["platform"]] or value.action in {
            "discover",
            "join",
        }:
            raise Conflict("该平台不支持此外发动作")
        policy = task["policy"]
        if policy.get("dispatch_policy") == "phone_queue_v1" and value.action in {
            "schedule_message",
            "schedule_file",
        }:
            raise Conflict("DurableQueueDoesNotChangeNativeSchedules")
        if not epoch(policy["starts_at"]) <= epoch(value.scheduled_at) < epoch(policy["ends_at"]):
            raise Conflict("计划时间超出任务执行窗口")
        due = epoch(value.scheduled_at)
        if next_publish_at(due, policy, task.get("name", "")) != due:
            raise Conflict(REASONS["aurax_scheduled_outside_window"])
        if not target_allowed(account["platform"], value.target, policy["target_allowlist"]):
            raise Conflict("目标不在任务的目标边界内")
        if RISK.search(value.target):
            raise Conflict("目标包含被禁止的类别信号")
        no_text_actions = {"like", "repost"}
        if account["platform"] == "tiktok":
            from .backends.tiktok import NO_TEXT_ACTIONS

            no_text_actions |= NO_TEXT_ACTIONS
        if value.action not in no_text_actions and not (value.text.strip() or value.media):
            raise Conflict("此动作需要正文或媒体")
        if value.action in {"like", "repost"} and (value.text or value.media or value.title):
            raise Conflict("点赞和转发不能附带正文或媒体")
        platform = account["platform"]
        desktop_actions = {"comment", "reply"}
        if platform == "tiktok":
            desktop_actions |= {"send_direct_message", "reply_direct_message"}
        if account.get("execution_backend") == "desktop" and value.action not in desktop_actions:
            raise Conflict("该浏览器连接当前只接入文字评论和回复")
        if platform in {"facebook", "instagram"} and value.action in {"comment", "reply"}:
            from .meta_browser import event_key

            try:
                event_key(platform, value.target)
            except ValueError as exc:
                raise Conflict(str(exc)) from None
            if value.media or value.title or len(value.text) > 2200:
                raise Conflict("Facebook／IG 浏览器互动支持最多 2200 字符的精确文字评论或回复")
            if account["mode"] == "live" and (
                value.action not in account["automatic_actions"]
                or task["policy"].get("execution_channel") != "local"
            ):
                raise Conflict("请使用已接入的浏览器账号，并为评论任务选择本机通道")
        if platform != "tiktok" and (
            value.tiktok_video_id
            or value.tiktok_comment_id
            or value.tiktok_options
            or value.tiktok_conversation_id
            or value.tiktok_message_id
        ):
            raise Conflict("TikTok 字段仅用于 TikTok")
        if platform == "tiktok":
            from .backends.tiktok import validate_item as validate_api_item
            from .backends.tiktok_desktop import validate_item as validate_desktop_item
            from .tiktok_browser import validate_browser_item

            try:
                if task["policy"].get("execution_method") == "phone":
                    from .retired_phone import validate_item as validate_phone_item

                    validate_phone_item(account, value.model_dump())
                elif account.get("execution_backend") == "phone":
                    # Already validated by the narrow phone text flow above.
                    pass
                elif account.get("execution_backend") == "desktop":
                    if (
                        task["policy"].get("execution_channel") != "local"
                        or value.action not in account["automatic_actions"]
                    ):
                        raise Conflict("TikTok 网页互动需要已登记浏览器账号和本机任务通道")
                    validate_browser_item(value.model_dump())
                    if (
                        value.action in {"send_direct_message", "reply_direct_message"}
                        and value.tiktok_conversation_id
                    ):
                        conversation = self.store.one(
                            "SELECT peer_username FROM tiktok_dm_conversations WHERE account_id=? AND conversation_id=?",
                            (value.account_id, value.tiktok_conversation_id),
                        )
                        if not conversation or conversation["peer_username"] != value.recipient_id:
                            raise Conflict("私信会话与已采集的收件人不一致")
                elif account["mode"] == "live" and route_for(account).transport == "tabbit":
                    validate_desktop_item(value.model_dump())
                else:
                    validate_api_item(value.model_dump())
            except (BackendError, ValueError) as exc:
                raise Conflict(
                    getattr(exc, "safe_code", str(exc) or "TikTok 发布选项无效")
                ) from None
            for entry in value.media:
                self.verify_media(entry.model_dump())
                ceiling = 20 * 1024 * 1024 if entry.media_type == "IMAGE" else 1024 * 1024 * 1024
                if Path(entry.path).stat().st_size > ceiling:
                    raise Conflict("TikTok 图片最多 20 MiB，视频最多 1 GiB；网页上传仍最多 50 MiB")
        if platform != "discord" and value.discord_reply_to:
            raise Conflict("Discord 原消息 ID 仅用于 Discord")
        if platform == "discord":
            from .backends.discord import MAX_FILE_BYTES, MAX_TOTAL_BYTES, snowflake

            try:
                snowflake(value.target)
                if value.action == "reply":
                    snowflake(value.discord_reply_to)
            except BackendError:
                raise Conflict("Discord 需要有效的频道 ID；回复还需要原消息 ID") from None
            if value.reply_to or value.title or value.recipient_id:
                raise Conflict("Discord 请使用频道 ID 和 Discord 原消息 ID，不支持标题或私信")
            if len(value.text) > 2000:
                raise Conflict("Discord 正文最多 2000 字符")
            if value.action == "send_file" and not value.media:
                raise Conflict("Discord 发送文件需要媒体")
            if value.action == "send_message" and value.media:
                raise Conflict("请使用 Discord 发送文件或回复动作上传媒体")
            if value.action != "reply" and value.discord_reply_to:
                raise Conflict("Discord 原消息 ID 仅用于回复")
            total = 0
            for media in value.media:
                self.verify_media(media.model_dump())
                size = Path(media.path).stat().st_size
                total += size
                if size > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES:
                    raise Conflict("Discord 单文件最多 10 MiB，一条消息附件合计最多 25 MiB")
                if any(c in media.filename for c in '\r\n"\\'):
                    raise Conflict("Discord 文件名不能包含换行、引号或反斜杠")
        if platform == "x":
            parsed = urlparse(value.target)
            if value.action == "post":
                identity = urlparse(account.get("owned_target_url", "")).path.lstrip("/")
                if (
                    not policy.get("allow_owned_x_posts")
                    or not value.target_owned
                    or not owned_x_target(value.target, identity)
                ):
                    raise Conflict("X 原创发布需要本任务明确启用，并使用当前账号的自有主页链接")
                if value.title or value.reply_to or value.recipient_id:
                    raise Conflict("X 原创推文不使用标题、回复或收件人字段")
                if any(m.mime_type not in {"image/png", "image/jpeg"} for m in value.media):
                    raise Conflict("X 原创配图仅支持 PNG 或 JPEG")
            elif (
                parsed.scheme != "https"
                or parsed.hostname not in {"x.com", "www.x.com", "twitter.com", "www.twitter.com"}
                or parsed.netloc != parsed.hostname
                or parsed.query
                or parsed.fragment
                or parsed.params
                or not re.fullmatch(r"/(?:[A-Za-z0-9_]+|i/web)/status/[0-9]+/?", parsed.path)
            ):
                raise Conflict("X 目标必须是明确的帖子链接")
            if (
                (x_post_weight(value.text) if value.action == "post" else len(value.text)) > 280
                or len(value.media) > 4
                or (value.media and value.action not in {"reply", "post"})
            ):
                raise Conflict("X 正文最多 280 加权字符；回复与原创推文最多 4 个媒体")
        if platform == "reddit":
            if value.media:
                raise Conflict("Reddit 当前执行器仅支持文字")
            if value.action == "post" and (
                not value.title.strip()
                or not re.fullmatch(r"(?:r/)?[A-Za-z0-9_]{2,21}", value.target)
            ):
                raise Conflict("Reddit 帖子需要标题和社区名称")
            if value.action == "reply":
                u = urlparse(value.target)
                if (
                    u.scheme != "https"
                    or u.hostname not in {"reddit.com", "www.reddit.com", "old.reddit.com"}
                    or "/comments/" not in u.path
                ):
                    raise Conflict("Reddit 回复需要帖子链接")
        if platform == "instagram":
            if value.action == "publish" and (not value.target_owned or not value.media):
                raise Conflict("Instagram 发布必须使用自有账号并提供媒体")
            if value.action == "manual_comment" and (value.media or not value.text.strip()):
                raise Conflict("人工评论需要精确正文，不支持媒体")
            if (
                value.action == "publish"
                and account["mode"] == "live"
                and any(
                    not m.source_url or not urlparse(m.source_url).hostname for m in value.media
                )
            ):
                raise Conflict("Instagram 媒体需要可访问的 HTTPS 来源地址")
        if platform == "telegram":
            if value.action == "send_text":
                if (
                    value.reply_to
                    or value.media
                    or not value.text.strip()
                    or len(value.text) > 4096
                ):
                    raise Conflict("Explicit Telegram text cannot contain a reply or media")
                if policy.get("execution_channel") != "cloud":
                    raise Conflict("Explicit Telegram text requires the cloud device workflow")
            if value.action in {"send_file", "schedule_file"} and len(value.media) != 1:
                raise Conflict("此 Telegram 动作需要一个媒体文件")
            if value.action in {"send_message", "schedule_message", "reply"} and value.media:
                raise Conflict("请选择发送文件动作")
            if value.action == "reply" and not value.reply_to:
                raise Conflict("Telegram 回复需要原消息 ID")
        for media in value.media:
            self.verify_media(media.model_dump())
        return account

    def _validate_outbound_readiness(
        self, db, task, *, check_membership=True, resume_frozen_x=False
    ):
        now = self.clock()
        policy = json.loads(task["policy"])
        if now >= epoch(policy["ends_at"]):
            raise Conflict("任务执行窗口已过期，请创建新任务")
        for row in db.execute(
            "SELECT * FROM items WHERE task_id=? ORDER BY position", (task["id"],)
        ):
            payload = json.loads(row["payload"])
            if resume_frozen_x:
                if row["status"] in {"executing", "scheduled"}:
                    raise Conflict("任务仍有执行中或平台排期项目，不能恢复")
                if row["status"] != "not_attempted":
                    continue
                if (
                    row["attempt_id"]
                    or row["claimed_at"]
                    or row["external_reference"]
                    or db.execute("SELECT 1 FROM attempts WHERE item_id=?", (row["id"],)).fetchone()
                ):
                    raise Conflict("未执行项目存在尝试或回执，不能恢复")
                if late(policy, row["due_at"], now):
                    # The normal claim boundary records this as missed; it must never send late.
                    continue
            native = payload["action"] in {"schedule_message", "schedule_file"}
            if late(policy, row["due_at"], now) or (native and row["due_at"] <= now):
                raise Conflict("清单包含已过期的计划时间，请创建新任务")
            reason = (
                telegram_blocker(db, task, payload, row["due_at"]) if check_membership else None
            )
            if reason:
                raise Conflict(f"{payload['target']}：{REASONS[reason]}")

    def verify_media(self, media):
        if Path(media["filename"]).name != media["filename"]:
            raise Conflict("媒体文件名不能包含目录")
        if not media["path"]:
            raise Conflict("请先上传媒体并绑定文件哈希")
        path = Path(media["path"]).resolve()
        if not path.is_relative_to(self.media_root) or not path.is_file():
            raise Conflict("媒体不在项目允许目录中")
        if hashlib.sha256(path.read_bytes()).hexdigest() != media["sha256"]:
            raise Conflict("媒体内容已变化，请创建新任务")
        if media.get("source_url") and urlparse(media["source_url"]).scheme != "https":
            raise Conflict("媒体来源地址必须使用 HTTPS")

    def set_items(self, task_id, values, *, content_claim=None, apply_aurax_default=False):
        task = self.task(task_id)
        if task["policy"].get("project_id") in ("aurax", "nscandy"):
            import re as rx

            for item in values:
                if (
                    item.action in ("reply", "comment")
                    and any(
                        a.get("platform") in {"x", "facebook", "instagram"}
                        for a in task["account_snapshot"]
                    )
                    and rx.search(
                        r"(?i)https?://|www\.|(?<![\w@])(?:[\w-]+\.)+(?:com|net|org|io|co|one|ai|app|me|xyz|dev|ly|link|site|cn|us|uk|ca)\b",
                        item.text or "",
                    )
                ):
                    raise Conflict("InteractionLinkNotAllowed")
                if task["policy"]["project_id"] == "nscandy":
                    if item.action not in ("comment", "reply") or item.media or item.opportunity_id:
                        raise Conflict("NSCandyRequiresIndependentTextDraft")
                    if rx.search(
                        r"(?i)\baura\s*x\b|aurax\.one|com\.insvideo\.app|6779545792", item.text
                    ):
                        raise Conflict("ProjectBrandMismatch")
                elif rx.search(r"(?i)\bns\s*candy\b|nscandy\.com|\bcandy\s*yoga\b", item.text):
                    raise Conflict("ProjectBrandMismatch")
        if is_rolling(task["policy"]):
            raise Conflict("RollingDraftRequiresOriginalItems")
        from .aurax_rolling import default_for, rolling_policy

        rolling = apply_aurax_default and not content_claim and default_for(task, values)
        if task["policy"].get("aurax_r73") and (not rolling or len(values) != 1):
            raise Conflict("R73SingleReviewedItemRequired")
        if rolling:
            task["policy"] = rolling_policy(task["policy"], self.clock())
            values = [
                v.model_copy(update={"scheduled_at": task["policy"]["starts_at"]}) for v in values
            ]
        if not values or len(values) > 200:
            raise Conflict("每批需要 1–200 个执行项")
        if task["policy"].get("allow_local_owned_x_posts") and (
            len(values) != 1 or values[0].action != "post" or not values[0].target_owned
        ):
            raise Conflict("本机 X 原创任务需要且只允许一条自有账号原创推文")
        if task["policy"].get("user_daily_limit") == 3 and (
            len(values) != 1 or values[0].action != "post" or not values[0].target_owned
        ):
            raise Conflict("三次尝试额度需要且只允许一条自有账号原创推文")
        if task["policy"].get("outbound_after_task_ids") and (
            len(values) != 1 or values[0].action != "post"
        ):
            raise Conflict("完成互动后发布的任务需要且只允许一条原创推文")
        previous_due = 0
        last_by_account = {}
        payloads = []
        for index, value in enumerate(values):
            if not value.scheduled_at:
                if value.action not in INTERACTION_ACTIONS:
                    raise Conflict("此动作需要明确的计划时间")
                account = self.account(value.account_id)
                due = max(epoch(task["policy"]["starts_at"]), self.clock(), previous_due)
                previous = (
                    previous_due
                    if task["policy"].get("pacing_scope", "task") == "task"
                    else last_by_account.get(value.account_id, 0)
                )
                if previous:
                    due = max(
                        due,
                        previous
                        + interaction_delay(
                            task["policy"],
                            pacing_floor(task["policy"], value.action, account["min_interval"]),
                        ),
                    )
                if value.account_id in last_by_account:
                    due = max(
                        due,
                        last_by_account[value.account_id]
                        + pacing_floor(task["policy"], value.action, account["min_interval"]),
                    )
                due = next_publish_at(due, task["policy"], task["name"])
                value = value.model_copy(
                    update={"scheduled_at": datetime.fromtimestamp(due, timezone.utc).isoformat()}
                )
            if isinstance(value, DraftItemInput):
                value = ItemInput(**value.model_dump())
            if reason := draft_blocker(
                task["policy"], task["name"], epoch(value.scheduled_at), self.clock()
            ):
                raise Conflict(REASONS[reason])
            if not value.target:
                account = self.account(value.account_id)
                if account["platform"] != "tiktok" or route_for(account).transport not in {
                    "desktop",
                    "tabbit",
                }:
                    raise Conflict("TikTokIDResolutionRequiresDesktopAccount")
                from .tiktok_targets import resolve_video_target

                resolved = resolve_video_target(
                    self,
                    account,
                    value.tiktok_video_id,
                    task_id=task_id,
                    opportunity_id=value.opportunity_id,
                    action=value.action,
                    parent_comment_id=value.tiktok_comment_id,
                )
                value = ItemInput(
                    **{
                        **value.model_dump(),
                        "target": resolved["target"],
                        "tiktok_target_evidence": resolved["target_evidence"],
                    }
                )
            account = self.validate_item(task, value)
            due = epoch(value.scheduled_at)
            if due < previous_due:
                raise Conflict("执行项必须按计划时间排序")
            if (
                index
                and task["policy"].get("pacing_scope", "task") == "task"
                and due - previous_due < pacing_floor(task["policy"], value.action)
            ):
                raise Conflict("执行项之间短于任务最小间隔")
            gap = pacing_floor(task["policy"], value.action, account["min_interval"])
            if (
                not rolling
                and value.account_id in last_by_account
                and due - last_by_account[value.account_id] < gap
            ):
                raise Conflict("计划间隔短于账号或任务限额")
            previous_due = due
            last_by_account[value.account_id] = due
            payloads.append(
                {
                    **value.model_dump(),
                    "position": index,
                    "platform": account["platform"],
                    "account_label": account["label"],
                }
            )
        if len(
            {
                digest({k: v for k, v in p.items() if k not in {"position", "scheduled_at"}})
                for p in payloads
            }
        ) != len(payloads):
            raise Conflict("清单含重复动作")
        with self.store.connect(write=True) as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            self._integrity(db, row, "discovery_join")
            if (
                row["manifest_hash"]
                or row["phase"] == "starting"
                or row["state"] in {"cancelled", "completed"}
            ):
                raise Conflict("清单已经冻结；变更内容请创建新任务")
            if row["campaign_id"] and any(not p.get("opportunity_id") for p in payloads):
                raise Conflict("活动执行项必须关联已分配的共享内容")
            validate_desktop_reply_style(
                db, row, ((i, payload, "not_attempted") for i, payload in enumerate(payloads, 1))
            )
            if (
                not content_claim
                and db.execute(
                    "SELECT 1 FROM content_queue_batches WHERE task_id=?", (task_id,)
                ).fetchone()
            ):
                raise Conflict("ContentTaskImmutable")
            if content_claim:
                batch = db.execute(
                    "SELECT * FROM content_queue_batches WHERE id=?", (content_claim[0],)
                ).fetchone()
                if (
                    not batch
                    or batch["request_hash"] != content_claim[1]
                    or batch["task_id"] != task_id
                ):
                    raise Conflict("ContentBatchClaimMismatch")
                if db.execute("SELECT 1 FROM items WHERE task_id=?", (task_id,)).fetchone():
                    return self.task(task_id)
            if row["policy_hash"] != task["policy_hash"]:
                raise Conflict("DraftPolicyChanged")
            if rolling:
                if (
                    row["state"] != "draft"
                    or db.execute("SELECT 1 FROM items WHERE task_id=?", (task_id,)).fetchone()
                    or db.execute("SELECT 1 FROM approvals WHERE task_id=?", (task_id,)).fetchone()
                ):
                    raise Conflict("RollingDraftChanged")
                policy_hash = digest(
                    {"accounts": json.loads(row["account_snapshot"]), "policy": task["policy"]}
                )
                db.execute(
                    "UPDATE tasks SET policy=?,policy_hash=? WHERE id=?",
                    (canonical(task["policy"]), policy_hash, task_id),
                )
                Store.audit(
                    db,
                    "task.rolling_default",
                    {"interval_seconds": [1200, 4200], "policy_hash": policy_hash},
                    task_id,
                    self.clock(),
                )
            db.execute("UPDATE campaign_assignments SET item_id=NULL WHERE task_id=?", (task_id,))
            db.execute("DELETE FROM items WHERE task_id=?", (task_id,))
            for payload in payloads:
                db.execute(
                    "INSERT INTO items(id,task_id,account_id,position,payload,payload_hash,due_at) VALUES(?,?,?,?,?,?,?)",
                    (
                        "item-" + uuid.uuid4().hex[:16],
                        task_id,
                        payload["account_id"],
                        payload["position"],
                        canonical(payload),
                        digest(payload),
                        epoch(payload["scheduled_at"]),
                    ),
                )
                # A validated standalone content batch owns its binding; campaign
                # tasks still require the original assignment, including queued drafts.
                if payload.get("opportunity_id") and (row["campaign_id"] or not content_claim):
                    assignment = db.execute(
                        "SELECT id,account_id FROM campaign_assignments WHERE task_id=? AND opportunity_id=?",
                        (task_id, payload["opportunity_id"]),
                    ).fetchone()
                    if not assignment or assignment["account_id"] != payload["account_id"]:
                        raise Conflict("执行项与活动分配不一致")
                    db.execute(
                        "UPDATE campaign_assignments SET item_id=(SELECT id FROM items WHERE task_id=? AND position=?) WHERE id=?",
                        (task_id, payload["position"], assignment["id"]),
                    )
            from .promotion_links import link_items

            link_items(db, task_id, self.clock())
            Store.audit(db, "items.saved", {"count": len(payloads)}, task_id, self.clock())
        return self.task(task_id)

    def prepare(self, task_id):
        task = self.task(task_id)
        if not task["items"]:
            raise Conflict("请先保存执行项")
        for item in task["items"]:
            payload = {
                k: v
                for k, v in item["payload"].items()
                if k not in {"position", "platform", "account_label"}
            }
            self.validate_item(task, ItemInput(**payload))
        with self.store.connect(write=True) as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            self._integrity(db, row, "discovery_join")
            if row["state"] in {"cancelled", "completed"}:
                raise Conflict("任务已结束")
            validate_desktop_reply_style(db, row)
            self._freeze_manifest(db, row)
        from .retired_phone import auto_register_new_phone_task

        auto_register_new_phone_task(self, task_id)
        return self.task(task_id)

    def _freeze_manifest(self, db, row):
        if row["manifest_hash"]:
            self._integrity(db, row, "outbound")
            return
        self._resolve_task_schedule(db, row)
        self._validate_outbound_readiness(db, row)
        quotas.reserve(db, row)
        items = [
            json.loads(r["payload"])
            for r in db.execute(
                "SELECT payload FROM items WHERE task_id=? ORDER BY position", (row["id"],)
            )
        ]
        manifest = {
            "task_id": row["id"],
            "accounts": json.loads(row["account_snapshot"]),
            "policy": json.loads(row["policy"]),
            "items": items,
        }
        if row["campaign_id"]:
            manifest["campaign_id"] = row["campaign_id"]
            manifest["profiles"] = {
                r["account_id"]: json.loads(r["profile_snapshot"])
                for r in db.execute(
                    "SELECT account_id,profile_snapshot FROM campaign_assignments WHERE task_id=?",
                    (row["id"],),
                )
            }
        h = digest(manifest)
        db.execute(
            "UPDATE tasks SET manifest=?,manifest_hash=?,phase='review',updated_at=? WHERE id=?",
            (canonical(manifest), h, self.clock(), row["id"]),
        )
        Store.audit(
            db, "manifest.frozen", {"hash": h, "count": len(items)}, row["id"], self.clock()
        )

    def change_state(self, task_id, state, *, source="internal", reason=None):
        stop_revision = self._start_stop_revision(task_id) if state == "active" else None
        audit_details = {"source": source}
        if reason is not None:
            audit_details["reason"] = reason
        if state in {"paused", "cancelled"}:
            service = getattr(self.adapters, "phone_social", None)
            pause_receipts = getattr(service, "pause_receipts", None)
            stopped = pause_receipts(task_id) if callable(pause_receipts) else 0
            if (
                state == "paused"
                and stopped
                and self.store.one("SELECT state FROM tasks WHERE id=?", (task_id,))["state"]
                == "completed"
            ):
                return self.task(task_id)
        # A local cancel can close receipt follow-up without retracting a native schedule.
        if state == "cancelled":
            with self.store.connect(write=True) as db:
                row = db.execute("SELECT state FROM tasks WHERE id=?", (task_id,)).fetchone()
                if row and row["state"] == "completed":
                    db.execute(
                        "UPDATE tasks SET state='cancelled',updated_at=? WHERE id=?",
                        (self.clock(), task_id),
                    )
                    Store.audit(
                        db,
                        "task.cancelled",
                        {
                            **audit_details,
                            "previous_state": row["state"],
                            "execution_already_finished": True,
                            "receipts_preserved": True,
                        },
                        task_id,
                        self.clock(),
                    )
            if row and row["state"] == "completed":
                return self.task(task_id)
        if state == "active" and self.store.one(
            "SELECT 1 FROM meta_browser_history h JOIN items i ON i.id=h.item_id WHERE i.task_id=? "
            "UNION SELECT 1 FROM meta_browser_sources WHERE task_id=? LIMIT 1",
            (task_id, task_id),
        ):
            raise Conflict("历史接入任务只同步原状态，不能重新恢复执行")
        task = self.task(task_id)
        if state == "active":
            if task["state"] in {"cancelled", "completed"}:
                raise Conflict("已结束任务不可恢复")
            self._check_start_accounts(task)
        with self.store.connect(write=True) as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row["state"] in {"cancelled", "completed"}:
                raise Conflict("已结束任务不可恢复")
            if state == "active":
                if self._start_stop_revision(task_id, db) != stop_revision:
                    raise Conflict("恢复请求期间任务收到新的暂停指令，请刷新任务状态")
                self._integrity(db, row, "discovery_join")
                self._validate_start_accounts(row)
                validate_desktop_reply_style(db, row)
            db.execute(
                "UPDATE tasks SET state=?,updated_at=? WHERE id=?", (state, self.clock(), task_id)
            )
            if state == "cancelled":
                db.execute(
                    "UPDATE items SET status='cancelled' WHERE task_id=? AND status='not_attempted'",
                    (task_id,),
                )
                db.execute(
                    "DELETE FROM quota_reservations WHERE task_id=? AND state='reserved'",
                    (task_id,),
                )
                db.execute(
                    "DELETE FROM content_contacts WHERE assignment_id IN (SELECT ca.id FROM campaign_assignments ca LEFT JOIN items i ON i.id=ca.item_id WHERE ca.task_id=? AND (i.id IS NULL OR i.attempt_id IS NULL))",
                    (task_id,),
                )
            Store.audit(
                db,
                "task." + state,
                {
                    **audit_details,
                    "previous_state": row["state"],
                    "native_schedules": "already submitted schedules require platform reconciliation",
                },
                task_id,
                self.clock(),
            )
        return self.task(task_id)

    def set_stop(self, stopped):
        with self.store.connect(write=True) as db:
            db.execute(
                "UPDATE meta SET value=? WHERE key='global_stop'", ("1" if stopped else "0",)
            )
            Store.audit(db, "global_stop", {"stopped": stopped})
        if stopped:
            pause_receipts = getattr(
                getattr(self.adapters, "phone_social", None), "pause_receipts", None
            )
            if callable(pause_receipts):
                pause_receipts()
        from .cloud_control import queue_settings

        queue_settings(self, {"global_stop": stopped})
        return {
            "global_stop": stopped,
            "native_schedule_note": "已提交的平台排期不受本地停止开关撤回",
        }

    def recover(self, lease_seconds=300):
        from .final_receipts import binding, proof

        cutoff = self.clock() - lease_seconds
        # Private SQLite I/O must not hold the shared database's writer lock.
        proofs = []
        for row in self.store.rows(
            "SELECT * FROM items WHERE attempt_id IS NOT NULL AND "
            "((status='executing' AND claimed_at<?) OR status='unknown')",
            (cutoff,),
        ):
            evidence = proof(self.store, row)
            if evidence:
                proofs.append(evidence)
        with self.store.connect(write=True) as db:
            for claim, expected, result in proofs:
                account = db.execute(
                    "SELECT * FROM accounts WHERE id=?", (expected["account_id"],)
                ).fetchone()
                row = db.execute("SELECT * FROM items WHERE id=?", (claim["item_id"],)).fetchone()
                job = db.execute(
                    "SELECT * FROM execution_jobs WHERE id=?", (expected["job_id"],)
                ).fetchone()
                if (
                    not account
                    or not row
                    or not job
                    or row["status"] not in {"executing", "unknown"}
                ):
                    continue
                if job["state"] == "leased" and job["lease_until"] > self.clock():
                    continue
                if (
                    binding(
                        db,
                        claim,
                        account["id"],
                        account["platform"],
                        account["backend_label"],
                        job["id"],
                    )
                    != expected
                ):
                    continue
                self.finish(claim, result, _db=db)
                db.execute(
                    "UPDATE execution_jobs SET state=?,owner=NULL,lease_until=0,updated_at=? "
                    "WHERE id=?",
                    (result["status"], self.clock(), job["id"]),
                )
                Store.audit(
                    db,
                    "attempt.private_receipt_reconciled",
                    {
                        "item_id": claim["item_id"],
                        "attempt_id": claim["attempt_id"],
                        "hash_scope": expected["hash_scope"],
                    },
                    claim["task_id"],
                    self.clock(),
                )
            rows = db.execute(
                "SELECT id,task_id,attempt_id,result FROM items WHERE status='executing' AND claimed_at<? "
                "AND NOT EXISTS(SELECT 1 FROM execution_jobs j WHERE j.kind='send' "
                "AND j.reference_id=items.id AND j.state='leased' AND j.lease_until>?)",
                (cutoff, self.clock()),
            ).fetchall()
            for row in rows:
                db.execute(
                    "UPDATE items SET status='unknown',result=? WHERE id=?",
                    (
                        canonical(
                            {
                                **json.loads(row["result"]),
                                "reason": "worker_lease_expired",
                                "status": "unknown",
                                "verified": False,
                            }
                        ),
                        row["id"],
                    ),
                )
                db.execute(
                    "UPDATE attempts SET outcome='unknown',finished_at=? WHERE id=?",
                    (self.clock(), row["attempt_id"]),
                )
                Store.audit(
                    db,
                    "attempt.recovered_unknown",
                    {"item_id": row["id"]},
                    row["task_id"],
                    self.clock(),
                )
            joins = db.execute(
                "SELECT id,candidate_id FROM join_attempts WHERE outcome='claimed' AND started_at<?",
                (self.clock() - lease_seconds,),
            ).fetchall()
            for row in joins:
                db.execute(
                    "UPDATE join_attempts SET outcome='unknown',finished_at=? WHERE id=?",
                    (self.clock(), row["id"]),
                )
                db.execute(
                    "UPDATE candidates SET state='unknown',result=? WHERE id=?",
                    (canonical({"reason": "worker_lease_expired"}), row["candidate_id"]),
                )
        return len(rows)

    def _skip(self, item_id, reason, db=None, *, candidate=False):
        if db is None:
            with self.store.connect(write=True) as connection:
                return self._skip(item_id, reason, connection, candidate=candidate)
        table, state = ("candidates", "state") if candidate else ("items", "status")
        row = db.execute(f"SELECT * FROM {table} WHERE id=?", (item_id,)).fetchone()
        if not row or row[state] != "not_attempted":
            return None
        result = json.loads(row["result"])
        if result.get("skip_reason") == reason:
            return None
        result.update(
            skip_reason=reason, skip_message=REASONS[reason], skip_recorded_at=self.clock()
        )
        db.execute(f"UPDATE {table} SET result=? WHERE id=?", (canonical(result), item_id))
        Store.audit(
            db,
            "candidate.skipped" if candidate else "item.skipped",
            {"candidate_id" if candidate else "item_id": item_id, "reason": reason},
            row["task_id"],
            self.clock(),
        )
        return None

    def _claim(self, item_id, backend_gate=None):
        from .local_release_control import outbound_blocker

        now = self.clock()
        prepared = self.store.one("SELECT payload,payload_hash FROM items WHERE id=?", (item_id,))
        if not prepared:
            return None
        # File hashing can be slow. Do it without holding SQLite's only writer;
        # the provider checks the same frozen hashes again before submission.
        for media in json.loads(prepared["payload"])["media"]:
            self.verify_media(media)
        with self.store.connect(write=True) as db:
            if outbound_blocker(db):
                return None
            row = db.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
            if not row or row["status"] != "not_attempted":
                return None
            if (
                row["payload_hash"] != prepared["payload_hash"]
                or row["payload"] != prepared["payload"]
            ):
                raise Conflict("执行项在检查期间发生变化")
            task = db.execute("SELECT * FROM tasks WHERE id=?", (row["task_id"],)).fetchone()
            from .retired_phone import submission_blocker

            reason = submission_blocker(db, task["id"], now)
            if reason:
                return self._skip(item_id, reason, db)
            if task["state"] != "active":
                return self._skip(item_id, "task_not_active", db)
            if task["campaign_id"]:
                campaign = db.execute(
                    "SELECT state FROM campaigns WHERE id=?", (task["campaign_id"],)
                ).fetchone()
                if not campaign or campaign[0] in {"paused", "cancelled"}:
                    return self._skip(item_id, "task_not_active", db)
            if task["phase"] != "ready":
                return self._skip(item_id, "task_not_started", db)
            policy = self._integrity(db, task, "outbound")
            native_schedule = json.loads(row["payload"])["action"] in {
                "schedule_message",
                "schedule_file",
            }
            if reason := dispatch_blocker(
                policy, task["name"], self.clock(), row["due_at"], native=native_schedule
            ):
                return self._skip(item_id, reason, db)
            if db.execute("SELECT value FROM meta WHERE key='global_stop'").fetchone()[0] != "0":
                return self._skip(item_id, "global_stop", db)
            payload = json.loads(row["payload"])
            account = db.execute(
                "SELECT * FROM accounts WHERE id=?", (row["account_id"],)
            ).fetchone()
            account = dict(account)
            account["automatic_actions"] = automatic_actions(account)
            if policy.get("aurax_r73") is True:
                from .r73_receipts import duplicate, scoped

                if not scoped(policy) or duplicate(db, task, payload, account["platform"], item_id):
                    return self._skip(item_id, "interaction_history_unresolved_or_published", db)
            if account["platform"] in {"facebook", "instagram", "tiktok"}:
                from .meta_browser import claim_blocker

                reason = claim_blocker(db, account, payload, item_id, now)
                if reason:
                    return self._skip(item_id, reason, db)
            if (
                account["mode"] == "live"
                and (
                    (
                        account["platform"] == "reddit"
                        and not automatic_action_allowed(account, payload["action"], policy)
                    )
                    or (
                        account["platform"] == "x"
                        and not automatic_action_allowed(account, payload["action"], policy)
                    )
                )
                and payload.get("execution_mode", "automatic") != "manual"
            ):
                return self._skip(item_id, "platform_policy_blocked", db)
            if payload.get("tiktok_target_evidence"):
                from .tiktok_targets import validate_target_evidence

                try:
                    validate_target_evidence(db, account, payload, task["id"], now)
                except BackendError:
                    return self._skip(item_id, "tiktok_video_evidence_invalid", db)
            if payload.get("opportunity_id"):
                from .planner import execution_mode

                source = db.execute(
                    "SELECT payload FROM opportunities WHERE id=?", (payload["opportunity_id"],)
                ).fetchone()
                if not source or execution_mode(dict(account), json.loads(source[0]))[
                    0
                ] != payload.get("execution_mode", "automatic"):
                    return self._skip(item_id, "target_cannot_send", db)
                content = json.loads(source[0])
                if content.get("expires_at") and now >= epoch(content["expires_at"]):
                    return self._skip(item_id, "delivery_window_elapsed", db)
            if account["disabled"]:
                return self._skip(item_id, "account_disabled", db)
            if account["status"] != "healthy" and not self._phone_account_ready(
                task["id"], account
            ):
                return self._skip(item_id, "account_unhealthy", db)
            from .account_blocks import active_block

            if active_block(db, account["id"], now):
                return self._skip(item_id, "account_outbound_blocked", db)
            if account["cooldown_until"] > now:
                return self._skip(item_id, "account_cooldown", db)
            if account["next_at"] > now or (
                policy.get("pacing_scope", "task") == "task" and task["next_at"] > now
            ):
                return self._skip(item_id, "pacing_wait", db)
            if (
                account["mode"] == "live"
                and payload.get("execution_mode", "automatic") == "automatic"
            ):
                if not self.live_enabled:
                    return self._skip(item_id, "live_writes_disabled", db)
                if not self.adapters.commissioned(account):
                    return self._skip(item_id, "backend_not_commissioned", db)
                if not backend_gate or backend_gate.get("allowed") is not True:
                    return self._skip(item_id, "backend_gate_blocked", db)
            if policy.get("aurax_r73") is True:
                from .r73_schedule import blocker as r73_window_blocker

                if wait := r73_window_blocker(db, task["id"], item_id, self.clock()):
                    return self._skip(item_id, wait, db)
            # Native schedules are submitted ahead of delivery; other actions are claimed when due.
            native = payload["action"] in {"schedule_message", "schedule_file"}
            if now < epoch(policy["starts_at"]) or (not native and row["due_at"] > now):
                return self._skip(item_id, "scheduled_time_pending", db)
            if (
                now >= epoch(policy["ends_at"])
                or (
                    late(policy, row["due_at"], now)
                    and not (row["phase"] == "starting" and policy.get("outbound_after_task_ids"))
                )
                or (native and row["due_at"] <= now)
            ):
                db.execute(
                    "UPDATE items SET status='missed',result=? WHERE id=?",
                    (canonical({"reason": "delivery_window_elapsed"}), item_id),
                )
                return None
            if policy.get("ordering_mode", "strict") == "independent_accounts":
                earlier = db.execute(
                    "SELECT id,status FROM items WHERE task_id=? AND account_id=? AND position<?",
                    (task["id"], account["id"], row["position"]),
                ).fetchall()
            else:
                earlier = db.execute(
                    "SELECT id,status FROM items WHERE task_id=? AND position<?",
                    (task["id"], row["position"]),
                ).fetchall()
            if is_rolling(policy):
                from .preflight_hold import held

                earlier = [
                    r for r in earlier if not (r["status"] == "not_attempted" and held(db, r["id"]))
                ]
            if any(r["status"] not in TERMINAL for r in earlier):
                return self._skip(item_id, "earlier_item_pending", db)
            target_key = digest([account["platform"], payload["target"].casefold()])
            user_key = digest([account["platform"], quotas.user_identifier(payload)])
            day = now - now % 86400
            mode = account["mode"]
            if backend_gate and "daily_remaining" in backend_gate:
                used = db.execute(
                    "SELECT count(*) FROM activity WHERE account_id=? AND started_at>=?",
                    (account["id"], day),
                ).fetchone()[0]
                if used >= int(backend_gate["daily_remaining"]):
                    return self._skip(item_id, "activity_limit", db)
            quota_reason = quotas.check_claim(
                db, account, task, payload, row["due_at"], now, item_id
            )
            if quota_reason:
                return self._skip(item_id, quota_reason, db)
            reason = telegram_blocker(db, task, payload, now)
            if reason:
                return self._skip(item_id, reason, db)
            from .interaction_intents import candidate_guard, claim_intent

            reason = candidate_guard(db, item_id, now)
            if not reason:
                reason = claim_intent(db, account, task, payload, item_id, now)
            if reason:
                return self._skip(item_id, reason, db)
            attempt = "attempt-" + uuid.uuid4().hex
            db.execute(
                "INSERT INTO attempts(id,item_id,account_id,task_id,target_key,user_key,mode,started_at) VALUES(?,?,?,?,?,?,?,?)",
                (attempt, item_id, account["id"], task["id"], target_key, user_key, mode, now),
            )
            db.execute(
                "UPDATE items SET status='executing',attempt_id=?,claimed_at=?,result='{}' WHERE id=?",
                (attempt, now, item_id),
            )
            db.execute(
                "UPDATE hf_candidates SET state='PUBLISHING',verification_started_at=COALESCE(verification_started_at,?) WHERE item_id=?",
                (now, item_id),
            )
            db.execute("UPDATE quota_reservations SET state='consumed' WHERE item_id=?", (item_id,))
            if is_rolling(policy):
                # One durable draw for this attempt, irrespective of polls, retries or restarts.
                account_gap = task_gap = interaction_delay(policy)
            else:
                account_gap = pacing_floor(policy, payload["action"], account["min_interval"])
                task_gap = pacing_floor(policy, payload["action"])
            db.execute(
                "UPDATE accounts SET next_at=? WHERE id=?", (now + account_gap, account["id"])
            )
            db.execute("UPDATE tasks SET next_at=? WHERE id=?", (now + task_gap, task["id"]))
            Store.audit(
                db, "attempt.claimed", {"item_id": item_id, "attempt_id": attempt}, task["id"], now
            )
            return {
                "item_id": item_id,
                "task_id": task["id"],
                "attempt_id": attempt,
                "payload": payload,
                "manifest_hash": task["manifest_hash"],
            }

    def _queue_pooled_task(self, task_id):
        runtime = self.store.one("SELECT value FROM meta WHERE key='execution_runtime'")
        if getattr(self.adapters.context, "job", None):
            return False
        explicit = False
        if task_id:
            task = self.store.one("SELECT policy,account_ids FROM tasks WHERE id=?", (task_id,))
            explicit = bool(
                task and json.loads(task["policy"]).get("execution_channel", "inherit") != "inherit"
            )
            if task and not explicit:
                accounts = json.loads(task["account_ids"])
                explicit = bool(
                    self.store.one(
                        "SELECT 1 FROM account_task_channels WHERE account_id IN ("
                        + ",".join("?" for _ in accounts)
                        + ") LIMIT 1",
                        tuple(accounts),
                    )
                )
        if not explicit and (not runtime or runtime["value"] != "pooled"):
            return False
        from .queue_store import JobQueue

        JobQueue(self).sync(task_id)
        return True

    def run_once(self, task_id=None):
        from .local_release_control import outbound_blocker

        with self.store.connect() as db:
            if reason := outbound_blocker(db):
                return {"processed": [], "waiting": reason}
        if self._queue_pooled_task(task_id):
            return {"processed": [], "queued": True}
        self.recover()
        if task_id:
            self.task(task_id)
        stopped = self.store.one("SELECT value FROM meta WHERE key='global_stop'")["value"] != "0"
        sql = "SELECT i.id,i.account_id,i.task_id,i.payload,i.due_at,t.name,t.policy,t.mode,t.next_at,t.state,t.phase FROM items i JOIN tasks t ON t.id=i.task_id WHERE i.status='not_attempted' AND t.state NOT IN ('cancelled','completed')"
        if not getattr(self.adapters.context, "job", None):
            sql += " AND COALESCE(json_extract(t.policy,'$.execution_channel'),'inherit')='inherit'"
            sql += " AND NOT EXISTS(SELECT 1 FROM account_task_channels ch WHERE ch.account_id=i.account_id)"
        params = ()
        if task_id:
            sql += " AND i.task_id=?"
            params = (task_id,)
        rows = self._dispatchable_rows(
            self.store.rows(sql + " ORDER BY due_at,i.position", params), stopped
        )
        groups = {}
        strict = {}
        for row in rows:
            if json.loads(row["policy"]).get("ordering_mode", "strict") == "strict":
                strict.setdefault(row["task_id"], []).append(row)
            else:
                groups.setdefault(row["account_id"], []).append(row)
        limits = self.execution_settings()
        processed = []
        with ThreadPoolExecutor(
            max_workers=limits["max_workers"], thread_name_prefix="account-sender"
        ) as executor:
            futures = [
                executor.submit(self._run_account_group, group, stopped, limits)
                for group in groups.values()
            ]
            futures.extend(
                executor.submit(self._run_strict_rows, group, stopped, limits)
                for group in strict.values()
            )
            for future in futures:
                processed.extend(future.result())
        with self.store.connect(write=True) as db:
            self._mark_completed(db)
        return {"processed": processed}

    def _run_strict_rows(self, rows, stopped, limits):
        processed = []
        for row in rows:
            processed.extend(self._run_account_group([row], stopped, limits))
        return processed

    def _dispatchable_rows(self, rows, stopped):
        """Keep local waits out of shared account lanes; claims recheck every gate."""
        ready = []
        for row in rows:
            policy = json.loads(row["policy"])
            payload = json.loads(row["payload"])
            now = self.clock()
            native = payload["action"] in {"schedule_message", "schedule_file"}
            reason = None
            if row["state"] != "active":
                reason = "task_not_active"
            elif (
                now >= epoch(policy["ends_at"])
                or late(policy, row["due_at"], now)
                or (native and row["due_at"] <= now)
            ):
                with self.store.connect(write=True) as db:
                    db.execute(
                        "UPDATE items SET status='missed',result=? WHERE id=? AND status='not_attempted'",
                        (canonical({"reason": "delivery_window_elapsed"}), row["id"]),
                    )
                continue
            elif row["phase"] != "ready":
                reason = "task_not_started"
            elif stopped:
                reason = "global_stop"
            elif (
                row["mode"] == "live"
                and payload.get("execution_mode", "automatic") != "manual"
                and not self.live_enabled
            ):
                reason = "live_writes_disabled"
            elif now < epoch(policy["starts_at"]) or (not native and row["due_at"] > now):
                reason = "scheduled_time_pending"
            elif wait_reason := dispatch_blocker(
                policy,
                row["name"] if "name" in row.keys() else "",
                now,
                row["due_at"],
                native=native,
            ):
                reason = wait_reason
            elif policy.get("pacing_scope", "task") == "task" and row["next_at"] > now:
                reason = "pacing_wait"
            else:
                account = self.account(row["account_id"])
                if account["disabled"]:
                    reason = "account_disabled"
                elif account["cooldown_until"] > now:
                    reason = "account_cooldown"
                elif account["next_at"] > now:
                    reason = "pacing_wait"
                else:
                    with self.store.connect() as db:
                        task = db.execute(
                            "SELECT * FROM tasks WHERE id=?", (row["task_id"],)
                        ).fetchone()
                        reason = telegram_blocker(db, task, payload, now)
                        if not reason and policy.get("aurax_r73") is True:
                            from .r73_schedule import blocker as r73_window_blocker

                            reason = r73_window_blocker(db, row["task_id"], row["id"], now)
            if reason:
                self._skip(row["id"], reason)
            else:
                ready.append(row)
        return ready

    def _run_account_group(self, rows, stopped, limits):
        rows = self._dispatchable_rows(rows, stopped)
        if not rows:
            return []
        try:
            account = self.account(rows[0]["account_id"])
            route = task_route(
                account,
                json.loads(rows[0]["payload"]),
                self._execution_method(rows[0]["task_id"]),
                self.adapters,
            )
            with self.lanes.acquire(rows[0]["account_id"], limits, resource=route.resource):
                return self._run_account_rows(rows, stopped)["processed"]
        except AccountBusy:
            for row in rows:
                self._skip(row["id"], "account_busy")
            return []

    def _run_account_rows(self, rows, stopped):
        processed = []
        checked = {}
        for row in rows:
            if row["state"] != "active":
                self._skip(row["id"], "task_not_active")
                continue
            if row["phase"] != "ready":
                self._skip(
                    row["id"],
                    "task_not_started",
                )
                continue
            if stopped:
                self._skip(row["id"], "global_stop")
                continue
            manual = json.loads(row["payload"]).get("execution_mode", "automatic") == "manual"
            if row["mode"] == "live" and not manual and not self.live_enabled:
                self._skip(row["id"], "live_writes_disabled")
                continue
            if (
                json.loads(row["policy"]).get("pacing_scope", "task") == "task"
                and row["next_at"] > self.clock()
            ):
                self._skip(row["id"], "pacing_wait")
                continue
            policy = json.loads(row["policy"])
            native = json.loads(row["payload"])["action"] in {"schedule_message", "schedule_file"}
            if (
                self.clock() >= epoch(policy["ends_at"])
                or late(policy, row["due_at"], self.clock())
                or (native and row["due_at"] <= self.clock())
            ):
                with self.store.connect(write=True) as db:
                    db.execute(
                        "UPDATE items SET status='missed',result=? WHERE id=? AND status='not_attempted'",
                        (canonical({"reason": "delivery_window_elapsed"}), row["id"]),
                    )
                continue
            if self.clock() < epoch(policy["starts_at"]) or (
                not native and row["due_at"] > self.clock()
            ):
                self._skip(row["id"], "scheduled_time_pending")
                continue
            try:
                with self.store.connect() as db:
                    task = db.execute(
                        "SELECT * FROM tasks WHERE id=?", (row["task_id"],)
                    ).fetchone()
                    self._integrity(db, task, "outbound")
                    reason = telegram_blocker(db, task, json.loads(row["payload"]), self.clock())
                    evidence_payload = json.loads(row["payload"])
                    if not reason and evidence_payload.get("tiktok_target_evidence"):
                        from .tiktok_targets import validate_target_evidence

                        try:
                            evidence_account = dict(
                                db.execute(
                                    "SELECT * FROM accounts WHERE id=?", (row["account_id"],)
                                ).fetchone()
                            )
                            validate_target_evidence(
                                db, evidence_account, evidence_payload, task["id"], self.clock()
                            )
                        except BackendError:
                            reason = "tiktok_video_evidence_invalid"
                if reason:
                    self._skip(row["id"], reason)
                    continue
            except Conflict as exc:
                self._skip(row["id"], getattr(exc, "reason", "preflight_or_claim_conflict"))
                processed.append({"item_id": row["id"], "status": "blocked", "reason": str(exc)})
                continue
            account = self.account(row["account_id"])
            if not manual and not self.adapters.commissioned(account):
                self._skip(row["id"], "backend_not_commissioned")
                continue
            if account["disabled"] or account["cooldown_until"] > self.clock():
                self._skip(
                    row["id"], "account_disabled" if account["disabled"] else "account_cooldown"
                )
                continue
            from .interaction_intents import intent_blocker

            with self.store.connect() as db:
                blocked = intent_blocker(db, account, task, json.loads(row["payload"]), row["id"])
            if blocked:
                self._skip(row["id"], blocked["reason"])
                processed.append({"item_id": row["id"], "status": "blocked", **blocked})
                continue
            from .target_checks import TargetChecks

            deferred = TargetChecks(
                self, account, "preflight", {"payload": json.loads(row["payload"])}
            ).read()
            if not manual and deferred:
                self._skip(row["id"], "backend_gate_blocked")
                continue
            if not manual and account["id"] not in checked:
                # A fresh read-only health check before a live claim; simulation needs one too.
                phone = getattr(self.adapters, "phone_social", None)
                if (
                    phone is not None
                    and account["id"] in phone.config.bindings
                    and (
                        self._execution_method(row["task_id"]) == "phone"
                        or route_for(account).transport == "phone"
                    )
                ):
                    phone.ensure_identity(account["id"], task_id=row["task_id"])
                checked[account["id"]] = (
                    self.check_account(account["id"], force=True, task_id=row["task_id"])
                    if self._execution_method(row["task_id"]) == "phone"
                    else self.check_account(account["id"], force=True)
                )
            if (
                not manual
                and checked[account["id"]]["connection_state"] != "healthy"
                and not self._phone_account_ready(row["task_id"], checked[account["id"]])
            ):
                self._skip(row["id"], "account_unhealthy")
                continue
            account = self.account(row["account_id"])
            if (
                account["connection_state"] != "healthy"
                and not self._phone_account_ready(row["task_id"], account)
            ) or account["cooldown_until"] > self.clock():
                self._skip(
                    row["id"],
                    "account_cooldown"
                    if account["cooldown_until"] > self.clock()
                    else "account_unhealthy",
                )
                continue
            try:
                gate = (
                    self.call(
                        account,
                        "preflight",
                        {"payload": json.loads(row["payload"])},
                        row["task_id"],
                    )
                    if account["mode"] == "live" and not manual
                    else None
                )
                if gate:
                    self.apply_cooldown(account["id"], gate)
                if gate and gate.get("allowed") is not True:
                    self._skip(row["id"], "backend_gate_blocked")
                    processed.append(
                        {
                            "item_id": row["id"],
                            "status": "blocked",
                            "reason": "原平台停止、冷却或限额尚未允许执行",
                        }
                    )
                    continue
                claim = self._claim(row["id"], gate)
            except Conflict as exc:
                self._skip(row["id"], "preflight_or_claim_conflict")
                processed.append({"item_id": row["id"], "status": "blocked", "reason": str(exc)})
                continue
            if not claim:
                continue
            account = self.account(row["account_id"])
            if manual or claim["payload"]["action"] == "manual_comment":
                result = {"status": "manual_attention", "reason": "manual_publication_required"}
            else:
                # Stop/pause can race a claim. Recheck before entering the adapter.
                current = self.task(claim["task_id"])
                stopped = (
                    self.store.one("SELECT value FROM meta WHERE key='global_stop'")["value"] != "0"
                )
                if stopped or current["state"] != "active":
                    result = {"status": "failed_known", "reason": "stopped_before_submission"}
                elif reason := dispatch_blocker(
                    current["policy"], current["name"], self.clock(), row["due_at"], native=native
                ):
                    result = {
                        "status": "failed_known",
                        "reason": reason,
                        "submission_started": False,
                    }
                else:
                    try:
                        result = self.call(account, "execute", claim, claim["task_id"])
                    except Conflict:
                        result = {"status": "unknown", "reason": "transport_outcome_unknown"}
            normalized = self.finish(claim, result)
            processed.append({"item_id": row["id"], **normalized})
        with self.store.connect(write=True) as db:
            self._mark_completed(db)
        return {"processed": processed}

    def _mark_completed(self, db, task_id=None):
        db.execute(
            "DELETE FROM quota_reservations WHERE state='reserved' AND item_id IN (SELECT id FROM items WHERE status IN ('cancelled','missed') AND attempt_id IS NULL)"
        )
        db.execute(
            "DELETE FROM content_contacts WHERE assignment_id IN (SELECT ca.id FROM campaign_assignments ca JOIN items i ON i.id=ca.item_id WHERE i.status IN ('cancelled','missed') AND i.attempt_id IS NULL)"
        )
        from .task_lifecycle import complete_batches

        complete_batches(db, self.clock(), task_id)
        db.execute(
            "UPDATE campaigns SET state='completed',updated_at=? WHERE state='materialized' AND EXISTS(SELECT 1 FROM tasks WHERE campaign_id=campaigns.id) AND NOT EXISTS(SELECT 1 FROM tasks WHERE campaign_id=campaigns.id AND state NOT IN ('completed','cancelled'))",
            (self.clock(),),
        )

    def finish(self, claim, result, *, _db=None, _allow_skipped_confirmation=False):
        status = result.get("status", "unknown")
        reference = result.get("external_reference")
        if status == "confirmed" and not (result.get("verified") and reference):
            status = "unknown"
        if status == "scheduled":
            ids = set(map(str, result.get("message_ids", [])))
            found = set(map(str, result.get("lookup_message_ids", [])))
            if not (
                reference
                and ids
                and ids <= found
                and all(result.get(k) is True for k in ("scheduled", "active", "verified"))
            ):
                status = "unknown"
        if status not in TERMINAL:
            status = "unknown"
        safe = {
            k: result[k]
            for k in (
                "verified",
                "confirmed_not_submitted",
                "scheduled",
                "active",
                "message_ids",
                "lookup_message_ids",
                "reason",
                "external_reference",
                "published_at",
                "scheduled_message_ids",
                "reconciliation_source",
                "reference_kind",
                "original_runtime_status",
                "publish_id",
                "reply_id",
                "post_ids",
                "comment_id",
                "native_id",
                "native_comment_id",
                "receipt_contract",
                "receipt_reader",
                "receipt_evidence_sha256",
                "x_public_parent_id",
                "x_public_observed_at",
                "message_id",
                "conversation_id",
                "recipient_id",
                "interaction_channel",
                "tiktok_receipt_binding",
                "platform_status",
            )
            + FIELDS
            + BLOCK_FIELDS
            if k in result
        }
        safe["status"] = status
        now = self.clock()
        if "published_at" in safe:
            safe["published_at"] = publication_time(safe["published_at"], now)
        with (
            contextlib.nullcontext(_db) if _db is not None else self.store.connect(write=True)
        ) as db:
            row = db.execute(
                "SELECT * FROM items WHERE id=? AND attempt_id=?",
                (claim["item_id"], claim["attempt_id"]),
            ).fetchone()
            if not row:
                raise Conflict("执行所有者不匹配")
            previous = json.loads(row["result"])
            if row["status"] not in {"executing", "unknown"}:
                # A user-skipped unknown may later receive an independently
                # verified platform receipt. Only the Meta receipt validator
                # enables this transition; the original attempt is never replayed.
                if not (
                    _allow_skipped_confirmation
                    and row["status"] == "cancelled"
                    and previous.get("reason") == "UserSkippedUnknownSubmission"
                    and status == "confirmed"
                ):
                    return previous
            for key in FIELDS:
                if key not in safe and key in previous:
                    safe[key] = previous[key]
            if not reference and row["external_reference"]:
                reference = row["external_reference"]
                safe["external_reference"] = reference
            from .r73_receipts import delivery_state, task_scope

            if task_scope(db, row["task_id"]):
                delivery_state(row, safe, result, previous)
            db.execute(
                "UPDATE items SET status=?,external_reference=?,result=? WHERE id=?",
                (status, reference, canonical(safe), claim["item_id"]),
            )
            db.execute(
                "UPDATE attempts SET outcome=?,finished_at=? WHERE id=?",
                (status, now, claim["attempt_id"]),
            )
            if status == "confirmed":
                record_publication(db, claim["item_id"], safe, now)
            if result.get("rate_limited") or result.get("risk_warning"):
                cooldown = now + max(1, int(result.get("retry_after_seconds") or 3600))
                db.execute(
                    "UPDATE accounts SET cooldown_until=max(cooldown_until,?) WHERE id=?",
                    (cooldown, row["account_id"]),
                )
                if result.get("risk_warning"):
                    db.execute("UPDATE accounts SET disabled=1 WHERE id=?", (row["account_id"],))
                Store.audit(
                    db,
                    "account.cooldown",
                    {"account_id": row["account_id"], "until": cooldown},
                    claim["task_id"],
                    now,
                )
            Store.audit(
                db,
                "attempt." + status,
                {
                    "item_id": claim["item_id"],
                    "external_reference": reference,
                    **{
                        k: safe[k]
                        for k in (
                            "reason",
                            "execution_step",
                            "submission_started",
                            "exception_type",
                        )
                        if k in safe
                    },
                },
                claim["task_id"],
                now,
            )
            channel = db.execute(
                "SELECT j.id,c.channel,c.generation FROM execution_jobs j JOIN task_channel_claims c ON c.job_id=j.id WHERE j.kind='send' AND j.reference_id=?",
                (claim["item_id"],),
            ).fetchone()
            if channel:
                Store.audit(
                    db,
                    "execution.channel_result",
                    {
                        **dict(channel),
                        "item_id": claim["item_id"],
                        "stage": "receipt",
                        "status": status,
                        "verified": safe.get("verified") is True,
                    },
                    claim["task_id"],
                    now,
                )
            from .content_origins import sync_content_origins

            sync_content_origins(db, now, item_id=claim["item_id"])
            self._mark_completed(db, claim["task_id"])
        return safe

    def reconcile(
        self,
        item_id,
        *,
        read_scan_rpc_limit=None,
        phone_receipt_lookup=False,
        resume_phone_receipt=False,
        x_public_reader_id=None,
        _r73=False,
    ):
        row = self.store.one("SELECT * FROM items WHERE id=?", (item_id,))
        if not row:
            raise NotFound("执行项不存在")
        if row["status"] == "confirmed" and self._execution_method(row["task_id"]) == "phone":
            service = getattr(self.adapters, "phone_social", None)
            if service and self.account(row["account_id"])["platform"] in {
                "instagram",
                "facebook",
                "x",
            }:
                return service.read_confirmed_comment_id(row)
        if row["status"] not in {"unknown", "scheduled"}:
            raise Conflict("只有未知结果或平台排期需要核对")
        if not _r73 and "r73_receipt" in json.loads(row["result"]):
            from .r73_receipts import reconcile_once

            return reconcile_once(self, item_id)
        payload = {
            "item_id": item_id,
            "task_id": row["task_id"],
            "attempt_id": row["attempt_id"],
            "attempt_started_at": row["claimed_at"],
            "payload": json.loads(row["payload"]),
            "external_reference": row["external_reference"],
            "result": json.loads(row["result"]),
        }
        account = self.account(row["account_id"])
        if x_public_reader_id:
            task = self.store.one("SELECT mode FROM tasks WHERE id=?", (row["task_id"],))
            if (
                not isinstance(x_public_reader_id, str)
                or len(x_public_reader_id) > 128
                or not task
                or task["mode"] != "live"
                or row["status"] != "unknown"
                or account.get("mode") != "live"
                or account.get("platform") != "x"
                or self._execution_method(row["task_id"]) != "browser"
            ):
                raise Conflict("XPublicReceiptScopeInvalid")
        if (
            account["platform"] in {"telegram", "discord", "tiktok"}
            and account["cooldown_until"] > self.clock()
        ):
            raise Conflict("账号仍在冷却，请稍后核对")
        if resume_phone_receipt:
            if not phone_receipt_lookup:
                raise Conflict("ExplicitPhoneReceiptReadRequired")
            service = getattr(self.adapters, "phone_social", None)
            if service and self._execution_method(row["task_id"]) == "phone":
                from .retired_phone import resume

                resume(service, item_id)
        if phone_receipt_lookup:
            payload["allow_receipt_lookup"] = True
        if read_scan_rpc_limit is not None:
            payload["read_scan_rpc_limit"] = read_scan_rpc_limit
        result = self.call(account, "verify", payload, row["task_id"])
        from .telegram_reading import read_diagnostics

        reads = read_diagnostics(result)
        self.apply_cooldown(account["id"], result)
        if (
            x_public_reader_id
            and result.get("verified") is not True
            and result.get("reason") == "XReceiptParentNotVerified"
            and not result.get("rate_limited")
            and not result.get("risk_warning")
        ):
            latest_account = self.account(account["id"])
            if (
                not latest_account.get("disabled")
                and not latest_account.get("outbound_block")
                and latest_account.get("status") == "healthy"
                and latest_account.get("connection_state") == "healthy"
                and (latest_account.get("health") or {}).get("identity_verified") is True
                and (latest_account.get("cooldown_until") or 0) <= self.clock()
                and latest_account.get("owned_target_url") == account.get("owned_target_url")
            ):
                from .x_public_receipt import observe

                public_proof = observe(self, row, payload, latest_account, x_public_reader_id)
                if public_proof:
                    result = {k: v for k, v in result.items() if k != "reason"}
                    result.update(public_proof)
        if not result.get("verified"):
            if _r73 and account["platform"] == "x":
                for key in (
                    "receipt_api_issue",
                    "r73_page_visible",
                    "x_reply_parent_conflict",
                    "risk_warning",
                    "rate_limited",
                    "account_block_reason",
                    "identity_mismatch",
                ):
                    if result.get(key):
                        reads[key] = result[key]
            if account["platform"] == "tiktok":
                progress = {
                    k: result[k]
                    for k in (
                        "publish_id",
                        "reply_id",
                        "post_ids",
                        "comment_id",
                        "tiktok_receipt_binding",
                        "platform_status",
                        "reason",
                    )
                    if k in result
                }
                with self.store.connect(write=True) as db:
                    db.execute(
                        "UPDATE items SET result=? WHERE id=? AND status='unknown'",
                        (canonical({**json.loads(row["result"]), **progress}), item_id),
                    )
                return {"status": row["status"], **progress}
            return {
                "status": row["status"],
                "reason": safe_code(result.get("reason"), "not_conclusively_verified"),
                **reads,
            }
        # Reconciliation never turns an item back into a retryable state.
        with self.store.connect(write=True) as db:
            db.execute(
                "UPDATE items SET status='unknown' WHERE id=? AND status='scheduled'", (item_id,)
            )
        return {**self.finish(payload, result), **reads}

    def collect_feedback(self, item_id, *, read_scan_rpc_limit=None):
        row = self.store.one("SELECT account_id FROM items WHERE id=?", (item_id,))
        if not row:
            raise Conflict("回复采集需要已核验的发布结果")
        account = self.account(row["account_id"])
        with self.lanes.acquire(
            account["id"], resource=route_for(account, {}).resource
        ) as lane_owner:
            return self._collect_feedback_locked(
                item_id, read_scan_rpc_limit=read_scan_rpc_limit, lane_owner=lane_owner
            )

    def _collect_feedback_locked(self, item_id, *, read_scan_rpc_limit=None, lane_owner=None):
        row = self.store.one("SELECT * FROM items WHERE id=?", (item_id,))
        if not row or row["status"] != "confirmed":
            raise Conflict("回复采集需要已核验的发布结果")
        account = self.account(row["account_id"])
        if account["mode"] != "live" or account["platform"] != "telegram":
            raise Conflict("当前回复采集仅接入真实 Telegram 互动")
        if account["cooldown_until"] > self.clock():
            raise Conflict("账号仍在冷却，请稍后采集回复")
        check = self.store.one("SELECT * FROM feedback_checks WHERE item_id=?", (item_id,))
        statistics = Statistics(self.store, clock=self.clock)
        binding = self.store.one(
            "SELECT * FROM telegram_read_cursors WHERE account_id=? AND identity_key='feedback' AND scope_key=?",
            (account["id"], item_id),
        )
        binding_value = json.loads(binding["cursor"]) if binding else None
        if binding_value and binding_value["identity_hash"] != account.get("identity_hash"):
            raise Conflict("TelegramFeedbackIdentityChanged")
        try:
            result = self.call(
                account,
                "feedback",
                {
                    "item_id": item_id,
                    "payload": json.loads(row["payload"]),
                    "result": json.loads(row["result"]),
                    "feedback_cursor": binding_value["cursor"] if binding_value else 0,
                    **({"read_peer_id": binding_value["peer_id"]} if binding_value else {}),
                    **(
                        {"read_scan_rpc_limit": read_scan_rpc_limit}
                        if read_scan_rpc_limit is not None
                        else {}
                    ),
                },
                row["task_id"],
            )
            self.apply_cooldown(account["id"], result)
            if result.get("verified") is not True:
                statistics.mark_feedback(
                    item_id,
                    self.clock(),
                    "failed",
                    error_code=result.get("reason", "feedback_unverified"),
                )
                return {
                    "item_id": item_id,
                    "status": "failed",
                    "reason": safe_code(result.get("reason"), "feedback_unverified"),
                    **read_diagnostics(result),
                }
            if "read_identity_verified" in result and (
                result.get("read_identity_verified") is not True
                or (
                    account.get("identity_hash")
                    and result.get("read_identity_hash") != account["identity_hash"]
                )
            ):
                raise Conflict("TelegramFeedbackIdentityChanged")
            count = statistics.save_feedback_page(
                item_id,
                result,
                expected_cursor=check["last_message_id"] if check else 0,
                expected_identity=account.get("identity_hash"),
                expected_binding=binding,
                lane_owner=lane_owner,
            )
            return {
                "item_id": item_id,
                "status": result["feedback_status"],
                "new_replies": count,
                "read_rpc_used": result.get("read_rpc_used"),
                "read_complete": result.get(
                    "read_complete", result["feedback_status"] == "complete"
                ),
                **({"reason": safe_code(result["reason"])} if result.get("reason") else {}),
            }
        except Exception as exc:
            statistics.mark_feedback(
                item_id,
                self.clock(),
                "failed",
                error_code=getattr(exc, "safe_code", type(exc).__name__),
            )
            raise

    def collect_statistics(self, *, max_items=100):
        """Resume fair read-only rounds; persist completion only after every page."""
        if (
            not isinstance(max_items, int)
            or isinstance(max_items, bool)
            or not 1 <= max_items <= 1000
        ):
            raise ValueError("InvalidStatisticsReadLimit")
        now = self.clock()
        local = datetime.fromtimestamp(now, ZONE)
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        slot = midnight + max(h for h in (0, 3, 6, 9, 12, 15, 18, 20, 21) if h <= local.hour) * 3600
        from .statistics_retries import (
            claim_round,
            finish_round,
            pending_until,
            round_pending,
            settle_read,
        )
        from .telegram_reading import read_diagnostics

        owner = uuid.uuid4().hex
        idle = claim_round(self.store, slot, owner, self.clock)
        if idle is not None:
            return idle
        processed, seen, calls, rpc_used = [], set(), {}, {}
        try:
            pending = round_pending(self.store, slot, now)
            for entry in pending:
                if len(processed) >= max_items:
                    break
                item_id, account_id = entry["item_id"], entry["account_id"]
                if item_id in seen:
                    continue
                seen.add(item_id)
                with self.store.connect() as db:
                    retry_at = max(
                        pending_until(db, item_id), pending_until(db, "account:" + account_id)
                    )
                if retry_at > self.clock():
                    continue
                account = self.account(account_id)
                policy = self.telegram_read_policy(account_id)["policy"]
                if calls.get(account_id, 0) >= policy["groups_per_scan"]:
                    continue
                used = rpc_used.get(account_id, 0)
                if used is None or used >= policy["scan_rpc_limit"]:
                    continue
                if account["disabled"] or account["cooldown_until"] > self.clock():
                    with self.store.connect(write=True) as db:
                        db.execute(
                            "UPDATE telegram_statistics_progress SET retry_at=? WHERE item_id=? AND complete=0",
                            (max(account["cooldown_until"], self.clock() + 60), item_id),
                        )
                    continue
                result, completed, verification = None, False, {}
                try:
                    if (
                        entry["status"] in {"scheduled", "unknown"}
                        and entry["due_at"] <= self.clock()
                    ):
                        verification = self.reconcile(
                            item_id, read_scan_rpc_limit=policy["scan_rpc_limit"] - used
                        )
                        amount = verification.get("read_rpc_used")
                        if not isinstance(amount, int) or isinstance(amount, bool) or amount < 0:
                            result = {
                                "item_id": item_id,
                                "status": "pending_verification",
                                "read_rpc_used": None,
                                "reason": verification.get("reason", "pending_verification"),
                                **read_diagnostics(verification),
                            }
                        else:
                            used += amount
                            rpc_used[account_id] = used
                    current = self.store.one("SELECT status FROM items WHERE id=?", (item_id,))
                    if (
                        result is None
                        and used < policy["scan_rpc_limit"]
                        and current
                        and current["status"] == "confirmed"
                    ):
                        result = self.collect_feedback(
                            item_id, read_scan_rpc_limit=policy["scan_rpc_limit"] - used
                        )
                        completed = (
                            result["status"] == "complete"
                            and result.get("read_complete") is not False
                        )
                    elif result is None:
                        result = {
                            "item_id": item_id,
                            "status": "pending_verification",
                            "read_rpc_used": 0,
                            "reason": verification.get("reason", "pending_verification"),
                            **read_diagnostics(verification),
                        }
                        result["read_rpc_used"] = 0  # Verification was already charged above.
                except Exception as exc:
                    result = {
                        "item_id": item_id,
                        "status": "unavailable",
                        "reason": safe_code(getattr(exc, "safe_code", type(exc).__name__)),
                    }
                calls[account_id] = calls.get(account_id, 0) + 1
                amount = result.get("read_rpc_used")
                rpc_used[account_id] = (
                    used + amount
                    if isinstance(amount, int) and not isinstance(amount, bool) and amount >= 0
                    else None
                )
                processed.append(result)
                with self.store.connect(write=True) as db:
                    lease = db.execute(
                        "SELECT owner FROM telegram_statistics_rounds WHERE slot=?", (slot,)
                    ).fetchone()
                    if not lease or lease[0] != owner:
                        break
                    retry_at = settle_read(db, item_id, result, completed, self.clock())
                    if "BudgetExhausted" in result.get("reason", ""):
                        settle_read(db, "account:" + account_id, result, False, self.clock())
                    db.execute(
                        "UPDATE telegram_statistics_progress SET complete=?,retry_at=? WHERE item_id=? AND slot<=? AND complete=0",
                        (
                            int(completed),
                            retry_at,
                            item_id,
                            slot,
                        ),
                    )
                    db.execute(
                        "UPDATE telegram_statistics_rounds SET lease_until=?,next_position=next_position+1 WHERE slot=? AND owner=?",
                        (self.clock() + 600, slot, owner),
                    )
            done = finish_round(self.store, slot, owner)
            return {
                "processed": processed,
                "complete": done,
                "slot": slot,
                "read_rpc_used_by_account": rpc_used,
            }
        finally:
            with self.store.connect(write=True) as db:
                db.execute(
                    "UPDATE telegram_statistics_rounds SET owner=NULL,lease_until=0 WHERE slot=? AND owner=?",
                    (slot, owner),
                )

    def manual_outcome(self, item_id, value):
        row = self.store.one("SELECT * FROM items WHERE id=?", (item_id,))
        if not row or row["status"] != "manual_attention":
            raise Conflict("该项目不在人工处理状态")
        payload = json.loads(row["payload"])
        if payload["action"] != "manual_comment" and payload.get("execution_mode") != "manual":
            raise Conflict("该动作不支持人工登记")
        hosts = {
            "instagram": {"www.instagram.com", "instagram.com"},
            "x": {"x.com", "twitter.com", "www.x.com", "www.twitter.com"},
            "reddit": {"www.reddit.com", "reddit.com", "old.reddit.com"},
            "telegram": {"t.me"},
            "discord": {"discord.com"},
            "tiktok": {"www.tiktok.com", "tiktok.com"},
        }
        reference = urlparse(value.external_reference)
        exact = value.observed_text == payload["text"]
        status = (
            "confirmed"
            if exact
            and value.verified
            and reference.scheme == "https"
            and reference.hostname in hosts[payload["platform"]]
            else "unknown"
        )
        result = {
            "status": status,
            "verified": status == "confirmed",
            "external_reference": value.external_reference,
            "reason": "manual_result_recorded",
        }
        with self.store.connect(write=True) as db:
            db.execute(
                "UPDATE items SET status=?,external_reference=?,result=? WHERE id=?",
                (status, value.external_reference, canonical(result), item_id),
            )
            db.execute(
                "UPDATE attempts SET outcome=?,finished_at=? WHERE id=?",
                (status, self.clock(), row["attempt_id"]),
            )
            Store.audit(
                db,
                "manual.outcome",
                {"item_id": item_id, "exact_text": exact, "status": status},
                row["task_id"],
                self.clock(),
            )
            self._mark_completed(db, row["task_id"])
        return result

    def candidate(self, task_id, value: CandidateInput, *, _db=None):
        task = self.task(task_id)
        if value.account_id not in task["account_ids"]:
            raise Conflict("候选账号超出任务范围")
        p = task["policy"]
        snapshot = next(
            (a for a in (task.get("account_snapshot") or []) if a.get("id") == value.account_id),
            None,
        )
        platform = snapshot.get("platform") if snapshot else None
        if not platform:
            platform = self.account(value.account_id)["platform"]
        # Keep the existing treatment of the literal "non-adult" annotation for
        # task-specific keyword policies; the original candidate text is retained.
        content = (
            value.title + " " + NON_ADULT.sub("", value.text) + " " + value.target
        ).casefold()
        reasons = []
        if RISK.search(content):
            reasons.append("blocked_category")
        if not value.is_public:
            reasons.append("not_public")
        if value.confidence < p["min_confidence"]:
            reasons.append("low_confidence")
        if value.language not in p["languages"]:
            reasons.append("language")
        if value.members < p["min_members"] or value.activity < p["min_activity"]:
            reasons.append("size_or_activity")
        if any(k.casefold() not in content for k in p["required_keywords"]):
            reasons.append("required_keywords")
        if any(k.casefold() in content for k in p["blocked_keywords"]):
            reasons.append("blocked_keywords")
        if p["queries"] and not any(
            any(w in content for w in q.casefold().split()) for q in p["queries"]
        ):
            reasons.append("unrelated_topic")
        if not target_allowed(platform, value.target, p["target_allowlist"]):
            reasons.append("target_boundary")
        decision = "rejected" if reasons else "qualified"
        with (
            contextlib.nullcontext(_db) if _db is not None else self.store.connect(write=True)
        ) as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            self._integrity(db, row, "discovery_join")
            if row["state"] in {"paused", "cancelled", "completed"}:
                raise Conflict("任务已暂停或结束")
            target_predicate = (
                "lower(target)=lower(?)"
                if platform == "telegram" and telegram_public_handle(value.target)
                else "target=?"
            )
            existing = db.execute(
                "SELECT * FROM candidates WHERE task_id=? AND account_id=? AND "
                + target_predicate
                + " ORDER BY CASE WHEN state='not_attempted' THEN 1 ELSE 0 END,id LIMIT 1",
                (task_id, value.account_id, value.target),
            ).fetchone()
            if existing and existing["target"] != value.target:
                # Preserve the first spelling and identity; never create another
                # candidate or join attempt merely because Telegram changed case.
                value = value.model_copy(update={"target": existing["target"]})
            payload = canonical(value.model_dump())
            if existing:
                if existing["payload"] == payload:
                    return {
                        "decision": existing["decision"],
                        "reasons": json.loads(existing["reasons"]),
                    }
                if row["manifest_hash"] or existing["state"] != "not_attempted":
                    raise Conflict("已冻结清单或已尝试入群的候选不可更正")
                if db.execute(
                    "SELECT 1 FROM join_attempts WHERE candidate_id=?", (existing["id"],)
                ).fetchone():
                    raise Conflict("已尝试入群的候选不可更正")
                db.execute(
                    "UPDATE candidates SET payload=?,decision=?,reasons=? WHERE id=?",
                    (payload, decision, canonical(reasons), existing["id"]),
                )
                Store.audit(
                    db,
                    "candidate.corrected",
                    {
                        "candidate_id": existing["id"],
                        "before_hash": digest(json.loads(existing["payload"])),
                        "after_hash": digest(value.model_dump()),
                        "decision": decision,
                        "reasons": reasons,
                    },
                    task_id,
                    self.clock(),
                )
                return {"decision": decision, "reasons": reasons}
            if (
                db.execute(
                    "SELECT count(*) FROM candidates WHERE task_id=?", (task_id,)
                ).fetchone()[0]
                >= p["max_candidates"]
            ):
                raise Conflict("已达到候选上限")
            db.execute(
                "INSERT OR IGNORE INTO candidates(id,task_id,account_id,target,payload,decision,reasons) VALUES(?,?,?,?,?,?,?)",
                (
                    "candidate-" + uuid.uuid4().hex[:12],
                    task_id,
                    value.account_id,
                    value.target,
                    payload,
                    decision,
                    canonical(reasons),
                ),
            )
            Store.audit(
                db,
                "candidate." + decision,
                {"target": value.target, "reasons": reasons},
                task_id,
                self.clock(),
            )
        return {"decision": decision, "reasons": reasons}

    def search_x_content(
        self, account_id, query, *, lookback_hours=12, timeout_seconds=30, max_results=100
    ):
        from .x_reading import search

        return search(
            self,
            account_id,
            query,
            lookback_hours=lookback_hours,
            timeout_seconds=timeout_seconds,
            max_results=max_results,
        )

    def discover(self, task_id, account_id):
        task = self.task(task_id)
        if account_id not in task["account_ids"]:
            raise Conflict("账号不在任务内")
        account = self.account(account_id)
        if "discover" not in CAPABILITIES[account["platform"]]:
            raise Conflict("该平台请通过候选录入接入")
        if task["policy"].get("promotion_track") == "realtime":
            now = self.clock()
            opening = next_publish_at(now, task["policy"], task["name"])
            if opening > now:
                return {
                    "decisions": [],
                    "read_state": "waiting",
                    "reason": "aurax_realtime_discovery_window",
                    "retry_at": opening,
                    "read_complete": False,
                }
        if account["platform"] == "x" and account["mode"] == "live":
            if task["state"] in {"paused", "cancelled", "completed"}:
                raise Conflict("任务已暂停或结束")
            if not task["policy"]["queries"]:
                raise Conflict("XSearchQueryRequired")
            return self.search_x_content(
                account_id,
                task["policy"]["queries"][0],
                lookback_hours=AURAX_RULES["tracks"][task["policy"]["promotion_track"]][
                    "lookback_hours"
                ]
                if task["policy"].get("promotion_track")
                else 12,
                max_results=min(100, task["policy"]["max_candidates"]),
            )
        from .health_checks import probe_revision
        from .telegram_reading import read_diagnostics

        with self.lanes.acquire(account_id, resource=route_for(account, {}).resource) as lane_owner:
            account, task = self.account(account_id), self.task(task_id)
            with self.store.connect() as db:
                row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                self._integrity(db, row, "discovery_join")
                if row["state"] in {"paused", "cancelled", "completed"}:
                    raise Conflict("任务已暂停或结束")
            revision = probe_revision(account, self.store.path)
            identity_key = digest([account_id, account.get("identity_hash"), revision])
            scope = digest(["telegram_discovery_v1", task_id, task["policy"]])
            previous = (
                self.store.one(
                    "SELECT * FROM telegram_read_cursors WHERE account_id=? AND identity_key=? AND scope_key=?",
                    (account_id, identity_key, scope),
                )
                if account["platform"] == "telegram"
                else None
            )
            if previous is None and account["platform"] == "telegram":
                old = self.store.one(
                    "SELECT cursor FROM telegram_read_cursors WHERE account_id=? AND scope_key=? ORDER BY updated_at DESC LIMIT 1",
                    (account_id, scope),
                )
                if old and not json.loads(old["cursor"]).get("complete", False):
                    return {
                        "decisions": [],
                        "read_complete": False,
                        "read_page_complete": False,
                        "read_state": "scope_changed",
                        "reason": "TelegramDiscoveryScopeChanged",
                        "source_note": "连接或身份已变化；旧扫描保留。请创建新任务重新扫描群目录。",
                    }
            if len(task["candidates"]) >= task["policy"]["max_candidates"]:
                return {
                    "decisions": [],
                    "read_complete": False,
                    "read_state": "candidate_limit",
                    "source_note": "已达到任务候选上限；后续目录尚未扫描。",
                }
            payload = {"policy": task["policy"]}
            if previous:
                payload["read_cursor"] = json.loads(previous["cursor"])
            result = self.call(account, "discover", payload, task_id)
            values = [
                CandidateInput(**{**value, "account_id": account_id})
                for value in result.get("candidates", [])
            ]
            if len(values) > task["policy"]["max_candidates"]:
                raise Conflict("DiscoveryPageTooLarge")
            live_telegram = account["mode"] == "live" and account["platform"] == "telegram"
            if live_telegram and "read_identity_verified" in result:
                if result.get("read_identity_verified") is not True or (
                    account.get("identity_hash")
                    and result.get("read_identity_hash") != account["identity_hash"]
                ):
                    raise Conflict("TelegramReadIdentityChanged")
                if result.get("read_page_complete") is not True:
                    return {
                        "decisions": [],
                        "source_note": result.get("source_note", ""),
                        **read_diagnostics(result),
                    }
                if not isinstance(result.get("read_cursor_next"), dict):
                    raise Conflict("TelegramReadCursorUnavailable")
            with self.store.connect(write=True) as db:
                lane = db.execute(
                    "SELECT owner,expires_at FROM account_lanes WHERE account_id=?", (account_id,)
                ).fetchone()
                if not lane or lane["owner"] != lane_owner or lane["expires_at"] <= time.time():
                    raise Conflict("TelegramReadLaneLost")
                current = dict(
                    db.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
                )
                current_task = db.execute(
                    "SELECT policy FROM tasks WHERE id=?", (task_id,)
                ).fetchone()
                if (
                    current["identity_hash"] != account.get("identity_hash")
                    or probe_revision(current, self.store.path) != revision
                    or json.loads(current_task[0]) != task["policy"]
                ):
                    raise Conflict("TelegramReadScopeChanged")
                if account["platform"] == "telegram":
                    old = db.execute(
                        "SELECT revision FROM telegram_read_cursors WHERE account_id=? AND identity_key=? AND scope_key=?",
                        (account_id, identity_key, scope),
                    ).fetchone()
                    if (old[0] if old else None) != (previous["revision"] if previous else None):
                        raise Conflict("TelegramReadCursorChanged")
                decisions = [self.candidate(task_id, value, _db=db) for value in values]
                if result.get("read_cursor_next") is not None and account["platform"] == "telegram":
                    db.execute(
                        "INSERT INTO telegram_read_cursors VALUES(?,?,?,?,1,?) ON CONFLICT(account_id,identity_key,scope_key) DO UPDATE SET cursor=excluded.cursor,revision=telegram_read_cursors.revision+1,updated_at=excluded.updated_at",
                        (
                            account_id,
                            identity_key,
                            scope,
                            canonical(result["read_cursor_next"]),
                            self.clock(),
                        ),
                    )
            return {
                "decisions": decisions,
                "source_note": result.get("source_note", ""),
                **read_diagnostics(result),
            }

    def run_joins(self, task_id):
        from .local_release_control import outbound_blocker

        with self.store.connect() as db:
            if reason := outbound_blocker(db):
                return {"processed": [], "waiting": reason}
        task = self.task(task_id)
        if self._queue_pooled_task(task_id):
            return {"processed": [], "queued": True}
        processed = []
        if not task["policy"]["max_joins"]:
            return {"processed": processed}
        for account_id in task["account_ids"]:
            task = self.task(task_id)
            # Future windows, cooldowns and completed candidates need no account lane.
            pending = [
                c
                for c in task["candidates"]
                if c["account_id"] == account_id and c["state"] == "not_attempted"
            ]
            account = self.account(account_id)
            if account["platform"] != "telegram":
                continue
            eligible = False
            for candidate in pending:
                reason = self._join_blocker(task, candidate, account)
                if reason:
                    self._skip(candidate["id"], reason, candidate=True)
                else:
                    eligible = True
            if not eligible:
                continue
            try:
                with self.lanes.acquire(account_id, self.execution_settings()):
                    processed.extend(self._run_joins(task_id, account_id)["processed"])
            except AccountBusy:
                continue
        return {"processed": processed}

    def _join_blocker(self, task, candidate, account):
        if candidate["decision"] != "qualified":
            return "candidate_rejected"
        if task["state"] != "active":
            return "task_not_active"
        if task["phase"] not in {"discovered", "starting", "ready"}:
            return "task_not_started"
        if self.store.one("SELECT value FROM meta WHERE key='global_stop'")["value"] != "0":
            return "global_stop"
        if account["mode"] == "live" and not self.live_enabled:
            return "live_writes_disabled"
        if not self.adapters.commissioned(account):
            return "backend_not_commissioned"
        now = self.clock()
        if now >= epoch(task["policy"]["ends_at"]):
            return "delivery_window_elapsed"
        if now < epoch(task["policy"]["starts_at"]):
            return "scheduled_time_pending"
        if account["disabled"]:
            return "account_disabled"
        if account["cooldown_until"] > now:
            return "account_cooldown"
        if account["next_at"] > now or task["next_at"] > now:
            return "pacing_wait"
        return None

    def _run_joins(self, task_id, account_id, candidate_id=None):
        self.recover()
        task = self.task(task_id)
        processed = []
        if not task["policy"]["max_joins"]:
            return {"processed": []}
        for candidate in task["candidates"]:
            if candidate_id and candidate["id"] != candidate_id:
                continue
            if candidate["account_id"] != account_id:
                continue
            if candidate["state"] != "not_attempted":
                continue
            if candidate["decision"] != "qualified":
                self._skip(candidate["id"], "candidate_rejected", candidate=True)
                continue
            account = self.account(candidate["account_id"])
            if account["platform"] != "telegram":
                continue
            if account["mode"] == "live" and not self.live_enabled:
                self._skip(candidate["id"], "live_writes_disabled", candidate=True)
                continue
            if not self.adapters.commissioned(account):
                self._skip(candidate["id"], "backend_not_commissioned", candidate=True)
                continue
            if task["state"] != "active":
                self._skip(candidate["id"], "task_not_active", candidate=True)
                continue
            if self.store.one("SELECT value FROM meta WHERE key='global_stop'")["value"] != "0":
                self._skip(candidate["id"], "global_stop", candidate=True)
                continue
            if (
                not epoch(task["policy"]["starts_at"])
                <= self.clock()
                < epoch(task["policy"]["ends_at"])
            ):
                self._skip(
                    candidate["id"],
                    "scheduled_time_pending"
                    if self.clock() < epoch(task["policy"]["starts_at"])
                    else "delivery_window_elapsed",
                    candidate=True,
                )
                continue
            with self.store.connect() as db:
                row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                self._integrity(db, row, "discovery_join")
            # Avoid an unnecessary live identity check while this task is waiting
            # for its persisted per-account interval or platform cooldown.
            if (
                account["next_at"] > self.clock()
                or task["next_at"] > self.clock()
                or account["cooldown_until"] > self.clock()
            ):
                self._skip(
                    candidate["id"],
                    "account_cooldown"
                    if account["cooldown_until"] > self.clock()
                    else "pacing_wait",
                    candidate=True,
                )
                continue
            phone = getattr(self.adapters, "phone_social", None)
            if phone is not None and account["id"] in phone.config.bindings:
                phone.ensure_identity(account["id"], task_id=task_id)
            probe = self.check_account(account["id"], force=True)
            if probe["connection_state"] != "healthy":
                self._skip(candidate["id"], "account_unhealthy", candidate=True)
                continue
            now = self.clock()
            with self.store.connect(write=True) as db:
                row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                policy = self._integrity(db, row, "discovery_join")
                a = db.execute("SELECT * FROM accounts WHERE id=?", (account["id"],)).fetchone()
                c = db.execute("SELECT * FROM candidates WHERE id=?", (candidate["id"],)).fetchone()
                from .health_checks import probe_key

                if probe["health"].get("probe_key") != probe_key(dict(a), self.store.path):
                    self._skip(candidate["id"], "account_unhealthy", db, candidate=True)
                    continue
                if (
                    row["state"] != "active"
                    or c["state"] != "not_attempted"
                    or c["decision"] != "qualified"
                ):
                    self._skip(candidate["id"], "task_not_active", db, candidate=True)
                    continue
                from .local_release_control import outbound_blocker

                if outbound_blocker(db):
                    break
                if (
                    db.execute("SELECT value FROM meta WHERE key='global_stop'").fetchone()[0]
                    != "0"
                ):
                    self._skip(candidate["id"], "global_stop", db, candidate=True)
                    break
                if not epoch(policy["starts_at"]) <= now < epoch(policy["ends_at"]):
                    self._skip(candidate["id"], "delivery_window_elapsed", db, candidate=True)
                    continue
                if (
                    a["disabled"]
                    or a["status"] != "healthy"
                    or a["cooldown_until"] > now
                    or a["next_at"] > now
                    or row["next_at"] > now
                ):
                    reason = (
                        "account_disabled"
                        if a["disabled"]
                        else "account_unhealthy"
                        if a["status"] != "healthy"
                        else "account_cooldown"
                        if a["cooldown_until"] > now
                        else "pacing_wait"
                    )
                    self._skip(candidate["id"], reason, db, candidate=True)
                    continue
                if (
                    db.execute(
                        "SELECT count(*) FROM join_attempts WHERE task_id=?", (task_id,)
                    ).fetchone()[0]
                    >= policy["max_joins"]
                ):
                    self._skip(candidate["id"], "join_limit", db, candidate=True)
                    break
                quota_reason = quotas.check_claim(
                    db, a, row, {"target": c["target"], "recipient_id": ""}, now, now, None
                )
                if quota_reason:
                    self._skip(candidate["id"], quota_reason, db, candidate=True)
                    continue
                attempt = "join-" + uuid.uuid4().hex
                key = digest(["telegram", c["target"].casefold()])
                # Prevent another task from attempting a target already attempted by this account.
                if db.execute(
                    "SELECT 1 FROM join_attempts WHERE account_id=? AND target_key=?",
                    (a["id"], key),
                ).fetchone():
                    self._skip(candidate["id"], "join_already_attempted", db, candidate=True)
                    continue
                db.execute(
                    "INSERT INTO join_attempts(id,candidate_id,account_id,task_id,target_key,user_key,mode,started_at) VALUES(?,?,?,?,?,?,?,?)",
                    (attempt, c["id"], a["id"], task_id, key, key, a["mode"], now),
                )
                db.execute("UPDATE candidates SET state='executing' WHERE id=?", (c["id"],))
                db.execute(
                    "UPDATE accounts SET next_at=? WHERE id=?",
                    (
                        now
                        + max(
                            policy["min_interval"],
                            a["min_interval"],
                            90 if a["mode"] == "live" else 0,
                        ),
                        a["id"],
                    ),
                )
                db.execute(
                    "UPDATE tasks SET next_at=? WHERE id=?",
                    (now + policy["min_interval"], task_id),
                )
                Store.audit(db, "join.claimed", {"candidate_id": c["id"]}, task_id, now)
            try:
                if (
                    self.task(task_id)["state"] != "active"
                    or self.store.one("SELECT value FROM meta WHERE key='global_stop'")["value"]
                    != "0"
                ):
                    result = {"status": "failed_known", "reason": "stopped_before_submission"}
                else:
                    result = self.call(
                        account,
                        "join",
                        {
                            "candidate_id": candidate["id"],
                            "target": candidate["target"],
                            "min_interval": policy["min_interval"],
                        },
                        task_id,
                    )
            except Conflict:
                result = {"status": "unknown", "reason": "transport_outcome_unknown"}
            status = result.get("status", "unknown")
            if status not in {
                "joined",
                "already_joined",
                "pending_admin_approval",
                "failed_known",
                "unknown",
            }:
                status = "unknown"
            if status in {"joined", "already_joined"} and not result.get("verified"):
                status = "unknown"
            if status in {"joined", "already_joined"} and account["mode"] == "simulation":
                result.setdefault(
                    "outbound_eligible_at_utc",
                    datetime.fromtimestamp(self.clock() + 3600, timezone.utc).isoformat(),
                )
            with self.store.connect(write=True) as db:
                db.execute(
                    "UPDATE candidates SET state=?,result=? WHERE id=?",
                    (status, canonical(result), candidate["id"]),
                )
                db.execute(
                    "UPDATE join_attempts SET outcome=?,finished_at=? WHERE id=?",
                    (status, self.clock(), attempt),
                )
                if result.get("rate_limited") or result.get("risk_warning"):
                    db.execute(
                        "UPDATE accounts SET cooldown_until=max(cooldown_until,?),disabled=max(disabled,?) WHERE id=?",
                        (
                            self.clock() + max(1, int(result.get("retry_after_seconds") or 3600)),
                            int(bool(result.get("risk_warning"))),
                            account["id"],
                        ),
                    )
                Store.audit(
                    db, "join." + status, {"candidate_id": candidate["id"]}, task_id, self.clock()
                )
            processed.append({"candidate_id": candidate["id"], "status": status})
        return {"processed": processed}

    def run_reference_job(self, job):
        """Execute one persisted reference through the existing publication safeguards."""
        if job["kind"] == "join":
            account = self.account(job["account_id"])
            with self.lanes.acquire(account["id"], self.execution_settings()):
                result = self._run_joins(job["task_id"], account["id"], job["reference_id"])
            task = self.task(job["task_id"])
            if task["state"] == "active" and task["phase"] == "starting":
                self.start_task(task["id"], source="scheduler")
            candidate = self.store.one(
                "SELECT target FROM candidates WHERE id=?", (job["reference_id"],)
            )
            if candidate:
                self._resume_membership_dependents(account["id"], candidate["target"])
            return result
        self.recover()
        row = self.store.one(
            "SELECT i.id,i.account_id,i.task_id,i.payload,i.due_at,t.name,t.policy,t.mode,t.next_at,t.state,t.phase "
            "FROM items i JOIN tasks t ON t.id=i.task_id WHERE i.id=? AND i.status='not_attempted' AND i.attempt_id IS NULL",
            (job["reference_id"],),
        )
        if not row:
            return {"processed": []}
        return {"processed": self._run_account_group([row], False, self.execution_settings())}

    def reconcile_join(self, candidate_id):
        row = self.store.one("SELECT * FROM candidates WHERE id=?", (candidate_id,))
        if not row:
            raise NotFound("候选不存在")
        if row["state"] not in {
            "not_attempted",
            "unknown",
            "pending_admin_approval",
            "joined",
            "already_joined",
        }:
            raise Conflict("只有已尝试的入群或成员身份需要核对")
        account = self.account(row["account_id"])
        result = self.call(
            account,
            "verify_join",
            {"candidate_id": candidate_id, "target": row["target"]},
            row["task_id"],
        )
        self.apply_cooldown(account["id"], result)
        if result.get("verified") is not True or result.get("status") not in {
            "joined",
            "already_joined",
        }:
            reason = result.get("reason")
            if not isinstance(reason, str) or reason not in {
                "not_current_member",
                "membership_state_unrecognized",
            }:
                reason = "not_conclusively_verified"
            if row["state"] in {"joined", "already_joined"}:
                with self.store.connect(write=True) as db:
                    db.execute(
                        "UPDATE candidates SET state='unknown',result=? WHERE id=? AND result=?",
                        (
                            canonical(
                                {**json.loads(row["result"]), "verified": False, "can_send": False}
                            ),
                            candidate_id,
                            row["result"],
                        ),
                    )
                return {"status": "unknown", "reason": reason}
            return {"status": row["state"], "reason": reason}
        # Membership lookup may confirm joining, but never grants another attempt.
        safe = {
            k: result[k]
            for k in (
                "status",
                "verified",
                "can_send",
                "outbound_eligible_at_utc",
                "external_reference",
            )
            if k in result
        }
        if row["state"] == "not_attempted":
            # A read-only observation can confirm existing membership without
            # claiming a join attempt or issuing a JoinChannel request.
            safe["status"] = "already_joined"
        previous = json.loads(row["result"])
        if previous.get("outbound_eligible_at_utc"):
            # A read-only permission refresh is not a new join; retain the
            # original waiting deadline instead of postponing it every time.
            safe["outbound_eligible_at_utc"] = previous["outbound_eligible_at_utc"]
        with self.store.connect(write=True) as db:
            db.execute(
                "UPDATE candidates SET state=?,result=? WHERE id=? AND state IN ('not_attempted','unknown','pending_admin_approval','joined','already_joined')",
                (safe["status"], canonical(safe), candidate_id),
            )
            db.execute(
                "UPDATE join_attempts SET outcome=?,finished_at=? WHERE candidate_id=?",
                (safe["status"], self.clock(), candidate_id),
            )
            Store.audit(
                db,
                "join.reconciled",
                {"candidate_id": candidate_id, "status": safe["status"]},
                row["task_id"],
                self.clock(),
            )
        self._resume_membership_dependents(row["account_id"], row["target"])
        return safe

    def run_cycle(self):
        if self.store.one("SELECT value FROM meta WHERE key='global_stop'")["value"] != "0":
            return self.run_once()
        for row in self.store.rows("SELECT id,phase FROM tasks WHERE state='active'"):
            try:
                self.run_joins(row["id"])
                if row["phase"] == "starting":
                    self.start_task(row["id"], source="scheduler")
            except Conflict:
                pass
        return self.run_once()

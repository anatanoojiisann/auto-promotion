"""Isolated execution of the backends bundled with this package."""

from __future__ import annotations

import contextlib
import io
import json
import logging
import sqlite3
import sys
import time

from .account_blocks import FIELDS as BLOCK_FIELDS
from .backends.common import BackendError, Receipts, account_lock, verify_claim
from .execution_diagnostics import FIELDS, browser_read_failure_reason, exception_details
from .models import PLATFORMS, canonical
from .runtime_identity import result_runtime
from .store import Store
from .text_integrity import configure_utf8_stdio, validate_outbound_payload

RUNTIME = result_runtime("native_bridge")

OPERATIONS = {
    "health",
    "preflight",
    "discover",
    "execute",
    "verify",
    "join",
    "verify_join",
    "targets",
    "feedback",
    "content",
    "insights",
    "engagement",
}
RESULT_FIELDS = {
    "status",
    "healthy",
    "service_ready",
    "identity_verified",
    "account_identity",
    "permissions",
    "reason",
    "allowed",
    "candidates",
    "source_note",
    "verified",
    "external_reference",
    "message_ids",
    "lookup_message_ids",
    "scheduled",
    "active",
    "can_send",
    "outbound_eligible_at_utc",
    "rate_limited",
    "risk_warning",
    "retry_after_seconds",
    "target_verified",
    "x_reply_parent_conflict",
    "reconciliation_source",
    "container_id",
    "media_id",
    "targets",
    "truncated",
    "published_at",
    "scheduled_message_ids",
    "feedback_events",
    "feedback_checked_through",
    "feedback_cursor",
    "feedback_status",
    "content_items",
    "publish_id",
    "post_ids",
    "comment_id",
    "tiktok_receipt_binding",
    "platform_status",
    "insights",
    "next_cursor",
    "has_more",
    "mutation_accepted",
    "message_chat_id",
}
RESULT_FIELDS.update(FIELDS)
RESULT_FIELDS.update({"r73_page_visible", "receipt_api_issue", "x_reply_parent_conflict"})
RESULT_FIELDS.update(
    {
        "engagement_metrics",
        "engagement_estimated",
        "engagement_subject_verified",
        "engagement_observed_at",
        "engagement_source",
    }
)
RESULT_FIELDS.update(BLOCK_FIELDS)
RESULT_FIELDS.add("progress_mirror_deferred")
RESULT_FIELDS.update(
    {
        "search_diagnostics",
        "read_failure_step",
        "context_layout_diagnostics",
        "timeline_diagnostics",
        "scan_rounds",
        "lead_source",
    }
)
RESULT_FIELDS.update(
    {
        "coverage_complete",
        "eligibility",
        "source",
        "source_status",
        "actual_cost",
        "confirmed_not_submitted",
        "rate_limit_remaining",
        "rate_limit_reset_at",
    }
)


def x_search_diagnostics(result, platform, operation):
    """Pass only bounded, categorical read diagnostics across the bridge."""
    result = dict(result)
    diagnostics = result.pop("search_diagnostics", None)
    layout = result.pop("context_layout_diagnostics", None)
    timeline = result.pop("timeline_diagnostics", None)
    step = result.pop("read_failure_step", None)
    if (
        platform == "x"
        and operation == "preflight"
        and isinstance(layout, dict)
        and layout.get("inspect_only") is True
        and layout.get("submitted") is False
        and result.get("allowed") is False
    ):
        safe = {"inspect_only": True, "submitted": False}
        for field in ("target_verified", "composer_ready", "empty"):
            if type(layout.get(field)) is bool:
                safe[field] = layout[field]
        if layout.get("layout") in ("legacy_inline", "FORM", "DIV", "DIALOG", "SECTION"):
            safe["layout"] = layout["layout"]
        for field in (
            "visible_buttons",
            "target_editors",
            "visible_editors",
            "legacy_action_count",
            "target_forms",
            "visible_dialogs",
            "inline_buttons",
            "target_textareas",
        ):
            v = layout.get(field)
            if type(v) is int and 0 <= v <= 100:
                safe[field] = v
        result["context_layout_diagnostics"] = safe
    if platform != "x" or operation != "discover":
        return result
    if isinstance(timeline, dict):
        safe_timeline = {}
        if timeline.get("ready") in {"loading", "interactive", "complete"}:
            safe_timeline["ready"] = timeline["ready"]
        for key in ("tabs", "known"):
            rows = timeline.get(key)
            if isinstance(rows, list):
                safe_timeline[key + "_count"] = min(len(rows), 20)
                if key == "known":
                    safe_timeline["known_kinds"] = [
                        {
                            "tag": x.get("tag")
                            if x.get("tag") in {"A", "BUTTON", "DIV", "SPAN"}
                            else None,
                            "role": x.get("role")
                            if x.get("role") in {"tab", "link", "button"}
                            else None,
                        }
                        for x in rows
                        if isinstance(x, dict)
                    ][:12]
        n = timeline.get("articles")
        if type(n) is int and 0 <= n <= 10000:
            safe_timeline["articles"] = n
        if safe_timeline:
            result["timeline_diagnostics"] = safe_timeline
    if isinstance(diagnostics, dict):
        safe = {}
        for key in (
            "available",
            "primary_column_present",
            "loading_visible",
            "retry_visible",
            "empty_message_visible",
            "error_message_visible",
        ):
            if type(diagnostics.get(key)) is bool:
                safe[key] = diagnostics[key]
        ready = diagnostics.get("document_ready")
        if isinstance(ready, str) and ready in {"loading", "interactive", "complete"}:
            safe["document_ready"] = ready
        count = diagnostics.get("tweet_elements")
        if type(count) is int and 0 <= count <= 10000:
            safe["tweet_elements"] = count
        if safe:
            result["search_diagnostics"] = safe
    if isinstance(layout, dict):
        safe_layout = {}
        if layout.get("reply_control") in {"visible_enabled", "visible_disabled", "unverified"}:
            safe_layout["reply_control"] = layout["reply_control"]
        if layout.get("reply_scope") in ("visible_chain", "visible_empty", "unverified"):
            safe_layout["reply_scope"] = layout["reply_scope"]
        if layout.get("collapsed_replies") is True:
            safe_layout["collapsed_replies"] = True
        if layout.get("scope_incomplete") is True:
            safe_layout["scope_incomplete"] = True
            for key in ("scope_busy", "scope_hidden_or_ambiguous"):
                if type(layout.get(key)) is bool:
                    safe_layout[key] = layout[key]
            count = layout.get("scope_unassigned_cards")
            if type(count) is int and 0 <= count <= 100:
                safe_layout["scope_unassigned_cards"] = count
        for key in ("visible_reply_ids", "brand_review_ids", "direct_reply_ids", "unassigned_ids"):
            ids = layout.get(key)
            if (
                isinstance(ids, list)
                and len(ids) <= 100
                and all(
                    isinstance(n, str) and n.isascii() and n.isdigit() and 0 < len(n) <= 25
                    for n in ids
                )
            ):
                safe_layout[key] = ids
        if layout.get("layout") == "legacy":
            safe_layout["layout"] = "legacy"
        for key in (
            "thread_articles",
            "recommendation_articles",
            "visible_replies",
            "unparsed_reply_cards",
            "nested_replies",
            "direct_count_gap",
            "expansion_attempts",
            "eligible_controls",
            "unknown_controls",
            "filtered_promotions",
            "ambiguous_cards",
            "missing_cards",
            "conflicting_edges",
            "bound_by_conversation",
        ):
            value = layout.get(key)
            if type(value) is int and 0 <= value <= 10000:
                safe_layout[key] = value
        count = layout.get("reported_reply_count")
        if type(count) is int and 0 <= count <= 99999:
            safe_layout["reported_reply_count"] = count
        for key in (
            "loading_visible",
            "scan_limited",
            "expansion_stalled",
            "conversation_conflict",
        ):
            if type(layout.get(key)) is bool:
                safe_layout[key] = layout[key]
        visibility = layout.get("reply_visibility")
        if isinstance(visibility, str) and visibility in {
            "partial_replies",
            "replies_unavailable",
            "replies_visible",
            "zero_replies_reported",
            "no_reply_evidence",
        }:
            safe_layout["reply_visibility"] = visibility
        latest = layout.get("latest_sort")
        if isinstance(latest, str) and latest in {"latest", "unavailable", "not_needed"}:
            safe_layout["latest_sort"] = latest
        if safe_layout:
            result["context_layout_diagnostics"] = safe_layout
    if isinstance(step, str) and step in {
        "account_state_check",
        "home_navigation",
        "identity_check",
        "search_navigation",
        "search_results",
        "context_navigation",
        "context_results",
    }:
        result["read_failure_step"] = step
    return result


def dispatch(request):
    platform, label, operation = request["platform"], request["account"], request["operation"]
    if operation not in OPERATIONS or platform not in PLATFORMS:
        raise BackendError("UnsupportedPlatformOperation")
    if operation == "join" and platform != "telegram":
        raise BackendError("UnsupportedPlatformOperation")
    payload = dict(request.get("payload", {}))
    if operation in {"execute", "preflight"}:
        # Also protects new child processes called by a sender not yet reloaded.
        # Read-only verify deliberately retains access to damaged old receipts.
        validate_outbound_payload(payload.get("payload", {}))
    write = operation in {"execute", "join"}

    if operation == "health" and request.get("database") and request.get("account_id"):
        from .account_blocks import active_block, blocked_health

        with Store(request["database"], initialize=False).connect() as db:
            block = active_block(db, request["account_id"], time.time())
        generation = payload.get("account_block_recovery_generation")
        if block and not (type(generation) is int and generation == block["generation"]):
            # Do not navigate away from a verification page on an ordinary probe.
            # A matching explicit recovery check remains read-only and never clears it.
            return blocked_health(block)

    def authorize():
        return verify_claim(request)

    if write:
        authorize()
    with account_lock(platform, label):
        receipt = None
        key = ("join:" if operation in {"join", "verify_join"} else "execute:") + str(
            payload.get("candidate_id")
            if operation in {"join", "verify_join"}
            else payload.get("item_id")
        )
        if write or operation == "verify":
            receipt = Receipts(platform, label)
            if write:
                from .final_receipts import capture

                receipt_binding = capture(request) if operation == "execute" else None
                previous = receipt.begin(key, payload, binding=receipt_binding)
                if previous is not None:
                    return {k: v for k, v in previous.items() if k in RESULT_FIELDS}
            else:
                payload["receipt"] = receipt.read(key) or payload.get("result", {})

        pending_guard = {}

        def checkpoint(result):
            nonlocal pending_guard
            from .account_blocks import normalize_evidence

            normalize_evidence(result, platform)
            guard_evidence = any(
                field in result
                for field in ("account_block_reason", "account_restriction", "browser_page_anomaly")
            )
            event = None
            if guard_evidence:
                from .account_blocks import clear_private_stop, observe, save_private_stop

                pending_guard = result
                journal_saved = central_saved = False
                try:
                    event = save_private_stop(platform, label, result)
                    journal_saved = True
                except (OSError, sqlite3.Error):
                    result["progress_mirror_deferred"] = True
                if receipt:
                    try:
                        receipt.save(key, {**(receipt.read(key) or {}), **result})
                    except (OSError, sqlite3.Error):
                        result["progress_mirror_deferred"] = True
                if request.get("database") and request.get("account_id"):
                    try:
                        with Store(request["database"], initialize=False).connect(write=True) as db:
                            observe(
                                db,
                                request["account_id"],
                                result,
                                now=time.time(),
                                operation=operation,
                                payload=payload,
                                task_id=payload.get("task_id"),
                            )
                        central_saved = True
                    except (OSError, sqlite3.Error):
                        result["progress_mirror_deferred"] = True
                if not journal_saved and not central_saved:
                    # No code can promise restart durability while every guard
                    # store is unwritable. Keep an explicit stop for the caller.
                    result["guard_persistence_failed"] = True
                    result["account_block_reason"] = "account_guard_unavailable"
                if receipt:
                    try:
                        receipt.save(key, {**(receipt.read(key) or {}), **result})
                    except (OSError, sqlite3.Error):
                        result["progress_mirror_deferred"] = True
                if central_saved and event:
                    try:
                        clear_private_stop(platform, label, event)
                    except OSError:
                        result["progress_mirror_deferred"] = True
                return
            if receipt:
                receipt.save(key, {**(receipt.read(key) or {}), **result})
            # Keep progress visible even if the provider is terminated before returning.
            if write and operation == "execute" and request.get("database"):
                details = {
                    k: result[k]
                    for k in FIELDS + BLOCK_FIELDS + ("external_reference", "reason")
                    if k in result
                }
                mirror = Store(request["database"], initialize=False)
                mirror.lock_timeout = 0.2
                mirror.lock_retry_delays = (0.05, 0.1, 0.2)
                try:
                    with mirror.connect(write=True) as db:
                        row = db.execute(
                            "SELECT result FROM items WHERE id=? AND attempt_id=? AND status='executing'",
                            (payload.get("item_id"), payload.get("attempt_id")),
                        ).fetchone()
                        if row:
                            db.execute(
                                "UPDATE items SET result=?,external_reference=COALESCE(?,external_reference) "
                                "WHERE id=? AND attempt_id=? AND status='executing'",
                                (
                                    canonical({**json.loads(row[0]), **details}),
                                    details.get("external_reference"),
                                    payload.get("item_id"),
                                    payload.get("attempt_id"),
                                ),
                            )
                        else:
                            raise BackendError("ExecutionClaimNotActive")
                except sqlite3.OperationalError as exc:
                    if receipt is None or not Store.locked(exc):
                        raise
                    # The synchronous, account-local receipt above is already
                    # durable. A busy shared progress mirror must not abort a
                    # reply. Submission still performs every normal claim,
                    # stop, permission, quota and lease check through authorize.
                    receipt.save(
                        key, {**(receipt.read(key) or {}), "progress_mirror_deferred": True}
                    )

        def progress(step, submission_started=None):
            details = {"execution_step": step, "step_started_at": time.time()}
            if submission_started is not None:
                details["submission_started"] = submission_started
            checkpoint(details)

        checkpoint.progress = progress
        if write:
            progress("backend_start", False)

        try:
            if platform == "x" and operation == "engagement":
                from .backends.engagement import call_x

                result = call_x(label, payload, checkpoint)
            elif platform == "telegram":
                from .backends.telegram import call

                backend_payload = dict(payload)
                if request.get("database") and request.get("account_id"):
                    from .health_checks import probe_revision
                    from .telegram_reading import read_policy_context

                    context = {
                        "database": request["database"],
                        "account_id": request["account_id"],
                        "backend_label": label,
                    }
                    policy = read_policy_context(context)
                    with Store(request["database"], initialize=False).connect() as db:
                        account = dict(
                            db.execute(
                                "SELECT * FROM accounts WHERE id=?", (request["account_id"],)
                            ).fetchone()
                        )
                    context["identity_hash"] = account["identity_hash"]
                    backend_payload.update(
                        read_policy=policy["policy"],
                        read_policy_context=context,
                        read_connection_revision=probe_revision(account, request["database"]),
                    )
                result = call(label, operation, backend_payload, checkpoint, authorize)
            elif platform == "instagram":
                from .backends.instagram import call

                result = call(label, operation, payload, checkpoint, authorize)
            elif platform == "discord":
                from .backends.discord import call

                result = call(label, operation, payload, checkpoint, authorize)
            elif platform == "tiktok":
                from .backends.tiktok import call

                result = call(label, operation, payload, checkpoint, authorize)
            else:
                from .backends.browser import call

                backend_payload = payload
                if (
                    platform == "x"
                    and operation == "execute"
                    and request.get("database")
                    and (payload.get("payload") or {}).get("action") == "reply"
                ):
                    from .r73_receipts import task_scope

                    with Store(request["database"], initialize=False).connect() as db:
                        if task_scope(db, payload.get("task_id")):
                            backend_payload = dict(payload, _aurax_r73=True)
                result = call(
                    platform,
                    label,
                    operation,
                    backend_payload,
                    checkpoint,
                    authorize,
                    account_id=request.get("account_id"),
                )
        except Exception as exc:
            code = getattr(exc, "safe_code", type(exc).__name__)
            if not isinstance(code, str) or not code.isidentifier():
                code = "BackendError"
            if operation == "health":
                if platform in {"x", "reddit"} and code in {"Error", "TargetClosedError"}:
                    code = browser_read_failure_reason(
                        exc, getattr(exc, "browser_diagnostic", code)
                    )
                result = {
                    "healthy": False,
                    "service_ready": False,
                    "identity_verified": False,
                    "reason": code,
                    **exception_details(exc),
                }
                from .account_blocks import normalize_evidence

                normalize_evidence(result, platform)
                if result.get("account_block_reason"):
                    checkpoint(result)
                return result
            if write:
                result = {
                    **(receipt.read(key) or {}),
                    **pending_guard,
                    "status": pending_guard.get("status", "unknown"),
                    "verified": False,
                    "reason": pending_guard.get("reason", code),
                    **exception_details(exc),
                }
            else:
                error = BackendError(code)
                details = exception_details(exc)
                error.rpc_counts = details.get("rpc_counts")
                error.rpc_count_source = details.get("rpc_count_source")
                error.read_diagnostics = {key: details[key] for key in FIELDS if key in details}
                raise error from None
        from .account_blocks import normalize_evidence

        normalize_evidence(result, platform)
        result = x_search_diagnostics(result, platform, operation)
        result = {**RUNTIME, **result}
        if write:
            progress_fields = {
                field: value
                for field, value in (receipt.read(key) or {}).items()
                if field in FIELDS
            }
            result = {**progress_fields, **result}
        result = {key: value for key, value in result.items() if key in RESULT_FIELDS}
        if not write and operation != "verify" and result.get("account_block_reason"):
            checkpoint(result)
        if operation == "verify" and result.get("verified") is True:
            checkpoint(result)
        if write:
            accepted = receipt.read(key) or {}
            if (
                accepted.get("message_ids")
                or accepted.get("media_id")
                or accepted.get("external_reference")
                or accepted.get("publish_id")
                or (platform == "tiktok" and accepted.get("comment_id"))
            ):
                result = {**accepted, **result}
                if result.get("status") == "failed_known" and not (
                    platform == "tiktok" and result.get("verified") is True
                ):
                    result["status"] = "unknown"
                    result.pop("confirmed_not_submitted", None)
            checkpoint(result)
            if operation == "execute" and receipt_binding:
                from .models import digest

                # A provider checkpoint is not a final result. Publish final proof
                # only after the provider has returned and normalization completed.
                final_result = {k: v for k, v in result.items() if k in RESULT_FIELDS}
                finalized_at = time.time()
                receipt.save(
                    key,
                    {
                        **(receipt.read(key) or {}),
                        "receipt_binding": receipt_binding,
                        "receipt_finalized_at": finalized_at,
                        "receipt_final_result": final_result,
                        "receipt_final_hash": digest(
                            {
                                "binding": receipt_binding,
                                "result": final_result,
                                "finalized_at": finalized_at,
                            }
                        ),
                    },
                )
        return {k: v for k, v in result.items() if k in RESULT_FIELDS}


def main():
    configure_utf8_stdio()
    previous_log_limit = logging.root.manager.disable
    try:
        logging.disable(logging.CRITICAL)
        request = json.load(sys.stdin)
        try:
            with (
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                from .background_desktop import (
                    BackgroundDesktopUnavailable,
                    dispatch_on_background_desktop,
                    needs_background_desktop,
                )

                if needs_background_desktop(request):
                    try:
                        result = dispatch_on_background_desktop(request)
                    except BackgroundDesktopUnavailable:
                        # Keep read-only collection available if Windows cannot
                        # prepare a private desktop; no child has been started.
                        result = dispatch(request)
                else:
                    result = dispatch(request)
        except Exception as exc:
            code = getattr(exc, "safe_code", type(exc).__name__)
            result = {
                "bridge_error": code
                if isinstance(code, str) and code.isidentifier()
                else "BackendError",
                **exception_details(exc),
            }
        print(json.dumps(result, ensure_ascii=True))
    finally:
        logging.disable(previous_log_limit)


if __name__ == "__main__":
    main()

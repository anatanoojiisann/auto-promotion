"""Execution diagnostics without exception messages, source lines, or local variables."""

import re
from pathlib import Path

from .read_cooldowns import FIELDS as X_READ_FIELDS
from .telegram_reading import READ_FIELDS, read_diagnostics

FIELDS = (
    (
        "execution_step",
        "step_started_at",
        "submission_started",
        "exception_type",
        "browser_diagnostic",
        "diagnostic_traceback",
    )
    + READ_FIELDS
    + X_READ_FIELDS
)


def safe_code(value, default="BackendError"):
    return (
        value
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}", value)
        else default
    )


def admission_failure_reason(exc):
    """Retain only known guard codes; never retain arbitrary exception text."""
    allowed = {
        "PacingWait",
        "AccountChannelLocalActive",
        "ExecutionStopped",
        "ActionNotEnabled",
        "ExecutionWindowElapsed",
        "AttemptRequired",
        "AttemptAlreadyRecorded",
        "QuotaExceeded",
        "LeaseExpired",
        "LeaseNotFound",
        "CloudExecutionClaimRequired",
        "TaskChannelClaimExpired",
        "CloudControlConfigurationMissing",
        "CloudCredentialNotConfigured",
        "CloudOperatorCredentialUnavailable",
        "CloudTransportUnavailable",
        "LocalDatabaseUnavailable",
        "CloudControlRejected",
        "CloudWriteQuotaExceeded",
        "CloudAuthorizationUnavailable",
        "InvalidLease",
        "NodeUnauthorized",
        "PoolNotAssigned",
        "TaskChannelMismatch",
        "AccountChannelNotAssigned",
        "AccountChannelGenerationChanged",
        "AccountIdentityChanged",
        "CloudWorkerException",
        "CloudRequestRejected",
    }
    code = getattr(exc, "safe_code", "BackendError")
    detail = exc.args[0] if getattr(exc, "args", ()) else None
    if code == "CloudControlUnavailable" and isinstance(detail, str) and detail in allowed:
        return detail
    return safe_code(code)


def browser_read_failure_reason(exc, fallback):
    """Classify known browser failures without exposing paths, URLs or credentials."""
    message = str(exc).casefold()
    groups = (
        (
            ("processsingleton", "user data directory is already in use", "profile is in use"),
            "BrowserProfileBusy",
        ),
        (
            ("err_proxy_connection_failed", "err_tunnel_connection_failed"),
            "BrowserProxyUnavailable",
        ),
        (
            (
                "err_connection_reset",
                "err_connection_closed",
                "err_network_changed",
                "err_http2_protocol_error",
                "err_name_not_resolved",
            ),
            "BrowserNetworkUnavailable",
        ),
        (
            (
                "eacces",
                "eperm",
                "access is denied",
                "permission denied",
                "failed to create named pipe",
                "createprocessw failed: 5",
            ),
            "BrowserLocalAccessDenied",
        ),
        (("executable doesn't exist",), "BrowserExecutableUnavailable"),
        (
            ("target page, context or browser has been closed", "target closed"),
            "BrowserContextClosed",
        ),
    )
    for markers, reason in groups:
        if any(marker in message for marker in markers):
            return reason
    return fallback


def exception_details(exc):
    frames = []
    trace = exc.__traceback__
    package = Path(__file__).resolve().parent
    while trace:
        code = trace.tb_frame.f_code
        try:
            source = Path(code.co_filename).resolve().relative_to(package).as_posix()
        except ValueError:
            pass
        else:
            frames.append(
                {
                    "file": source,
                    "function": safe_code(code.co_name, "unknown"),
                    "line": trace.tb_lineno,
                }
            )
        trace = trace.tb_next
    result = {
        "exception_type": safe_code(type(exc).__name__),
        "diagnostic_traceback": frames[-12:],
    }
    for field in ("sqlite_errorcode", "sqlite_errorname", "db_phase", "lock_wait_ms"):
        value = getattr(exc, field, None)
        if type(value) in {str, int, float}:
            result[field] = value
    counts = getattr(exc, "rpc_counts", None)
    if isinstance(counts, dict):
        result["rpc_counts"] = {
            key: count
            for key, count in counts.items()
            if key
            in {"mutation", "identity", "permissions", "discovery", "history", "entity", "other"}
            and isinstance(count, int)
            and not isinstance(count, bool)
            and count >= 0
        }
    source = getattr(exc, "rpc_count_source", None)
    if isinstance(source, str):
        result["rpc_count_source"] = safe_code(source)
    extra = getattr(exc, "read_diagnostics", None)
    if isinstance(extra, dict):
        result.update(read_diagnostics(extra))
    if getattr(exc, "execution_step", None):
        result["execution_step"] = safe_code(exc.execution_step, "unknown")
    if diagnostic := getattr(exc, "browser_diagnostic", None):
        result["browser_diagnostic"] = safe_code(diagnostic)
    exit_code = getattr(exc, "process_exit_code", None)
    if type(exit_code) is int and -(2**31) <= exit_code < 2**32:
        result["process_exit_code"] = exit_code
    if isinstance(getattr(exc, "submission_started", None), bool):
        result["submission_started"] = exc.submission_started
    return result

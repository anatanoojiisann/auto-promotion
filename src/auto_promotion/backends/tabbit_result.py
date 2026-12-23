"""Read inline or file-backed JSON replies from a task owned by the Tabbit CLI."""

import json
import os
import re
import sys
from pathlib import Path

from .common import BackendError

MAX_RESULT_BYTES = 1_000_000


def artifact_root():
    if os.name == "nt":
        user_data = Path.home() / "AppData/Local/Tabbit/User Data"
    elif sys.platform == "darwin":
        user_data = Path.home() / "Library/Application Support/Tabbit"
    else:
        user_data = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "Tabbit"
    return user_data / "LocalAgent/Runtime/artifacts"


def read_object(response, request_id, *, initial_task=None):
    body = response.get("result") if isinstance(response, dict) else None
    if not isinstance(body, dict) or body.get("requestId", request_id) != request_id:
        raise BackendError("TabbitReadResultUnavailable")
    task = response.get("task") or {}
    task_id = task.get("taskId") if isinstance(task, dict) else None
    if initial_task and task_id and task_id != initial_task:
        raise BackendError("TabbitReadResultTaskMismatch")
    if isinstance(body.get("value"), dict):
        return body["value"]

    # Large responses from the Windows CLI have path and mimeType but no type.
    path = body.get("path")
    mime = str(body.get("mimeType", "")).partition(";")[0].strip().lower()
    if not isinstance(path, str) or not path:
        raise BackendError("TabbitReadResultUnavailable")
    if mime != "application/json" and not (not mime and body.get("type") == "file"):
        raise BackendError("TabbitReadResultFormatInvalid")
    task_id = task_id or initial_task
    if not isinstance(task_id, str) or not re.fullmatch(r"task-[A-Za-z0-9_-]+", task_id):
        raise BackendError("TabbitReadResultTaskMismatch")
    reported = body.get("byteLength")
    if reported is not None and (type(reported) is not int or not 0 < reported <= MAX_RESULT_BYTES):
        raise BackendError("TabbitReadResultSizeInvalid")
    try:
        file = Path(path)
        root = artifact_root().resolve(strict=True)
        if not file.is_absolute() or file.suffix.lower() != ".json":
            raise BackendError("TabbitReadResultPathInvalid")
        file = file.resolve(strict=True)
        if file.parent != root / task_id or not file.is_file():
            raise BackendError("TabbitReadResultPathInvalid")
        with file.open("rb") as handle:
            raw = handle.read(MAX_RESULT_BYTES + 1)
    except BackendError:
        raise
    except (OSError, ValueError, RuntimeError):
        raise BackendError("TabbitReadResultUnavailable") from None
    if len(raw) > MAX_RESULT_BYTES or (reported is not None and len(raw) != reported):
        raise BackendError("TabbitReadResultSizeInvalid")
    try:
        parsed = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeError, ValueError, RecursionError):
        raise BackendError("TabbitReadResultFormatInvalid") from None
    if not isinstance(parsed, dict):
        raise BackendError("TabbitReadResultFormatInvalid")
    return parsed

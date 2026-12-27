"""Explicit, snapshot-bound recovery of one paused frozen X reply task."""

import re

from .core import Conflict


def snapshot(engine, task_id):
    task = engine.task(task_id)
    if task["state"] != "paused" or task["phase"] != "ready":
        raise Conflict("FrozenResumeRequiresPausedReady")
    manifest_hash = task.get("manifest_hash")
    if not isinstance(manifest_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", manifest_hash):
        raise Conflict("FrozenResumeRequiresManifest")
    if len(task["account_ids"]) != 1 or not task["items"]:
        raise Conflict("FrozenResumeRequiresSingleAccount")
    if any(
        item["payload"].get("platform") != "x"
        or item["payload"].get("account_id") != task["account_ids"][0]
        or item["payload"].get("action") != "reply"
        or item["payload"].get("execution_mode") != "automatic"
        or item["payload"].get("media")
        or item["status"] not in {"confirmed", "not_attempted"}
        for item in task["items"]
    ):
        raise Conflict("FrozenResumeRequiresResolvedTextReplies")
    pending = [item for item in task["items"] if item["status"] == "not_attempted"]
    if not pending:
        raise Conflict("FrozenResumeNoPendingItems")
    revision = engine._start_stop_revision(task_id)
    if not isinstance(revision, int) or revision <= 0:
        raise Conflict("FrozenResumePauseEvidenceMissing")
    return dict(
        task_id=task_id,
        state=task["state"],
        manifest_hash=manifest_hash,
        pause_revision=revision,
        account_id=task["account_ids"][0],
        pending=[
            dict(item_id=item["id"], target=item["payload"]["target"], text=item["payload"]["text"])
            for item in pending
        ],
    )


def resume(engine, task_id, expected_manifest_hash, expected_pause_revision):
    if not isinstance(expected_pause_revision, int) or isinstance(expected_pause_revision, bool):
        raise Conflict("FrozenResumeSnapshotChanged")
    current = snapshot(engine, task_id)
    if (
        current["manifest_hash"] != expected_manifest_hash
        or current["pause_revision"] != expected_pause_revision
    ):
        raise Conflict("FrozenResumeSnapshotChanged")
    return engine.start_and_run(
        task_id,
        source="codex",
        expected_manifest_hash=expected_manifest_hash,
        _expected_paused_revision=expected_pause_revision,
    )

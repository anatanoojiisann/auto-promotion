"""Resume one explicitly reviewed, untouched local Meta comment after maintenance."""

import json
import re
import sqlite3
from pathlib import Path

from .core import Conflict
from .preflight_hold import held

FIELDS = (
    "same_author",
    "original_checked",
    "discussion_checked",
    "permission_checked",
    "identity_checked",
    "no_prior_interaction",
    "still_relevant",
    "rules_allow",
)


def snapshot(engine, task_id):
    task = engine.task(task_id)
    if task.get("state") != "paused" or task.get("phase") != "ready":
        raise Conflict("MetaResumeRequiresPausedReady")
    pause = task.get("progress", {}).get("pause") or {}
    if pause.get("reason") != "maintenance" or pause.get("previous_state") != "active":
        raise Conflict("MetaResumeRequiresMaintenancePause")
    mh = task.get("manifest_hash")
    if not isinstance(mh, str) or not re.fullmatch(r"[a-f0-9]{64}", mh):
        raise Conflict("MetaResumeRequiresManifest")
    items = task.get("items") or []
    if len(task.get("account_ids") or []) != 1 or len(items) != 1:
        raise Conflict("MetaResumeRequiresOneItem")
    item = items[0]
    p = item.get("payload") or {}
    aid = task["account_ids"][0]
    if (
        p.get("platform") not in ("facebook", "instagram")
        or p.get("account_id") != aid
        or p.get("action") != "comment"
        or p.get("execution_mode") != "automatic"
        or p.get("media")
        or item.get("status") != "not_attempted"
        or item.get("attempt_id")
        or item.get("claimed_at")
        or item.get("external_reference")
    ):
        raise Conflict("MetaResumeRequiresUntouchedComment")
    with engine.store.connect() as db:
        if (
            db.execute("SELECT 1 FROM attempts WHERE item_id=? LIMIT 1", (item["id"],)).fetchone()
            or db.execute(
                "SELECT 1 FROM desktop_reservations WHERE item_id=? AND expires_at>? LIMIT 1",
                (item["id"], engine.clock()),
            ).fetchone()
            or held(db, item["id"])
        ):
            raise Conflict("MetaResumeRequiresUntouchedUnheldComment")
    revision = engine._start_stop_revision(task_id)
    if not isinstance(revision, int) or revision <= 0:
        raise Conflict("MetaResumePauseEvidenceMissing")
    return dict(
        task_id=task_id,
        manifest_hash=mh,
        pause_revision=revision,
        account_id=aid,
        item_id=item["id"],
        payload_hash=item["payload_hash"],
        target=p.get("target"),
        author=p.get("source_author_id"),
        platform=p["platform"],
        project=task.get("policy", {}).get("project_id"),
    )


def review_proof(engine, current, root, expected_digest, signature):
    path = Path(engine.store.path).resolve().parents[2] / "var/research/operations.sqlite3"
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        row = db.execute(
            "SELECT q.*,p.selected FROM ops_q q JOIN plans p ON p.day=q.day "
            "WHERE p.selected=1 AND q.root=?",
            (root,),
        ).fetchone()
        if not row:
            raise Conflict("MetaResumeReviewMissing")

        def setting(k):
            r = db.execute(
                "SELECT v FROM ops_settings WHERE day=? AND k=?", (row["day"], k)
            ).fetchone()
            return json.loads(r[0]) if r else {}

        plan = setting("continuation:plan")
        staged = setting("staged:" + root)
        proof = setting("continuation:preflight:" + current["task_id"])
        auth = db.execute(
            "SELECT * FROM authorizations WHERE day=? AND task=?", (row["day"], current["task_id"])
        ).fetchone()
        receipt = db.execute(
            "SELECT * FROM task_receipts WHERE day=? AND task=?", (row["day"], current["task_id"])
        ).fetchone()
        decision = json.loads(row["decision"] or "{}")
    finally:
        db.close()
    att = proof.get("attested") or {}
    obs = (proof.get("detail") or {}).get("observation") or {}
    control = obs.get("comment_control") or {}
    original = obs.get("exact_original") or {}
    if (
        not plan.get("active")
        or current["account_id"] not in plan.get("accounts", [])
        or proof.get("generation") != plan.get("generation")
        or proof.get("coordination_hold")
        or proof.get("digest") != expected_digest
        or proof.get("signature") != signature
        or att.get("signature") != signature
        or not all(att.get(k) is True for k in FIELDS)
        or not str(att.get("note") or "").strip()
        or proof.get("expires", 0) <= engine.clock() + 10
        or staged.get("id") != current["task_id"]
        or row["bound"] != 1
        or row["reader"] != current["account_id"]
        or row["platform"] != current["platform"]
        or row["brand"] != current["project"]
        or row["url"].rstrip("/") != str(current["target"] or "").rstrip("/")
        or decision.get("account_id") != current["account_id"]
        or decision.get("root") != root
        or not auth
        or auth["state"] != "started"
        or auth["manifest"] != expected_digest
        or not receipt
        or receipt["state"] != "paused"
        or receipt["item"] != current["item_id"]
        or receipt["manifest"] != current["manifest_hash"]
        or receipt["attempt"]
        or receipt["receipt"]
        or obs.get("account_id") != current["account_id"]
        or obs.get("read_state") != "observed"
        or str(obs.get("url") or "").rstrip("/") != str(current["target"] or "").rstrip("/")
        or obs.get("external_interactions") != 0
        or obs.get("interaction_skip")
        or obs.get("comment_state") not in ("visible", "empty")
        or control.get("count") != 1
        or control.get("disabled") is not False
        or str(original.get("author") or "").lstrip("@").casefold()
        != str(current["author"] or "").lstrip("@").casefold()
        or not row["published"]
        or not 0 <= engine.clock() - row["published"] <= 24 * 3600
    ):
        raise Conflict("MetaResumeFreshReviewRequired")
    return True


def resume(
    engine,
    task_id,
    expected_manifest_hash,
    expected_pause_revision,
    root,
    expected_digest,
    signature,
):
    if not isinstance(expected_pause_revision, int) or isinstance(expected_pause_revision, bool):
        raise Conflict("MetaResumeSnapshotChanged")
    current = snapshot(engine, task_id)
    if (
        current["manifest_hash"] != expected_manifest_hash
        or current["pause_revision"] != expected_pause_revision
    ):
        raise Conflict("MetaResumeSnapshotChanged")
    review_proof(engine, current, root, expected_digest, signature)
    return engine.start_and_run(
        task_id,
        source="codex",
        expected_manifest_hash=expected_manifest_hash,
        _expected_paused_revision=expected_pause_revision,
    )

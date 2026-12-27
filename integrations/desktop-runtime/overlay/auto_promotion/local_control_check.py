"""Narrow, single-use MCP requests for the browser-owning desktop worker."""

import json
import os
import time
from uuid import uuid4

from . import desktop_site as site
from .core import Conflict
from .execution_diagnostics import safe_code
from .local_release_control import outbound_blocker
from .models import canonical
from .store import Store

KEY = "local_browser_inspection"
TABBIT_ACCOUNT = site.account("fb_primary")
OFFICIAL = site.account("x_brand")


def inspect_x(engine, task_id, item_id):
    from .core import Conflict

    task = engine.task(task_id)
    item = next((i for i in task["items"] if i["id"] == item_id), None)
    if (
        not item
        or task["mode"] != "live"
        or task["policy"].get("execution_channel") != "local"
        or task["policy"].get("execution_method") != "browser"
        or item["payload"].get("action") != "reply"
        or item["status"] not in ("failed_known", "not_attempted")
        or item.get("external_reference")
        or (item.get("result") or {}).get("submission_started")
    ):
        raise Conflict("ExistingUnsentXReplyRequired")
    account = engine.account(item["payload"]["account_id"])
    secondary = (
        account.get("id") == site.account("x_secondary")
        and account.get("backend_label") == site.label("x_secondary")
        and account.get("owned_target_url", "").lower().rstrip("/")
        == "https://x.com/" + site.handle("x_secondary")
    )
    if (
        account["platform"] != "x"
        or account.get("disabled")
        or account.get("outbound_block")
        or account.get("cooldown_until", 0) > engine.clock()
        or account["status"] != "healthy"
        or (
            account["id"]
            not in (
                site.account("x_brand"),
                site.account("x_delegated"),
                site.account("x_reader_a"),
            )
            and not secondary
        )
    ):
        raise Conflict("XAccountNotReadyForInspection")
    try:
        result = engine.call(
            account, "preflight", {"payload": item["payload"], "inspect_reply_only": True}, task_id
        )
    except Conflict as error:
        # Keep the inspection a failed call. No provider text or page data.
        from .execution_diagnostics import safe_code

        if not getattr(error, "safe_code", None):
            raise
        step = (getattr(error, "read_diagnostics", None) or {}).get("execution_step")
        raise Conflict(
            "XReplyInspection/" + safe_code(error.safe_code) + "/" + safe_code(step, "unknown")
        ) from None
    layout = dict(result.get("context_layout_diagnostics") or {})
    layout.update(reason=result.get("reason"), diagnostic=result.get("browser_diagnostic"))
    return layout


def eligible(engine, task_id, item_id):
    task = engine.task(task_id)
    item = next((i for i in task["items"] if i["id"] == item_id), None)
    if (
        not item
        or task["mode"] != "live"
        or item.get("external_reference")
        or task["policy"].get("execution_channel") != "local"
        or task["policy"].get("execution_method") != "browser"
        or (item.get("result") or {}).get("submission_started")
        or not item.get("payload_hash")
    ):
        raise Conflict("UnsentLocalBrowserItemRequired")
    payload = item["payload"]
    account = engine.account(payload["account_id"])
    if (
        account["mode"] != "live"
        or account.get("disabled")
        or account.get("outbound_block")
        or account.get("cooldown_until", 0) > engine.clock()
        or account["status"] != "healthy"
    ):
        raise Conflict("AccountNotReadyForInspection")
    if account["id"] == OFFICIAL and account["platform"] == "x":
        if (
            payload["action"] != "reply"
            or item["status"] != "failed_known"
            or (item.get("result") or {}).get("confirmed_not_submitted") is not True
        ):
            raise Conflict("ConfirmedUnsentReplyRequired")
    elif account["id"] == TABBIT_ACCOUNT and account["platform"] == "facebook":
        from .facebook_reading import valid_public_reel_target

        held = task.get("progress", {}).get("desktop_preflight_errors", [])
        if (
            payload["action"] != "comment"
            or item["status"] != "not_attempted"
            or item.get("attempt_id")
            or not valid_public_reel_target(payload["target"])
            or not payload.get("source_author_id")
            or not any(e.get("item_id") == item_id and e.get("held") is True for e in held)
        ):
            raise Conflict("HeldReelReviewRequired")
    else:
        raise Conflict("UnsupportedDesktopInspection")
    return item


def observe(engine, job):
    item = eligible(engine, job["task_id"], job["item_id"])
    payload = item["payload"]
    if item["payload_hash"] != job["payload_hash"] or payload["account_id"] != job["account_id"]:
        raise Conflict("InspectionTargetChanged")
    if job["account_id"] == OFFICIAL:
        result = inspect_x(engine, job["task_id"], job["item_id"])
        fields = (
            "inspect_only",
            "submitted",
            "target_verified",
            "composer_ready",
            "empty",
            "layout",
            "visible_buttons",
            "target_editors",
            "visible_editors",
            "reason",
            "diagnostic",
        )
        return {k: result[k] for k in fields if k in result}
    from .facebook_reading import read
    from .meta_browser import MetaBrowser

    meta = MetaBrowser(engine)
    if any(
        j["account_id"] == TABBIT_ACCOUNT and j["due"] and not j.get("blocker")
        for j in meta.pending()["jobs"]
    ):
        raise Conflict("FacebookReadDeferredForSend")
    result = read(engine, TABBIT_ACCOUNT, site.TABBIT_INSTANCE, target=payload["target"])
    return reel_snapshot(payload, result)


def reel_snapshot(payload, result):
    # Tabbit returns structural metadata, unlike the Chrome reader. Only
    # count corroborating native profile links outside comment articles.
    import re

    matches_url = result.get("read_state") == "observed" and (result.get("url") or "").rstrip(
        "/"
    ) == payload["target"].rstrip("/")
    layout = result.get("reel_layout_diagnostics") or {}
    links = layout.get("links") or []
    expected = " ".join(payload["source_author_id"].split()).casefold()
    headers = [
        a["profile_id"]
        for a in links
        if a.get("path") == "/profile.php"
        and re.fullmatch(r"[0-9]+", a.get("profile_id") or "")
        and a.get("before_editor")
        and not a.get("in_article")
        and not a.get("in_nav")
        and not a.get("has_comment")
        and " ".join((a.get("label") or "").split()).casefold() == expected
    ]
    from .facebook_reading import checked_composer_review

    check = checked_composer_review(payload["target"], result.get("composer_review"))
    author_ok = (
        matches_url
        and check["ready"]
        and not result.get("interaction_skip")
        and not result.get("comments_disabled")
        and result.get("external_interactions") == 0
        and check["author"] == " ".join(payload["source_author_id"].split())
    )
    linked = author_ok and check.get("thread_basis") == "linked_comment"
    editors = result.get("editor_diagnostics") or []
    controls = [c for editor in editors for c in (editor.get("nearby") or [])]
    return dict(
        inspect_only=True,
        submitted=False,
        target_verified=author_ok,
        exact_reel=matches_url,
        read_state=result.get("read_state"),
        reason=result.get("reason") or check.get("reason"),
        author_basis=check.get("author_basis"),
        thread_basis=check.get("thread_basis"),
        submit_control=check["button"],
        publication_authorized=False,
        matching_header_links=len(headers),
        linked_discussion=linked,
        visible_editors=layout.get("visible_editors"),
        nearby_controls=len(controls),
        comment_control_opened=result.get("reel_comment_control_opened"),
        restricted=bool(result.get("interaction_skip")),
    )


def current(db):
    row = db.execute("SELECT value FROM meta WHERE key=?", (KEY,)).fetchone()
    return json.loads(row[0]) if row else {}


def write(db, record):
    db.execute(
        "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (KEY, canonical(record)),
    )


def request(engine, task_id, item_id):
    release = os.getenv("AP_MANAGED_RELEASE")
    if not release or not getattr(engine, "local_browser_checks", None):
        raise Conflict("ManagedDesktopMcpRequired")
    item = eligible(engine, task_id, item_id)
    now = engine.clock()
    job = dict(
        id=uuid4().hex,
        release=release,
        state="queued",
        task_id=task_id,
        item_id=item_id,
        account_id=item["payload"]["account_id"],
        payload_hash=item["payload_hash"],
        created_at=now,
        start_by=now + 25,
        expires_at=now + 235,
    )
    with engine.store.connect(write=True) as db:
        if reason := outbound_blocker(db):
            raise Conflict(reason)
        old = current(db)
        if old.get("state") in ("queued", "running") and old.get("expires_at", 0) > now:
            raise Conflict("AccountInspectionBusy")
        write(db, job)
        Store.audit(
            db, "desktop.requested_control_check", {"id": job["id"], "item": item_id}, task_id, now
        )
    deadline = time.monotonic() + 235
    while time.monotonic() < deadline:
        time.sleep(0.5)
        with engine.store.connect() as db:
            result = current(db)
        if result.get("id") != job["id"]:
            raise Conflict("AccountInspectionSuperseded")
        if result["state"] == "finished":
            return result["result"]
        if result["state"] == "failed":
            raise Conflict(result["reason"])
        if result["state"] == "queued" and engine.clock() >= job["start_by"]:
            break
    raise Conflict("AccountInspectionExpired")


def tick(engine):
    """Only the managed desktop worker claims an explicitly requested check, at most once."""
    with engine.store.connect() as db:
        if current(db).get("state") != "queued":
            return
    with engine.store.connect(write=True) as db:
        job = current(db)
        if job.get("state") != "queued":
            return
        if (
            not job.get("release")
            or job["release"] != os.getenv("AP_MANAGED_RELEASE")
            or outbound_blocker(db)
            or not job["created_at"] <= engine.clock() < job["start_by"]
        ):
            write(db, dict(job, state="failed", reason="AccountInspectionExpired"))
            return
        write(db, dict(job, state="running"))
    try:
        final = dict(job, state="finished", result=observe(engine, job))
    except Exception as exc:
        code = safe_code(getattr(exc, "safe_code", type(exc).__name__))
        if isinstance(exc, Conflict):
            import re

            if re.fullmatch(
                r"(?:XReplyInspection|FacebookRead[A-Za-z]+)[/: ]+[A-Za-z_0-9]{1,80}(?:/[A-Za-z_0-9]{1,80})?",
                str(exc),
            ):
                code = str(exc)
            else:
                code = safe_code(str(exc), code)
        final = dict(job, state="failed", reason=code)
    with engine.store.connect(write=True) as db:
        if current(db).get("id") == job["id"]:
            write(db, final)
        Store.audit(
            db,
            "desktop.finished_control_check",
            {"id": job["id"], "state": final["state"]},
            job["task_id"],
            engine.clock(),
        )

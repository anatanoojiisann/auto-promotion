"""Account-scoped desktop executor registration and durable work reservation."""

import hashlib
import hmac
import json
import re
import secrets
import shutil
from pathlib import Path

from . import desktop_site as site
from . import facebook_chrome_reading as chrome_read
from . import facebook_reel_review as reels
from . import r73_receipt_extension as r73_extension
from .core import Conflict
from .executor_version import (
    BOUND_BUILDS,
    BOUND_VERSION,
    BUILD,
    CHROME_BUILD,
    CHROME_VERSION,
    PREVIOUS_CHROME_BUILD,
    PREVIOUS_CHROME_VERSION,
    REEL_BUILDS,
    REEL_VERSION,
    VERSION,
)
from .meta_browser import MetaBrowser, desktop_not_before
from .models import canonical
from .store import Store

API_PATH = "/api/meta-browser/local-executor"
PROTOCOL = 1

ACCOUNT_EXTENSION_VERSIONS = dict.fromkeys(
    (site.account("fb_primary"), chrome_read.CHROME_ACCOUNT, site.account("ig_primary")), VERSION
)
ACCOUNT_EXTENSION_VERSIONS[chrome_read.CHROME_ACCOUNT] = CHROME_VERSION

ACCOUNT_EXTENSION_VERSIONS.update(dict.fromkeys(REEL_BUILDS, REEL_VERSION))
ACCOUNT_EXTENSION_VERSIONS.update(dict.fromkeys(BOUND_BUILDS, BOUND_VERSION))
BUILD_KEY = "desktop.build:"


def bundle(account, version):
    """An open Facebook tab can finish on the prior pinned bundle during handoff."""
    if account in r73_extension.BUILDS and version == r73_extension.VERSION:
        return version, r73_extension.BUILDS[account]
    if account in BOUND_BUILDS and version == BOUND_VERSION:
        return BOUND_VERSION, BOUND_BUILDS[account]
    if account in REEL_BUILDS and version == REEL_VERSION:
        return REEL_VERSION, REEL_BUILDS[account]
    if account == chrome_read.CHROME_ACCOUNT:
        if version == PREVIOUS_CHROME_VERSION:
            return PREVIOUS_CHROME_VERSION, PREVIOUS_CHROME_BUILD
        return CHROME_VERSION, CHROME_BUILD
    return VERSION, BUILD


def observed_build(body, version, previous, now, account=None):
    """Recent evidence is diagnostic only. Never authorize from this record."""
    expected, digest = bundle(account, version)
    state = build_state(body, digest)
    if version != expected or not state["worker_ok"]:
        return state
    if state["content_ok"]:
        state["last_confirmed"] = now
    elif (
        body.get("operation", "poll") == "poll"
        and body.get("content_build") == ""
        and previous.get("worker_ok")
        and previous.get("expected") == digest
        and 0 <= now - previous.get("last_confirmed", -7200) <= 3600
    ):
        state["last_confirmed"] = previous["last_confirmed"]
    return state


def build_state(body, digest=BUILD):
    worker = body.get("worker_build") == digest
    return {
        "worker_ok": worker,
        "content_ok": worker and body.get("content_build") == digest,
        "expected": digest,
    }


class DesktopExecutor:
    def __init__(self, engine):
        self.engine, self.store = engine, engine.store
        self.directory = Path(self.store.path).parent / "desktop-executor-bindings"

    def enroll(self, account_id, output, *, r73=False):
        browser = MetaBrowser(self.engine)
        connection = browser.connection(account_id)
        from .desktop_identity import supported

        account = self.engine.account(account_id)
        if (
            account["mode"] != "live"
            or account["disabled"]
            or not supported({**connection, "platform": account["platform"]})
        ):
            raise Conflict("RegisteredDesktopAccountRequired")
        folder = Path(output).resolve()
        if folder.exists() and any(folder.iterdir()):
            raise Conflict("ExecutorOutputMustBeEmpty")
        folder.mkdir(parents=True, exist_ok=True)
        assets = (
            Path(__file__).parent
            / "web"
            / (
                "desktop-executor"
                if account_id == chrome_read.CHROME_ACCOUNT
                else "desktop-executor-135"
            )
        )
        if account_id in BOUND_BUILDS:
            assets = assets.parent / (
                "bound-tabbit" if account_id == chrome_read.TABBIT_ACCOUNT else "bound-instagram"
            )
        elif account_id in REEL_BUILDS:
            assets = assets.parent / ("reel-" + reels.BROWSERS[account_id])
        if r73:
            for name, data in r73_extension.assets(account_id).items():
                (folder / name).write_text(data, encoding="utf-8", newline="\n")
        else:
            for source in assets.iterdir():
                shutil.copyfile(source, folder / source.name)
        token = secrets.token_urlsafe(32)
        executor = "desktop-" + secrets.token_hex(12)
        settings = {
            "accountId": account_id,
            "executorId": executor,
            "executorToken": token,
            "profileUrl": connection["profile_url"],
            "identity": connection["identity"],
            "browser": connection["browser"],
            "platform": account["platform"],
        }
        if account_id == chrome_read.TABBIT_ACCOUNT:
            settings["boundTabbitAccountId"] = account_id
        (folder / "config.json").write_text(canonical(settings), encoding="utf-8")
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        if not r73:
            manifest["version"] = ACCOUNT_EXTENSION_VERSIONS.get(account_id, manifest["version"])
        host = (
            "https://www.instagram.com/*"
            if account["platform"] == "instagram"
            else "https://www.facebook.com/*"
        )
        manifest["host_permissions"] = ["http://127.0.0.1/*", host]
        manifest["content_scripts"][0]["matches"] = [host]
        (folder / "manifest.json").write_text(canonical(manifest), encoding="utf-8")
        self.directory.mkdir(exist_ok=True)
        binding = {
            "executor_id": executor,
            "account_id": account_id,
            "browser": connection["browser"],
            "profile_url": connection["profile_url"],
            "identity": connection["identity"],
            "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
        }
        (self.directory / (account_id + ".json")).write_text(canonical(binding), encoding="utf-8")
        with self.store.connect(write=True) as db:
            db.execute(
                "UPDATE desktop_executors SET state='revoked' WHERE account_id=?", (account_id,)
            )
            db.execute(
                "INSERT INTO desktop_executors VALUES(?,?,?,?,?,?)",
                (executor, account_id, connection["browser"], PROTOCOL, 0, "enrolled"),
            )
            Store.audit(
                db,
                "desktop.executor_enrolled",
                {"account_id": account_id, "executor_id": executor},
                now=self.engine.clock(),
            )
        return {
            "account_id": account_id,
            "executor_id": executor,
            "extension_directory": str(folder),
            "state": "awaiting_browser",
            "protocol": PROTOCOL,
        }

    def authenticate(self, request, body):
        account = body.get("account_id", "")
        executor = body.get("executor_id", "")
        token = request.headers.get("authorization", "")
        origin = request.headers.get("origin", "")
        if (
            not isinstance(account, str)
            or not re.fullmatch(r"acc-[a-f0-9]+", account)
            or not request.client
            or request.client.host not in {"127.0.0.1", "::1"}
            or not re.fullmatch(r"Bearer [A-Za-z0-9_-]{43}", token)
            or (origin and not re.fullmatch(r"chrome-extension://[a-p]{32}", origin))
        ):
            raise PermissionError("ExecutorAuthenticationRequired")
        try:
            binding = json.loads((self.directory / (account + ".json")).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise PermissionError("ExecutorAuthenticationRequired") from None
        connection = MetaBrowser(self.engine).connection(account)
        if (
            binding.get("executor_id") != executor
            or any(binding.get(k) != connection[k] for k in ("identity", "browser", "profile_url"))
            or not hmac.compare_digest(
                hashlib.sha256(token[7:].encode()).hexdigest(), binding.get("token_sha256", "")
            )
        ):
            raise PermissionError("ExecutorAuthenticationRequired")
        registered = self.store.one(
            "SELECT * FROM desktop_executors WHERE id=? AND state<>'revoked'", (executor,)
        )
        if (
            not registered
            or type(body.get("protocol")) is not int
            or body.get("protocol") != PROTOCOL
        ):
            raise PermissionError("ExecutorProtocolOrBindingInvalid")
        return binding

    def exchange(self, request, body):
        binding = self.authenticate(request, body)
        account, executor = binding["account_id"], binding["executor_id"]
        now = self.engine.clock()
        version = body.get("client_version")
        if (
            not isinstance(version, str)
            or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", version)
            or len(version) > 32
        ):
            version = None
        with self.store.connect(write=True) as db:
            db.execute(
                "UPDATE desktop_executors SET heartbeat_at=?,state='online' WHERE id=?",
                (now, executor),
            )
            db.execute(
                "INSERT INTO desktop_executor_versions VALUES(?,?) ON CONFLICT(executor_id) DO UPDATE "
                "SET version=excluded.version WHERE version IS NOT excluded.version",
                (executor, version),
            )
            if account in ACCOUNT_EXTENSION_VERSIONS:
                prior = db.execute(
                    "SELECT value FROM meta WHERE key=?", (BUILD_KEY + executor,)
                ).fetchone()
                evidence = observed_build(
                    body, version, json.loads(prior[0]) if prior else {}, now, account
                )
                db.execute(
                    "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value "
                    "WHERE value<>excluded.value",
                    (BUILD_KEY + executor, canonical(evidence)),
                )
        browser = MetaBrowser(self.engine)
        operation = body.get("operation", "poll")
        expected_version, expected_digest = bundle(account, version)
        r73_client = account in r73_extension.BUILDS and version == r73_extension.VERSION
        bound = account in BOUND_BUILDS and (version == BOUND_VERSION or r73_client)
        reel_client = account in REEL_BUILDS and (version == REEL_VERSION or bound or r73_client)
        fb_reader = chrome_read.is_bound(binding) or (bound and chrome_read.tabbit_bound(binding))
        if account in ACCOUNT_EXTENSION_VERSIONS and operation in {
            "poll",
            "read_result",
            "begin",
            "guard",
        }:
            build = build_state(body, expected_digest)
            if (
                version != expected_version
                or not build["worker_ok"]
                or (operation != "poll" and not build["content_ok"])
            ):
                if operation == "poll":
                    return {
                        "job": None,
                        "next_check_seconds": 30,
                        "reason": "DesktopExecutorUpgradeRequired",
                    }
                raise Conflict("DesktopScriptBuildMismatch")
        if operation == "reel_result":
            if not reel_client or not all(
                build_state(body, expected_digest)[k] for k in ("worker_ok", "content_ok")
            ):
                raise Conflict("ReelExecutorReloadRequired")
            return reels.finish(self.engine, binding, body)
        if operation == "poll":
            if account in ACCOUNT_EXTENSION_VERSIONS and version != expected_version:
                return {
                    "job": None,
                    "next_check_seconds": 30,
                    "reason": "DesktopExecutorUpgradeRequired",
                }
            if reel_client:
                review = reels.reserve(self.engine, binding)
                if review:
                    return {"job": None, "reel_review": review}
            if fb_reader:
                read_job = chrome_read.reserve(self.engine, binding)
                if read_job:
                    return {"job": None, "read_job": read_job}
            if binding["profile_url"].startswith("https://www.instagram.com/"):
                from .instagram_reading import reserve

                read_job = reserve(self.engine, binding)
                if read_job:
                    return {"job": None, "read_job": read_job}
            return self.reserve(browser, binding, r73_client=r73_client)
        if operation in ("read_result", "read_error") and fb_reader:
            if version != expected_version:
                raise Conflict("DesktopExecutorUpgradeRequired")
            return chrome_read.finish(self.engine, binding, body)
        if operation == "read_result":
            from .instagram_reading import finish

            return finish(self.engine, binding, body)
        if operation == "read_error" and binding["profile_url"].startswith(
            "https://www.instagram.com/"
        ):
            from .instagram_reading import finish_error

            return finish_error(self.engine, binding, body)
        item_id = body.get("item_id", "")
        row = self.store.one(
            "SELECT * FROM desktop_reservations WHERE item_id=? AND executor_id=?",
            (item_id, executor),
        )
        item = self.store.one("SELECT * FROM items WHERE id=? AND account_id=?", (item_id, account))
        if not row or not item:
            raise Conflict("ExecutorReservationRequired")
        if operation == "preflight_error":
            stage = body.get("stage")
            reason = body.get("reason")
            if (
                stage
                not in {"identity", "open_target", "review_context", "prepare_editor", "begin"}
                or not isinstance(reason, str)
                or not re.fullmatch(r"[A-Za-z0-9_]{1,80}", reason)
            ):
                raise ValueError("DesktopPreflightErrorInvalid")
            with self.store.connect(write=True) as db:
                current = db.execute(
                    "SELECT i.status,i.attempt_id,r.reserved_at,r.expires_at FROM items i "
                    "JOIN desktop_reservations r ON r.item_id=i.id WHERE i.id=? AND r.executor_id=?",
                    (item_id, executor),
                ).fetchone()
                if (
                    not current
                    or current["reserved_at"] != body.get("reservation_at")
                    or current["expires_at"] <= now
                    or current["status"] != "not_attempted"
                    or current["attempt_id"]
                ):
                    return {"recorded": False}
                prior = db.execute(
                    "SELECT * FROM desktop_preflight_backoff WHERE item_id=?", (item_id,)
                ).fetchone()
                if prior and prior["reservation_at"] == current["reserved_at"]:
                    return {"recorded": True, "retry_at": prior["retry_at"]}
                from .preflight_hold import record

                record(db, item, stage, reason, now)
                failures = prior["failures"] + 1 if prior else 1
                retry_at = now + min(900, 120 * 2 ** min(failures - 1, 3))
                db.execute(
                    "INSERT INTO desktop_preflight_backoff VALUES(?,?,?,?) ON CONFLICT(item_id) DO UPDATE "
                    "SET failures=excluded.failures,retry_at=excluded.retry_at,reservation_at=excluded.reservation_at",
                    (item_id, failures, retry_at, current["reserved_at"]),
                )
                db.execute(
                    "INSERT INTO desktop_executor_preflight_errors VALUES(?,?,?,?,?) ON CONFLICT(item_id) "
                    "DO UPDATE SET executor_id=excluded.executor_id,stage=excluded.stage,reason=excluded.reason,"
                    "observed_at=excluded.observed_at",
                    (item_id, executor, stage, reason, now),
                )
                Store.audit(
                    db,
                    "desktop.executor_preflight_error",
                    {
                        "item_id": item_id,
                        "stage": stage,
                        "reason": reason,
                        "retry_at": retry_at,
                    },
                    item["task_id"],
                    now,
                )
            return {"recorded": True}
        if operation == "result":
            if not isinstance(body.get("receipt"), dict):
                raise ValueError("ExecutorReceiptRequired")
            receipt = body["receipt"]
            if "reel_row" in receipt:
                trusted = reel_client and all(
                    build_state(body, expected_digest)[k] for k in ("worker_ok", "content_ok")
                )
                receipt = (
                    reels.instant(self.engine, binding, item_id, receipt)
                    if trusted
                    else {"status": "unknown"}
                )
            from .r73_receipts import task_scope

            with self.store.connect() as db:
                r73 = task_scope(db, item["task_id"])
            if r73:
                deferred = (
                    r73_client
                    and receipt.get("status") == "unknown"
                    and receipt.get("r73_deferred") is True
                    and build_state(body, expected_digest)["worker_ok"]
                )
                snapshot = (
                    receipt.get("r73_visible")
                    if (deferred and build_state(body, expected_digest)["content_ok"])
                    else None
                )
                result = browser.result(
                    item_id,
                    receipt,
                    body.get("owner"),
                    _executor_checked=not deferred,
                    _executor_visible=snapshot,
                )
                if result.get("status") == "unknown" and result.get("r73_receipt"):
                    # Acknowledge durable handoff without reviving the old auto-reader.
                    return dict(
                        result, status=result["r73_receipt"]["state"], native_status="unknown"
                    )
            else:
                result = browser.result(item_id, receipt, body.get("owner"))
            if not r73 and result.get("status") == "unknown" and chrome_read.is_bound(binding):
                from .rolling_receipt import enqueue

                try:
                    enqueue(self.engine, binding, item_id)
                except Exception as exc:
                    self.store.audit_best_effort(
                        "meta_browser.independent_read_unavailable",
                        {"item_id": item_id, "error": type(exc).__name__},
                        task_id=item["task_id"],
                    )
            return result
        if row["expires_at"] <= now:
            raise Conflict("ExecutorReservationExpired")
        if operation == "begin":
            proof = body.get("proof") or {}
            if not isinstance(proof, dict):
                raise ValueError("ExecutorProofRequired")
            if binding["profile_url"].startswith("https://www.instagram.com/"):
                from .instagram_reading import outbound_review

                target = json.loads(item["payload"])["target"]
                review = outbound_review(
                    self.engine, item_id, item["payload_hash"], target, self.engine.clock()
                )
                if review:
                    proof = {**proof, "latest_reply_review": review}
            observation = proof.get("identity_observation")
            try:
                if observation:
                    browser.observe(account, observation)
                if (
                    binding["profile_url"].startswith("https://www.instagram.com/")
                    and proof.get("target") != target
                ):
                    begun = browser.begin(item_id, proof, enrolled_executor=executor)
                else:
                    begun = browser.begin(item_id, proof)
            except (Conflict, ValueError) as exc:
                # The extension intentionally reports generic HTTP failures. Record a
                # local reason without logging the proof, platform text or credentials.
                with self.store.connect(write=True) as db:
                    at = self.engine.clock()
                    earliest = desktop_not_before(db, item_id, self.engine.clock())
                    code = "DesktopBeginRejected"
                    if earliest is not None and earliest > at:
                        code = "DesktopPacingWait"
                    elif str(exc) in {
                        "LocalPrimaryAccountNotAuthorized",
                        "TaskChannelHandoffBusy",
                        "DesktopIdentityMismatch",
                        "DesktopIdentityUnverified",
                        "MetaBrowserRecheckRequired",
                        "InstagramLatestReplyReviewRequired",
                    }:
                        code = str(exc)
                    elif str(exc).startswith("任务尚未到期"):
                        code = "DesktopQueueUnavailable"
                    elif str(exc).startswith("提交前需要"):
                        code = "DesktopProofInvalid"
                    elif str(exc).startswith("请先在原浏览器"):
                        code = "DesktopIdentityUnverified"
                    elif str(exc).startswith("浏览器已被"):
                        code = "DesktopResourceBusy"
                    elif str(exc).startswith("统一任务"):
                        code = "DesktopClaimRejected"
                    Store.audit(
                        db,
                        "desktop.begin_rejected",
                        {
                            "item_id": item_id,
                            "reason": code,
                            "not_before": earliest,
                        },
                        item["task_id"],
                        at,
                    )
                raise
            with self.store.connect(write=True) as db:
                db.execute(
                    "DELETE FROM desktop_executor_preflight_errors WHERE item_id=?", (item_id,)
                )
                db.execute("DELETE FROM desktop_preflight_backoff WHERE item_id=?", (item_id,))
                db.execute(
                    "UPDATE desktop_reservations SET expires_at=? WHERE item_id=? AND executor_id=?",
                    (begun["expires_at"], item_id, executor),
                )
            return begun
        if operation == "guard":
            return browser.guard(item_id, body.get("owner"))
        raise ValueError("UnknownExecutorOperation")

    def reserve(self, browser, binding, *, r73_client=False):
        now = self.engine.clock()
        account, executor = binding["account_id"], binding["executor_id"]
        jobs = browser.pending()["jobs"]
        pending = [
            job
            for job in jobs
            if job["account_id"] == account
            and job["due"]
            and not job.get("blocker")
            and not job.get("needs_latest_reply_review")
            and not job["payload"].get("media")
            and job["payload"]["action"] in {"comment", "reply"}
        ]
        if not pending:
            if binding["profile_url"].startswith("https://www.instagram.com/"):
                from .instagram_refresh import reserve_refresh

                refresh = reserve_refresh(self.engine, binding, jobs)
                if refresh:
                    return {"job": None, "read_job": refresh}
            return {"job": None, "next_check_seconds": 30}
        with self.store.connect(write=True) as db:
            # Reservation only navigates the browser. The normal begin boundary owns the send lease.
            from .r73_receipts import task_scope

            for job in pending:
                if task_scope(db, job["task_id"]):
                    if not r73_client:
                        continue
                    job = dict(job, r73_defer_receipt=True)
                now = self.engine.clock()
                earliest = desktop_not_before(db, job["item_id"], now)
                if earliest is None or earliest > now or now >= job["expires_at"]:
                    continue
                if db.execute(
                    "SELECT 1 FROM account_lanes WHERE account_id=? AND expires_at>?",
                    (account, now),
                ).fetchone():
                    continue
                occupied = db.execute(
                    "SELECT * FROM desktop_reservations WHERE item_id=?", (job["item_id"],)
                ).fetchone()
                if occupied and occupied["expires_at"] > now:
                    continue
                db.execute(
                    "INSERT INTO desktop_reservations VALUES(?,?,?,?) ON CONFLICT(item_id) DO UPDATE SET "
                    "executor_id=excluded.executor_id,reserved_at=excluded.reserved_at,expires_at=excluded.expires_at",
                    (job["item_id"], executor, now, min(now + 120, job["expires_at"])),
                )
                Store.audit(
                    db,
                    "desktop.executor_reserved",
                    {"executor_id": executor, "item_id": job["item_id"]},
                    job["task_id"],
                    now,
                )
                if binding["profile_url"].startswith("https://www.instagram.com/"):
                    from .instagram_post_view import reviewed_view

                    route = reviewed_view(
                        db,
                        job["item_id"],
                        job["payload_hash"],
                        job["payload"],
                        account,
                        executor,
                        now,
                    )
                    if route:
                        job = {**job, "payload": {**job["payload"], "target": route[0]}}
                        Store.audit(
                            db,
                            "desktop.instagram_post_view",
                            {"item_id": job["item_id"], "read_id": route[2]},
                            job["task_id"],
                            now,
                        )
                return {"job": {**job, "reservation_at": now}}
        return {"job": None, "next_check_seconds": 30}

    def revoke(self, account_id):
        if not re.fullmatch(r"acc-[a-f0-9]+", account_id):
            raise ValueError("AccountIDRequired")
        with self.store.connect(write=True) as db:
            db.execute(
                "UPDATE desktop_executors SET state='revoked' WHERE account_id=?", (account_id,)
            )
            Store.audit(
                db, "desktop.executor_revoked", {"account_id": account_id}, now=self.engine.clock()
            )
        (self.directory / (account_id + ".json")).unlink(missing_ok=True)
        return {"account_id": account_id, "state": "revoked"}

    def status(self):
        now = self.engine.clock()
        expected = json.loads(
            (Path(__file__).parent / "web/desktop-executor/manifest.json").read_text(
                encoding="utf-8"
            )
        )["version"]
        rows = self.store.rows(
            "SELECT e.*,v.version AS reported_version FROM desktop_executors e "
            "LEFT JOIN desktop_executor_versions v ON v.executor_id=e.id ORDER BY e.account_id"
        )
        result = []
        for row in rows:
            record = dict(row)
            configured = record["account_id"] in ACCOUNT_EXTENSION_VERSIONS
            account_expected, digest = (
                bundle(record["account_id"], record["reported_version"])
                if configured
                else (expected, None)
            )
            info = self.store.one("SELECT value FROM meta WHERE key=?", (BUILD_KEY + record["id"],))
            build = json.loads(info["value"]) if info else {}
            version_ok = record["reported_version"] == account_expected
            worker_ok = (
                version_ok and build.get("expected") == digest and build.get("worker_ok") is True
            )
            verified = worker_ok and build.get("content_ok") is True
            online = (
                record["state"] != "revoked"
                and record["protocol"] == PROTOCOL
                and 0 <= now - record["heartbeat_at"] <= 70
            )
            result.append(
                {
                    **record,
                    "expected_version": account_expected,
                    "expected_build": digest,
                    "build_state": (
                        "offline"
                        if not online
                        else "unmanaged"
                        if not configured
                        else "verified"
                        if verified
                        else "awaiting_content"
                        if worker_ok
                        else "upgrade_required"
                    ),
                    "content_last_verified_at": build.get("last_confirmed") if worker_ok else None,
                    "matches_release": (worker_ok if configured else version_ok),
                    "online": record["state"] != "revoked"
                    and record["protocol"] == PROTOCOL
                    and 0 <= now - record["heartbeat_at"] <= 70,
                }
            )
        return result

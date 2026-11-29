"""Account-scoped desktop executor registration and durable work reservation."""

import hashlib
import hmac
import json
import re
import secrets
import shutil
from pathlib import Path

from .core import Conflict
from .meta_browser import MetaBrowser
from .models import canonical
from .store import Store

API_PATH = "/api/meta-browser/local-executor"
PROTOCOL = 1


class DesktopExecutor:
    def __init__(self, engine):
        self.engine, self.store = engine, engine.store
        self.directory = Path(self.store.path).parent / "desktop-executor-bindings"

    def enroll(self, account_id, output):
        browser = MetaBrowser(self.engine)
        connection = browser.connection(account_id)
        from .desktop_identity import supported

        account = self.engine.account(account_id)
        if account["mode"] != "live" or account["disabled"] or not supported({**connection, "platform": account["platform"]}):
            raise Conflict("RegisteredDesktopAccountRequired")
        folder = Path(output).resolve()
        if folder.exists() and any(folder.iterdir()):
            raise Conflict("ExecutorOutputMustBeEmpty")
        folder.mkdir(parents=True, exist_ok=True)
        assets = Path(__file__).parent / "web" / "desktop-executor"
        for source in assets.iterdir():
            shutil.copyfile(source, folder / source.name)
        token = secrets.token_urlsafe(32)
        executor = "desktop-" + secrets.token_hex(12)
        settings = {"accountId": account_id, "executorId": executor, "executorToken": token,
                    "profileUrl": connection["profile_url"], "identity": connection["identity"],
                    "browser": connection["browser"], "platform": account["platform"]}
        (folder / "config.json").write_text(canonical(settings), encoding="utf-8")
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        host = "https://www.instagram.com/*" if account["platform"] == "instagram" else "https://www.facebook.com/*"
        manifest["host_permissions"] = ["http://127.0.0.1/*", host]
        manifest["content_scripts"][0]["matches"] = [host]
        (folder / "manifest.json").write_text(canonical(manifest), encoding="utf-8")
        self.directory.mkdir(exist_ok=True)
        binding = {"executor_id": executor, "account_id": account_id, "browser": connection["browser"],
                   "profile_url": connection["profile_url"], "identity": connection["identity"],
                   "token_sha256": hashlib.sha256(token.encode()).hexdigest()}
        (self.directory / (account_id + ".json")).write_text(canonical(binding), encoding="utf-8")
        with self.store.connect(write=True) as db:
            db.execute("UPDATE desktop_executors SET state='revoked' WHERE account_id=?", (account_id,))
            db.execute("INSERT INTO desktop_executors VALUES(?,?,?,?,?,?)",
                       (executor, account_id, connection["browser"], PROTOCOL, 0, "enrolled"))
            Store.audit(db, "desktop.executor_enrolled", {"account_id": account_id, "executor_id": executor},
                        now=self.engine.clock())
        return {"account_id": account_id, "executor_id": executor, "extension_directory": str(folder),
                "state": "awaiting_browser", "protocol": PROTOCOL}

    def authenticate(self, request, body):
        account = body.get("account_id", "")
        executor = body.get("executor_id", "")
        token = request.headers.get("authorization", "")
        origin = request.headers.get("origin", "")
        if (not isinstance(account, str) or not re.fullmatch(r"acc-[a-f0-9]+", account)
                or not request.client or request.client.host not in {"127.0.0.1", "::1"}
                or not re.fullmatch(r"Bearer [A-Za-z0-9_-]{43}", token)
                or (origin and not re.fullmatch(r"chrome-extension://[a-p]{32}", origin))):
            raise PermissionError("ExecutorAuthenticationRequired")
        try:
            binding = json.loads((self.directory / (account + ".json")).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise PermissionError("ExecutorAuthenticationRequired") from None
        connection = MetaBrowser(self.engine).connection(account)
        if (binding.get("executor_id") != executor or
                any(binding.get(k) != connection[k] for k in ("identity", "browser", "profile_url")) or
                not hmac.compare_digest(hashlib.sha256(token[7:].encode()).hexdigest(), binding.get("token_sha256", ""))):
            raise PermissionError("ExecutorAuthenticationRequired")
        registered = self.store.one("SELECT * FROM desktop_executors WHERE id=? AND state<>'revoked'", (executor,))
        if not registered or type(body.get("protocol")) is not int or body.get("protocol") != PROTOCOL:
            raise PermissionError("ExecutorProtocolOrBindingInvalid")
        return binding

    def exchange(self, request, body):
        binding = self.authenticate(request, body)
        account, executor = binding["account_id"], binding["executor_id"]
        now = self.engine.clock()
        with self.store.connect(write=True) as db:
            db.execute("UPDATE desktop_executors SET heartbeat_at=?,state='online' WHERE id=?", (now, executor))
        browser = MetaBrowser(self.engine)
        operation = body.get("operation", "poll")
        if operation == "poll":
            return self.reserve(browser, binding)
        item_id = body.get("item_id", "")
        row = self.store.one("SELECT * FROM desktop_reservations WHERE item_id=? AND executor_id=?", (item_id, executor))
        item = self.store.one("SELECT * FROM items WHERE id=? AND account_id=?", (item_id, account))
        if not row or not item:
            raise Conflict("ExecutorReservationRequired")
        if operation == "result":
            if not isinstance(body.get("receipt"), dict):
                raise ValueError("ExecutorReceiptRequired")
            return browser.result(item_id, body.get("receipt", {}), body.get("owner"))
        if row["expires_at"] <= now:
            raise Conflict("ExecutorReservationExpired")
        if operation == "begin":
            proof = body.get("proof") or {}
            if not isinstance(proof, dict):
                raise ValueError("ExecutorProofRequired")
            observation = proof.get("identity_observation")
            if observation:
                browser.observe(account, observation)
            begun = browser.begin(item_id, proof)
            with self.store.connect(write=True) as db:
                db.execute("UPDATE desktop_reservations SET expires_at=? WHERE item_id=? AND executor_id=?",
                           (begun["expires_at"], item_id, executor))
            return begun
        if operation == "guard":
            return browser.guard(item_id, body.get("owner"))
        raise ValueError("UnknownExecutorOperation")

    def reserve(self, browser, binding):
        now = self.engine.clock()
        account, executor = binding["account_id"], binding["executor_id"]
        pending = browser.pending()
        with self.store.connect(write=True) as db:
            # Reservation only navigates the browser. The normal begin boundary owns the send lease.
            for job in pending["jobs"]:
                if job["account_id"] != account or not job["due"] or job.get("blocker"):
                    continue
                payload = job["payload"]
                if payload.get("media") or payload["action"] not in {"comment", "reply"}:
                    continue
                occupied = db.execute("SELECT * FROM desktop_reservations WHERE item_id=?", (job["item_id"],)).fetchone()
                if occupied and occupied["expires_at"] > now:
                    continue
                db.execute("INSERT INTO desktop_reservations VALUES(?,?,?,?) ON CONFLICT(item_id) DO UPDATE SET "
                           "executor_id=excluded.executor_id,reserved_at=excluded.reserved_at,expires_at=excluded.expires_at",
                           (job["item_id"], executor, now, min(now + 120, job["expires_at"])))
                Store.audit(db, "desktop.executor_reserved",
                            {"executor_id": executor, "item_id": job["item_id"]}, job["task_id"], now)
                return {"job": job}
        return {"job": None, "next_check_seconds": 30}

    def revoke(self, account_id):
        if not re.fullmatch(r"acc-[a-f0-9]+", account_id):
            raise ValueError("AccountIDRequired")
        with self.store.connect(write=True) as db:
            db.execute("UPDATE desktop_executors SET state='revoked' WHERE account_id=?", (account_id,))
            Store.audit(db, "desktop.executor_revoked", {"account_id": account_id}, now=self.engine.clock())
        (self.directory / (account_id + ".json")).unlink(missing_ok=True)
        return {"account_id": account_id, "state": "revoked"}

    def status(self):
        now = self.engine.clock()
        rows = self.store.rows("SELECT * FROM desktop_executors ORDER BY account_id")
        return [{**r, "online": r["state"] != "revoked" and r["protocol"] == PROTOCOL
                 and 0 <= now - r["heartbeat_at"] <= 70} for r in rows]

"""Wake an enrolled executor, never provision a profile or start work."""

import hashlib
import json
import os
import subprocess
import time
import uuid
from pathlib import Path

from . import desktop_site as site
from .core import Conflict
from .desktop_executor import DesktopExecutor
from .facebook_chrome_reading import TABBIT_ACCOUNT
from .local_release_control import outbound_blocker
from .store import Store

KEY = "local_instagram_edge_reconnect"
TTL = 30
CHROME_ACCOUNT = site.account("fb_secondary")
TABBIT_EXE = site.TABBIT_PATH
TABBIT_SHA256 = site.TABBIT_DIGEST


def enrolled_profile(directory, extension):
    """Accept only the original default profile with the exact enabled extension."""
    if not extension.is_dir() or not (extension / "manifest.json").is_file():
        return False
    for name in ("Secure Preferences", "Preferences"):
        try:
            prefs = json.loads((directory / name).read_text(encoding="utf-8"))
            settings = prefs["extensions"]["settings"]
        except (OSError, KeyError, TypeError, ValueError):
            continue
        if not isinstance(settings, dict):
            continue
        for config in settings.values():
            path = config.get("path") if isinstance(config, dict) else None
            if isinstance(path, str) and Path(path).is_absolute() and Path(path) == extension:
                return not config.get("disable_reasons") and config.get("state") != 0
    return False


def _eligible(engine, account_id):
    if os.name != "nt" or os.getenv("AP_MANAGED_ISOLATED") == "1":
        raise Conflict("RegisteredWindowsEdgeRequired")
    facebook = account_id in (CHROME_ACCOUNT, TABBIT_ACCOUNT)
    browser = {CHROME_ACCOUNT: "chrome", TABBIT_ACCOUNT: "tabbit"}.get(account_id, "edge")
    platform = "facebook" if facebook else "instagram"
    connector = "tabbit" if account_id == TABBIT_ACCOUNT else browser + "_browser_use"
    if facebook:
        account = engine.account(account_id)
        if (
            account.get("status") != "healthy"
            or account.get("outbound_block")
            or (account.get("cooldown_until") or 0) > engine.clock()
        ):
            raise Conflict("FacebookReaderUnavailable")
    with engine.store.connect() as db:
        if reason := outbound_blocker(db):
            raise Conflict(reason)
        if not db.execute(
            "SELECT 1 FROM meta_browser_accounts m JOIN accounts a ON a.id=m.account_id "
            "WHERE a.id=? AND a.platform=? AND a.mode='live' AND a.disabled=0 "
            "AND m.browser=? AND m.connector=?",
            (account_id, platform, browser, connector),
        ).fetchone():
            if account_id == TABBIT_ACCOUNT:
                raise Conflict("RegisteredFacebookTabbitRequired")
            raise Conflict(
                "RegisteredFacebookChromeRequired"
                if facebook
                else "RegisteredInstagramEdgeRequired"
            )
        if db.execute(
            "SELECT 1 FROM items i JOIN tasks t ON t.id=i.task_id "
            "WHERE i.account_id=? AND (t.state='active' OR i.status='executing') LIMIT 1",
            (account_id,),
        ).fetchone():
            raise Conflict("ActiveTaskNeedsSeparateReview")
    rows = [
        e
        for e in DesktopExecutor(engine).status()
        if e["account_id"] == account_id and e["state"] != "revoked" and e["browser"] == browser
    ]
    if len(rows) != 1:
        raise Conflict(
            "UniqueFacebookExecutorRequired" if facebook else "UniqueInstagramExecutorRequired"
        )
    if rows[0]["online"]:
        return None
    return rows[0]["id"]


def _launch(engine, account_id):
    extension = (
        Path(engine.store.path).resolve().parent / "desktop-executor-extensions" / account_id
    )
    chrome = account_id == CHROME_ACCOUNT
    vendor = {TABBIT_ACCOUNT: "Tabbit", CHROME_ACCOUNT: "Google/Chrome"}.get(
        account_id, "Microsoft/Edge"
    )
    profile = Path.home() / "AppData/Local" / vendor / "User Data/Default"
    if extension.resolve() != extension or profile.resolve() != profile:
        raise Conflict("ExecutorProfilePathChanged")
    if not enrolled_profile(profile, extension):
        if account_id == TABBIT_ACCOUNT:
            raise Conflict("ExistingTabbitExecutorProfileNotFound")
        raise Conflict(
            "ExistingChromeExecutorProfileNotFound"
            if chrome
            else "ExistingEdgeExecutorProfileNotFound"
        )
    if account_id == TABBIT_ACCOUNT:
        exe = TABBIT_EXE
        if (
            not exe.is_file()
            or exe.resolve() != exe
            or hashlib.sha256(exe.read_bytes()).hexdigest() != TABBIT_SHA256
        ):
            raise Conflict("TabbitInstallationChanged")
    else:
        exe = (
            Path(os.environ["ProgramFiles"]) / "Google/Chrome/Application/chrome.exe"
            if chrome
            else Path(os.environ["ProgramFiles(x86)"]) / "Microsoft/Edge/Application/msedge.exe"
        )
        if not exe.is_file():
            raise Conflict("ChromeNotInstalled" if chrome else "EdgeNotInstalled")
    # No debugging port, new profile, driver, sandbox flags or login URL.
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    subprocess.Popen(
        [str(exe), "--profile-directory=Default", "--start-minimized", "about:blank"],
        startupinfo=startup,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    return {"state": "waiting_for_heartbeat", "opened": True, "account_id": account_id}


def _read(db):
    row = db.execute("SELECT value FROM meta WHERE key=?", (KEY,)).fetchone()
    return json.loads(row[0]) if row else {}


def _save(db, value):
    db.execute(
        "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (KEY, json.dumps(value)),
    )


def request(engine, account_id):
    """One operator-initiated request. No persistent preference or auto-restart."""
    binding = _eligible(engine, account_id)
    if binding is None:
        return {"state": "already_online", "opened": False}
    with engine.store.connect(write=True) as db:
        if reason := outbound_blocker(db):
            raise Conflict(reason)
        now = engine.clock()
        prev = _read(db)
        if prev.get("expires_at", 0) > now and prev.get("state") in (
            "queued",
            "claimed",
            "waiting_for_heartbeat",
        ):
            if prev["account_id"] != account_id:
                raise Conflict("BrowserReconnectBusy")
            return prev
        value = dict(
            request_id=uuid.uuid4().hex,
            state="queued",
            account_id=account_id,
            executor=binding,
            release=os.getenv("AP_MANAGED_RELEASE"),
            requested_at=now,
            expires_at=now + TTL,
            opened=False,
        )
        _save(db, value)
        Store.audit(
            db,
            "desktop.reconnect_requested",
            {"account_id": account_id, "request_id": value["request_id"]},
            now=now,
        )
        return value


def reconnect(engine, account_id):
    if account_id in (CHROME_ACCOUNT, TABBIT_ACCOUNT):
        raise Conflict("RegisteredInstagramEdgeRequired")
    return _wait(engine, account_id)


def reconnect_tabbit(engine, account_id):
    if account_id != TABBIT_ACCOUNT:
        raise Conflict("RegisteredFacebookTabbitRequired")
    return _wait(engine, account_id)


def reconnect_chrome(engine, account_id):
    if account_id != CHROME_ACCOUNT:
        raise Conflict("RegisteredFacebookChromeRequired")
    return _wait(engine, account_id)


def _wait(engine, account_id):
    job = request(engine, account_id)
    end = time.monotonic() + TTL
    while job["state"] in ("queued", "claimed") and time.monotonic() < end:
        time.sleep(0.5)
        with engine.store.connect() as db:
            current = _read(db)
        if current.get("request_id") != job["request_id"]:
            raise Conflict("ReconnectStateChanged")
        job = current
    return {
        key: job[key]
        for key in ("state", "opened", "account_id", "reason", "expires_at")
        if key in job
    }


def tick(engine):
    """Only the resident sender may consume a fresh request. Never replay a claim."""
    with engine.store.connect() as db:
        if _read(db).get("state") != "queued":
            return
    with engine.store.connect(write=True) as db:
        job = _read(db)
        if job.get("state") != "queued":
            return
        if (
            not job.get("release")
            or job["release"] != os.getenv("AP_MANAGED_RELEASE")
            or outbound_blocker(db)
            or not job["requested_at"] <= engine.clock() < job["expires_at"]
        ):
            _save(db, {**job, "state": "expired"})
            return
        _save(db, {**job, "state": "claimed"})
    try:
        binding = _eligible(engine, job["account_id"])
        if binding is None:
            result = {"state": "already_online", "opened": False}
        elif binding != job["executor"]:
            raise Conflict("ExecutorBindingChanged")
        elif engine.clock() >= job["expires_at"]:
            result = {"state": "expired", "opened": False}
        else:
            result = _launch(engine, job["account_id"])
    except Exception as exc:
        result = {
            "state": "failed",
            "opened": False,
            "reason": str(exc) if isinstance(exc, Conflict) else type(exc).__name__,
        }
    with engine.store.connect(write=True) as db:
        if _read(db).get("request_id") == job["request_id"]:
            _save(db, {**job, **result})
        Store.audit(
            db,
            "desktop.reconnect_result",
            {"account_id": job["account_id"], "request_id": job["request_id"], **result},
            now=engine.clock(),
        )

"""Enroll a user-owned X account in an isolated, sandboxed Edge profile."""

import os
import re
import subprocess
from pathlib import Path
from urllib.parse import urlparse

from .backends.browser import identity, launch_context, navigate_home
from .backends.browser_status import check_context_status, check_status
from .backends.common import BackendError, account_lock, profile_path, save_profile
from .core import Conflict
from .models import AccountInput
from .store import Store
from .x_tabbit_binding import configured_profile


def open_login(directory):
    bases = [
        os.environ.get("ProgramFiles(x86)"),
        os.environ.get("ProgramFiles"),
        os.environ.get("LOCALAPPDATA"),
    ]
    candidates = [Path(base) / "Microsoft/Edge/Application/msedge.exe" for base in bases if base]
    edge = next((p for p in candidates if p.is_file()), None)
    if edge is None:
        raise Conflict("EdgeNotInstalled")
    directory.mkdir(parents=True, exist_ok=True)
    child = subprocess.Popen(
        [
            str(edge),
            "--user-data-dir=" + str(directory),
            "--no-first-run",
            "--no-default-browser-check",
            "--new-window",
            "https://x.com/i/flow/login",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return {"state": "awaiting_login", "pid": child.pid, "browser_channel": "msedge"}


def read_identity(root):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as runtime:
        context = launch_context(
            runtime,
            root,
            platform="x",
            browser_channel="msedge",
            headless=True,
            allow_automatic=True,
        )
        try:
            check_context_status(context)
            page = context.pages[0] if context.pages else context.new_page()
            page.set_default_timeout(15000)
            navigate_home(page, "x", timeout=30000)
            observed = identity("x", context, page)
            check_status(page)
            if urlparse(page.url).hostname not in {"x.com", "www.x.com"}:
                raise Conflict("XIdentityUnavailable")
            return observed
        finally:
            context.close()


def connect(engine, username, step):
    username = username.strip().removeprefix("@").lower()
    if not re.fullmatch("[a-z0-9_]{1,15}", username):
        raise Conflict("InvalidXUsername")
    label = "x-edge-" + username
    with account_lock("x", label):
        root = profile_path("x", label)
        directory = root / "browser-msedge"
        if directory.resolve() != directory:
            raise Conflict("UnexpectedEdgeProfilePath")
        for row in engine.store.rows(
            "SELECT backend_label FROM accounts WHERE platform='x' AND mode='live'"
        ):
            other = row["backend_label"]
            profile = configured_profile(other) or {}
            if (
                other == label
                or str(profile.get("identity", "")).removeprefix("@").lower() == username
            ):
                raise Conflict("XAccountAlreadyRegistered")
        settings = {
            "browser_channel": "msedge",
            "identity": username,
            "automatic_actions": ["reply"],
        }
        prior = configured_profile(label)
        if prior is not None and prior != {**settings, "label": label}:
            raise Conflict("ExistingAccountConfigurationConflict")
        if step == "open_login":
            return open_login(directory)
        if step != "register_reply" or not (directory / "Local State").is_file():
            raise Conflict("DedicatedEdgeLoginRequired")
        try:
            observed = read_identity(root)
        except BackendError as exc:
            raise Conflict(exc.safe_code) from None
        except Exception:
            raise Conflict("EdgeIdentityCheckFailed") from None
        if observed != username:
            raise Conflict("BrowserIdentityMismatch")
        if prior is None:
            save_profile("x", label, settings)
        account = engine.add_account(
            AccountInput(platform="x", label=f"X · @{username}（Edge）", backend_label=label)
        )
        with engine.store.connect(write=True) as db:
            Store.audit(
                db,
                "account.edge_reply_enrolled",
                {"account_id": account["id"], "browser_channel": "msedge", "actions": ["reply"]},
            )
        from .local_primary import x_dispatch_status

        with engine.store.connect() as db:
            dispatch = x_dispatch_status(db, account["id"])
        return {
            "account_id": account["id"],
            "identity_verified": True,
            "local_dispatch": dispatch,
            "publication_authorized": False,
            "automatic_actions": account["automatic_actions"],
            "created": True,
        }

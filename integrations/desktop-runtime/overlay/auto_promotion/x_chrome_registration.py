"""User-owned Chrome login in a new X profile, with separate read-only verification."""

import os
import re
import subprocess
import sys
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
    if sys.platform == "darwin":
        chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    elif os.name == "nt":
        chrome = Path(os.environ["ProgramFiles"]) / "Google/Chrome/Application/chrome.exe"
    else:
        raise Conflict("ChromeLoginPlatformUnsupported")
    if not chrome.is_file():
        raise Conflict("ChromeNotInstalled")
    directory.mkdir(exist_ok=True)
    # The user signs in directly. No debugging port, browser driver or session export.
    child = subprocess.Popen(
        [
            str(chrome),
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
    return {"state": "awaiting_login", "pid": child.pid, "browser_channel": "chrome"}


def read_identity(root):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as runtime:
        context = launch_context(
            runtime, root, platform="x", browser_channel="chrome", headless=True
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
    label = "x-" + username
    with account_lock("x", label):
        root = profile_path("x", label)
        directory = root / "browser-chrome"
        if directory.resolve() != directory:
            raise Conflict("UnexpectedChromeProfilePath")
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
        actions = ["reply"] if step == "register_reply" else []
        settings = {"browser_channel": "chrome", "identity": username, "automatic_actions": actions}
        prior = configured_profile(label)
        if prior is not None and prior != {**settings, "label": label}:
            raise Conflict("ExistingAccountConfigurationConflict")
        if step == "open_login":
            return open_login(directory)
        if (
            step not in ("register_reader", "register_reply")
            or not (directory / "Local State").is_file()
        ):
            raise Conflict("DedicatedChromeLoginRequired")
        try:
            observed = read_identity(root)
        except BackendError as exc:
            raise Conflict(exc.safe_code) from None
        except Exception:
            raise Conflict("ChromeIdentityCheckFailed") from None
        if observed != username:
            raise Conflict("BrowserIdentityMismatch")
        if prior is None:
            save_profile("x", label, settings)
        account = engine.add_account(
            AccountInput(
                platform="x",
                label=f"X · @{username}（Chrome）",
                backend_label=label,
            )
        )
        with engine.store.connect(write=True) as db:
            Store.audit(
                db,
                "account.chrome_reply_enrolled" if actions else "account.chrome_reader_enrolled",
                {
                    "account_id": account["id"],
                    "browser_channel": "chrome",
                    "actions": actions,
                },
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

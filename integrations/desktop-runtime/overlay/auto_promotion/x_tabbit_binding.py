"""Enroll X accounts with independently verified Tabbit instances."""

import re

from .backends import tabbit
from .backends.common import BackendError, account_lock, read_profile, save_profile
from .core import Conflict
from .models import AccountInput
from .routing import tabbit_resource


def configured_profile(label):
    try:
        return read_profile("x", label)
    except BackendError as error:
        if error.safe_code != "AccountNotConfigured":
            raise
        return None


def verify_identity(settings):
    evidence = tabbit.call("x", settings, "health")
    if not (
        evidence.get("healthy") is True
        and evidence.get("identity_verified") is True
        and evidence.get("account_identity") == settings["identity"]
    ):
        raise Conflict(evidence.get("reason") or "TabbitIdentityMismatch")


def register(engine, username, instance_id):
    username = username.strip().removeprefix("@").lower()
    if not re.fullmatch(r"[a-z0-9_]{1,15}", username):
        raise Conflict("InvalidXUsername")
    if not re.fullmatch(r"[0-9A-F]{16}", instance_id):
        raise Conflict("InvalidTabbitInstance")
    label = "x-tabbit-" + username
    settings = {
        "browser_channel": "tabbit",
        "identity": username,
        "tabbit_instance": instance_id,
        "automatic_actions": ["reply"],
    }
    with account_lock("x", "tabbit-instance-" + instance_id), account_lock("x", label):
        registered = None
        prior = configured_profile(label)
        if prior and any(
            prior.get(key) != settings[key]
            for key in ("browser_channel", "identity", "tabbit_instance")
        ):
            raise Conflict("ExistingAccountConfigurationConflict")
        for row in engine.store.rows(
            "SELECT id,backend_label FROM accounts WHERE platform='x' AND mode='live'"
        ):
            other_label = row["backend_label"]
            profile = configured_profile(other_label)
            if other_label == label:
                if not prior:
                    raise Conflict("ExistingAccountConfigurationConflict")
                registered = row["id"]
                continue
            if not profile:
                continue
            if str(profile.get("identity", "")).removeprefix("@").casefold() == username:
                raise Conflict("XAccountAlreadyRegistered")
            if (
                profile.get("browser_channel") == "tabbit"
                and profile.get("tabbit_instance") == instance_id
            ):
                raise Conflict("TabbitInstanceAlreadyBound")
        verify_identity(prior or settings)
        if registered:
            account = engine.account(registered)
        else:
            if prior is None:
                save_profile("x", label, settings)
            account = engine.add_account(
                AccountInput(
                    platform="x",
                    label=f"X · @{username}（Tabbit）",
                    backend_label=label,
                    min_interval=480,
                )
            )
        return {
            "account_id": account["id"],
            "identity_verified": True,
            "instance_id": instance_id,
            "created": registered is None,
            "disabled": bool(account["disabled"]),
            "automatic_actions": account["automatic_actions"],
        }


def bind(engine, account_id, instance_id):
    if not re.fullmatch(r"[0-9A-F]{16}", instance_id):
        raise Conflict("InvalidTabbitInstance")
    account = engine.account(account_id)
    if account["platform"] != "x" or account["mode"] != "live":
        raise Conflict("LiveXAccountRequired")

    label = account["backend_label"]
    resource = tabbit_resource(instance_id)
    with engine.lanes.acquire(account_id, resource=resource, read_wait_seconds=5):
        with account_lock("x", "tabbit-instance-" + instance_id), account_lock("x", label):
            settings = read_profile("x", label)
            if settings.get("browser_channel") != "tabbit":
                raise Conflict("TabbitXAccountRequired")

            for other in engine.store.rows(
                "SELECT backend_label FROM accounts WHERE platform='x' AND mode='live' AND id<>?",
                (account_id,),
            ):
                profile = configured_profile(other["backend_label"])
                if not profile:
                    continue
                if (
                    profile.get("browser_channel") == "tabbit"
                    and profile.get("tabbit_instance") == instance_id
                ):
                    raise Conflict("TabbitInstanceAlreadyBound")

            updated = {**settings, "tabbit_instance": instance_id}
            verify_identity(updated)

            changed = settings.get("tabbit_instance") != instance_id
            if changed:
                save_profile("x", label, updated)
            return {
                "account_id": account_id,
                "instance_id": instance_id,
                "identity_verified": True,
                "changed": changed,
            }

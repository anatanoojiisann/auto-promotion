"""Use each explicitly scoped isolated X profile, never the ambient Edge session."""

from . import desktop_site as site
from .health_checks import probe_key

DEDICATED = {site.account(k): (site.label(k), site.handle(k)) for k in site.EDGE_ROLES}


def scoped(account):
    match = DEDICATED.get(account["id"])
    return bool(
        match
        and account["platform"] == "x"
        and account["mode"] == "live"
        and account["backend_label"] == match[0]
        and (account.get("owned_target_url") or "").casefold().rstrip("/")
        == "https://x.com/" + match[1]
    )


def view(engine, account, ambient):
    if account["id"] not in DEDICATED:
        return ambient
    health = account.get("health") or {}
    now = engine.clock()
    verified = health.get("last_verified_at") or 0
    state = "awaiting_check"
    if not scoped(account):
        state = "account_mismatch"
    elif (
        account.get("disabled")
        or account.get("outbound_block")
        or account.get("cooldown_until", 0) > now
    ):
        state = "blocked"
    elif (
        health.get("identity_verified") is True
        and health.get("reason") == "account_read_verified"
        and health.get("probe_key") == probe_key(account, engine.store.path)
        and account.get("connection_state") == "healthy"
        and 0 <= now - verified <= 180
    ):
        state = "connected"
    elif health.get("identity_verified") is False:
        state = "identity_unverified"
    return dict(
        state=state,
        browser="edge",
        source="dedicated_profile",
        evidence_scope="identity_read_only",
        last_verified_at=verified or None,
        paired=False,
        observer_online=False,
        shared_observer_state=ambient.get("state"),
        shared_observer_diagnostic=ambient.get("diagnostic"),
        expected_identity=DEDICATED[account["id"]][1],
    )


def refresh(engine, account, ambient):
    from .core import Conflict

    if not scoped(account):
        raise Conflict("DedicatedXBindingMismatch")
    blocked = (
        account.get("disabled")
        or account.get("outbound_block")
        or account["cooldown_until"] > engine.clock()
    )
    at = engine.clock()
    checked = account if blocked else engine.check_account(account["id"], force=True)
    result = view(engine, checked, ambient)
    if (
        not blocked
        and result["state"] == "connected"
        and ((result["last_verified_at"] or 0) < at or checked["health"].get("probe_cached"))
    ):
        result["state"] = "awaiting_check"
    return dict(
        account_id=account["id"],
        account_label=account["label"],
        requested=not blocked,
        requested_at=None if blocked else at,
        local_identity=result,
        reason=checked.get("health", {}).get("reason"),
    )

"""Candidate-only control inspection prototype; it never authorizes publication."""

import re
from urllib.parse import urlsplit

from . import desktop_site as site
from .core import Conflict

ACCOUNTS = {site.account("x_brand"), site.account("x_delegated"), site.account("x_secondary")}
MAX_EVIDENCE_SECONDS = 180


def check_account(engine, account_id):
    account = engine.account(account_id)
    if (
        account.get("id") != account_id
        or account.get("platform") != "x"
        or account.get("mode") != "live"
        or account.get("status") != "healthy"
        or account.get("disabled")
        or account.get("outbound_block")
        or (account.get("cooldown_until") or 0) > engine.clock()
    ):
        raise Conflict("XAccountNotReadyForInspection")
    if engine.store.one(
        "SELECT 1 FROM items WHERE account_id=? AND status='executing' LIMIT 1", (account_id,)
    ):
        raise Conflict("XAccountBusy")
    return account


def inspect(engine, account_id, target, author):
    if account_id not in ACCOUNTS or not isinstance(target, str) or not isinstance(author, str):
        raise Conflict("UnsupportedCandidateInspection")
    author = author.removeprefix("@")
    url = urlsplit(target)
    path = re.fullmatch(r"/([A-Za-z0-9_]{1,15})/status/([0-9]{1,25})/?", url.path)
    if (
        url.scheme != "https"
        or url.netloc not in {"x.com", "www.x.com"}
        or url.query
        or url.fragment
        or not path
        or path[1].casefold() != author.casefold()
    ):
        raise Conflict("InvalidCandidateTarget")
    account = check_account(engine, account_id)
    payload = {
        "account_id": account_id,
        "action": "reply",
        "target": target,
        "source_author_id": author,
    }
    # engine.call owns the established account/resource lane. Its preflight
    # provider checks identity and exact target; no text or submission is given.
    started = engine.clock()
    result = engine.call(account, "preflight", {"payload": payload, "inspect_reply_only": True})
    finished = engine.clock()
    check_account(engine, account_id)
    detail = result.get("context_layout_diagnostics") or {}
    if (
        finished < started
        or finished - started >= MAX_EVIDENCE_SECONDS
        or detail.get("inspect_only") is not True
        or detail.get("submitted") is not False
    ):
        raise Conflict("CandidateInspectionUnverified")
    return {
        "account_id": account_id,
        "target": target,
        "author": author,
        "target_verified": detail.get("target_verified") is True,
        "composer_ready": detail.get("composer_ready") is True,
        "empty": detail.get("empty") is True,
        "inspect_only": True,
        "submitted": False,
        "observed_at": finished,
        "expires_at": started + MAX_EVIDENCE_SECONDS,
        "publication_authorized": False,
        "reason": detail.get("reason"),
    }

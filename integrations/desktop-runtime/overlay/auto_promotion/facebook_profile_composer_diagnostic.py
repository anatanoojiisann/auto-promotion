"""Candidate only: read existing profile-post controls via the local MCP's Tabbit lane.

This module is not registered or deployed. It never creates, focuses, changes,
or submits a draft; it is not identity, permission, or publication evidence.
"""

import json
import logging
import re
import uuid
from pathlib import Path
from urllib.parse import urlparse


def validate(instance, target, author, tab_id):
    url = urlparse(target or "")
    match = re.fullmatch(
        r"/([A-Za-z0-9._-]+)/posts/(?:pfbid[A-Za-z0-9]{15,200}|[0-9]+)/?", url.path
    )
    if (
        not re.fullmatch(r"[0-9A-F]{16}", instance or "")
        or type(tab_id) is not int
        or tab_id <= 0
        or url.scheme != "https"
        or url.netloc != "www.facebook.com"
        or url.query
        or url.fragment
        or not match
        or match.group(1).lower() in {"groups", "reel", "share", "watch"}
        or not isinstance(author, str)
        or not author.strip()
        or len(author) > 150
    ):
        raise ValueError("FacebookProfileComposerInputInvalid")


def tabs(engine, account_id, instance, target):
    from auto_promotion.core import Conflict
    from auto_promotion.facebook_reading import tabbit_read_call
    from auto_promotion.meta_browser import MetaBrowser
    from auto_promotion.routing import route_for

    validate(instance, target, "placeholder", 1)
    account = engine.account(account_id)
    connection = MetaBrowser(engine).connection(account_id)
    if (
        account["platform"] != "facebook"
        or account["mode"] != "live"
        or account.get("disabled")
        or connection["browser"] != "tabbit"
    ):
        raise Conflict("FacebookIdentityRecheckRequired")
    with engine.lanes.acquire(
        account_id, resource=route_for(account, {}).resource, read_wait_seconds=20
    ):
        current = MetaBrowser(engine).connection(account_id)
        if any(current[k] != connection[k] for k in ("browser", "profile_url", "identity")):
            raise Conflict("FacebookIdentityRecheckRequired")
        result = tabbit_read_call("Inventory", ["diagnose"], instance, timeout_seconds=30)
    available, claimed = result.get("available"), result.get("claimed", [])
    if not isinstance(available, dict) or not isinstance(claimed, list):
        raise Conflict("FacebookProbeInventoryUnavailable")
    wanted = urlparse(target).path.rstrip("/")
    selected, partial = [], bool(result.get("truncated") or result.get("partial"))
    for section in [available, *claimed]:
        if not isinstance(section, dict):
            partial = True
            continue
        entries = list(section.get("tabs") or [])
        for group in section.get("groups") or []:
            if isinstance(group, dict):
                entries.extend(group.get("tabs") or [])
                partial = partial or bool(group.get("partial"))
        for tab in entries:
            if not isinstance(tab, dict):
                continue
            observed = urlparse(tab.get("url") or "")
            if (
                observed.scheme == "https"
                and observed.netloc == "www.facebook.com"
                and observed.path.rstrip("/") == wanted
                and not observed.query
                and not observed.fragment
            ):
                selected.append({"tab_id": tab.get("tabId"), "owner": section.get("taskName")})
    return {
        "read_only": True,
        "truncated": partial,
        "target_tabs": selected,
        "identity_verified": False,
        "publication_authorized": False,
    }


def inspect(engine, account_id, instance, target, author, tab_id):
    from auto_promotion.backends.tabbit_result import read_object
    from auto_promotion.core import Conflict
    from auto_promotion.facebook_reading import tabbit_read_call
    from auto_promotion.meta_browser import MetaBrowser
    from auto_promotion.routing import route_for

    validate(instance, target, author, tab_id)
    account = engine.account(account_id)
    connection = MetaBrowser(engine).connection(account_id)
    if (
        account["platform"] != "facebook"
        or account["mode"] != "live"
        or account.get("disabled")
        or connection["browser"] != "tabbit"
    ):
        raise Conflict("FacebookIdentityRecheckRequired")
    payload = json.dumps({"target": target, "author": author.strip()}, ensure_ascii=False)
    expression = Path(__file__).with_name("inspect.js").read_text(encoding="utf-8")
    script = (
        "const inspect = "
        + expression
        + ";\nconst input = "
        + payload
        + ";\nreturn await page.evaluate(inspect, input);"
    )
    task, request_id = (
        "Facebook readonly profile composer " + uuid.uuid4().hex,
        "inspect-" + uuid.uuid4().hex,
    )
    settled = False
    with engine.lanes.acquire(
        account_id, resource=route_for(account, {}).resource, read_wait_seconds=20
    ):
        current = MetaBrowser(engine).connection(account_id)
        if any(current[k] != connection[k] for k in ("browser", "profile_url", "identity")):
            raise Conflict("FacebookIdentityRecheckRequired")
        try:
            result = tabbit_read_call(
                "Launch",
                [
                    "nodejs",
                    "--task",
                    task,
                    "--claim",
                    "tab:" + str(tab_id),
                    "--request-id",
                    request_id,
                    "--timeout-ms",
                    "75000",
                ],
                instance,
                code=script,
                timeout_seconds=85,
            )
            initial = (result.get("task") or {}).get("taskId")
            if result.get("status") in {"queued", "running"}:
                result = tabbit_read_call(
                    "Receipt",
                    ["receipt", "--task", task, "--request-id", request_id, "--wait-ms", "60000"],
                    instance,
                    timeout_seconds=65,
                )
            settled = result.get("status") in {"succeeded", "failed", "interrupted"}
            if result.get("status") != "succeeded":
                raise Conflict("FacebookComposerReadFailedOrPending")
            result = read_object(result, request_id, initial_task=initial)
            return dict(
                result,
                evidence_scope="diagnostic_only",
                identity_verified=False,
                publication_authorized=False,
                external_interactions=0,
            )
        finally:
            if settled:
                try:
                    tabbit_read_call("Cleanup", ["finish", "--task", task], instance)
                except Conflict as error:
                    logging.getLogger(__name__).warning("%s", error)

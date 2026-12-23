"""Bounded read-only Facebook discovery through a registered Tabbit session."""

import json
import logging
import re
import uuid
from pathlib import Path
from urllib.parse import urlparse

from .backends.common import BackendError
from .backends.tabbit import cli
from .backends.tabbit_result import read_object
from .facebook_skips import apply_group_observation
from .meta_browser import MetaBrowser, fresh
from .reader_scope import enrolled
from .routing import route_for

LOG = logging.getLogger(__name__)


def identity_matches(connection, observation, now):
    return (
        isinstance(observation, dict)
        and fresh(observation, now)
        and observation.get("identity_verified") is True
        and all(
            observation.get(field) == connection[field]
            for field in ("identity", "profile_url", "browser")
        )
    )


def valid_group_read_target(group):
    """Allow only a group homepage or its read-only about/rules pages."""
    group_url = urlparse(group)
    return (
        group_url.scheme == "https"
        and group_url.netloc == "www.facebook.com"
        and not group_url.query
        and not group_url.fragment
        and bool(re.fullmatch(r"/groups/[A-Za-z0-9._-]+(?:/(?:about|rules))?/?", group_url.path))
    )


def valid_public_reel_target(target):
    """Allow an exact public Facebook Reel without navigation parameters."""
    url = urlparse(target)
    return (
        url.scheme == "https"
        and url.netloc == "www.facebook.com"
        and not url.query
        and not url.fragment
        and bool(re.fullmatch(r"/reel/[0-9]+/?", url.path))
    )


def valid_public_post_target(target):
    """Allow only an exact public profile-post URL, without parameters."""
    url = urlparse(target)
    match = re.fullmatch(
        r"/([A-Za-z0-9._-]+)/(?:posts)/(pfbid[A-Za-z0-9]{15,200}|[0-9]+)/?", url.path
    )
    return (
        url.scheme == "https"
        and url.netloc == "www.facebook.com"
        and not url.query
        and not url.fragment
        and bool(match)
        and match.group(1).lower() not in {"groups", "reel", "share", "watch"}
    )


def matching_public_post_timestamp(observation, target):
    """Require a visible post timestamp to agree with the requested URL.

    Facebook can keep the requested address while presenting a different post.
    Ignore comments and non-time links, including a misleading translate link.
    Ambiguous or unavailable timestamp evidence remains unobservable.
    """
    times = set()
    relative = re.compile(
        r"^\s*\d+\s*(?:h|hr|hrs|hour|hours|小时|小時|m|min|mins|minute|minutes|分钟|分鐘|d|day|days|天|w|week|weeks|周|週)\s*$",
        re.I,
    )
    for article in observation.get("articles", []):
        if not isinstance(article, dict):
            continue
        for link in article.get("links", []):
            if not isinstance(link, dict):
                continue
            href, text = link.get("href", ""), link.get("text", "")
            if (
                isinstance(href, str)
                and isinstance(text, str)
                and relative.fullmatch(text)
                and valid_public_post_target(href)
            ):
                times.add(href.rstrip("/"))
    return times == {target.rstrip("/")}


def public_post_evidence(observation, target):
    """Keep an exact post excerpt even when its localized time control is missing."""
    if not valid_public_post_target(target) or observation.get("read_state") != "observed":
        return observation
    if matching_public_post_timestamp(observation, target):
        return observation
    wanted = target.rstrip("/")
    exact, urls = [], set()
    for article in observation.get("articles", []):
        if not isinstance(article, dict):
            continue
        refs = {
            x["href"].rstrip("/")
            for x in article.get("links", [])
            if isinstance(x, dict)
            and isinstance(x.get("href"), str)
            and valid_public_post_target(x["href"])
        }
        urls.update(refs)
        if refs == {wanted} and str(article.get("text") or "").strip():
            exact.append(article)
    base = dict(
        url=observation.get("url"),
        coverage_complete=False,
        external_interactions=0,
        comment_state="unverified",
        observed_at=observation.get("observed_at"),
    )
    if urls and urls != {wanted}:
        return dict(base, read_state="unobservable", reason="FacebookPostAmbiguous")
    original = observation.get("original") or {}
    if original.get("url") == target and original.get("source") == "exact_original":
        base["original"] = original
        if original.get("body") and original.get("published"):
            return observation
        if not exact and (original.get("body") or original.get("description_hint")):
            return dict(
                base,
                read_state="partial",
                reason="FacebookTimestampUnavailable",
                missing_fields=["timestamp", "comments"],
            )
    if not exact:
        return dict(base, read_state="unobservable", reason="FacebookPostBindingNotReady")
    return dict(
        base,
        read_state="partial",
        articles=exact,
        body_excerpt=exact[0]["text"][:2800],
        reason="FacebookTimestampUnavailable",
        missing_fields=["timestamp", "comments"],
    )


def tabbit_read_call(stage, arguments, instance, **kwargs):
    from .core import Conflict

    try:
        return cli(arguments, instance, **kwargs)
    except (RuntimeError, OSError) as error:
        code = error.safe_code if isinstance(error, BackendError) else type(error).__name__
        diagnostic = getattr(error, "browser_diagnostic", "")
        if diagnostic in {
            "TabbitCliTimeout",
            "TabbitCliAccessDenied",
            "TabbitCliLaunchFailed",
            "TabbitCliExited",
            "TabbitCliInvalidResponse",
            "TabbitCliRejected",
        }:
            code = f"{code}/{diagnostic}"
        raise Conflict(f"FacebookRead{stage}: {code}") from None


# This function is evaluated only on the exact target Reel and can only
# expand one unique visible caption control. It never types or submits.


def _snippet(name):
    return (Path(__file__).parent / "reader_js" / (name + ".js")).read_text(encoding="utf8") + "\n"


def read(
    engine, account_id, instance, query="", target="", group="", *, pending=None, post_context=False
):
    """Retry a missing read result once after releasing its browser resources."""
    from .core import Conflict

    for attempt in range(2):
        try:
            return _read_once(
                engine,
                account_id,
                instance,
                query=query,
                target=target,
                group=group,
                pending=pending,
                post_context=post_context,
            )
        except Conflict as error:
            if attempt or str(error) != "FacebookReadResultUnavailable":
                raise
            LOG.warning("Facebook read result unavailable; retrying the read once")


def _read_once(
    engine, account_id, instance, query="", target="", group="", *, pending=None, post_context=False
):
    from .core import Conflict

    if not re.fullmatch(r"[0-9A-F]{16}", instance or ""):
        raise Conflict("FacebookTabbitInstanceRequired")
    if sum(bool(value) for value in (query, target, group)) != 1 or len(query) > 200:
        raise Conflict("FacebookReadTargetOrQueryRequired")
    if group:
        if not valid_group_read_target(group):
            raise Conflict("FacebookInvalidGroupTarget")
    group_post = False
    if target:
        url = urlparse(target)
        group_post = (
            url.scheme == "https"
            and url.netloc == "www.facebook.com"
            and not url.fragment
            and bool(
                re.fullmatch(r"/groups/[A-Za-z0-9._-]+/(?:posts|permalink)/[0-9]+/?", url.path)
            )
        )
        if (
            not group_post
            and not valid_public_reel_target(target)
            and not valid_public_post_target(target)
        ):
            raise Conflict("FacebookInvalidContextTarget")
    account = engine.account(account_id)
    if post_context and (
        not valid_public_post_target(target)
        or not enrolled(account_id)
        or account.get("outbound_block")
        or account.get("status") != "healthy"
        or (account.get("cooldown_until") or 0) > engine.clock()
    ):
        raise Conflict("ReaderUnavailable")
    if account["platform"] != "facebook" or account["mode"] != "live" or account.get("disabled"):
        raise Conflict("LiveFacebookAccountRequired")
    meta = MetaBrowser(engine)
    connection = meta.connection(account_id)
    if connection["browser"] != "tabbit" or not identity_matches(
        connection, connection["observation"], engine.clock()
    ):
        raise Conflict("FacebookIdentityRecheckRequired")
    task = "Facebook read " + uuid.uuid4().hex
    request_id = "read-" + uuid.uuid4().hex
    payload = json.dumps(
        {
            "query": query,
            "target": target,
            "group": group,
            "profile": connection["profile_url"],
            "postContext": post_context,
            "identity": connection["identity"],
        },
        ensure_ascii=False,
    )
    script = _snippet("capture")
    # Expand fixed templates before inserting the user-supplied JSON exactly once.
    for marker, replacement in {
        "PUBLIC_ORIGINAL": _snippet("original"),
        "REEL_EDITOR_STATUS": _snippet("editor"),
        "REEL_CAPTION": _snippet("caption"),
        "REEL_CONTROL": _snippet("control") if target and valid_public_reel_target(target) else "",
        "REEL_DISCUSSION": _snippet("discussion"),
        "POST_STORY": (Path(__file__).parent / "post_story.js").read_text(encoding="utf8")
        if post_context
        else "null",
    }.items():
        script = script.replace(marker, replacement)
    script = script.replace("INPUT", payload, 1)
    settled = False
    with engine.lanes.acquire(
        account_id,
        resource=route_for(account, {}).resource,
    ):
        current = meta.connection(account_id)
        identity_fields = ("browser", "profile_url", "identity")
        if any(current[key] != connection[key] for key in identity_fields):
            raise Conflict("FacebookIdentityRecheckRequired")
        try:
            started_at = engine.clock()
            result = tabbit_read_call(
                "Launch",
                ["nodejs", "--task", task, "--request-id", request_id, "--timeout-ms", "75000"],
                instance,
                code=script,
                timeout_seconds=85,
            )
            initial_task = (result.get("task") or {}).get("taskId")
            if result.get("status") in {"queued", "running"}:
                result = tabbit_read_call(
                    "Receipt",
                    ["receipt", "--task", task, "--request-id", request_id, "--wait-ms", "60000"],
                    instance,
                    timeout_seconds=65,
                )
            settled = result.get("status") in {"succeeded", "failed", "interrupted"}
            if result.get("status") != "succeeded":
                raise Conflict("FacebookReadFailedOrPending")
            try:
                observation = read_object(result, request_id, initial_task=initial_task)
            except BackendError as error:
                if error.safe_code == "TabbitReadResultUnavailable":
                    raise Conflict("FacebookReadResultUnavailable") from None
                raise Conflict(f"FacebookReadReceipt: {error.safe_code}") from None
            if target and (valid_public_reel_target(target) or valid_public_post_target(target)):
                observed = urlparse(observation.get("url") or "")
                requested = urlparse(target)
                if (
                    observed.scheme != "https"
                    or observed.netloc != "www.facebook.com"
                    or observed.path.rstrip("/") != requested.path.rstrip("/")
                    or re.search(
                        r"(?:^|&)(?:comment_id|reply_comment_id|story_fbid|fbid|multi_permalinks)=",
                        observed.query,
                    )
                ):
                    reason = (
                        "FacebookExactReelNotReady"
                        if valid_public_reel_target(target)
                        else "FacebookExactPostNotReady"
                    )
                    return {
                        "read_state": "unobservable",
                        "reason": reason,
                        "url": observation.get("url"),
                        "external_interactions": 0,
                        "coverage_complete": False,
                    }
            if observation.get("read_state") == "observed" and (
                target
                and (valid_public_post_target(target) or valid_public_reel_target(target))
                or observation.get("identity_observed_at") is not None
            ):
                observed_at = observation.get("identity_observed_at")
                proof = {key: connection[key] for key in identity_fields}
                proof.update(
                    identity_verified=True,
                    observed_at=observed_at,
                    evidence="The requested Tabbit read observed the registered owner profile controls.",
                )
                now = engine.clock()
                if (
                    type(observed_at) not in (float, int)
                    or not identity_matches(connection, proof, now)
                    or not started_at <= observed_at <= now
                ):
                    raise Conflict("FacebookIdentityRecheckRequired")
                observation["account_id"] = account_id
                with engine.store.connect(write=True) as db:
                    # Bind the observation to the connection that is still enrolled.
                    # No change to account health, observation age or publishing permissions.
                    active = db.execute(
                        "SELECT identity,profile_url,browser FROM meta_browser_accounts WHERE account_id=?",
                        (account_id,),
                    ).fetchone()
                    if active is None or any(active[key] != proof[key] for key in identity_fields):
                        raise Conflict("FacebookIdentityRecheckRequired")
                    if group or group_post:
                        apply_group_observation(db, account_id, group or target, observation)
            if target and (valid_public_post_target(target) or valid_public_reel_target(target)):
                from .facebook_visible import focus

                if post_context:
                    return dict(observation, review_only=True, coverage_complete=False)
                scoped = focus(target, observation, pending)
                if scoped.get("interaction_skip") or (
                    scoped.get("thread_binding") == "exact_permalink"
                    and (scoped.get("original") or {}).get("body")
                ):
                    return scoped
                return public_post_evidence(scoped, target)
            return observation
        finally:
            if settled:
                try:
                    tabbit_read_call("Cleanup", ["finish", "--task", task], instance)
                except Conflict as error:
                    LOG.warning("%s", error)

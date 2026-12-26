"""Evidence for a named rolling task. Never infer a click from an editor."""

import hashlib
import time

from candidate_checks import local_editor, native_issue
from coordinator import check_observation
from read_public import _editor_state, facebook_control_issue
from review_queue import dump, key


def fingerprint(obj):
    return hashlib.sha256(dump(obj).encode()).hexdigest()


def controls(platform, speaker, url, obs, inspection=None):
    """Keep the reader, the speaker and the actual submit control distinct."""
    via = obs.get("account_id")
    result = dict(
        platform=platform,
        speaker=speaker,
        reader=via,
        target=url,
        source="native",
        editor="unknown",
        submit="not_observed",
        final_guard_required=True,
        submitted=False,
    )
    if obs.get("external_interactions") != 0:
        result["submitted"] = None
        return result
    if via != speaker:
        if platform == "x" and inspection:
            result["source"] = "inspect_x_reply_controls"
            if (
                all(
                    inspection.get(k) is True
                    for k in ("inspect_only", "target_verified", "composer_ready", "empty")
                )
                and inspection.get("submitted") is False
                and inspection.get("account_id", speaker) == speaker
                and inspection.get("external_interactions", 0) == 0
            ):
                result["editor"] = "verified_empty"
        return result
    if platform == "facebook":
        form = obs.get("composer_review")
        if form is not None or obs.get("facebook_controls_required"):
            actual = obs.get("url") if obs.get("redirect_from") == url else url
            issue = facebook_control_issue(actual, obs)
            if issue:
                result["issue"] = issue
            else:
                result.update(
                    source="composer_review",
                    editor="exact_composer",
                    submit=form["button"],
                    author=form["author"],
                )
        elif obs.get("comment_control") is not None:
            result.update(source="comment_control", editor=_editor_state(platform, obs))
        elif local_editor(platform, obs):
            form = obs["editor_diagnostics"][0]
            state = (
                "enabled"
                if form.get("enabled") is True and form.get("empty") is True
                else "form_only"
            )
            result.update(source="editor_diagnostics", editor=state)
    elif platform == "instagram":
        result.update(source="comment_control", editor=_editor_state(platform, obs))
    elif platform == "x":
        result.update(
            source="context_layout_diagnostics",
            editor="enabled" if local_editor(platform, obs) else "unverified",
        )
    return result


def ensure_account(account, item):
    health = account.get("health") or {}
    dispatch = account.get("local_dispatch") or {}
    if dispatch.get("required") and dispatch.get("registered") is not True:
        raise ValueError("LocalPrimaryAccountNotAuthorized")
    action = "reply" if item["platform"] == "x" else "comment"
    if (
        account.get("id") != item["account"]
        or account.get("platform") != item["platform"]
        or not item.get("identity")
        or account.get("identity_hash") != item["identity"]
        or health.get("identity_verified") is not True
        or health.get("healthy") is not True
        or action not in health.get("permissions", [])
        or action not in account.get("automatic_actions", [])
        or account.get("disabled")
        or account.get("outbound_block")
        or not account.get("writable")
    ):
        raise ValueError("Account identity or permission changed")
    if max(account.get("next_at") or 0, account.get("cooldown_until") or 0) > time.time():
        raise ValueError("Account interval not reached")


def verify(q, item, proof, started):
    """Compare fresh native pages to the editorial decision frozen on explicit start."""
    detail = proof["detail"]
    obs = detail["observation"]
    platform = item["platform"]
    speaker = item["account"]
    url = item["target"]
    via = obs.get("account_id")
    now = time.time()
    if (
        proof.get("digest") != item["digest"]
        or proof.get("expires", 0) <= now
        or proof.get("coordination_hold")
        or proof.get("attested")
        or proof.get("signature") != fingerprint([item["digest"], detail])
    ):
        raise ValueError("Stale or replaced native evidence")
    report = controls(platform, speaker, url, obs, detail.get("own_controls"))
    if report != detail.get("speaker_controls") or report["editor"] not in {
        "enabled",
        "verified_empty",
        "exact_composer",
    }:
        raise ValueError(report.get("issue") or "Speaker editor unverified")
    issue = check_observation(q, item["root"], detail)
    if issue:
        raise ValueError(issue)
    pages = [obs, *(obs.get("intermediate_reads") or [])]
    if detail.get("parent"):
        pages.append(detail["parent"])
    for index, page in enumerate(pages):
        target = url if not index else page["url"]
        issue = native_issue(platform, target, via, page, started, now)
        if issue:
            raise ValueError(issue)
        if any(
            page.get(k)
            for k in (
                "interaction_skip",
                "pending_review",
                "pending_admin_approval",
                "prior_interaction",
                "already_replied",
                "already_commented",
                "login_required",
                "challenge_required",
                "account_block_reason",
            )
        ):
            raise ValueError("Restricted or previously handled discussion")
    if key(obs["url"]) != key(url):
        raise ValueError("Wrong target")
    author = obs["exact_original"]["author"]
    if author.lstrip("@").casefold() != item["author"].lstrip("@").casefold():
        raise ValueError("Author changed")
    if platform == "x" and key(url) != item["root"] and not detail.get("parent"):
        raise ValueError("Missing parent discussion")
    return dict(
        controls=report,
        signature=proof["signature"],
        expires=proof["expires"],
        discussion=obs["comment_state"],
        pages=len(pages),
        observed_by=via,
    )

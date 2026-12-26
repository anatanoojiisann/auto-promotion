"""Read-only platform checks, bound human review, explicit start kept separate."""

import hashlib
import json
import re
import time

from continuation import isolated, put, value
from evidence_flow import group_ok
from permalinks import group_home, normalize
from read_public import evidence_issue, facebook_control_issue
from review_queue import X, dump, read_one
from round_scope import board_args

ATTESTATION_FIELDS = (
    "same_author",
    "original_checked",
    "discussion_checked",
    "permission_checked",
    "identity_checked",
    "no_prior_interaction",
    "still_relevant",
    "rules_allow",
)


def positive(d, fields):
    return all(d.get(k) is True for k in fields)


def observed_x_parent(target, observation):
    """Use only the directly observed parent edge of this exact X target."""
    target_id = normalize("x", target).rstrip("/").rsplit("/", 1)[-1]
    if (
        observation.get("context_target") != target_id
        or observation.get("target_visible") is not True
    ):
        return None
    candidates = observation.get("candidates") or []
    if not isinstance(candidates, list) or any(not isinstance(item, dict) for item in candidates):
        raise ValueError("X observed thread is ambiguous")
    matches = [item for item in candidates if str(item.get("id")) == target_id]
    if len(matches) > 1:
        raise ValueError("X observed target is ambiguous")
    if not matches or matches[0].get("visible_parent_id") is None:
        return None
    parent_id = str(matches[0]["visible_parent_id"])
    if (
        not re.fullmatch(r"[0-9]{1,25}", parent_id)
        or parent_id == target_id
        or not any(str(item.get("id")) == parent_id for item in candidates)
    ):
        raise ValueError("X observed parent is ambiguous")
    return "https://x.com/i/web/status/" + parent_id


def public_route(platform, speaker, original, requested, plan, unavailable):
    # This selects only a public observation. The submitting account still
    # has to verify its own editor, identity and permissions on the same item.
    if (
        platform != "x"
        or speaker in X
        or original not in X
        or requested not in X
        or not plan.get("active")
        or not plan.get("carry_round")
        or not {speaker, original, requested}.issubset(plan.get("accounts", []))
        or {speaker, original, requested} & set(unavailable)
    ):
        raise ValueError("Public reader is not eligible for this delegated observation")
    return requested


async def check(q, client, invoke, task, h, digest, review, reader=read_one, *, public_reader=None):
    item = task["items"][0]
    aid = h["account_ids"][0]
    url = h["item"]["target"]
    pf = h["platform"]
    root = h["root"]
    name = "preflight:" + task["id"]
    generation = value(q, "plan", {}).get("generation")
    if not group_ok(q, aid, url):
        raise ValueError("Group review required")
    if review is None:
        via = aid
        if pf == "x" and aid not in X:
            r = q.db.execute("SELECT * FROM q WHERE root=?", (root,)).fetchone()
            via = q.source(r)["via"]
            if via not in X:
                raise ValueError("Existing registered reader required")
        if public_reader is not None:
            via = public_route(pf, aid, via, public_reader, value(q, "plan", {}), isolated(q))

        async def observe(target):
            kw = {"permitted_group": True} if group_home(target) else {}
            if pf == "x" and reader is read_one:
                kw["native_only"] = True
            d = await reader(pf, via, target, **kw)
            observed_target = target
            if pf == "facebook" and d.get("evidence_issue") == "FacebookCaptionUnavailable":
                from meta_refresh import caption_for_plan

                d = await caption_for_plan(
                    q,
                    reader,
                    target,
                    d,
                    lambda: invoke(client, "daily_promotion_board", **board_args(q)),
                )
            if pf == "facebook" and d.get("redirect_from") == target:
                from read_public import canonical_post

                observed_target = (
                    canonical_post(
                        target,
                        dict(
                            read_state="unobservable",
                            reason="FacebookReadTargetChanged",
                            external_interactions=d.get("external_interactions"),
                            canonical_candidate=d.get("url"),
                        ),
                    )
                    or target
                )
            if (
                d.get("account_id") != via
                or d.get("review_only")
                or d.get("read_observation_source") == "fxembed"
                or not (
                    d.get("read_state") == "observed"
                    or (
                        pf == "x"
                        and d.get("read_state") == "partial"
                        and d.get("discussion_scope") == "visible_only"
                        and d.get("comment_state") in ("visible", "empty")
                    )
                )
                or d.get("error")
                or d.get("evidence_issue")
                or d.get("external_interactions") != 0
                or evidence_issue(pf, observed_target, d)
            ):
                raise ValueError(
                    "Fresh exact observation and discussion required: "
                    f"state={d.get('read_state')!r}, reason={d.get('reason')!r}, "
                    f"issue={d.get('evidence_issue')!r}, "
                    f"validation={evidence_issue(pf, observed_target, d)!r}, "
                    f"comments={d.get('comment_state')!r}, "
                    f"account_match={d.get('account_id') == via}, "
                    f"external_interactions={d.get('external_interactions')!r}, "
                    f"review_only={d.get('review_only')!r}"
                )
            if pf == "x" and (
                d.get("reason") == "context_replies_unobservable" or not d.get("target_visible")
            ):
                raise ValueError("X discussion unavailable")
            if pf != "x" and d.get("comment_state") not in ("visible", "empty"):
                raise ValueError("Check exact comment scope")
            if pf == "facebook" and target == url:
                issue = facebook_control_issue(observed_target, d)
                if issue:
                    raise ValueError("Facebook control check failed: " + issue)
                if d.get("composer_review"):
                    bound = item["payload"].get("source_author_id")
                    if not bound or " ".join(bound.split()) != " ".join(
                        d["composer_review"]["author"].split()
                    ):
                        raise ValueError("Facebook control author differs from the bound task")
            if pf == "instagram" and (
                not d.get("read_id")
                or not d.get("root_time")
                or not d.get("body_excerpt")
                or not 0 <= time.time() - d.get("observed_at", 0) < 180
            ):
                raise ValueError("Instagram exact review expired or incomplete")
            return d

        obs = await observe(url)
        saved = q.db.execute("SELECT * FROM q WHERE root=?", (root,)).fetchone()
        source = q.source(saved)
        parent = source["hints"].get("parent_url")
        previous = json.loads(saved["evidence"] or "{}").get("x_thread") if saved else None
        if pf == "x" and previous:
            from review_queue import key
            from x_threads import resolve

            parent = await resolve(url, obs, parent, via, observe)
            if not parent or key(parent) != root or obs["x_thread"]["ids"] != previous.get("ids"):
                raise ValueError("X parent source conflicts with observed thread")
            thread = obs.get("parent_read")
        else:
            # Existing frozen tasks lack a verified chain. Do not rewrite or
            # reinterpret their original direct-parent binding during preflight.
            if pf == "x":
                native = observed_x_parent(url, obs)
                if native and parent and parent != url:
                    hinted_id = normalize("x", parent).rstrip("/").rsplit("/", 1)[-1]
                    if hinted_id != native.rsplit("/", 1)[-1]:
                        raise ValueError("X parent source conflicts with observed thread")
                parent = native or parent
            thread = await observe(parent) if parent and parent != url else None
        if pf == "x" and via != aid:
            controls = await invoke(
                client, "inspect_x_reply_controls", task_id=task["id"], item_id=item["id"]
            )
            if (
                not positive(
                    controls, ("inspect_only", "target_verified", "composer_ready", "empty")
                )
                or controls.get("submitted") is not False
            ):
                raise ValueError("Speaker cannot verify its own reply control")
        else:
            controls = None
        from delivery_evidence import controls as speaker_controls

        detail = dict(
            observation=obs,
            parent=thread,
            speaker_controls=speaker_controls(pf, aid, url, obs, controls),
        )
        if controls is not None:
            detail["own_controls"] = controls
        signature = hashlib.sha256(dump([digest, detail]).encode()).hexdigest()
        stamps = [
            d.get("observed_at", d.get("read_observed_at"))
            for d in (obs, *(obs.get("intermediate_reads") or []), thread)
            if d and d.get("observed_at", d.get("read_observed_at")) is not None
        ]
        now = time.time()
        if any(not isinstance(t, (int, float)) or not 0 <= now - t < 180 for t in stamps):
            raise ValueError("Fresh observation required for both target and parent")
        expires = min([now, *stamps]) + 180
        with q.db:
            q.db.execute("BEGIN IMMEDIATE")
            if (
                value(q, "plan", {}).get("generation") != generation
                or aid in isolated(q)
                or via in isolated(q)
                or expires <= time.time()
            ):
                raise ValueError("Read scope changed or expired")
            put(q, "draft_hold:" + task["id"], None)
            put(
                q,
                name,
                dict(
                    digest=digest,
                    signature=signature,
                    expires=expires,
                    detail=detail,
                    generation=generation,
                ),
            )
        return dict(task=task["id"], digest=digest, signature=signature, expires=expires, **detail)
    state = value(q, name, {})
    if (
        state.get("digest") != digest
        or state.get("generation") != generation
        or state.get("signature") != review.get("signature")
        or state.get("expires", 0) <= time.time()
        or state.get("attested")
        or state.get("coordination_hold")
        or not review.get("note", "").strip()
        or not positive(
            review,
            ATTESTATION_FIELDS,
        )
    ):
        raise ValueError("Fresh target-specific review required")
    if pf == "x" and not positive(review, ("no_aurax_in_thread", "reply_allowed")):
        raise ValueError("Check X thread and reply permissions")
    if pf == "instagram":
        rid = state["detail"]["observation"]["read_id"]
        receipt = await invoke(
            client,
            "record_instagram_outbound_review",
            item_id=item["id"],
            read_id=rid,
            note=review["note"],
        )
        if (
            receipt.get("item_id") != item["id"]
            or receipt.get("read_id") != rid
            or receipt.get("expires_at", 0) <= time.time()
        ):
            raise ValueError("Instagram review not verified")
        state["expires"] = min(state["expires"], receipt["expires_at"])
    with q.db:
        q.db.execute("BEGIN IMMEDIATE")
        latest = value(q, name, {})
        if (
            value(q, "plan", {}).get("generation") != generation
            or latest.get("signature") != state["signature"]
            or latest.get("attested")
            or latest.get("coordination_hold")
            or latest.get("expires", 0) <= time.time()
        ):
            raise ValueError("Changed observation")
        put(q, name, dict(state, attested=review))
    return dict(checked=True, digest=digest, expires=state["expires"])

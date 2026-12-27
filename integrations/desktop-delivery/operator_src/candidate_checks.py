"""Verify a candidate without composing, creating a task or granting a start."""

from read_public import _editor_state, evidence_issue


def fresh(stamp, started, now):
    return type(stamp) in (float, int) and started - 1 <= stamp <= now and 0 <= now - stamp < 180


def native_issue(platform, url, via, data, started, now):
    if data.get("account_id") != via:
        return "ReaderAccountMismatch"
    if data.get("external_interactions") != 0:
        return "UnexpectedExternalInteraction"
    if data.get("review_only") or data.get("read_observation_source") == "fxembed":
        return "research_only"
    if not fresh(data.get("observed_at", data.get("read_observed_at")), started, now):
        return "observation_expired"
    if (
        data.get("interaction_blocked")
        or data.get("comments_disabled")
        or data.get("reply_allowed") is False
    ):
        return "interaction_blocked"
    if data.get("redirect_from") == url and platform == "facebook":
        from read_public import canonical_post

        url = (
            canonical_post(
                url,
                dict(
                    read_state="unobservable",
                    reason="FacebookReadTargetChanged",
                    external_interactions=0,
                    canonical_candidate=data.get("url"),
                ),
            )
            or url
        )
    issue = data.get("error") or data.get("evidence_issue") or evidence_issue(platform, url, data)
    if issue:
        return issue
    if data.get("comment_state") not in ("visible", "empty"):
        return "comments_unverified"
    original = data.get("exact_original") or {}
    if not original.get("body") or not original.get("author"):
        return "original_incomplete"
    if not (original.get("published") or original.get("published_minute") or data.get("root_time")):
        return "original_time_unverified"
    if platform == "x":
        if data.get("context_target") != url.rstrip("/").split("/")[-1]:
            return "target_changed"
        if data.get("read_state") == "partial" and data.get("discussion_scope") != "visible_only":
            return "discussion_unverified"
    elif data.get("read_state") != "observed":
        return "incomplete_observation"
    return None


def local_editor(platform, data):
    if platform == "x":
        return (data.get("context_layout_diagnostics") or {}).get(
            "reply_control"
        ) == "visible_enabled"
    if data.get("comment_control") is not None or platform == "instagram":
        return _editor_state(platform, data) == "enabled"
    # The desktop Facebook reader reports the form on an ordinary post.
    forms = data.get("editor_diagnostics") or []
    if len(forms) != 1 or data.get("thread_binding") != "exact_permalink":
        return False
    form = forms[0]
    return (
        form.get("inForm") is True
        and form.get("disabled") is not True
        and form.get("empty") is not False
        and form.get("enabled") is not False
        and (form.get("enabled") is True or form.get("role") == "textbox")
    )

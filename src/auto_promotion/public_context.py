"""Research-only supplements. Native scope, editors and permissions stay authoritative."""

import asyncio
import re
import unicodedata

from .reader_scope import enrolled


def normalized(s):
    return " ".join(unicodedata.normalize("NFC", s).split()) if isinstance(s, str) else ""


def x_text_match(native, public, data):
    """Allow DOM link wrapping and X's redundant reply prefix, never edits."""
    left, right = native["body"], public.get("text")
    if not normalized(right):
        return None
    if normalized(left) == normalized(right):
        return "exact"
    if not native.get("published") or native["published"] != public.get("source_event_at"):
        return None

    def display(text):
        text = re.sub(r"(https?://)[ \t]*\r?\n[ \t]*(?=[a-zA-Z0-9])", r"\1", text)
        text = re.sub(r"\n(@[a-zA-Z0-9_]{1,15})\n", r" \1 ", text)
        return re.sub(r"\s+([),.!?])", r"\1", re.sub(r"\(\s+@", "(@", normalized(text)))

    if display(left) == display(right):
        return "wrapped_link"
    parent = public.get("visible_parent_id")
    cards = data.get("candidates", [])
    same = [p for p in cards if p.get("id") == public.get("id")]
    owners = [p for p in cards if p.get("id") == parent]
    if (
        not parent
        or len(same) != 1
        or same[0].get("visible_parent_id") != parent
        or len(owners) != 1
    ):
        return None
    prefix = re.match(r"^((?:@[a-zA-Z0-9_]{1,15}\s+){1,8})(.+)$", normalized(right))
    if (
        prefix
        and prefix[1].split()[0].lstrip("@").casefold()
        == (owners[0].get("author_id") or "").lstrip("@").casefold()
        and display(prefix[2]) == display(left)
    ):
        return "parent_mentions"
    return None


def linked_clock(data, target, result, meta):
    """Require native media identity plus an independently bound public story."""
    diag = result.get("diagnostics") or {}
    clock = data.get("clock_diagnostics") or data["exact_original"].get("clock_diagnostics") or {}
    src = diag.get("sources") or {}
    return (
        diag.get("revision") == "reel-public-v2"
        and not diag.get("conflicts")
        and diag.get("post_count") == diag.get("seed_count") == 1
        and (diag.get("linked_fragments") or 0) > 0
        and "linked_story" in (src.get("published") or [])
        and bool(set(src.get("author") or []) & {"video_owner_id", "video_owner", "linked_story"})
        and (data.get("url") or "").rstrip("/") == target.rstrip("/")
        and (data.get("read_fields") or {}).get("target_observed") is True
        and (clock.get("matching_videos") or 0) > 0
        and not data.get("context_reason")
        and not clock.get("limited")
        and not clock.get("conflict")
        and bool(normalized(meta.get("author")))
    )


def merge_clock(data, target, result):
    fields = data["exact_original"]
    meta = result.get("metadata") or {}
    stamp = meta.get("published")
    if (
        result.get("target") != target
        or result.get("source") != "yt-dlp"
        or meta.get("id") != target.rstrip("/").split("/")[-1]
        or normalized(meta.get("author")) != normalized(fields["author"])
        or type(stamp) is not int
        or not 1200000000 < stamp <= (data.get("observed_at") or 0)
    ):
        return dict(data, public_issue="ReelMetadataMismatch")
    body, caption = normalized(fields["body"]), normalized(meta.get("body"))
    basis = "exact_caption"
    if body != caption:
        # In translated UI require independent, unchanged multi-tag evidence
        # in addition to the exact Video ID and the same native author.
        def tags(s):
            return set(re.findall(r"(?<!\w)#[\w]{3,}", s))

        if not fields.get("translated_possible"):
            return dict(data, public_issue="ReelCaptionMismatch")
        if len(tags(body)) >= 2 and tags(body) == tags(caption):
            basis = "translated_matching_tags"
        elif linked_clock(data, target, result, meta):
            # Bind the creation time by ID and native owner. Different-language
            # text is separate review material, never a rewrite of the post.
            basis = "native_owner_and_linked_creation_story"
        else:
            return dict(data, public_issue="ReelCaptionMismatch")
    return dict(
        data,
        exact_original=dict(fields, published=stamp, time_source="yt-dlp"),
        public_metadata=dict(
            id=meta["id"],
            source="yt-dlp",
            published=stamp,
            basis=basis,
            observed_at=result.get("observed_at"),
            review_only=True,
        ),
        read_fields=dict(data["read_fields"], timestamp_observed=True),
    )


def caption_limit(result):
    diag = result.get("diagnostics") or {}
    if (
        diag.get("revision") == "reel-public-v2"
        and not diag.get("conflicts")
        and diag.get("post_count") == diag.get("seed_count") == 1
        and "linked_story" in ((diag.get("sources") or {}).get("body") or [])
    ):
        return 16000
    return 4000


def merge_caption(data, target, result):
    """Only a public caption for the same author and second, for review."""
    from .original_fields import time_value

    fields = data["exact_original"]
    meta = result.get("metadata") or {}
    stamp = meta.get("published")
    body = meta.get("body")
    if (
        result.get("source") != "yt-dlp"
        or result.get("target") != target
        or meta.get("id") != target.rstrip("/").split("/")[-1]
        or not normalized(fields.get("author"))
        or normalized(meta.get("author")) != normalized(fields.get("author"))
        or type(stamp) is not int
        or stamp != time_value(fields.get("published"))
        or not 1200000000 < stamp <= (data.get("observed_at") or 0)
        or not normalized(body)
    ):
        return dict(data, public_issue="ReelMetadataMismatch")
    if len(body) > caption_limit(result) or body.strip().endswith(("…", "...")):
        return dict(data, public_issue="ReelCaptionLengthOrTruncation")
    return dict(
        data,
        exact_original=dict(fields, body=body.strip(), evidence="yt_dlp_verified_caption"),
        public_metadata=dict(
            source="yt-dlp",
            id=meta["id"],
            published=stamp,
            basis="matching_author_and_native_time",
            review_only=True,
            observed_at=result.get("observed_at"),
        ),
        read_fields=dict(
            data["read_fields"],
            original_excerpt_present=True,
            caption_status="public_supplement",
            issue=None,
        ),
        evidence_issue=None,
        supplement_kind="public_caption_only",
    )


def translated_owner(data, target, result):
    """Two independent visible bylines around a translated caption without Follow."""
    from .original_fields import time_value

    meta = result.get("metadata") or {}
    proof = data.get("reel_fields") or {}
    clock = data.get("clock_diagnostics") or {}
    native = data.get("exact_original") or {}
    owner = normalized(meta.get("author"))
    if (
        native.get("author")
        or native.get("body")
        or not owner
        or data.get("evidence_issue") != "FacebookCaptionUnavailable"
        or data.get("thread_binding") != "reel_comment_permalinks"
        or data.get("comment_state") != "visible"
        or not data.get("identity_observed_at")
        or not data.get("reel_comment_control_opened")
        or proof.get("state") != "unverified"
        or proof.get("story_empty") is not False
        or proof.get("story_authors") != 1
        or proof.get("story_messages") != 1
        or proof.get("feedback_count") != 1
        or clock.get("distinct_times") != 1
        or clock.get("matching_stories") != 1
        or not clock.get("bound_fragments")
        or not linked_clock(data, target, result, meta)
        or time_value(native.get("published")) != meta.get("published")
        or "linked_story" not in (result["diagnostics"]["sources"].get("body") or [])
    ):
        return None
    lines = [
        normalized(s.lstrip("\ufeff"))
        for s in (data.get("body_excerpt") or "").splitlines()
        if s.strip()
    ]
    panel = next((j for j, s in enumerate(lines) if s in ("评论", "留言", "Comments")), None)
    if panel is None:
        return None
    headers = [j for j, s in enumerate(lines[:panel]) if s == owner]
    if len(headers) != 2 or headers[0] > 8:
        return None
    first, second = headers
    if not all(re.fullmatch(r"(?:\d+个未读聊天|未读通知数量|\d+)", s) for s in lines[:first]):
        return None
    labels = {"隐藏翻译", "隱藏翻譯", "Hide translation"}
    if lines[panel - 1] not in labels:
        return None
    end = next((j for j in range(first + 1, second) if lines[j] in labels), None)
    if (
        end is None
        or not 2 <= second - end - 1 <= 8
        or not all(re.fullmatch(r"[\d,.]+(?:\s*[万萬KM])?", s) for s in lines[end + 1 : second])
    ):
        return None

    def caption(block):
        while block and block[0] in (
            "AI 内容",
            "AI content",
            "·",
            owner + " · 原声",
            owner + " · Original audio",
        ):
            block = block[1:]
        return " ".join(block)

    full = caption(lines[first + 1 : end])
    clip = caption(lines[second + 1 : panel - 1])
    prefix = re.sub(r"\s*(?:…|\.\.\.)\s*(?:展开|展開|See more)$", "", clip)
    if (
        len(prefix) < 6
        or prefix == clip
        or not full.startswith(prefix)
        or not full.endswith((" 收起", " See less"))
    ):
        return None
    merged = merge_caption(
        dict(
            data,
            exact_original=dict(
                native, author=owner, author_source="two_visible_bylines_and_linked_owner"
            ),
        ),
        target,
        result,
    )
    if merged.get("public_issue"):
        return None
    merged["public_metadata"]["basis"] = "translated_bylines_and_native_time"
    return merged


def merge_discussion(data, post_id, result):
    rows = [p for p in result.get("candidates", []) if p.get("id") == post_id]
    native = data["exact_original"]
    if (
        result.get("context_target") != post_id
        or result.get("read_observation_source") != "fxembed"
        or result.get("account_id") != data.get("account_id")
        or result.get("external_interactions") != 0
        or result.get("review_only") is not True
        or not result.get("target_visible")
        or len(rows) != 1
        or not normalized(native.get("author"))
        or not normalized(native.get("body"))
        or normalized(rows[0].get("author_id")).lstrip("@").casefold()
        != normalized(native.get("author")).lstrip("@").casefold()
        or not (basis := x_text_match(native, rows[0], data))
    ):
        return dict(data, public_issue="FxTargetMismatch")
    if (
        rows[0].get("source_event_at")
        and native.get("published")
        and rows[0]["source_event_at"] != native["published"]
    ):
        return dict(data, public_issue="FxTargetMismatch")
    native_ids = {p["id"] for p in data.get("visible_replies", [])}
    replies = result.get("visible_replies") or []
    diag = result.get("context_layout_diagnostics") or {}
    supplement = dict(
        source="fxembed",
        review_only=True,
        coverage_complete=False,
        text_basis=basis,
        observed_at=result.get("read_observed_at"),
        pages=diag.get("pages"),
        stop=diag.get("stop"),
        conflicts=diag.get("conflicts"),
        unbound=diag.get("unbound"),
        extra_ids=[p["id"] for p in replies if p["id"] not in native_ids],
        replies=replies,
        brand_review_ids=diag.get("brand_review_ids", []),
    )
    parent = str(rows[0].get("visible_parent_id") or "")
    if (
        parent != post_id
        and re.fullmatch(r"[1-9][0-9]{0,24}", parent)
        and rows[0].get("source_event_at")
        and rows[0]["source_event_at"] == native.get("published")
        and not diag.get("conflicts")
        and not diag.get("unbound")
    ):
        supplement["parent_hint"] = parent
    data = dict(data, public_discussion=supplement)
    if result.get("brand_review_required") or supplement["brand_review_ids"]:
        data["brand_review_required"] = True
        data["evidence_issue"] = "existing_brand_review_required"
        data["read_fields"] = dict(data["read_fields"], issue=data["evidence_issue"])
    return data


async def _supplement(call, platform, account_id, url, data):
    caption = platform == "facebook" and data.get("evidence_issue") == "FacebookCaptionUnavailable"
    if (
        data.get("account_id") != account_id
        or data.get("external_interactions") != 0
        or data.get("error")
        or data.get("interaction_skip")
        or data.get("review_only")
        or data.get("interaction_blocked")
        or data.get("comments_disabled")
        or data.get("reply_allowed") is False
        or data.get("brand_review_required")
        or (not caption and data.get("evidence_issue") not in (None, "", "comments_unverified"))
        or re.search(
            r"block|restrict|login|challenge|captcha|cooldown|limit|verification",
            data.get("reason") or "",
            re.I,
        )
    ):
        return data
    fields = data.get("exact_original") or {}
    if platform == "facebook":
        clock = data.get("clock_diagnostics") or fields.get("clock_diagnostics") or {}
        if (
            not enrolled(account_id)
            or data.get("read_state") != "observed"
            or clock.get("conflict")
            or (clock.get("distinct_times") or 0) > 1
            or data.get("comment_state") not in ("visible", "empty", "unverified", None)
            or fields.get("source") != "exact_original"
            or fields.get("url") != url
            or not re.fullmatch(r"https://www\.facebook\.com/reel/[1-9]\d{0,24}/?", url)
            or clock.get("limited")
        ):
            return data
        proof = data.get("reel_fields") or {}
        if proof.get("permission_conflict") or proof.get("viewer_can_comment") is False:
            return data
        preview_only = not normalized(fields.get("author")) or (
            not caption and not normalized(fields.get("body"))
        )
        if preview_only:
            # Never bind a public author to an unverified native header. This
            # lane is for research triage when the media ID itself is certain.
            if (
                (data.get("url") or "").rstrip("/") != url.rstrip("/")
                or not (data.get("read_fields") or {}).get("target_observed")
                or not clock.get("matching_videos")
                or not data.get("evidence_issue")
                or data.get("context_reason")
            ):
                return data
        elif caption:
            if (
                not proof.get("confirmed_headers")
                or proof.get("state") not in ("no_visible_caption", "caption_incomplete")
                or (proof["state"] == "caption_incomplete" and not proof.get("author_confirmed"))
                or proof.get("permission_conflict")
                or proof.get("viewer_can_comment") is False
                or fields.get("body")
                or not fields.get("published")
                or not clock.get("bound_fragments")
                or clock.get("distinct_times") != 1
                or data.get("url", "").rstrip("/") != url.rstrip("/")
                or not (data.get("read_fields") or {}).get("target_observed")
            ):
                return data
        elif fields.get("published") or fields.get("published_minute") or data.get("root_time"):
            # A translated headline may hide the original language. A matching
            # native second and author allow a parallel original, never a rewrite.
            if not (
                fields.get("translated_possible")
                and fields.get("published")
                and proof.get("confirmed_headers")
                and clock.get("distinct_times") == 1
                and clock.get("bound_fragments")
            ):
                return data
        name, kwargs, timeout = "read_facebook_reel_metadata", {"target": url}, 32
    else:
        return data
    try:
        result = await asyncio.wait_for(call(name, account_id=account_id, **kwargs), timeout)
    except (RuntimeError, TimeoutError) as exc:
        if str(exc) in (
            "UnexpectedExternalInteraction",
            "ReaderAccountMismatch",
            "LocalReleaseMismatch",
        ):
            raise
        reason = re.search(r"\bFx[A-Za-z0-9]{1,48}\b", str(exc))
        return dict(data, public_issue=reason[0] if reason else "PublicSupplementUnavailable")
    if result.get("account_id") != account_id:
        raise RuntimeError("ReaderAccountMismatch")
    if result.get("external_interactions") != 0 or result.get("review_only") is not True:
        raise RuntimeError("UnexpectedExternalInteraction")
    diag = result.get("diagnostics") or {}
    if diag.get("revision") == "reel-public-v2":
        data = dict(data, public_diagnostics=diag)
    if result.get("issue"):
        partial = result.get("partial_fields") or {}
        if (
            result["issue"] not in ("ReelPublicCaptionMissing", "ReelPublicEvidenceIncomplete")
            or result.get("source") != "yt-dlp"
            or result.get("target") != url
            or partial.get("id") != url.rstrip("/").split("/")[-1]
            or diag.get("revision") != "reel-public-v2"
            or diag.get("conflicts")
        ):
            return dict(data, public_issue=result["issue"])
        if (
            fields.get("author")
            and partial.get("author")
            and normalized(partial["author"]) != normalized(fields["author"])
        ):
            return dict(data, public_issue="ReelMetadataMismatch")
        from .original_fields import time_value

        stamp = partial.get("published")
        if stamp is not None and (
            type(stamp) is not int
            or not 1200000000 < stamp <= (data.get("observed_at") or 0)
            or (fields.get("published") and time_value(fields["published"]) != stamp)
        ):
            return dict(data, public_issue="ReelMetadataMismatch")
        partial = {
            k: partial[k]
            for k in ("author", "body", "published")
            if partial.get(k)
            and k not in (diag.get("missing") or [])
            and (diag.get("sources") or {}).get(k)
        }
        if partial:
            data = dict(
                data,
                public_partial=dict(
                    id=url.rstrip("/").split("/")[-1],
                    source="yt-dlp",
                    review_only=True,
                    observed_at=result.get("observed_at"),
                    **partial,
                ),
            )
        if (
            not preview_only
            and not caption
            and not fields.get("published")
            and "published" in partial
            and linked_clock(data, url, result, partial)
        ):
            result = dict(result, metadata=dict(partial, id=url.rstrip("/").split("/")[-1]))
        else:
            return dict(data, public_issue=result["issue"])
    if preview_only:
        meta = result.get("metadata") or {}
        from .original_fields import time_value

        if (
            result.get("source") != "yt-dlp"
            or result.get("target") != url
            or meta.get("id") != url.rstrip("/").split("/")[-1]
            or not normalized(meta.get("author"))
            or not normalized(meta.get("body"))
            or type(meta.get("published")) is not int
            or not 1200000000 < meta["published"] <= (data.get("observed_at") or 0)
            or (fields.get("published") and time_value(fields["published"]) != meta["published"])
            or (fields.get("author") and normalized(meta["author"]) != normalized(fields["author"]))
        ):
            return dict(data, public_issue="ReelMetadataMismatch")
        bound = translated_owner(data, url, result)
        if bound:
            return bound
        return dict(
            data,
            public_preview=dict(
                source="yt-dlp",
                review_only=True,
                id=meta["id"],
                author=meta["author"],
                body=meta["body"][: caption_limit(result)],
                truncated=len(meta["body"]) > caption_limit(result),
                published=meta["published"],
            ),
        )
    if caption or fields.get("published"):
        if caption and proof.get("caption_explicitly_empty"):
            return dict(data, public_issue="ReelNativeCaptionConflict")
        merged = merge_caption(data, url, result)
        if merged.get("public_issue"):
            return merged
        if not caption:
            return dict(
                data,
                public_metadata=merged["public_metadata"],
                original_language_text=merged["exact_original"]["body"],
            )
        if data.get("comment_state") not in ("visible", "empty"):
            return dict(
                merged,
                evidence_issue="comments_unverified",
                read_fields=dict(merged["read_fields"], issue="comments_unverified"),
            )
        return merged
    merged = merge_clock(data, url, result)
    meta = result.get("metadata") or {}
    if (
        not merged.get("public_issue")
        and fields.get("translated_possible")
        and linked_clock(data, url, result, meta)
        and normalized(meta.get("body"))
        and "linked_story" in ((diag.get("sources") or {}).get("body") or [])
        and len(meta["body"]) <= caption_limit(result)
        and not meta["body"].strip().endswith(("…", "..."))
        and normalized(meta["body"]) != normalized(fields.get("body"))
    ):
        merged = dict(merged, original_language_text=meta["body"])
    if data.get("comment_state") not in ("visible", "empty"):
        return dict(
            merged,
            evidence_issue="comments_unverified",
            read_fields=dict(merged["read_fields"], issue="comments_unverified"),
        )
    return merged


async def supplement(call, platform, account_id, url, data):
    """Report dispatch and adoption separately. Never manufacture a discussion."""
    if platform != "facebook" or "/reel/" not in url:
        return data
    attempted = False

    async def tracked(*args, **kwargs):
        nonlocal attempted
        attempted = True
        return await call(*args, **kwargs)

    result = await _supplement(tracked, platform, account_id, url, data)
    adopted = []
    if attempted and result.get("public_metadata") and not result.get("public_issue"):
        if result.get("original_language_text"):
            adopted.append("original_language_text")
        if result.get("supplement_kind") == "public_caption_only":
            adopted.append("body")
            if (result.get("exact_original") or {}).get(
                "author_source"
            ) == "two_visible_bylines_and_linked_owner":
                adopted.append("author")
        elif (result.get("exact_original") or {}).get("time_source") == "yt-dlp":
            adopted.append("published")
    if attempted and result.get("public_preview"):
        adopted.append("preview_only")
    reason = result.get("public_issue") or (
        None if attempted else (data.get("evidence_issue") or "native_complete_or_ineligible")
    )
    partial = result.get("public_partial") or {}
    return dict(
        result,
        public_trace=dict(
            provider="yt-dlp",
            attempted=attempted,
            partial_fields=[k for k in ("author", "published", "body") if k in partial],
            adopted=adopted,
            reason=reason,
        ),
    )

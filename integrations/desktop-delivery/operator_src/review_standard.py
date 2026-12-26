"""One checklist for operator guidance, offline review previews and new decisions."""

import json
import time

import reach_strategy as strategy

BASIC = (
    "priority",
    "interest_evidence",
    "contribution",
    "draft",
    "discussion",
    "permission_evidence",
    "source_evidence",
    "account_id",
)
CHECKS = (
    "checked_original",
    "checked_permissions",
    "checked_dedup",
    "voice_reviewed",
    "eligible",
)
AUXILIARY = (
    "post_views",
    "followers",
    "country",
    "device",
    "growth_per_hour",
    "purchase_intent",
    "full_history",
    "complete_video",
)
UNKNOWN = ("", "unknown", "待核", "未知", "unverified", "n/a", "未核实")

# Product fit only determines the route. A missing observation belongs in held.
SKIP_REASONS = {
    "off_topic": "与目标受众没有具体关联",
    "no_contribution": "普通交流也只能泛夸、重复或无关引流",
    "pure_ad": "纯广告或关键词引流，没有可补充的讨论",
    "restricted": "明确拒绝、关闭、需审核或无参与权限",
    "safety": "年龄、授权或内容安全限制",
    "duplicate": "讨论重复、已有互动或命中品牌排除",
    "expired": "已确认超出时效",
}


def check_skip(entry):
    if entry.get("skip_reason") not in SKIP_REASONS:
        raise ValueError(
            "Specify skip_reason and explain why ordinary conversation is unsuitable. "
            "Use held for missing evidence. " + ", ".join(SKIP_REASONS)
        )
    if entry.get("audience_fit") is True and entry.get("conversation_value") is True:
        if entry["skip_reason"] in ("off_topic", "no_contribution", "pure_ad"):
            raise ValueError("Review as conversation when audience and contribution both match")


def requirements(q, row, entry):
    """A missing optional observation never becomes a reason to reject a discussion."""
    modern = bool(q.reach_meta(row["root"]))
    brand, platform = row["brand"], row["platform"]
    fields, checks = list(BASIC), list(CHECKS)
    if modern:
        fields.append("author")
    if entry.get("decision") == "qualified":
        fields.extend(["brand_reason", brand + "_fit"])
        checks.extend(["relationship_disclosed", "fit_reviewed"])
        if not modern or entry.get("uses_profile") is not False:
            fields.append("access_check")
        if not modern or entry.get("country") not in (None, "", "unknown", "未知"):
            fields.extend(["country", "country_evidence"])
        if not modern or brand == "nscandy":
            fields.append("age_check")
        if not modern or entry.get("uses_example") is not False:
            fields.append("example_evidence")
        if brand == "nscandy":
            fields.append("product_source")
            checks.extend(["adult_audience_verified", "rights_verified", "context_fit"])
    if modern:
        if platform == "x":
            checks.extend(["no_aurax_in_thread", "reply_allowed"])
        if entry.get("relies_on_visual"):
            fields.append("visual_evidence")
        if (
            q.source(row)["hints"].get("parent_url")
            and q.source(row)["hints"]["parent_url"] != row["url"]
        ):
            fields.extend(["main_author", "main_published_at", "parent_discussion"])
    if entry.get("adult_theme") and "age_check" not in fields:
        fields.append("age_check")
    if entry.get("personal_experience") is True:
        fields.append("experience_source")
    return fields, checks


def guidance(q, row, entry=None):
    """Describe each stage without treating a search hint as proof."""
    d = entry or {}
    if d.get("decision") not in ("qualified", "drafts"):
        d = {}
    stamp = strategy.timestamp(d.get("published_at")) or row["published"]
    meta = q.reach_meta(row["root"])
    after = q.activity_required_after_hours() if meta else None
    fields, checks = requirements(q, row, d)
    return dict(
        content_review={
            "audience": "目标受众和这段公开讨论有什么具体关联？",
            "contribution": "能补充什么具体观察、建议、观点、创意或幽默？",
            "route": "先判断普通交流。仅推荐需要产品适配与关系披露。不得因无提问、在用竞品、没有替代需求或提及比例淘汰。",
            "missing_evidence": "held",
            "skip_reason": SKIP_REASONS,
        },
        required=[
            "root",
            "url",
            "brand",
            "decision",
            "kind",
            "note",
            "published_at",
            "personal_experience",
        ]
        + fields,
        confirm=checks,
        informational=list(AUXILIARY),
        conditional=dict(
            recommends=[
                "brand_reason",
                row["brand"] + "_fit",
                "fit_reviewed",
                "relationship_disclosed",
            ],
            uses_profile="access_check",
            uses_example="example_evidence",
            adult_theme="age_check",
            relies_on_visual="visual_evidence",
            personal_experience="experience_source",
            country_claimed="country_evidence",
            p0="observed_growth",
            older_than_hours=after,
            activity_needed=bool(after and stamp and time.time() - stamp > 3600 * after),
        ),
        before_start=[
            "exact_account",
            "current_discussion",
            "fresh_permissions",
            "dedup",
            "quiet_hours",
            "authorization",
        ],
        automatic_approval=False,
    )


def check(q, row, entry):
    if "observation_id" in entry:
        from editorial import observation_id

        if entry["observation_id"] != observation_id(q, row):
            raise ValueError("Editorial source changed")
        if "review_outstanding" in entry or "submit_eligible" in entry:
            raise ValueError("An unreviewed proposal is not a decision")
    fields, checks = requirements(q, row, entry)
    missing = [
        k
        for k in fields
        if not isinstance(entry.get(k), str) or entry[k].strip().lower() in UNKNOWN
    ]
    if missing:
        raise ValueError("Missing evidence " + ", ".join(missing))
    if not isinstance(entry.get("personal_experience"), bool):
        raise ValueError("Declare personal experience")
    missing = [k for k in checks if entry.get(k) is not True]
    if missing:
        raise ValueError("Missing checks " + ", ".join(missing))
    if not q.reach_meta(row["root"]):
        return
    raw = json.loads(row["evidence"] or "{}")
    from continuation import isolated, value
    from review_queue import X_BRAND, X_DELEGATED, X_SECONDARY, X

    supplement = value(q, "supplement:" + row["root"], {}) or {}
    if supplement.get("status") == "observed":
        raw = supplement.get("data") or raw
    original_reader = q.source(row)["via"]
    via = raw.get("observed_via", original_reader)
    if row["reader"] in (X_DELEGATED, X_BRAND, X_SECONDARY):
        proof = raw.get("candidate_check") or {}
        original = raw.get("exact_original") or {}
        observed_time = strategy.timestamp(original.get("published"))
        stated_time = strategy.timestamp(entry.get("published_at"))
        if (
            via not in X
            or raw.get("account_id") != via
            or raw.get("review_only")
            or raw.get("read_observation_source") == "fxembed"
            or proof.get("control") is not True
            or proof.get("discussion") is not True
            or proof.get("speaker") != row["reader"]
            or proof.get("public_reader") != via
            or proof.get("root") != row["root"]
            or proof.get("target") != row["url"]
            or proof.get("source") != "inspect_x_candidate_controls"
            or proof.get("control_evidence") != "verified_empty"
            or proof.get("publication_authorized") is not False
            or str(original.get("author") or "").lstrip("@").casefold()
            != entry["author"].lstrip("@").casefold()
            or not observed_time
            or not stated_time
            or abs(observed_time - stated_time) > 0.000001
        ):
            raise ValueError(
                "Check the native X discussion and the assigned speaker's own reply control"
            )
    if via != original_reader and not (
        row["platform"] == "x"
        and via in X
        and original_reader in X
        and via in value(q, "plan", {}).get("accounts", [])
        and via not in isolated(q)
    ):
        raise ValueError("Unverified public reader")
    if (
        not raw
        or raw.get("account_id", via) != via
        or raw.get("interaction_skip")
        or raw.get("external_interactions")
        or raw.get("error")
        or raw.get("evidence_issue")
        or raw.get("read_state") in ("blocked", "restricted", "challenge", "unobservable")
        or raw.get("comment_state") in ("unverified", "nearby_only", "unavailable")
        or raw.get("brand_review_required")
        or raw.get("interaction_blocked")
    ):
        raise ValueError("Original or discussion needs a fresh observation")
    if entry["discussion"].strip().casefold() in (
        "not visible",
        "不可见",
        "无法读取",
        "评论不可见",
    ):
        raise ValueError("Discussion unverified")
    if "main_published_at" in fields:
        main = strategy.timestamp(entry["main_published_at"])
        target = strategy.timestamp(entry.get("published_at"))
        if not main or not target or main > target:
            raise ValueError("Check parent time and timezone")
    if entry["priority"] == "P0":
        from review_queue import key

        result = strategy.rank(strategy.signals(entry), entry.get("published_at"))
        prior = strategy.timestamp(entry.get("previous_observed_at")) or 0
        published = strategy.timestamp(entry.get("main_published_at") or entry.get("published_at"))
        if (
            not (result["growth_per_hour"] or 0) > 0
            or key(entry["post_url"]) != row["root"]
            or not published
            or prior < published
        ):
            raise ValueError("P0 requires measured growth of this discussion")

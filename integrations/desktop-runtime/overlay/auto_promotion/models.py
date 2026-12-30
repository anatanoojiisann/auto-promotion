from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    field_validator,
    model_serializer,
    model_validator,
)

from .text_integrity import validate_outbound_text

PLATFORMS = ("telegram", "reddit", "instagram", "facebook", "x", "discord", "tiktok")
INTERACTION_ACTIONS = frozenset(
    {"comment", "manual_comment", "reply", "reply_direct_message", "like", "quote", "repost"}
)
DEFAULT_INTERACTION_INTERVAL_SECONDS = (1800, 4200)


def telegram_public_handle(target: str) -> bool:
    """Recognize only public @usernames, not case-sensitive invite links or IDs."""
    return bool(re.fullmatch(r"@[A-Za-z0-9_]{5,32}", target, flags=re.ASCII))


def target_allowed(platform: str, target: str, allowlist: list[str]) -> bool:
    """Match Telegram public usernames without changing frozen target strings."""
    if not allowlist or target in allowlist:
        return True
    if platform != "telegram" or not telegram_public_handle(target):
        return False
    return any(
        telegram_public_handle(allowed) and target.lower() == allowed.lower()
        for allowed in allowlist
    )


CAPABILITIES = {
    "telegram": {
        "discover",
        "send_message",
        "reply",
        "send_file",
        "schedule_message",
        "schedule_file",
        "join",
    },
    "reddit": {"discover", "reply", "post"},
    "instagram": {"publish", "manual_comment", "comment", "reply"},
    "facebook": {"comment", "reply"},
    "x": {"discover", "like", "reply", "repost", "quote", "post"},
    "discord": {"send_message", "reply", "send_file"},
    "tiktok": {
        "send_direct_message",
        "reply_direct_message",
        "publish",
        "reply",
        "comment",
        "like",
        "unlike",
        "hide_comment",
        "unhide_comment",
        "delete_comment",
    },
}


def canonical(value) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def telegram_target_aliases(target):
    """Equivalent public group spellings, without equating invites, posts or forum topics."""
    value = target.casefold().rstrip("/")
    match = re.fullmatch(
        r"(?:@|(?:https?://)?(?:t\.me|telegram\.me)/)([a-z][a-z0-9_]{3,31})", value
    )
    if not match:
        return (value,)
    name = match[1]
    return (
        "@" + name,
        *(
            p + name
            for p in (
                "https://t.me/",
                "http://t.me/",
                "t.me/",
                "https://telegram.me/",
                "http://telegram.me/",
                "telegram.me/",
            )
        ),
    )


def digest(value) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def epoch(value: str) -> float:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("时间必须包含明确的 UTC 偏移量")
    return parsed.timestamp()


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TelegramReadPolicy(Model):
    requests_per_window: StrictInt = Field(default=120, ge=1, le=10000)
    window_seconds: StrictInt = Field(default=3600, ge=60, le=86400)
    scan_rpc_limit: StrictInt = Field(default=40, ge=1, le=1000)
    messages_per_page: StrictInt = Field(default=100, ge=1, le=100)
    groups_per_scan: StrictInt = Field(default=10, ge=1, le=100)
    cache_ttl_seconds: StrictInt = Field(default=300, ge=0, le=3600)


class AccountInput(Model):
    platform: Literal["telegram", "reddit", "instagram", "facebook", "x", "discord", "tiktok"]
    label: str = Field(min_length=1, max_length=80)
    backend_label: str = Field(min_length=1, max_length=100)
    mode: Literal["live", "simulation"] = "live"
    daily_limit: int = Field(default=5, ge=1, le=300)
    hourly_limit: int = Field(default=3, ge=1, le=20)
    min_interval: int = Field(default=120, ge=0, le=86400)

    @field_validator("label", "backend_label")
    @classmethod
    def safe_label(cls, value):
        if not value.strip() or any(c in value for c in "\r\n\x00"):
            raise ValueError("账号标签不能为空或包含控制字符")
        return value.strip()


class AccountUpdate(Model):
    label: str = Field(min_length=1, max_length=80)
    daily_limit: int = Field(ge=1, le=300)
    hourly_limit: int = Field(ge=1, le=20)
    min_interval: int = Field(ge=0, le=86400)

    @field_validator("label")
    @classmethod
    def safe_label(cls, value):
        return AccountInput.safe_label(value)


class Policy(Model):
    project_id: str = Field(default="default", pattern=r"^[\w-]{1,80}$")
    promotion_track: Literal["realtime", "high_relevance"] | None = None
    local_ig_window_override_until: str | None = None
    local_facebook_window_override_until: str | None = None
    local_x_window_override_until: str | None = None
    local_aurax_rolling: Literal[True] | None = None
    aurax_r73: StrictBool | None = None
    aurax_r73_root: str | None = Field(
        default=None,
        pattern=r"^(x\.com#[0-9]+|facebook\.com#[a-zA-Z0-9_-]+|instagram\.com#[a-zA-Z0-9_-]+)$",
        max_length=180,
    )
    search_round_ticket: str | None = Field(
        default=None,
        pattern=r"^(grok-[0-9]{8}-[0-9]{2,9}|for-you-[0-9]{8}-[0-9a-f]{12}|muse-(facebook|instagram)-[0-9]{8}-[0-9a-f]{12})$",
    )
    local_nscandy_rolling: Literal[True] | None = None
    account_hourly_limit: int | None = Field(default=None, ge=1, le=20)
    account_daily_limit: int | None = Field(default=None, ge=1, le=300)
    execution_channel: Literal["inherit", "cloud", "local"] = "inherit"
    execution_channel_source: str = Field(default="", max_length=240)
    execution_method: Literal["inherit", "api", "browser", "phone"] = "inherit"
    execution_node_os: Literal["any", "windows", "macos"] = "any"
    dispatch_policy: Literal["legacy", "phone_queue_v1", "desktop_window_v1"] = "legacy"
    outbound_dependency_mode: Literal["published", "finished"] = "published"
    outbound_dependency_deadline: str | None = None
    queries: list[str] = Field(default_factory=list, max_length=20)
    required_keywords: list[str] = Field(default_factory=list)
    blocked_keywords: list[str] = Field(default_factory=list)
    languages: list[str] = Field(default_factory=lambda: ["en", "zh"])
    public_only: Literal[True] = True
    min_members: int = Field(default=0, ge=0)
    min_activity: int = Field(default=0, ge=0)
    min_confidence: float = Field(default=0.8, ge=0.5, le=1)
    max_candidates: int = Field(default=20, ge=1, le=200)
    max_joins: int = Field(default=0, ge=0, le=20)
    outbound_after_membership_seconds: int | None = Field(default=None, ge=600, le=604800)
    outbound_after_service_recovery_seconds: int | None = Field(default=None, ge=30, le=86400)
    allow_owned_x_posts: bool = False
    allow_local_owned_x_posts: bool = False
    outbound_after_task_ids: list[str] = Field(default_factory=list, max_length=50)
    outbound_after_tasks_seconds: int | None = Field(default=None, ge=0, le=604800)
    timezone: str = "Asia/Shanghai"
    starts_at: str
    ends_at: str
    min_interval: int = Field(default=120, ge=0, le=86400)
    ordering_mode: Literal["strict", "independent_accounts"] = "strict"
    pacing_scope: Literal["task", "account"] = "task"
    interaction_interval_seconds: tuple[StrictInt, StrictInt] | None = None
    quota_snapshot: dict = Field(default_factory=dict)
    daily_limit: int = Field(default=5, ge=1, le=300)
    target_daily_limit: int = Field(default=3, ge=1, le=3)
    user_daily_limit: int = Field(default=2, ge=1, le=3)
    target_allowlist: list[str] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def preserve_existing_policy(self, handler):
        value = handler(self)
        if self.aurax_r73 is None:
            for field in ("aurax_r73", "aurax_r73_root", "search_round_ticket"):
                value.pop(field, None)
        if self.promotion_track is None:
            value.pop("promotion_track", None)
        if self.local_ig_window_override_until is None:
            value.pop("local_ig_window_override_until", None)
        if self.local_facebook_window_override_until is None:
            value.pop("local_facebook_window_override_until", None)
        if self.local_x_window_override_until is None:
            value.pop("local_x_window_override_until", None)
        if self.local_nscandy_rolling is None:
            value.pop("local_nscandy_rolling", None)
        if self.local_aurax_rolling is None:
            value.pop("local_aurax_rolling", None)
        return value

    @model_validator(mode="after")
    def window(self):
        ZoneInfo(self.timezone)
        if self.aurax_r73 is False or bool(self.aurax_r73) != bool(self.aurax_r73_root):
            raise ValueError("IncompleteR73Binding")
        if self.aurax_r73:
            kind = self.aurax_r73_root.split(".")[0]
            prefix = ("grok-", "for-you-") if kind == "x" else "muse-" + kind + "-"
            if (
                not (self.search_round_ticket or "").startswith(prefix)
                or self.local_x_window_override_until
                or self.local_ig_window_override_until
                or self.local_facebook_window_override_until
                or self.project_id != "aurax"
                or self.daily_limit != 8
                or self.execution_channel != "local"
                or self.execution_method != "browser"
                or self.pacing_scope != "account"
                or self.interaction_interval_seconds != (1200, 4200)
                or self.promotion_track != "high_relevance"
                or self.dispatch_policy != "desktop_window_v1"
            ):
                raise ValueError("InvalidR73Scope")
        elif self.search_round_ticket is not None:
            raise ValueError("InvalidR73Scope")
        if self.local_aurax_rolling and self.local_nscandy_rolling:
            raise ValueError("MixedRollingProjects")
        if (self.local_aurax_rolling or self.local_nscandy_rolling) and (
            self.project_id != ("aurax" if self.local_aurax_rolling else "nscandy")
            or self.promotion_track not in ("realtime", "high_relevance")
            or self.execution_channel != "local"
            or self.execution_method != "browser"
            or self.dispatch_policy != "desktop_window_v1"
            or self.pacing_scope != "account"
            or self.interaction_interval_seconds != (1200, 4200)
            or self.local_x_window_override_until
            or self.local_ig_window_override_until
            or self.local_facebook_window_override_until
        ):
            raise ValueError(
                "InvalidAuraXRollingPolicy"
                if self.local_aurax_rolling
                else "InvalidNSCandyRollingPolicy"
            )
        if self.local_ig_window_override_until is not None:
            until = epoch(self.local_ig_window_override_until)
            starts = epoch(self.starts_at)
            if (
                self.project_id not in {"aurax", "nscandy"}
                or self.promotion_track != "high_relevance"
                or self.execution_channel != "local"
                or self.execution_method != "browser"
                or not self.execution_channel_source.strip()
                or not starts < until <= min(epoch(self.ends_at), starts + 4 * 3600)
            ):
                raise ValueError("InvalidLocalInstagramWindowOverride")
        if self.local_facebook_window_override_until is not None:
            starts = epoch(self.starts_at)
            until = epoch(self.local_facebook_window_override_until)
            if (
                self.project_id not in {"aurax", "nscandy"}
                or self.promotion_track != "high_relevance"
                or self.execution_channel != "local"
                or self.execution_method != "browser"
                or not self.execution_channel_source.strip()
                or self.local_ig_window_override_until
                or not starts < until == epoch(self.ends_at) <= starts + 2 * 3600
            ):
                raise ValueError("InvalidLocalFacebookWindowOverride")
        if self.local_x_window_override_until is not None:
            starts = epoch(self.starts_at)
            until = epoch(self.local_x_window_override_until)
            if (
                self.project_id not in {"aurax", "nscandy"}
                or self.promotion_track != "high_relevance"
                or self.execution_channel != "local"
                or self.execution_method != "browser"
                or not self.execution_channel_source.strip()
                or self.local_ig_window_override_until
                or self.local_facebook_window_override_until
                or not starts < until == epoch(self.ends_at) <= starts + 2 * 3600
            ):
                raise ValueError("InvalidLocalXWindowOverride")
        if (
            "dispatch_policy" not in self.model_fields_set
            and self.execution_channel == "local"
            and self.execution_method == "browser"
        ):
            self.dispatch_policy = "desktop_window_v1"
        if self.interaction_interval_seconds is not None:
            low, high = self.interaction_interval_seconds
            if not 1 <= low <= high <= 86400:
                raise ValueError("互动间隔须为 1 到 86400 秒，且下限不能大于上限")
        if self.dispatch_policy == "desktop_window_v1" and (
            self.execution_channel != "local" or self.execution_method == "phone"
        ):
            raise ValueError("DesktopWindowRequiresLocalBrowser")
        if self.dispatch_policy == "phone_queue_v1" and (
            self.execution_method != "phone" or self.execution_channel != "local"
        ):
            raise ValueError("DurableQueueRequiresLocalPhone")
        if self.execution_channel_source and self.execution_channel == "inherit":
            raise ValueError("明确的通道指令来源需要同时指定 cloud 或 local，不能跟随默认")
        if self.allow_local_owned_x_posts and (
            not self.allow_owned_x_posts
            or self.execution_channel != "local"
            or not self.execution_channel_source.strip()
            or self.daily_limit != 1
        ):
            raise ValueError("本机 X 原创发布需要明确的本机任务、指令来源和每日一条任务限制")
        if self.user_daily_limit == 3 and not (
            self.allow_owned_x_posts and self.execution_channel == "cloud" and self.daily_limit == 1
        ):
            raise ValueError("三次尝试额度仅用于每日一条的线上自有账号原创任务")
        if epoch(self.ends_at) <= epoch(self.starts_at):
            raise ValueError("结束时间必须晚于开始时间")
        if not self.languages:
            raise ValueError("必须指定允许语言")
        if bool(self.outbound_after_task_ids) != (self.outbound_after_tasks_seconds is not None):
            raise ValueError("完成后发布需要同时指定互动任务和等待秒数")
        if self.outbound_dependency_deadline is not None:
            if not self.outbound_after_task_ids or not epoch(self.starts_at) <= epoch(
                self.outbound_dependency_deadline
            ) <= epoch(self.ends_at):
                raise ValueError("依赖截止时间必须在本任务窗口内且配置前置任务")
        if len(set(self.outbound_after_task_ids)) != len(self.outbound_after_task_ids):
            raise ValueError("前置互动任务不能重复")
        if self.outbound_after_task_ids and (
            self.outbound_after_membership_seconds is not None
            or self.outbound_after_service_recovery_seconds is not None
        ):
            raise ValueError("互动完成后发布不能同时使用入群或服务恢复计时")
        return self


class TaskInput(Model):
    name: str = Field(min_length=1, max_length=160)
    account_ids: list[str] = Field(min_length=1, max_length=200)
    policy: Policy

    @model_validator(mode="after")
    def r73_owner(self):
        from . import desktop_site as site

        if self.policy.aurax_r73 and len(self.account_ids) != 1:
            raise ValueError("R73SingleOwnerRequired")
        if (self.policy.search_round_ticket or "").startswith("for-you-") and self.account_ids[
            0
        ] not in {site.account("x_reader_a"), site.account("x_reader_b")}:
            raise ValueError("R73SupplementReaderNotEnrolled")
        return self


class Media(Model):
    filename: str = Field(min_length=1, max_length=160)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    path: str = ""
    source_url: str = ""
    mime_type: str = "application/octet-stream"
    media_type: Literal["IMAGE", "VIDEO", "REELS", ""] = ""
    is_ai_generated: bool = False


class TikTokPostOptions(Model):
    privacy_level: Literal[
        "", "PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR", "SELF_ONLY"
    ] = ""
    disable_comment: bool = True
    disable_duet: bool = True
    disable_stitch: bool = True
    is_brand_organic: bool = False
    is_branded_content: bool = False
    is_ai_generated: bool = False
    thumbnail_offset: int = Field(default=0, ge=0, le=600000)
    photo_cover_index: int = Field(default=0, ge=0, le=9)
    auto_add_music: bool = False


class TikTokTargetEvidence(Model):
    kind: Literal["task_candidate", "account_opportunity"]
    source_id: str = Field(min_length=1, max_length=100)
    source_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class ItemInput(Model):
    account_id: str
    action: str
    target: str = Field(default="", max_length=500)
    text: str = Field(default="", max_length=40000)
    title: str = Field(default="", max_length=300)
    media: list[Media] = Field(default_factory=list, max_length=10)
    scheduled_at: str
    reply_to: int | None = Field(default=None, gt=0)
    discord_reply_to: str = Field(default="", pattern=r"^(?:|[1-9][0-9]{0,19})$")
    recipient_id: str = Field(default="", max_length=160)
    source_author_id: str = Field(default="", max_length=160)
    target_owned: bool = False
    execution_mode: Literal["automatic", "manual"] = "automatic"
    opportunity_id: str = ""
    tiktok_target_evidence: TikTokTargetEvidence | None = None
    content_key: str = ""
    profile_version: int = Field(default=0, ge=0)
    tiktok_video_id: str = Field(default="", pattern=r"^(?:|[0-9]{1,30})$")
    tiktok_comment_id: str = Field(default="", pattern=r"^(?:|[0-9]{1,30})$")
    tiktok_options: TikTokPostOptions | None = None
    tiktok_conversation_id: str = Field(default="", pattern=r"^[A-Za-z0-9:_-]{0,160}$")
    tiktok_message_id: str = Field(default="", pattern=r"^(?:|[0-9]{1,30})$")

    @model_serializer(mode="wrap")
    def preserve_legacy_payload(self, handler):
        value = handler(self)
        if not self.source_author_id:
            value.pop("source_author_id", None)
        return value

    @field_validator("text", "title")
    @classmethod
    def valid_outbound_text(cls, value):
        return validate_outbound_text(value)

    @model_validator(mode="after")
    def target_or_tiktok_video(self):
        if not self.target and not (self.tiktok_video_id and self.action in {"comment", "reply"}):
            raise ValueError("执行项需要目标；TikTok 视频评论可按已登记 video_id 解析")
        return self

    @field_validator("scheduled_at")
    @classmethod
    def valid_time(cls, value):
        epoch(value)
        return value


class DraftItemInput(ItemInput):
    scheduled_at: str = ""

    @field_validator("scheduled_at")
    @classmethod
    def valid_time(cls, value):
        if value:
            epoch(value)
        return value


class TaskStateInput(Model):
    state: Literal["paused", "active", "cancelled"]


TaskStateReason = Literal["operator_request", "content_review", "maintenance", "other"]


class TaskStateChangeInput(TaskStateInput):
    reason: TaskStateReason | None = None


class CandidateInput(Model):
    account_id: str
    target: str
    title: str = ""
    text: str = ""
    language: str = "unknown"
    members: int = Field(default=0, ge=0)
    activity: int = Field(default=0, ge=0)
    confidence: float = Field(default=0, ge=0, le=1)
    is_public: bool = True


class ManualOutcome(Model):
    observed_text: str
    external_reference: str
    verified: bool


class QuotaLimit(Model):
    daily: int = Field(default=100, ge=1, le=100000)
    hourly: int = Field(default=20, ge=1, le=10000)


class ExecutionSettings(Model):
    global_limit: QuotaLimit = Field(default_factory=QuotaLimit)
    platform_limits: dict[str, QuotaLimit] = Field(default_factory=dict)
    max_workers: int = Field(default=6, ge=1, le=50)
    platform_workers: dict[str, int] = Field(default_factory=lambda: {"x": 2, "reddit": 2})
    pool_workers: dict[str, int] = Field(default_factory=dict)
    quota_timezone: Literal["UTC"] = "UTC"

    @model_validator(mode="after")
    def platforms(self):
        from .routing import POOLS

        if any(p not in PLATFORMS for p in {*self.platform_limits, *self.platform_workers}):
            raise ValueError("未知平台")
        if any(not 1 <= n <= 50 for n in self.platform_workers.values()):
            raise ValueError("平台并发数必须为 1–50")
        if any(k not in POOLS or not 1 <= v <= 50 for k, v in self.pool_workers.items()):
            raise ValueError("工作池名称或并发数无效")
        return self


class AccountProfile(Model):
    brand: str = Field(default="", max_length=160)
    role: str = Field(default="", max_length=160)
    languages: list[str] = Field(default_factory=lambda: ["en", "zh"], max_length=30)
    topics: list[str] = Field(default_factory=list, max_length=50)
    audience: list[str] = Field(default_factory=list, max_length=50)
    tone: str = Field(default="", max_length=1000)
    facts: str = Field(default="", max_length=5000)
    blocked_keywords: list[str] = Field(default_factory=list, max_length=100)
    allowed_targets: list[str] = Field(default_factory=list, max_length=1000)
    reply_template: str = Field(default="", max_length=40000)
    work_start_hour: int = Field(default=0, ge=0, le=23)
    work_end_hour: int = Field(default=24, ge=1, le=24)
    timezone: str = "Asia/Shanghai"

    @model_validator(mode="after")
    def window(self):
        ZoneInfo(self.timezone)
        if not self.languages or self.work_end_hour <= self.work_start_hour:
            raise ValueError("请指定语言和有效工作时段")
        return self


class PoolInput(Model):
    name: str = Field(min_length=1, max_length=160)
    description: str = Field(default="", max_length=2000)
    account_ids: list[str] = Field(default_factory=list, max_length=1000)
    limit: QuotaLimit = Field(default_factory=lambda: QuotaLimit(daily=1000, hourly=100))


class OpportunityInput(Model):
    platform: Literal["telegram", "reddit", "instagram", "facebook", "x", "discord", "tiktok"]
    external_id: str = Field(min_length=1, max_length=160)
    native_target_id: str = Field(default="", pattern=r"^(?:|-?[1-9][0-9]{0,20})$")
    target: str = Field(min_length=1, max_length=500)
    action: str = "reply"
    author_id: str = Field(default="", max_length=160)
    title: str = Field(default="", max_length=300)
    context: str = Field(default="", max_length=40000)
    language: str = Field(default="unknown", max_length=30)
    topics: list[str] = Field(default_factory=list, max_length=50)
    audience: list[str] = Field(default_factory=list, max_length=50)
    confidence: float = Field(default=0.8, ge=0, le=1)
    value: float = Field(default=0.5, ge=0, le=1)
    priority: Literal["P0", "P1", "P2", "P3"] | None = None
    members: int = Field(default=0, ge=0)
    activity: int = Field(default=0, ge=0)
    is_public: bool = True
    permission: Literal["unknown", "allowed", "denied"] = "unknown"
    permission_evidence: str = Field(default="", max_length=2000)
    permission_account_ids: list[str] = Field(default_factory=list, max_length=1000)
    published_at: str | None = None
    expires_at: str | None = None
    draft_text: str = Field(default="", max_length=40000)
    draft_title: str = Field(default="", max_length=300)
    reply_to: int | None = Field(default=None, gt=0)
    discord_reply_to: str = Field(default="", pattern=r"^(?:|[1-9][0-9]{0,19})$")
    target_owned: bool = False
    media: list[Media] = Field(default_factory=list, max_length=10)
    tiktok_video_id: str = Field(default="", pattern=r"^(?:|[0-9]{1,30})$")
    tiktok_comment_id: str = Field(default="", pattern=r"^(?:|[0-9]{1,30})$")
    tiktok_options: TikTokPostOptions | None = None

    @model_serializer(mode="wrap")
    def preserve_ungraded_payload(self, handler):
        payload = handler(self)
        if self.priority is None:
            payload.pop("priority", None)
        return payload

    @model_validator(mode="after")
    def valid(self):
        if self.priority == "P3" and self.platform != "x":
            raise ValueError("P3 用于 X 互动候选")
        if self.platform == "tiktok" and self.action in {
            "send_direct_message",
            "reply_direct_message",
        }:
            raise ValueError("TikTok 私信保存在独立收件箱，不导入共享公开内容池")
        if self.action not in CAPABILITIES[self.platform] - {"discover", "join"}:
            raise ValueError("平台不支持该互动动作")
        for value in (self.published_at, self.expires_at):
            if value:
                epoch(value)
        if self.platform == "telegram" and self.action == "reply" and not self.reply_to:
            raise ValueError("Telegram 回复需要原消息 ID")
        if self.platform == "discord" and self.action == "reply" and not self.discord_reply_to:
            raise ValueError("Discord 回复需要原消息 ID")
        if self.platform == "tiktok" and self.action != "publish" and not self.tiktok_video_id:
            raise ValueError("TikTok 评论互动需要自有视频 ID")
        return self


class OpportunityImport(Model):
    items: list[OpportunityInput] = Field(min_length=1, max_length=5000)


class CampaignInput(Model):
    name: str = Field(min_length=1, max_length=160)
    pool_id: str
    opportunity_ids: list[str] = Field(min_length=1, max_length=10000)
    policy: Policy
    limit: QuotaLimit = Field(default_factory=QuotaLimit)
    batch_size: int = Field(default=50, ge=1, le=100)


class PlanInput(Model):
    expected_revision: int | None = Field(default=None, ge=1)


class AssignmentUpdate(Model):
    text: str = Field(max_length=40000)
    title: str = Field(default="", max_length=300)


class GenerateDraftsInput(Model):
    assignment_ids: list[str] = Field(min_length=1, max_length=100)


class ContentCollectInput(Model):
    target: str = Field(min_length=1, max_length=500)
    limit: int = Field(default=200, ge=1, le=1000)

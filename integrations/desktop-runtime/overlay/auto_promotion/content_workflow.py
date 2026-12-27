"""Local, preparation-only handoff from Content Workflow Go.

The workflow never receives platform credentials and this bridge never starts a
task.  Its source is restricted to a loopback HTTP service; exported media and
the immutable Go package digest are independently checked before saving.
"""

import hashlib
import http.cookiejar
import io
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Literal

from pydantic import Field, StrictBool

from .content_queue import ContentBatch, ContentDraft, ContentQueue
from .core import Conflict
from .models import ItemInput, Model, Policy, TaskInput, TikTokPostOptions, epoch

MAX_PACKAGE = 120 * 1024 * 1024
MAX_MEDIA = 50 * 1024 * 1024
TASK_ID = re.compile(r"^[0-9a-f]{24}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")


class WorkflowDraftRequest(Model):
    task_id: str = Field(pattern=r"^[0-9a-f]{24}$")
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    account_id: str = Field(min_length=1, max_length=120)
    target: str = Field(min_length=1, max_length=500)
    scheduled_at: str
    execution_channel: Literal["inherit", "cloud", "local"] = "inherit"
    execution_channel_source: str = Field(default="", max_length=240)
    allow_local_owned_x_posts: StrictBool = False
    execution_method: Literal["inherit", "api", "browser"] = "inherit"
    source_urls: list[str] = Field(default_factory=list, max_length=10)
    tiktok_options: TikTokPostOptions | None = None
    is_ai_generated: StrictBool | None = None


class _Number(str):
    """Preserve Go's exact representation of floating-point JSON numbers."""


def _go_json(value):
    if isinstance(value, _Number):
        return str(value)
    if isinstance(value, str):
        encoded = json.dumps(value, ensure_ascii=False)
        return (
            encoded.replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("&", "\\u0026")
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029")
        )
    if isinstance(value, list):
        return "[" + ",".join(_go_json(x) for x in value) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(_go_json(k) + ":" + _go_json(v) for k, v in value.items()) + "}"
    return json.dumps(value, allow_nan=False, separators=(",", ":"))


def checked_manifest(raw):
    try:
        value = json.loads(raw, parse_float=_Number)
        expected_keys = [
            "id",
            "task_id",
            "revision",
            "account_id",
            "platform",
            "primary_goal",
            "format",
            "title",
            "caption",
            "cta",
            "assets",
            "fact_refs",
            "policy_version",
            "capability_version",
            "authorization_version",
            "window_start",
            "window_end",
            "digest",
            "is_test",
        ]
        asset_keys = [
            "id",
            "unit_id",
            "path",
            "sha256",
            "mime",
            "bytes",
            "width",
            "height",
            "duration",
            "is_test",
        ]
        if not isinstance(value, dict) or list(value) != expected_keys:
            raise ValueError("package schema")
        assets = value["assets"]
        if not isinstance(assets, list) or not 1 <= len(assets) <= 10:
            raise ValueError("assets")
        if any(not isinstance(a, dict) or list(a) != asset_keys for a in assets):
            raise ValueError("asset schema")
        if not isinstance(value["is_test"], bool) or any(
            not isinstance(a["is_test"], bool) or a["is_test"] != value["is_test"] for a in assets
        ):
            raise ValueError("simulation provenance")
        original = value["digest"]
        if not isinstance(original, str) or not SHA256.fullmatch(original):
            raise ValueError("digest")
        value["digest"] = ""
        for asset in assets:
            asset["path"] = ""
        actual = hashlib.sha256(_go_json(value).encode("utf-8")).hexdigest()
        if actual != original:
            raise ValueError("digest mismatch")
        return json.loads(raw)
    except (TypeError, ValueError, KeyError, UnicodeError, json.JSONDecodeError):
        raise Conflict("内容工作流发布包摘要或格式无效") from None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class WorkflowClient:
    def __init__(self, base=None):
        base = base or os.getenv("AP_CONTENT_WORKFLOW_URL", "http://127.0.0.1:8788")
        parsed = urllib.parse.urlsplit(base)
        if (
            parsed.scheme != "http"
            or parsed.hostname != "127.0.0.1"
            or parsed.username
            or parsed.password
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
            or parsed.port is None
        ):
            raise Conflict("内容工作流地址必须是本机 127.0.0.1 HTTP 端口")
        self.base = base.rstrip("/")
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirect(),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        )
        self.token = ""
        try:
            health = json.loads(self.open("/healthz", limit=4096))
            if (
                health.get("service") != "content-workflow-go"
                or health.get("integration") != "auto-promotion-manual-start-v1"
            ):
                raise ValueError("incompatible service")
        except (ValueError, UnicodeError, AttributeError):
            raise Conflict("本机内容工作流版本不兼容，请启动已接入的版本") from None
        self.token = os.getenv("WF_API_TOKEN", "")
        self.open("/", limit=1024 * 1024)

    def open(self, path, *, data=None, limit=8 * 1024 * 1024):
        headers = {"Accept": "application/json", "X-Workflow-Client": "1"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        if data is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(data, ensure_ascii=False).encode()
        request = urllib.request.Request(self.base + path, data=data, headers=headers)
        try:
            with self.opener.open(request, timeout=20) as response:
                raw = response.read(limit + 1)
            if len(raw) > limit:
                raise Conflict("内容工作流响应超过大小限制")
            return raw
        except urllib.error.HTTPError as exc:
            if exc.code == 400:
                try:
                    message = json.loads(exc.read(4096)).get("error", "请求被拒绝")
                except (ValueError, UnicodeError):
                    message = "请求被拒绝"
                raise Conflict("内容工作流：" + str(message)[:300]) from None
            raise Conflict(f"内容工作流访问失败（HTTP {exc.code}）") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise Conflict("无法连接本机内容工作流，请先启动工作台") from None

    def records(self):
        try:
            result = json.loads(self.open("/api/records?kind=package"))
            if not isinstance(result, list):
                raise ValueError("records")
            return result
        except (ValueError, UnicodeError):
            raise Conflict("内容工作流返回的成品列表无效") from None


class ContentWorkflow:
    def __init__(self, engine):
        self.engine = engine
        self.queue = ContentQueue(engine)

    def status(self):
        try:
            config = json.loads(WorkflowClient().open("/api/config"))
            publisher = config["publisher"]
            return {
                "connected": publisher.get("kind") == "auto_promotion"
                and publisher.get("verified") is True,
                "url": publisher.get("url", ""),
                "is_test": config["is_test"],
                "configured_accounts": len(config.get("accounts") or []),
            }
        except (ValueError, TypeError, KeyError, AttributeError, UnicodeError):
            raise Conflict("内容工作流的接入状态无效") from None

    def packages(self):
        records = WorkflowClient().records()
        latest = {}
        for record in records:
            if not isinstance(record, dict) or record.get("validity") != "VALID":
                continue
            body = record.get("body")
            if not isinstance(body, dict):
                continue
            task_id = body.get("task_id")
            if not isinstance(task_id, str) or not TASK_ID.fullmatch(task_id):
                continue
            if task_id not in latest or body.get("revision", 0) > latest[task_id].get(
                "revision", 0
            ):
                latest[task_id] = body
        entries = self.engine.store.rows(
            "SELECT id,context FROM content_queue_entries "
            "WHERE json_extract(context,'$.source')='content_workflow_go'"
        )
        bindings = {}
        for entry in entries:
            context = json.loads(entry["context"])
            key = (context.get("workflow_task_id"), context.get("workflow_package_digest"))
            binding = self.queue.get(entry["id"])["binding"]
            bindings[key] = {"content_id": entry["id"], **(binding or {})}
        return [
            {**body, "ap_binding": bindings.get((task_id, body.get("digest")))}
            for task_id, body in latest.items()
        ]

    def _package(self, request):
        client = WorkflowClient()
        records = client.records()
        matching = [
            r.get("body")
            for r in records
            if isinstance(r, dict)
            and r.get("validity") == "VALID"
            and isinstance(r.get("body"), dict)
            and r["body"].get("task_id") == request.task_id
        ]
        if (
            not matching
            or max(matching, key=lambda p: p.get("revision", 0)).get("digest") != request.digest
        ):
            raise Conflict("成品版本已改变，请刷新后重新选择")
        raw = client.open("/api/tasks/" + request.task_id + "/export", limit=MAX_PACKAGE)
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                infos = archive.infolist()
                names = [i.filename for i in infos]
                if (
                    len(names) != len(set(names))
                    or "manifest.json" not in names
                    or "caption.txt" not in names
                ):
                    raise ValueError("duplicate or missing entries")
                if sum(i.file_size for i in infos) > MAX_PACKAGE:
                    raise ValueError("uncompressed package too large")
                manifest_info = archive.getinfo("manifest.json")
                caption_info = archive.getinfo("caption.txt")
                if manifest_info.file_size > 1024 * 1024 or caption_info.file_size > 200000:
                    raise ValueError("metadata too large")
                package = checked_manifest(archive.read(manifest_info))
                if (
                    package["task_id"] != request.task_id
                    or package["digest"] != request.digest
                    or archive.read(caption_info).decode("utf-8") != package["caption"]
                ):
                    raise ValueError("package mismatch")
                payloads = []
                for index, asset in enumerate(package["assets"], 1):
                    found = [
                        i
                        for i in infos
                        if re.fullmatch(
                            rf"media/{index:02d}\.(?:png|jpg|jpeg|mp4)", i.filename, re.I
                        )
                    ]
                    if (
                        len(found) != 1
                        or found[0].file_size > MAX_MEDIA
                        or found[0].file_size != asset["bytes"]
                    ):
                        raise ValueError("media size or order")
                    data = archive.read(found[0])
                    if (
                        not SHA256.fullmatch(asset["sha256"])
                        or hashlib.sha256(data).hexdigest() != asset["sha256"]
                    ):
                        raise ValueError("media digest")
                    payloads.append((Path(found[0].filename).suffix.lower(), data))
                return package, payloads
        except (ValueError, TypeError, KeyError, UnicodeError, zipfile.BadZipFile, RuntimeError):
            raise Conflict("内容工作流成品包或媒体校验失败") from None

    def prepare(self, request):
        package, payloads = self._package(request)
        account = self.engine.account(request.account_id)
        platform = package["platform"]
        if request.allow_local_owned_x_posts and (
            platform != "x"
            or request.execution_channel != "local"
            or not request.execution_channel_source.strip()
        ):
            raise Conflict("本机 X 原创发布需要明确选择本机通道和指令来源")
        if (
            platform == "x"
            and request.execution_channel == "local"
            and not request.allow_local_owned_x_posts
        ):
            raise Conflict("本机 X 原创发布需要明确启用本任务的本机原创选项")
        if platform not in {"instagram", "tiktok", "x"} or account["platform"] != platform:
            raise Conflict("该平台或账号暂不支持从内容工作流创建原创发布草稿")
        if platform == "tiktok" and request.is_ai_generated is None:
            raise Conflict("请确认 TikTok 成品是否包含 AI 生成素材")
        if package["is_test"]:
            if account["mode"] != "simulation":
                raise Conflict("模拟成品只能交给模拟账号")
        elif account["mode"] != "live" or package["account_id"] != request.account_id:
            raise Conflict("真实成品必须使用发布包指定的真实账号")
        try:
            if (
                not epoch(package["window_start"])
                <= epoch(request.scheduled_at)
                < epoch(package["window_end"])
            ):
                raise ValueError("window")
        except (ValueError, TypeError):
            raise Conflict("计划时间必须在成品许可窗口内并包含时区") from None
        policy = Policy(
            starts_at=package["window_start"],
            ends_at=package["window_end"],
            execution_channel=request.execution_channel,
            execution_method=request.execution_method,
            execution_channel_source=request.execution_channel_source,
            allow_owned_x_posts=platform == "x",
            allow_local_owned_x_posts=request.allow_local_owned_x_posts,
            daily_limit=1 if request.allow_local_owned_x_posts else 5,
            target_allowlist=[request.target],
        )
        self.engine.validate_x_original_channel([account], policy)
        if request.source_urls and len(request.source_urls) != len(payloads):
            raise Conflict("素材来源地址数量必须与素材数量一致，或全部留空")
        urls = request.source_urls or [""] * len(payloads)
        media = []
        for index, ((ext, data), asset, source_url) in enumerate(
            zip(payloads, package["assets"], urls), 1
        ):
            parsed = urllib.parse.urlsplit(source_url)
            if source_url and (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username
                or parsed.password
            ):
                raise Conflict("素材来源地址必须是无凭据的 HTTPS 地址")
            if asset["mime"] not in {"image/png", "image/jpeg", "video/mp4"}:
                raise Conflict("不支持的素材类型")
            if (
                (ext == ".png" and asset["mime"] != "image/png")
                or (ext in {".jpg", ".jpeg"} and asset["mime"] != "image/jpeg")
                or (ext == ".mp4" and asset["mime"] != "video/mp4")
            ):
                raise Conflict("素材类型与文件扩展名不一致")
            filename = f"workflow-{index:02d}{ext}"
            path = self.engine.media_root / (asset["sha256"] + "-" + filename)
            if path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() != asset["sha256"]:
                raise Conflict("本地同名素材哈希不一致")
            if not path.exists():
                with path.open("xb") as stream:
                    stream.write(data)
                path.chmod(0o600)
            media.append(
                {
                    "filename": filename,
                    "sha256": asset["sha256"],
                    "path": str(path),
                    "source_url": source_url,
                    "mime_type": asset["mime"],
                    "media_type": "VIDEO" if asset["mime"] == "video/mp4" else "IMAGE",
                    "is_ai_generated": request.is_ai_generated is True,
                }
            )
        action = "post" if platform == "x" else "publish"
        options = request.tiktok_options
        if platform == "tiktok":
            options = (options or TikTokPostOptions()).model_copy(
                update={"is_ai_generated": request.is_ai_generated}
            )
        content = ContentDraft(
            idempotency_key="workflow:" + request.task_id + ":" + request.digest,
            platform=platform,
            action=action,
            target=request.target,
            target_owned=True,
            text=package["caption"],
            media=media,
            tiktok_options=options,
            context={
                "source": "content_workflow_go",
                "is_test": package["is_test"],
                "workflow_task_id": request.task_id,
                "workflow_package_digest": request.digest,
                "workflow_account_id": package["account_id"],
            },
        )
        item = ItemInput(
            **content.model_dump(
                exclude={"idempotency_key", "context", "platform", "account_id", "scheduled_at"}
            ),
            account_id=request.account_id,
            scheduled_at=request.scheduled_at,
        )
        self.engine.validate_item(
            {
                "id": "workflow-preview",
                "account_ids": [request.account_id],
                "policy": policy.model_dump(),
                "mode": account["mode"],
            },
            item,
            account=account,
        )
        entry = self.queue.put(content)
        batch = ContentBatch(
            idempotency_key="workflow-draft:" + request.task_id + ":" + request.digest,
            task=TaskInput(
                name=("内容工作流 · " + package["title"])[:160],
                account_ids=[request.account_id],
                policy=policy,
            ),
            assignments=[
                {
                    "content_id": entry["id"],
                    "account_id": request.account_id,
                    "scheduled_at": request.scheduled_at,
                }
            ],
        )
        result = self.queue.materialize(batch, workflow_handoff=True)
        return {**result, "content_id": entry["id"], "is_test": package["is_test"]}

    def bind(self, content_id):
        entry = self.queue.get(content_id)
        context, binding = entry["context"], entry["binding"]
        if (
            context.get("source") != "content_workflow_go"
            or not binding
            or not binding.get("task_id")
        ):
            raise Conflict("内容尚未关联 Auto Promotion 草稿")
        if context.get("is_test") is not False:
            raise Conflict("模拟成品不绑定真实发布回执")
        task = self.engine.task(binding["task_id"])
        if not task.get("manifest_hash"):
            raise Conflict("请先在任务中心核对并冻结清单")
        task_id, digest = context["workflow_task_id"], context["workflow_package_digest"]
        if not TASK_ID.fullmatch(task_id) or not SHA256.fullmatch(digest):
            raise Conflict("内容工作流绑定信息无效")
        result = WorkflowClient().open(
            "/api/tasks/" + task_id + "/autopromotion",
            data={"Digest": digest, "ExternalTaskID": task["id"]},
        )
        try:
            if json.loads(result).get("bound") is not True:
                raise ValueError("not bound")
        except (ValueError, UnicodeError):
            raise Conflict("内容工作流未确认绑定") from None
        return {"bound": True, "task_id": task["id"]}

    def connect(self):
        result = WorkflowClient().open("/api/integrations/autopromotion", data={})
        try:
            if json.loads(result).get("connected") is not True:
                raise ValueError("not connected")
        except (ValueError, UnicodeError):
            raise Conflict("内容工作流未确认接入") from None
        return {"connected": True}

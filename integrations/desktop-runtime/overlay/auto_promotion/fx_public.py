"""Read-only public X evidence. Never supplies a browser identity, permission, or receipt."""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
from email.utils import parsedate_to_datetime
from pathlib import Path

from .engagement import counter
from .x_visible_thread import BRAND, scope

ID = re.compile(r"[1-9][0-9]{14,19}")
HANDLE = re.compile(r"[a-zA-Z0-9_]{1,15}")
BACKOFF = "fx_public:blocked_until"
SWITCH = "fx_public:since"


class Unavailable(Exception):
    def __init__(self, reason, retry=0):
        super().__init__(reason)
        self.safe_code = reason
        self.retry = retry


def setting(store, key):
    row = store.one("SELECT value FROM meta WHERE key=?", (key,))
    return float(row["value"]) if row else 0


def active(engine):
    from .local_release_control import outbound_blocker

    with engine.store.connect() as db:
        if outbound_blocker(db):
            raise Unavailable("LocalReleaseTransition")
    if not setting(engine.store, SWITCH):
        raise Unavailable("FxDisabled")
    wait = setting(engine.store, BACKOFF) - engine.clock()
    if wait > 0:
        raise Unavailable("FxBackoff", int(wait) + 1)


def transport(route, post_id, cursor):
    # Prefer an installed PowerShell 7. The managed sender can run without the IDE's PATH.
    exe = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "PowerShell/7/pwsh.exe"
    if not exe.is_file():
        runtime = (
            Path.home()
            / ".cache/codex-runtimes/codex-primary-runtime/dependencies/native/powershell/pwsh.exe"
        )
        exe = runtime if runtime.is_file() else shutil.which("pwsh")
    if not exe:
        raise Unavailable("FxPowerShellUnavailable")
    try:
        res = subprocess.run(
            [
                str(exe),
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(Path(__file__).with_suffix(".ps1")),
            ],
            input=json.dumps(dict(route=route, id=post_id, cursor=cursor)).encode("ascii"),
            capture_output=True,
            timeout=18,
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env={
                k: v
                for k, v in os.environ.items()
                if k.upper()
                in {
                    "SYSTEMROOT",
                    "LOCALAPPDATA",
                    "APPDATA",
                    "USERPROFILE",
                    "TEMP",
                    "TMP",
                    "PROGRAMFILES",
                    "PROGRAMDATA",
                    "WINDIR",
                    "HOMEDRIVE",
                    "HOMEPATH",
                    "PATH",
                    "DOTNET_ROOT",
                    "HTTPS_PROXY",
                    "HTTP_PROXY",
                    "NO_PROXY",
                    "ALL_PROXY",
                }
            },
        )
        header, _, body = res.stdout.partition(b"\n")
        meta = json.loads(header)
        if not isinstance(meta, dict) or not meta.get("http"):
            raise Unavailable("FxTransportUnavailable")
        return meta, body
    except (ValueError, OSError, subprocess.SubprocessError):
        raise Unavailable("FxTransportUnavailable") from None


def fetch(engine, route, post_id, cursor=None):
    if (
        route not in ("status", "conversation")
        or not ID.fullmatch(post_id)
        or cursor is not None
        and (not isinstance(cursor, str) or len(cursor) > 4096)
    ):
        raise Unavailable("FxInvalidRequest")
    active(engine)
    header, raw = transport(route, post_id, cursor)
    try:
        doc = json.loads(raw) if header.get("json") else None
    except (ValueError, RecursionError):
        doc = None
    code = header["http"]
    if code == 200:
        code = doc.get("code") if isinstance(doc, dict) else None
    if code in (401, 403, 429):
        wait = 3600 if code != 429 else 900
        retry = header.get("retry") or ""
        try:
            wait = max(
                wait,
                int(retry)
                if retry.isdecimal()
                else int(parsedate_to_datetime(retry).timestamp() - engine.clock()) + 1,
            )
        except (ValueError, TypeError, OverflowError):
            pass
        with engine.store.connect(write=True) as db:
            db.execute(
                "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET "
                "value=MAX(CAST(value AS REAL),CAST(excluded.value AS REAL))",
                (BACKOFF, str(engine.clock() + wait)),
            )
        raise Unavailable(f"FxHTTP{code}", wait)
    if code != 200:
        raise Unavailable(
            f"FxHTTP{code}" if type(code) is int and 100 <= code <= 599 else "FxInvalidResponse"
        )
    return doc


def card(raw):
    if not isinstance(raw, dict) or raw.get("type") != "status":
        return None
    author = raw.get("author")
    handle = author.get("screen_name") if isinstance(author, dict) else None
    key, stamp, text = raw.get("id"), raw.get("created_timestamp"), raw.get("text")
    edge = raw.get("replying_to")
    parent = edge.get("status") if isinstance(edge, dict) else None
    if (
        not isinstance(key, str)
        or not ID.fullmatch(key)
        or not isinstance(handle, str)
        or not HANDLE.fullmatch(handle)
        or not isinstance(text, str)
        or type(stamp) is not int
        or abs(stamp - ((int(key) >> 22) + 1288834974657) / 1000) > 2
        or edge is not None
        and (not isinstance(parent, str) or not ID.fullmatch(parent) or parent == key)
    ):
        return None
    counts = {k: counter(raw.get(k)) for k in ("views", "likes", "replies", "reposts")}
    return dict(
        id=key,
        author_id=handle,
        text=text,
        source_event_at=stamp,
        url=f"https://x.com/{handle}/status/{key}",
        visible_parent_id=parent,
        has_media=bool(raw.get("media")),
        **counts,
    )


def discussion(engine, post_id, author, pages=3):
    if (
        type(pages) is not int
        or not 1 <= pages <= 5
        or not ID.fullmatch(post_id)
        or author
        and not HANDLE.fullmatch(author)
    ):
        raise Unavailable("FxInvalidRequest")
    cursor, target, stop = None, None, "page_limit"
    rows, conflicts, cursors = {}, set(), set()
    for page in range(1, pages + 1):
        data = fetch(engine, "conversation", post_id, cursor)
        got = card(data.get("status"))
        if page == 1 or data.get("status") is not None:
            if (
                not got
                or got["id"] != post_id
                or (author and got["author_id"].lower() != author.lower())
            ):
                raise Unavailable("FxTargetNotVerified")
            if target and any(
                got[k] != target[k] for k in ("author_id", "text", "visible_parent_id")
            ):
                raise Unavailable("FxTargetChanged")
            target = target or got
        replies = data.get("replies")
        if not isinstance(replies, list):
            stop = "missing_replies"
            break
        before = len(rows)
        for r in replies:
            child = card(r)
            if not child or child["id"] == post_id:
                continue
            key = child["id"]
            if key in rows and any(
                rows[key][k] != child[k] for k in ("author_id", "visible_parent_id", "text")
            ):
                conflicts.add(key)
            rows[key] = child
        tokens = data.get("cursor")
        cursor = tokens.get("bottom") if isinstance(tokens, dict) else None
        if not cursor:
            stop = "end"
            break
        if not isinstance(cursor, str) or cursor in cursors or page > 1 and len(rows) == before:
            stop = "no_progress"
            break
        cursors.add(cursor)
    for key in conflicts:
        rows.pop(key)
    diag = dict(
        reported_reply_count=target["replies"], pages=page, stop=stop, conflicts=len(conflicts)
    )
    parents = {key: c["visible_parent_id"] for key, c in rows.items() if c["visible_parent_id"]}
    scope([target, *rows.values()], post_id, parents, diag)
    visible = [rows[key] for key in diag["visible_reply_ids"]]
    diag.update(unbound=len(rows) - len(visible), ranking="recency")
    hits = [c["id"] for c in visible if BRAND.search(c["text"]) or BRAND.search(c["author_id"])]
    # A reported zero can coexist with a confirmed reply. Escalate empty results to native review.
    state = "visible" if visible and not conflicts and not diag["unbound"] else "unverified"
    return dict(
        context_target=post_id,
        target_visible=True,
        url=target["url"],
        candidates=[target, *visible],
        visible_replies=visible,
        context_layout_diagnostics=dict(diag, brand_review_ids=hits),
        brand_review_required=bool(hits),
        comment_state=state,
        discussion_scope="visible_only",
        read_state="partial",
        read_observed_at=engine.clock(),
        read_observation_source="fxembed",
        review_only=True,
        context_complete=False,
        coverage_complete=False,
        external_interactions=0,
    )


def context(engine, account_id, post_id, author, pages):
    account = engine.account(account_id)
    if (
        account.get("platform") != "x"
        or account.get("mode") != "live"
        or account.get("disabled")
        or account.get("outbound_block")
        or account.get("status") != "healthy"
        or (account.get("cooldown_until") or 0) > engine.clock()
    ):
        raise Unavailable("ReaderUnavailable")
    return dict(discussion(engine, post_id, author, pages), account_id=account_id)


def visible_body(raw, target_author):
    detail = raw.get("raw_text")
    if not isinstance(detail, dict):
        return None
    text, span = detail.get("text"), detail.get("display_text_range")
    if (
        not isinstance(text, str)
        or not isinstance(span, list)
        or len(span) != 2
        or any(type(v) is not int for v in span)
    ):
        return None
    start, end = span
    if not 0 <= start < end or end != len(text):
        return None
    if start and (
        not re.fullmatch(r"(?:@[A-Za-z0-9_]{1,15} )+", text[:start])
        or text[:start].split()[0][1:].lower() != target_author.lower()
    ):
        return None
    return html.unescape(text[start:end])

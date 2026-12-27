"""Public metadata is supplementary research evidence only."""

import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

from . import desktop_site as site

_lock = threading.Lock()
BACKOFF = "reel_metadata:blocked_until"


def status(engine):
    import hashlib

    from . import fx_public, reel_metadata_worker

    now = engine.clock()
    return dict(
        fx_enabled=bool(fx_public.setting(engine.store, fx_public.SWITCH)),
        fx_wait=max(0, fx_public.setting(engine.store, fx_public.BACKOFF) - now),
        reel_wait=max(0, fx_public.setting(engine.store, BACKOFF) - now),
        parser=reel_metadata_worker.WHEEL.name,
        integrity=hashlib.sha256(reel_metadata_worker.WHEEL.read_bytes()).hexdigest()
        == reel_metadata_worker.DIGEST,
        external_interactions=0,
    )


def worker(key, *, post=False):
    clean = {
        k: v
        for k, v in os.environ.items()
        if k.upper() in {"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "PROGRAMDATA"}
    }
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            str(
                Path(__file__).with_name(
                    "post_metadata_worker.py" if post else "reel_metadata_worker.py"
                )
            ),
            key,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=25,
        env=clean,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(proc.stdout)


def context(engine, account_id, target, *, post=False):
    from .local_release_control import outbound_blocker

    match = re.fullmatch(r"https://www\.facebook\.com/reel/([1-9][0-9]{0,24})/?", target)
    if post:
        from .post_metadata_worker import TARGET

        match = TARGET.fullmatch(target)
    account = engine.account(account_id)
    result = dict(
        account_id=account_id,
        target=target,
        source="yt-dlp",
        review_only=True,
        external_interactions=0,
    )
    if (
        not match
        or account_id != site.account("fb_primary")
        or account.get("platform") != "facebook"
        or account.get("mode") != "live"
        or account.get("disabled")
        or account.get("outbound_block")
        or account.get("status") != "healthy"
        or (account.get("cooldown_until") or 0) > engine.clock()
    ):
        return dict(result, issue="ReaderUnavailable")
    with _lock:
        with engine.store.connect() as db:
            if outbound_blocker(db):
                return dict(result, issue="LocalReleaseTransition")
            row = db.execute("SELECT value FROM meta WHERE key=?", (BACKOFF,)).fetchone()
            if row and float(row[0]) > engine.clock():
                return dict(result, issue="ReelMetadataBackoff")
        try:
            meta = worker(target, post=True) if post else worker(match[1])
        except (OSError, subprocess.SubprocessError, ValueError):
            meta = dict(issue="ReelParserUnavailable")
        if meta.get("issue") == "ReelAccessLimited":
            with engine.store.connect(write=True) as db:
                db.execute(
                    "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET "
                    "value=MAX(CAST(value AS REAL),CAST(excluded.value AS REAL))",
                    (BACKOFF, str(engine.clock() + 1800)),
                )
        if post:
            return dict(
                result,
                observed_at=engine.clock(),
                **{k: meta[k] for k in ("issue", "diagnostics", "post", "comments") if k in meta},
            )
        if isinstance(meta.get("diagnostics"), dict):
            result.update(diagnostics=meta["diagnostics"], observed_at=engine.clock())
        if meta.get("id") != match[1]:
            return dict(result, issue=meta.get("issue") or "ReelMetadataMismatch")
        fields = {k: meta[k] for k in ("id", "author", "body", "published") if k in meta}
        if meta.get("issue"):
            # Old consumers see an issue and cannot silently accept partial proof.
            return dict(result, issue=meta["issue"], partial_fields=fields)
        return dict(result, metadata=fields, observed_at=engine.clock())

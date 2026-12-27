"""Review ledger shared with the local operator. Archived reservations remain read-only."""

import json
import re
import time
from datetime import datetime
from urllib.parse import parse_qs, urlsplit

import reach_strategy as strategy
from ops_store import DATABASE, checked_day, planning_window, scoped
from read_public import read_one as read_one
from site_config import DATA_ROOT
from site_config import FB_PRIMARY as FB_PRIMARY
from site_config import FB_SECONDARY as FB_SECONDARY
from site_config import POOL as POOL
from site_config import X_BRAND as X_BRAND
from site_config import X_DELEGATED as X_DELEGATED
from site_config import X_SECONDARY as X_SECONDARY
from site_config import X as X


def round_folder(day):
    return DATA_ROOT / "rounds" / checked_day(day)


def dump(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True)


def key(url, parent=None):
    u = urlsplit(url)
    host = u.hostname or ""
    host = host.removeprefix("www.").removeprefix("m.")
    host = {"twitter.com": "x.com"}.get(host, host)
    m = re.search(r"/(?:status|reels?|p|posts|permalink|videos)/([\w-]+)", u.path)
    val = parent or (m[1] if m else parse_qs(u.query).get("story_fbid", [u.path.rstrip("/")])[0])
    return host + "#" + str(val)


def epoch(iso):
    if not iso:
        return 0
    dt = datetime.fromisoformat(iso)
    if not dt.tzinfo:
        raise ValueError("Missing timezone")
    return int(dt.timestamp())


class Queue:
    def __init__(self, path, day, *, database=None):
        self.path = path
        self.day = day
        path.mkdir(parents=True, exist_ok=True)
        # Only isolated callers (fixtures and replays) get a private ledger.
        if database is None:
            database = (
                DATABASE
                if path.resolve() == round_folder(day).resolve()
                else path / "operations.sqlite3"
            )
        self.db = scoped(database, day)

    def activity_required_after_hours(self):
        row = self.db.execute("SELECT v FROM settings WHERE k='continuation:plan'").fetchone()
        plan = json.loads(row[0]) if row else {}
        return 72 if plan.get("relaxed_activity_72h") is True else 24

    def delivery_activity_required_after_hours(self, now=None):
        """A delivery exception is explicit, active, and limited to its own plan day."""
        row = self.db.execute("SELECT v FROM settings WHERE k='continuation:plan'").fetchone()
        plan = json.loads(row[0]) if row else {}
        clock = time.time() if now is None else now
        window = planning_window(self.day)
        start = datetime.fromisoformat(window["start"]).timestamp()
        end = datetime.fromisoformat(window["end_exclusive"]).timestamp()
        return (
            72
            if (
                start <= clock < end
                and plan.get("active") is True
                and plan.get("day") == self.day
                and plan.get("delivery_relaxed_activity_72h") is True
            )
            else 24
        )

    def check_review_time(self, entry, published):
        # Only growth of the reviewed main post can substitute for fresh replies.
        observed = strategy.signals(entry)
        if (
            entry.get("post_url")
            and entry.get("root") == key(entry["post_url"])
            and (observed.get("previous_observed_at") or 0)
            >= (
                strategy.timestamp(entry.get("main_published_at") or entry.get("published_at"))
                or float("inf")
            )
            and (strategy.rank(observed, entry.get("published_at"))["growth_per_hour"] or 0) > 0
        ):
            return
        return strategy.check_review_time(
            entry, published, activity_required_after_hours=self.activity_required_after_hours()
        )

    def log(self, root, state, note, detail=""):
        self.db.execute(
            "INSERT INTO event(root,stamp,state,note,detail) VALUES(?,?,?,?,?)",
            (root, int(time.time()), state, note, detail),
        )

    def bind(self, keys):
        with self.db as db:
            db.executemany("INSERT OR IGNORE INTO bindings VALUES(?)", [(k,) for k in keys])
            for r in db.execute("SELECT * FROM q WHERE bound=0").fetchall():
                if not db.execute(
                    "SELECT 1 FROM bindings WHERE root IN (?,?)", (r["root"], key(r["url"]))
                ).fetchone():
                    continue
                db.execute(
                    """UPDATE q SET bound=1,token=NULL,lease=0,updated=unixepoch(),
                  reason=CASE WHEN state IN ('waiting','manual','retry') THEN 'historical_binding' ELSE reason END,
                  state=CASE WHEN state IN ('waiting','manual','retry') THEN 'held' ELSE state END WHERE root=?""",
                    (r["root"],),
                )
                self.log(r["root"], "bound", "historical_binding")

    def source(self, r):
        saved = self.db.execute(
            "SELECT v FROM settings WHERE k=?", ("source:" + r["root"],)
        ).fetchone()
        return json.loads(saved[0]) if saved else {"via": r["reader"], "hints": {}}

    def reach_meta(self, root):
        record = self.db.execute("SELECT v FROM settings WHERE k=?", ("reach:" + root,)).fetchone()
        return json.loads(record[0]) if record else None


def ready(a, now, *, public_read=False):
    if (
        not a
        or a.get("mode", "live") != "live"
        or a.get("disabled")
        or a.get("outbound_block")
        or (
            a.get("writable") is False
            and not (
                public_read
                and a.get("platform") in ("facebook", "instagram")
                and a.get("connection_state") == "unverified"
                and (a.get("health") or {}).get("reason") == "meta_browser_identity_observed"
            )
        )
        or a.get("status") != "healthy"
        or (a.get("cooldown_until") or 0) > now
    ):
        return False
    if a["platform"] == "x":
        return a.get("connection_state") == "healthy" and a["id"] in (
            X if public_read else POOL["x"]
        )
    if not public_read and a.get("connection_state", "healthy") != "healthy":
        return False
    ex = a.get("local_executor") or {}
    if not (ex.get("online") and ex.get("matches_release")):
        return False
    # Opening a fresh public page lets the worker attest it after suspension.
    # Only a new read is allowed here. No cached proof authorizes a decision or submission.
    return ex.get("build_state") == "verified" or (
        public_read and ex.get("build_state") == "awaiting_content"
    )


def critical_read_issue(issue):
    """An unverified source author holds that candidate; reader mismatches stop the round."""
    remaining = re.sub(r"\bXContextAuthorMismatch\b", "", str(issue), flags=re.I)
    return bool(re.search(r"mismatch|unexpectedexternal", remaining, re.I))


def read_error(exc):
    if isinstance(exc, BaseExceptionGroup):
        causes = [read_error(e) for e in exc.exceptions]
        if len(set(causes)) == 1:
            return causes[0]
        return next(
            (
                s
                for s in causes
                if s
                in (
                    "ReaderAccountMismatch",
                    "UnexpectedExternalInteraction",
                    "LocalReleaseMismatch",
                )
            ),
            "MultipleReadErrors",
        )
    if re.search("upgradeRequired|ScriptBuildMismatch", str(exc), re.I):
        return "ReaderUpgradeRequired"
    if re.search(r"XChallengeRequired|x_challenge", str(exc), re.I):
        return "XChallengeRequired"
    if re.search(
        r"\blocked\b|busy.*database|database.*busy|SQLITE_(?:LOCKED|BUSY)", str(exc), re.I
    ):
        return "TemporaryDatabaseBusy"
    if "平台调用未完成" in str(exc):
        return "ReadProviderFailure"
    for code in (
        "FacebookReadFailedOrPending",
        "FacebookReadResultUnavailable",
        "FacebookCaptionUnavailable",
        "FacebookReelNotReady",
        "TabbitCliInvalidResponse",
    ):
        if code in str(exc):
            return code
    why = re.search(
        r"BrowserSearchRequestFailed|FacebookPostAmbiguous|XAccountNotReadyForInspection|CandidateInspectionUnverified|UnsupportedCandidateInspection|InvalidCandidateTarget|XEdgeAutoLaunchDisabled|DesktopIdentityUnverified|MetaIdentityUnverified|MetaWriteUnconfirmed|MetaPageNotVerified|MetaTargetNotVerified|LocalReleaseTransition|TargetClosedError|XChallengeRequired|CaptchaRequired|VerificationRequired|AccountBusy|DeferredForSend|Timeout|Transport closed|ReaderUnavailable|LocalReleaseMismatch|ReaderAccountMismatch|NativeSearchProvenanceMissing|UnexpectedExternalInteraction|ConnectionError|TabbitConnectionUnavailable|DesktopLoginRequired|DesktopPlatformVerification|AccountRestricted|RateLimit|ChromeReadTimeout|ReadDeadlineExceeded",
        str(exc),
        re.I,
    )
    return why[0] if why else type(exc).__name__

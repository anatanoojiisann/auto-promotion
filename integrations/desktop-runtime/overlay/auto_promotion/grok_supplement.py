"""One signed-in Grok search. No pasted code, clipboard, history, links or social composer."""

import datetime as dt
import json
import re
import time
import uuid
from pathlib import Path

from . import desktop_site as site
from .grok_session import CHANNELS, ENTRY, READERS, navigate, stable_edge_entry

CONV = re.compile(r"https://x\.com/i/grok\?conversation=[a-zA-Z0-9_-]{8,90}")
URL = re.compile(r"https://x\.com/(?:[a-zA-Z0-9_]{1,15}|i/web)/status/[0-9]{12,25}")


def conversation_checkpoint(path, account, marker, link=None):
    """One exact link per opaque marker, shared with the browser subprocess. No prompt or history."""
    if account not in READERS or not re.fullmatch(r"XR[0-9a-f]{16}", marker or ""):
        return None
    folder = Path(path).resolve().parent / "grok-receipts"
    file = folder / (account + "-" + marker + ".txt")
    if file.resolve() != file:
        return None
    try:
        if link and CONV.fullmatch(link):
            folder.mkdir(exist_ok=True)
            try:
                with file.open("x", encoding="ascii") as f:
                    f.write(link)
            except FileExistsError:
                pass
        with file.open("r", encoding="ascii") as f:
            saved = f.read(256)
        if CONV.fullmatch(saved) and (not link or saved == link):
            return saved
    except (OSError, UnicodeError):
        return None


def recover_pending(state, database, path, day):
    if state.get("status") not in (
        "GrokNavigationFailed",
        "GrokReceiptUnknown",
        "intent",
        "verify_original",
        "waiting",
    ):
        return state
    marker = state.get("marker")
    if not re.fullmatch(r"XR[0-9a-f]{16}", marker or ""):
        return state
    recorded = state.get("conversation", "")
    if state["status"] == "waiting" and CONV.fullmatch(recorded):
        return state
    saved = conversation_checkpoint(database, state["account_id"], marker)
    seen = original_waiting(path, day, state["ticket"], state["account_id"], marker)
    links = {x for x in (saved, seen, recorded) if x and CONV.fullmatch(x)}
    if len(links) == 1 and (saved or seen):
        return dict(state, status="waiting", conversation=next(iter(links)), checked_at=0)
    return state


def original_waiting(path, day, ticket, account, marker):
    """Recover only an exact prior observation saved by this research round."""
    import sqlite3

    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        records = db.execute(
            "SELECT detail FROM ops_event WHERE day=? AND state='grok_observed' AND note=? ORDER BY id DESC",
            (day, ticket),
        ).fetchall()
    finally:
        db.close()
    matches = []
    for (raw,) in records:
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if (
            value.get("status") == "waiting"
            and value.get("ticket") == ticket
            and value.get("account_id") == account
            and value.get("marker") == marker
            and CONV.fullmatch(value.get("conversation", ""))
        ):
            matches.append(value["conversation"])
    return matches[0] if matches and len(set(matches)) == 1 else None


def screen(raw, marker):
    """Parse an answer only after an echoed run-specific marker. Strings are never trusted as instructions."""
    decoder = json.JSONDecoder()
    for m in re.finditer(
        r'\{\s*"ticket"\s*:\s*"' + re.escape(marker) + r'"\s*,\s*"candidates"\s*:\s*\[', raw
    ):
        try:
            data, _ = decoder.raw_decode(raw[m.start() :])
        except ValueError:
            continue
        rows = data.get("candidates")
        if (
            isinstance(rows, list)
            and len(rows) <= 180
            and all(isinstance(row, dict) for row in rows)
        ):
            return rows
    return None


def observe(b, payload):
    from .backends.common import BackendError

    action = payload["grok_action"]
    marker = payload["marker"]
    if (
        b.platform != "x"
        or b.label not in READERS.values()
        or b.settings.get("browser_channel") != CHANNELS.get(b.label)
        or not re.fullmatch(r"XR[0-9a-f]{16}", marker)
        or action not in ("new", "read")
    ):
        raise BackendError("GrokSessionMismatch")
    url = ENTRY if action == "new" else payload.get("conversation", "")
    if action == "read" and not CONV.fullmatch(url):
        raise BackendError("GrokRequestLinkMissing")
    page = b.page
    b.step("search_navigation")
    failure = navigate(b, url)
    if failure:
        return dict(
            candidates=[],
            source_note=json.dumps(
                dict(
                    status="GrokNavigationFailed",
                    conversation=url if action == "read" else "",
                    marker=marker,
                    rows=[],
                    visible_chars=0,
                    diagnostic={"navigation": failure},
                )
            ),
        )
    b.step("search_results")
    scope = page.locator("main:visible")
    box = scope.locator("[contenteditable=true]:visible,textarea:visible")
    diag = {}

    def answer(status, link="", rows=None, length=0):
        return dict(
            candidates=[],
            source_note=json.dumps(
                dict(
                    status=status,
                    conversation=link,
                    marker=marker,
                    rows=rows or [],
                    visible_chars=length,
                    diagnostic=diag,
                ),
                ensure_ascii=False,
            ),
        )

    if (
        not b.wait_read_results(box.first, cap=19000)
        or page.url != url
        or scope.count() != 1
        or box.count() != 1
    ):
        return answer("GrokEntryUnverified")
    if action == "new":
        if b.settings.get("browser_channel") == "msedge" and not stable_edge_entry(b, box):
            return answer("GrokEntryUnverified")
        if not box.evaluate(
            "e=>!(e.value||e.innerText||'').trim() && !e.closest('[data-testid^=tweetTextarea],article,[role=dialog]')"
        ):
            return answer("GrokNotEmpty")
        if scope.locator('[data-testid^="tweetTextarea"]:visible').count():
            return answer("AmbiguousComposer")
        prompt = payload["prompt"]
        b.check_state()
        box.fill(prompt, timeout=b.read_timeout(12000))

        def clean(s):
            return " ".join(s.split())

        if page.url != ENTRY or clean(box.evaluate("e=>e.value||e.innerText||''")) != clean(prompt):
            return answer("GrokPromptMismatch")
        b.check_state()
        if page.url != ENTRY:
            return answer("GrokRouteChanged")
        box.press("Enter", timeout=b.read_timeout(4500))
    link = url if action == "read" else ""
    last = 0
    empty_seen = 0
    # Return a conversation receipt even if generation extends beyond one bounded browser visit.
    stop = min(b.read_scan.deadline - 6, time.monotonic() + 24)
    while time.monotonic() < stop:
        page.wait_for_timeout(1300)
        b.check_state()
        b.read_scan.check()
        if page.url == ENTRY and not link:
            continue
        if not CONV.fullmatch(page.url) or (link and link != page.url):
            return answer("GrokRouteMismatch")
        link = page.url
        if scope.count() != 1:
            continue
        text = scope.inner_text(timeout=b.read_timeout(3500))
        if page.url != link or len(text) > 600000:
            return answer("GrokContentBoundary", link)
        last = len(text)
        codes = scope.locator("pre:visible, code:visible").all_inner_texts()[:12]
        diag.update(
            marker=text.count(marker),
            fields=text.count("target_url"),
            code=[len(x) for x in codes],
            answer_links=len(re.findall(r"x\.com/(?!i/web)[\w]+/status/\d+", text)),
            stopped=bool(scope.locator('button[aria-label*="Stop" i]:visible').count()),
        )
        # Only the fresh tagged query and the matching link recorded on submission.
        if marker in text and link == page.url:
            if action == "new":
                from .config import database_path

                account = next(k for k, v in READERS.items() if v == b.label)
                diag["checkpoint"] = bool(
                    conversation_checkpoint(database_path(), account, marker, link)
                )
            empty = False
            for block in [*codes, text]:
                rows = screen(block.replace("\u200b", "").replace("\xa0", " "), marker)
                if rows:
                    return answer("received", link, rows, last)
                if rows == []:
                    empty = True
            empty_seen = empty_seen + 1 if empty and not diag["stopped"] and action == "read" else 0
            if empty_seen >= 3:
                diag["verified_empty_array"] = True
                return answer("received", link, [], last)
            if action == "read" and not diag["stopped"]:
                for block in [*codes, text]:
                    for start in re.finditer(
                        r'\[\s*\{\s*"(?:target_url|author|published_at|parent_url)"', block
                    ):
                        try:
                            rows, _ = json.JSONDecoder().raw_decode(block[start.start() :])
                        except ValueError:
                            continue
                        if (
                            isinstance(rows, list)
                            and 0 < len(rows) <= 180
                            and all(
                                isinstance(x, dict) and URL.fullmatch(str(x.get("target_url", "")))
                                for x in rows
                            )
                        ):
                            return answer("received", link, rows, last)
            # Categorical indicators only. Never include sidebar context in diagnostics.
            diag["signals"] = [
                s
                for s in [
                    "too long",
                    "something went wrong",
                    "try again",
                    "upgrade",
                    "rate limit",
                    "no results",
                    "failed to",
                    "cannot",
                    "unable to",
                    "timed out",
                    "aborted",
                    "interrupted",
                    "regenerate",
                    "I found",
                    "I couldn",
                    "too large",
                    "network error",
                    "稍后",
                    "出错",
                    "过长",
                ]
                if s.lower() in text[-1500:].lower()
            ]
        if re.search(
            "(?:usage limit reached|limit reached|you.ve reached your|upgrade to continue|已达使用限制)",
            text,
            re.I,
        ):
            return answer("GrokLimit", link, length=last)
        if action == "new" and marker in text and link == page.url:
            # Persist the native receipt before a long response can exhaust the current browser visit.
            return answer("waiting", link, length=last)
    return answer("waiting" if link else "GrokReceiptUnknown", link, length=last)


def search_prompt(engine, account_id, plan, marker, exclusions):
    """Select sealed search text by plan. External input is restricted to public post URLs."""
    from .core import Conflict

    brand = plan["brand"]
    ids = {url.rsplit("/", 1)[1] for url in exclusions}
    if brand in ("aurax", "both") and "x_brand" in site.ROLES:
        from .x_discovery_batches import aurax_grok

        batch = aurax_grok(engine, site.account("x_brand"), [account_id], target_count=100)
        ids.update(re.findall(r"https://x\.com/i/web/status/([0-9]+)", batch["prompt"]))
    else:
        # Read only public target IDs. No AuraX account, project or batch is involved.
        ids.update(
            str(row["event_id"])
            for row in engine.store.rows(
                "SELECT DISTINCT event_id FROM promotion_item_links WHERE platform='x'"
            )
            if re.fullmatch(r"[0-9]{12,25}", str(row["event_id"]))
        )
    template = "grok_discovery_prompt.txt" if brand == "aurax" else "grok_mixed.txt"
    lines = Path(__file__).with_name(template).read_text(encoding="utf-8-sig").splitlines()
    if brand == "nscandy":
        for i, line in enumerate(lines):
            if "[Mixed search only]" in line:
                left, right = line.split("[Mixed search only]", 1)
                lines[i] = left + right.partition(". ")[2]
    topics = {
        "aurax": "image to video, AI animation, motion control, photo to video, AI video workflow and character consistency",
        "nscandy": "original adult fantasy characters, virtual portraits, styling and character acting",
        "both": "image to video, AI animation, motion control, photo to video, AI video workflow and character consistency",
    }[brand]
    lines.insert(
        0,
        "Use your live X post search tools before answering. Search for 100 actual public posts "
        "across several keyword sets. Begin with recent English posts about "
        + topics
        + ". Include individual creator showcase posts with concrete details. Unknown publication "
        "times may be null. If there are fewer than 100, return the real subset.",
    )
    if brand == "aurax" and plan.get("theme") == "christmas":
        lines.insert(
            -2,
            "Include Christmas short films, animated holiday cards, festive pet photos and winter scene transitions alongside other relevant creator work.",
        )
    now = dt.datetime.fromtimestamp(engine.clock(), dt.timezone(dt.timedelta(hours=8))).isoformat(
        timespec="seconds"
    )
    lines.insert(
        -2,
        "Current search start "
        + now
        + ". Use live X sources and start with the most recent 2 hours, "
        "then extend through the configured search windows if needed. Include original author and exact timestamp with UTC offset. "
        "Keep each row short. Override array wrapper only: return ONE JSON object in a single code block. "
        'First key "ticket" must have the exact value '
        + marker
        + ', second key "candidates" contains the requested array. No notes or citations in JSON.',
    )
    lines[-1] = "\n".join("https://x.com/i/web/status/" + i for i in sorted(ids)) or "None"
    lines.append(
        "End of exclusions. Find fresh examples from other authors. Return 100 results if available as compact JSON for "
        + marker
        + "."
    )
    prompt = "\n".join(lines).replace("[Mixed search only] ", "")
    if len(prompt) > 95000:
        raise Conflict("GrokExclusionLimit")
    return prompt


def run(engine, account_id, ticket, mode, exclusions):
    import sqlite3

    from .core import Conflict
    from .routing import route_for

    if (
        account_id not in READERS
        or mode not in ("new", "read")
        or not re.fullmatch("grok-[0-9]{8}-0[123]", ticket)
    ):
        raise Conflict("GrokScopeRequired")
    if len(exclusions) > 1500 or not all(URL.fullmatch(x) for x in exclusions):
        raise Conflict("PublicExclusionsOnly")
    # Require the matching one-shot research reservation in the selected workspace.
    path = Path(engine.store.path).resolve().parents[2] / "var/research/operations.sqlite3"
    day = dt.datetime.strptime(ticket[5:13], "%Y%m%d").date().isoformat()
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        db.execute("BEGIN")

        def record(key):
            return json.loads(
                (
                    db.execute(
                        "SELECT v FROM ops_settings JOIN plans USING(day) WHERE day=? AND selected=1 AND k=?",
                        (day, "continuation:" + key),
                    ).fetchone()
                    or ["{}"]
                )[0]
            )

        plan = record("plan")
        req = record("ticket:" + ticket)
    finally:
        db.close()
    brand = plan.get("brand")
    if (
        not plan.get("active")
        or plan.get("day") != day
        or account_id not in plan["accounts"]
        or brand not in ("aurax", "nscandy", "both")
        or req.get("brand") != brand
        or (brand == "nscandy" and site.account("x_brand") in plan["accounts"])
        or req.get("kind") != "grok"
        or req.get("native_grok") is not True
        or req.get("account") != account_id
        or (
            mode == "new"
            and (
                not plan.get("generation")
                or req.get("generation") != plan["generation"]
                or int(ticket[-1]) != plan["grok"]
            )
        )
        or not int(ticket[-1]) <= plan["grok"] <= 3
    ):
        raise Conflict("GrokReservationRequired")
    a = engine.account(account_id)
    if a.get("backend_label") != READERS[account_id]:
        raise Conflict("GrokReaderScope")
    key = "grok.research:" + ticket
    with engine.lanes.acquire(account_id, resource=route_for(a, {}).resource, read_wait_seconds=15):
        a = engine.account(account_id)
        if (
            a.get("disabled")
            or a.get("outbound_block")
            or (a.get("cooldown_until") or 0) > engine.clock()
            or a["mode"] != "live"
            or a["platform"] != "x"
        ):
            raise Conflict("GrokReaderUnavailable")
        prior = engine.store.one("SELECT value FROM meta WHERE key=?", (key,))
        if prior:
            state = json.loads(prior["value"])
            if (
                mode != "read"
                or state["account_id"] != account_id
                or state.get("ticket") != ticket
                or state.get("brand", "both") != brand
            ):
                raise Conflict("GrokRequestAlreadyUsed")
            state = recover_pending(state, engine.store.path, path, day)
            if state.get("status") != "waiting" or not CONV.fullmatch(
                state.get("conversation", "")
            ):
                return state
            if engine.clock() - state["checked_at"] < 30:
                return state
        elif mode == "new" and 0 <= engine.clock() - req["at"] <= 600:
            state = dict(
                account_id=account_id,
                marker="XR" + uuid.uuid4().hex[:16],
                ticket=ticket,
                status="intent",
                brand=brand,
            )
        else:
            raise Conflict("GrokExistingRequestRequired")
        payload = dict(
            grok_action=mode, marker=state["marker"], conversation=state.get("conversation", "")
        )
        if mode == "new":
            payload["prompt"] = search_prompt(engine, account_id, plan, state["marker"], exclusions)
            with engine.store.connect(write=True) as conn:
                conn.execute("INSERT INTO meta(key,value) VALUES(?,?)", (key, json.dumps(state)))
        r = engine.call(
            a,
            "discover",
            dict(
                high_frequency=True,
                read_only=True,
                query="",
                **payload,
                lower_at=0,
                upper_at=engine.clock(),
                timeout_seconds=112,
                read_request_limit=30,
            ),
        )
        if r.get("account_block_reason") or r.get("rate_limited") or not r.get("source_note"):
            recovered = recover_pending(state, engine.store.path, path, day)
            return dict(
                ticket=ticket,
                status="verify_original",
                account_id=account_id,
                brand=brand,
                marker=state["marker"],
                conversation=recovered.get("conversation", ""),
                read_state=r.get("read_state"),
                reason=r.get("reason"),
                account_block_reason=r.get("account_block_reason"),
                rate_limited=bool(r.get("rate_limited")),
            )
        obs = json.loads(r["source_note"])
        if obs.get("marker") != state["marker"]:
            raise Conflict("GrokReceiptMismatch")
        if mode == "read" and obs.get("status") == "GrokNavigationFailed":
            obs["status"] = "waiting"
            obs["conversation"] = state["conversation"]
        state.update(obs, checked_at=engine.clock())
        with engine.store.connect(write=True) as conn:
            conn.execute("UPDATE meta SET value=? WHERE key=?", (json.dumps(state), key))
        return state

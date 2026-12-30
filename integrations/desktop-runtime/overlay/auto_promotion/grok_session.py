"""Grok within registered X sessions. No social actions."""

import re
import time
from urllib.parse import urlsplit

from . import desktop_site as site

READERS = {site.account(k): site.label(k) for k in site.GROK_ROLES}
CHANNELS = {site.label(k): site.channel(k) for k in site.GROK_ROLES}
ENTRY = "https://x.com/i/grok"


def _frame_entry(browser):
    """Use the registered account's own X navigation. Never fall back or type."""
    page = browser.page
    if page.url not in ("https://x.com/home", "https://x.com/"):
        return "home_unverified"
    browser.check_state()
    link = page.locator('nav a[href="/i/grok"]:visible')
    if link.count() != 1 or not link.evaluate(
        """a => a.href === 'https://x.com/i/grok' && (!a.target || a.target === '_self')
             && !a.closest('article,[role=dialog]') && !a.hasAttribute('download')"""
    ):
        return "entry_link_unverified"
    failed = []

    def response(r):
        if (
            r.request.is_navigation_request()
            and r.request.frame == page.main_frame
            and r.status >= 400
        ):
            failed.append(r.status)

    page.on("response", response)
    try:
        link.click(timeout=browser.read_timeout(7000))
        page.wait_for_url(ENTRY, wait_until="commit", timeout=browser.read_timeout(12000))
    except Exception:
        browser.check_state()
        browser.read_scan.check()
        return "entry_http_" + str(failed[0]) if failed else "entry_navigation_failed"
    finally:
        page.remove_listener("response", response)
    browser.check_state()
    browser.read_scan.check()
    if failed:
        return "entry_http_" + str(failed[0])
    if page.url != ENTRY:
        return "entry_changed"
    return None


def navigate(browser, url):
    """Expose only categorical navigation failure, accepting a committed exact route after abort."""
    if (
        url == ENTRY
        and getattr(browser, "label", "") == site.label("x_reader_b")
        and browser.platform == "x"
        and browser.settings.get("browser_channel") == "chrome"
    ):
        return _frame_entry(browser)
    if (
        re.fullmatch(r"https://x\.com/i/grok\?conversation=[a-zA-Z0-9_-]{8,90}", url)
        and getattr(browser, "label", "") == site.label("x_reader_b")
        and browser.platform == "x"
        and browser.settings.get("browser_channel") == "chrome"
    ):
        return _frame_conversation(browser, url)
    try:
        browser.navigate_x(url, read_cap=25000)
    except Exception as exc:
        from .backends.common import BackendError

        for attempt in range(3):
            try:
                browser.check_state()
                break
            except BackendError as state_error:
                if state_error.safe_code != "XStateObservationUnavailable" or attempt == 2:
                    raise
                browser.page.wait_for_timeout(500)
                browser.read_scan.check()
        codes = (
            "net::ERR_ABORTED",
            "net::ERR_TIMED_OUT",
            "net::ERR_CONNECTION_RESET",
            "net::ERR_CONNECTION_CLOSED",
            "net::ERR_NAME_NOT_RESOLVED",
            "net::ERR_INTERNET_DISCONNECTED",
            "net::ERR_FAILED",
            "net::ERR_TUNNEL_CONNECTION_FAILED",
            "net::ERR_PROXY_CONNECTION_FAILED",
            "net::ERR_CONNECTION_REFUSED",
            "net::ERR_CONNECTION_TIMED_OUT",
            "net::ERR_HTTP2_PROTOCOL_ERROR",
            "net::ERR_EMPTY_RESPONSE",
            "net::ERR_HTTP_RESPONSE_CODE_FAILURE",
        )
        code = next((s for s in codes if s in str(exc)), "other")
        # An already committed route still has to pass the normal exact URL,
        # account-state and unique fresh-input checks in observe().
        if code in ("net::ERR_ABORTED", "other") and browser.page.url == url:
            browser.read_scan.check()
            return None
        try:
            parsed = urlsplit(browser.page.url)
            path = parsed.path.rstrip("/")
            host = parsed.hostname
            route = (
                "browser-error"
                if parsed.scheme == "chrome-error"
                else "blank"
                if parsed.scheme == "about"
                else "grok-service"
                if host in {"grok.com", "www.grok.com", "x.ai", "accounts.x.ai"}
                else "grok"
                if host in {"x.com", "www.x.com"} and path == "/i/grok"
                else "home"
                if host in {"x.com", "www.x.com"} and path in ("", "/home")
                else "x-other"
                if host in {"x.com", "www.x.com"}
                else "other-host"
            )
        except Exception:
            route = "unknown"
        message = str(exc).lower()
        kind = (
            "timeout"
            if "timeout" in message
            else "interrupted"
            if "interrupted by another navigation" in message
            else "closed"
            if "closed" in message
            else "other"
        )
        browser_code = "unavailable"
        if route == "browser-error":
            try:
                node = browser.page.locator("#error-code")
                observed = node.inner_text(timeout=1000).strip() if node.count() == 1 else ""
                if re.fullmatch(r"(?:net::)?ERR_[A-Z0-9_]{1,64}", observed):
                    browser_code = observed
            except Exception:
                pass
        return code + ";route=" + route + ";kind=" + kind + ";browser=" + browser_code
    return None


def _frame_conversation(browser, url):
    """Open only the exact previously recorded conversation from the in-app history."""
    failure = _frame_entry(browser)
    if failure:
        return failure
    page = browser.page
    field = page.locator("main textarea:visible, main [contenteditable=true]:visible")
    if not browser.wait_read_results(field.first, cap=19000):
        return "grok_input_unavailable"
    browser.check_state()
    history = page.locator('main:visible button[aria-label="History"]:visible')
    if history.count() != 1:
        return "grok_history_control_unavailable"
    try:
        history.click(timeout=browser.read_timeout(7000))
        page.wait_for_timeout(1200)
    except Exception:
        browser.check_state()
        return "grok_history_unavailable"
    browser.check_state()
    # Never inspect unrelated conversation content or click an unmatched link.
    exact = page.locator("a[href]:visible")
    matches = []
    for i in range(min(exact.count(), 200)):
        node = exact.nth(i)
        if node.evaluate(
            "(a,u) => a.href === u && (!a.target || a.target === '_self') && !a.closest('article') && !!a.closest('[role=dialog]')",
            url,
        ):
            matches.append(node)
    if len(matches) != 1:
        return "conversation_link_unavailable"
    try:
        matches[0].click(timeout=browser.read_timeout(7000))
        page.wait_for_url(url, wait_until="commit", timeout=browser.read_timeout(12000))
    except Exception:
        browser.check_state()
        browser.read_scan.check()
        return "conversation_navigation_failed"
    browser.check_state()
    browser.read_scan.check()
    return None if page.url == url else "conversation_route_mismatch"


def run(engine, account_id, operation="probe", ticket=""):
    from .core import Conflict
    from .routing import route_for

    account = engine.account(account_id)
    if (
        account_id not in READERS
        or account.get("backend_label") != READERS[account_id]
        or account["platform"] != "x"
        or account["mode"] != "live"
        or operation != "probe"
    ):
        raise Conflict("GrokReaderScope")
    with engine.lanes.acquire(
        account_id, resource=route_for(account, {}).resource, read_wait_seconds=15
    ):
        a = engine.account(account_id)
        if (
            a.get("disabled")
            or a.get("outbound_block")
            or (a.get("cooldown_until") or 0) > engine.clock()
        ):
            raise Conflict("GrokReaderUnavailable")
        r = engine.call(
            a,
            "discover",
            dict(
                high_frequency=True,
                read_only=True,
                query="",
                grok_action=operation,
                lower_at=0,
                upper_at=engine.clock(),
                timeout_seconds=70,
                read_request_limit=20,
            ),
        )
    return {
        k: v
        for k, v in r.items()
        if k
        in (
            "read_state",
            "source_note",
            "reason",
            "account_block_reason",
            "rate_limited",
            "retry_after_seconds",
            "read_failure_step",
            "read_resource_failures",
        )
    }


def stable_edge_entry(browser, field):
    """Inspect the new tab in place. No reload, focus, history or editor mutation."""
    page, scan = browser.page, browser.read_scan
    main = page.locator("main:visible")
    stop = time.monotonic() + 2.25
    clean = 0
    browser.entry_state = "not_ready"
    for _ in range(10):
        scan.check()
        browser.check_state()
        if page.url != ENTRY or time.monotonic() >= stop:
            return False
        if main.count() != 1 or field.count() != 1:
            browser.entry_state = "ambiguous"
            return False
        if main.locator('[data-testid^="tweetTextarea"]:visible').count():
            browser.entry_state = "post_composer"
            return False
        # Only a category leaves the DOM. A nonempty editor always ends this attempt.
        code = field.evaluate(
            """e=>{
            if (!e.isConnected) return 'detached';
            if ((e.value || e.innerText || '').trim()) return 'nonempty';
            if (e.closest('[data-testid^=tweetTextarea],article,[role=dialog],nav,aside,[aria-hidden=true],[inert]')) return 'excluded';
            if (e.disabled || e.readOnly || e.closest('[aria-disabled=true],[aria-readonly=true]')) return 'disabled';
            return e.isContentEditable || e.tagName === 'TEXTAREA' ? 'blank' : 'not_editable';
        }""",
            timeout=browser.read_timeout(500),
        )
        if code not in ("detached", "nonempty", "excluded", "disabled", "blank", "not_editable"):
            code = "unknown"
        browser.entry_state = code
        if code not in ("blank", "disabled", "not_editable"):
            return False
        clean = clean + 1 if code == "blank" else 0
        if clean >= 3:
            scan.check()
            browser.check_state()
            return page.url == ENTRY and time.monotonic() < stop
        if time.monotonic() + 0.25 >= stop:
            return False
        page.wait_for_timeout(browser.read_timeout(250))
    return False


def observe(browser, payload):
    from .backends.common import BackendError

    if (
        browser.platform != "x"
        or browser.label not in READERS.values()
        or browser.settings.get("browser_channel") != CHANNELS.get(browser.label)
        or payload.get("grok_action") != "probe"
    ):
        raise BackendError("GrokChromeReaderRequired")
    browser.step("search_navigation")
    failure = navigate(browser, ENTRY)
    if failure:
        return dict(
            candidates=[], reason="GrokNavigationFailed", source_note="Grok navigation " + failure
        )
    page = browser.page
    browser.step("search_results")
    field = page.locator(
        'main textarea:visible,main [contenteditable=true]:visible, [data-testid="primaryColumn"] textarea:visible'
    )
    browser.wait_read_results(field.first, cap=18000)
    browser.check_state()
    u = urlsplit(page.url)
    if (
        u.scheme != "https"
        or u.netloc != "x.com"
        or u.path.rstrip("/") != "/i/grok"
        or u.query
        or u.fragment
    ):
        return dict(candidates=[], reason="GrokFreshPageUnavailable")
    if browser.settings.get("browser_channel") == "msedge" and not stable_edge_entry(
        browser, field
    ):
        return dict(candidates=[], reason="GrokEntryUnverified")
    # Counts and semantic kinds only. Do not read any prior conversation or chat history.
    return dict(
        candidates=[],
        source_note="Grok entry "
        + str(
            {
                "inputs": field.count(),
                "textarea": page.locator("textarea:visible").count(),
                "editable": page.locator("[contenteditable=true]:visible").count(),
                "empty": field.count() == 1
                and field.evaluate("e => !(e.value || e.innerText || '').trim()"),
                "grok": page.get_by_text("Grok", exact=True).count(),
                "main": page.locator("main:visible").count(),
            }
        ),
    )

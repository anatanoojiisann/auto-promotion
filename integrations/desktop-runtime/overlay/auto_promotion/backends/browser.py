"""Local, isolated browser profiles for Reddit and X. Never attaches to another PC."""

from __future__ import annotations

import math
import re
import time
import uuid
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote, urlparse

from .. import desktop_site as site
from ..execution_diagnostics import exception_details
from ..models import digest, epoch
from .browser_status import check_context_status, check_status
from .common import (
    BackendError,
    language_evidence,
    observed_timestamp,
    owned_x_target,
    profile_path,
    read_profile,
    save_profile,
)
from .x_reply_receipt import direct_reply_visible
from .x_text import EDITOR_TEXT_JS, TWEET_TEXT_JS

HOME = {"reddit": "https://www.reddit.com", "x": "https://x.com"}
X_REPLY_TARGET_WAIT_MS = 15000
X_REPLY_EDITOR_READY_MS = 10000
X_REPLY_EDITOR_FOCUS_MS = 15000
X_REPLY_TYPING_TIMEOUT_MS = 30000
X_SORT_PREFIX = (
    r"(?:Sort replies|回复排序|回覆排序|回覆排序方式|回复排序方式|排序回覆|排序回复)\s*[:：]\s*"
)
X_LATEST = r"(?:Latest|Most recent|最新|最新回复|最新回覆|最近发布|最近發佈)"
X_RELEVANT = r"(?:Relevant|Most relevant|相关|相關|最相关|最相關|相关性|相關性)"
X_SORT_LATEST = re.compile("^" + X_SORT_PREFIX + X_LATEST + "$", re.I)
X_SORT_OPTIONS = re.compile("^" + X_SORT_PREFIX + "(?:" + X_LATEST + "|" + X_RELEVANT + ")$", re.I)
X_REPLY_MEDIA_WAIT_MS = 45000
X_STATE_PAGE_LIMIT = 32


def x_reply_navigation_target(target, source_author):
    """Resolve only the frozen search alias and frozen author to the same post ID."""
    parsed = urlparse(target)
    alias = re.fullmatch(r"/i/web/status/([0-9]+)", parsed.path)
    author = re.fullmatch(r"@?([A-Za-z0-9_]{1,15})", source_author or "")
    if (
        parsed.scheme == "https"
        and parsed.hostname == "x.com"
        and not parsed.query
        and not parsed.fragment
        and alias
        and author
    ):
        return f"https://x.com/{author[1]}/status/{alias[1]}"
    return target


def verified_x_target_href(href, target):
    parsed = urlparse(target)
    return isinstance(href, str) and href.casefold() in {
        parsed.path.casefold(),
        (parsed.path + "/history").casefold(),
    }


def read_limits(payload):
    seconds = payload.get("timeout_seconds", 30)
    limit = payload.get("read_request_limit")
    if type(seconds) not in {int, float} or not math.isfinite(seconds) or not 1 <= seconds <= 120:
        raise BackendError("InvalidBrowserReadBudget")
    if limit is not None and (type(limit) is not int or not 1 <= limit <= 1000):
        raise BackendError("InvalidBrowserReadBudget")
    return seconds, limit


def retry_after(response, *, now=None):
    """Use only bounded retry headers; never retain response headers or URLs."""
    now = time.time() if now is None else now
    try:
        headers = response.headers
        value = headers.get("retry-after", headers.get("Retry-After", ""))
        wait = (
            int(value) if str(value).isdigit() else parsedate_to_datetime(value).timestamp() - now
        )
        if math.isfinite(wait) and wait > 0:
            return max(1, math.ceil(wait))
    except (AttributeError, TypeError, ValueError, OverflowError):
        pass
    return 900


class BrowserReadScan:
    """One bounded DOM scan. Counts primary read attempts, never all wire requests."""

    def __init__(self, page, payload):
        seconds, self.limit = read_limits(payload)
        self.page, self.deadline = page, time.monotonic() + seconds
        self.requests, self.responses, self.blocked = 0, 0, 0
        self.resources, self.resource_seen = {}, set()
        self.state, self.reason, self.wait = None, None, 0
        self.observed_at = None
        self.context_target = str(payload.get("context_target") or "")
        self.detail_views = []

    def primary(self, request):
        parsed = urlparse(request.url)
        if parsed.scheme != "https" or parsed.hostname not in {
            "x.com",
            "www.x.com",
            "api.x.com",
            "twitter.com",
            "www.twitter.com",
            "api.twitter.com",
        }:
            return False
        if request.is_navigation_request():
            return request.frame == self.page.main_frame and (
                parsed.path
                in {
                    "/",
                    "/home",
                    "/search",
                }
                or bool(
                    self.context_target
                    and re.fullmatch(
                        r"/(?:[A-Za-z0-9_]+/status|i/web/status)/" + re.escape(self.context_target),
                        parsed.path,
                    )
                )
            )
        if request.resource_type not in {"xhr", "fetch"}:
            return False
        parts = parsed.path.rstrip("/").split("/")
        return (
            "graphql" in parts
            and parts[-1]
            in (
                {"SearchTimeline", "SearchTimelineV2", "TweetDetail"}
                if self.context_target
                else {"SearchTimeline", "SearchTimelineV2", "HomeTimeline", "HomeLatestTimeline"}
            )
        ) or parsed.path in {
            "/i/api/2/search/adaptive.json",
            "/2/search/adaptive.json",
            "/1.1/search/tweets.json",
            "/i/api/1.1/search/tweets.json",
        }

    def route(self, route):
        if self.primary(route.request):
            if self.state or (self.limit is not None and self.requests >= self.limit):
                self.blocked += 1
                if not self.state:
                    self.state, self.reason = "budget_exhausted", "BrowserReadBudgetExhausted"
                route.abort("aborted")
                return
            self.requests += 1
        route.fallback()

    def resource_failure(self, request):
        if request in self.resource_seen:
            return
        self.resource_seen.add(request)
        kind = request.resource_type
        kind = kind if kind in {"image", "media", "font", "script", "stylesheet"} else "third_party"
        self.resources[kind] = self.resources.get(kind, 0) + 1

    def response(self, response):
        if self.primary(response.request):
            self.responses += 1
            if (
                self.context_target
                and response.status == 200
                and len(self.detail_views) < 10
                and urlparse(response.url).path.rstrip("/").endswith("/TweetDetail")
            ):
                self.detail_views.append(response)
            if response.status == 429:
                self.state, self.reason = "rate_limited", "BrowserRateLimited"
                self.wait = max(self.wait, retry_after(response))
                self.observed_at = time.time()
        elif response.status >= 400:
            self.resource_failure(response.request)

    def failed(self, request):
        if self.primary(request):
            if not self.state:
                self.state, self.reason = "network_error", "BrowserSearchRequestFailed"
                # Only categorical diagnostics. Never return request URLs, headers or raw errors.
                path = urlparse(request.url).path
                kind = (
                    "home"
                    if path in ("/", "/home")
                    else "status"
                    if "/status/" in path
                    else "thread"
                    if path.endswith("/TweetDetail")
                    else "search"
                )
                error = getattr(request, "failure", "") or ""
                self.primary_failure = {
                    "resource": kind,
                    "error": error
                    if error
                    in {
                        "net::ERR_ABORTED",
                        "net::ERR_TIMED_OUT",
                        "net::ERR_FAILED",
                        "net::ERR_CONNECTION_CLOSED",
                        "net::ERR_CONNECTION_RESET",
                        "net::ERR_INTERNET_DISCONNECTED",
                        "net::ERR_NAME_NOT_RESOLVED",
                        "net::ERR_BLOCKED_BY_CLIENT",
                    }
                    else "other",
                }
        else:
            self.resource_failure(request)

    def remaining(self, cap=15000):
        self.check()
        return max(1, min(cap, (self.deadline - time.monotonic()) * 1000))

    def check(self):
        if self.state:
            raise BackendError(self.reason)
        if time.monotonic() >= self.deadline:
            self.state, self.reason = "timeout", "BrowserReadDeadlineExceeded"
            raise BackendError(self.reason)

    def start(self):
        self.page.route("**/*", self.route)
        self.page.on("response", self.response)
        self.page.on("requestfailed", self.failed)

    def close(self):
        complete = True
        for cleanup in (
            lambda: self.page.unroute("**/*", self.route),
            lambda: self.page.remove_listener("response", self.response),
            lambda: self.page.remove_listener("requestfailed", self.failed),
        ):
            try:
                cleanup()
            except Exception:
                complete = False
        return complete

    def decorate(self, result):
        stopped = bool(
            self.state or result.get("rate_limited") or result.get("account_block_reason")
        )
        state = self.state or (
            "challenge"
            if result.get("account_block_reason")
            else "rate_limited"
            if result.get("rate_limited")
            else "partial"
        )
        if stopped:
            result.update(candidates=[], read_page_complete=False)
        else:
            result.setdefault("read_page_complete", bool(result.get("candidates")))
        values = result.get("candidates", [])
        result.update(
            read_state=state,
            coverage_complete=False,
            next_cursor=None,
            read_observed_at=self.observed_at if stopped else time.time(),
            read_observation_source="playwright_primary_response"
            if self.observed_at
            else "playwright_visible_dom",
            read_primary_request_count=self.requests,
            read_primary_response_count=self.responses,
            read_primary_requests_blocked=self.blocked,
            read_resource_failures=dict(self.resources),
            read_request_count_source="playwright_navigation_and_search_attempts",
            read_page_fingerprint=digest(
                sorted(str(row.get("id") or row.get("target") or row.get("url")) for row in values)
            )
            if result["read_page_complete"]
            else None,
        )
        if state == "network_error" and getattr(self, "primary_failure", None):
            result["read_primary_failure"] = self.primary_failure
        if state == "rate_limited":
            result.update(rate_limited=True, retry_after_seconds=self.wait or 900)
        return result

    def failure(self, exc):
        code = self.reason or getattr(exc, "safe_code", type(exc).__name__)
        if not self.state:
            self.state = "timeout" if type(exc).__name__ == "TimeoutError" else "unobservable"
        result = {"candidates": [], "reason": code, "read_page_complete": False}
        step = getattr(exc, "execution_step", None)
        if isinstance(step, str) and step in {
            "account_state_check",
            "home_navigation",
            "identity_check",
            "search_navigation",
            "search_results",
            "context_navigation",
            "context_results",
        }:
            result["read_failure_step"] = step
        return self.decorate(result)


class XStateError(BackendError):
    """Only safe, categorical evidence; never includes page or response text."""

    def __init__(self, code, failure_class, account_block_reason=None, *, rejected=False):
        super().__init__(code)
        self.failure_class = failure_class
        self.account_block_reason = account_block_reason
        self.confirmed_rejected = rejected


def check_x_state(page):
    """Inspect trusted routes and visible controls, never user-authored tweet text."""
    if not isinstance(page.url, str):
        return
    parsed = urlparse(page.url)
    if parsed.scheme != "https" or parsed.hostname not in {
        "x.com",
        "www.x.com",
        "twitter.com",
        "www.twitter.com",
    }:
        return
    path = parsed.path.rstrip("/").casefold()
    if path in {"/account/access", "/i/flow/arkose", "/i/flow/challenge"}:
        raise XStateError("XChallengeRequired", "challenge", "x_challenge")
    if path in {"/login", "/i/flow/login"}:
        raise XStateError("XLoginRequired", "login_required", "x_login_required")
    if path in {"/account/suspended", "/account/locked"}:
        raise XStateError("XAccountRestricted", "restricted", "x_account_restricted")
    components = (
        ('iframe[src^="https://client-api.arkoselabs.com/"]', "challenge", "x_challenge"),
        ('iframe[src^="https://iframe.arkoselabs.com/"]', "challenge", "x_challenge"),
        ('iframe[src^="https://challenges.cloudflare.com/"]', "challenge", "x_challenge"),
        ("#arkoseFrame", "challenge", "x_challenge"),
        ('[data-testid="arkoseChallenge"]', "challenge", "x_challenge"),
        ('[data-testid="accountSuspended"]', "restricted", "x_account_restricted"),
        ('[data-testid="accountLocked"]', "restricted", "x_account_restricted"),
    )
    for selector, kind, block in components:
        locator = page.locator(selector)
        count = locator.count()
        if count > X_STATE_PAGE_LIMIT:
            raise BackendError("XStateObservationUnavailable")
        if any(
            locator.nth(i).is_visible()
            and locator.nth(i).evaluate("""el => {
              for (let node = el; node; node = node.parentElement) {
                const style = getComputedStyle(node);
                if (style.visibility === 'hidden' || style.visibility === 'collapse' ||
                    Number(style.opacity) === 0 || node.getAttribute('aria-hidden') === 'true')
                  return false;
              }
              return true;
            }""")
            for i in range(count)
        ):
            raise XStateError(
                "XChallengeRequired" if kind == "challenge" else "XAccountRestricted",
                kind,
                block,
            )


def check_x_context_state(context, selected):
    """Observe only this account's context; never navigate away from evidence.

    A failed observation cannot establish health. Continue past unreadable pages
    so reliable challenge evidence on another page still takes precedence.
    """
    incomplete = False
    try:
        pages = context.pages if context is not None else [selected]
        if not isinstance(pages, (list, tuple)) or len(pages) > X_STATE_PAGE_LIMIT:
            raise BackendError("XStateObservationUnavailable")
        pages = list(pages)
        if selected not in pages:
            raise BackendError("XStateObservationUnavailable")
    except Exception:
        raise BackendError("XStateObservationUnavailable") from None
    for page in pages:
        try:
            closed = getattr(page, "is_closed", lambda: False)() is True
            if closed:
                incomplete |= page is selected
                continue
            before = page.url
            check_x_state(page)
            # Recheck the route after DOM observation; a navigation can change
            # the route to a challenge while locators are being inspected.
            after = page.url
            if after != before:
                check_x_state(page)
                incomplete = True
        except XStateError:
            raise
        except Exception:
            # A sibling proven closed is no longer an observable account page.
            # Unknown/failed closure checks remain incomplete, never healthy.
            try:
                closed = getattr(page, "is_closed", lambda: False)() is True
            except Exception:
                closed = False
            incomplete |= page is selected or not closed
    if context is not None:
        try:
            current = context.pages
            incomplete |= (
                not isinstance(current, (list, tuple))
                or len(current) > X_STATE_PAGE_LIMIT
                or selected not in current
                or any(page not in pages for page in current)
            )
        except Exception:
            incomplete = True
    try:
        incomplete |= getattr(selected, "is_closed", lambda: False)() is True
    except Exception:
        incomplete = True
    if incomplete:
        raise BackendError("XStateObservationUnavailable")


def legacy_x_state_error(exc):
    """Bridge exact trusted helper codes, never exception text or page prose."""
    signals = {
        "BrowserVerificationRequired": ("challenge", "x_challenge"),
        "BrowserAccountRestricted": ("restricted", "x_account_restricted"),
        "BrowserLoginRequired": ("login_required", "x_login_required"),
    }
    code = getattr(exc, "safe_code", None)
    if isinstance(exc, BackendError) and code in signals:
        kind, block = signals[code]
        return XStateError(code, kind, block, rejected=getattr(exc, "confirmed_rejected", False))
    return exc


def x_response_error(document, status):
    """Classify structured API codes, not message substrings or tweet content."""
    errors = document.get("errors", []) if isinstance(document, dict) else []
    codes = set()
    for error in errors if isinstance(errors, list) else []:
        if not isinstance(error, dict):
            continue
        extensions = error.get("extensions") or {}
        if not isinstance(extensions, dict):
            extensions = {}
        for value in (error.get("code"), extensions.get("code"), error.get("type")):
            if isinstance(value, (str, int)):
                codes.add(str(value).upper())
    if codes & {"CHALLENGE_REQUIRED", "CAPTCHA_REQUIRED", "ARKOSE_CHALLENGE_REQUIRED"}:
        return XStateError("XChallengeRequired", "challenge", "x_challenge", rejected=True)
    if codes & {"64", "226", "326", "ACCOUNT_LOCKED", "ACCOUNT_SUSPENDED"}:
        return XStateError(
            "XAccountRestricted", "restricted", "x_account_restricted", rejected=True
        )
    if status == 401 or codes & {"32", "89", "215", "AUTHENTICATION_REQUIRED", "UNAUTHORIZED"}:
        return XStateError("XLoginRequired", "login_required", "x_login_required", rejected=True)
    if status == 429 or codes & {"88", "185", "RATE_LIMITED", "TOO_MANY_REQUESTS"}:
        return XStateError("BrowserRateLimited", "rate_limited", rejected=True)
    if status == 403:
        return XStateError("XHTTPForbidden", "http_forbidden", rejected=True)
    if errors:
        return XStateError("XResponseRejected", "response_rejected", rejected=True)
    return None


def parse_create_tweet(response):
    try:
        document = response.json()
    except Exception:
        document = {}
    data = document if isinstance(document, dict) else {}
    for key in ("data", "create_tweet", "tweet_results", "result"):
        data = data.get(key) if isinstance(data, dict) else None
    data = data or {}
    if isinstance(data, dict):
        data = data.get("tweet", data)
    if isinstance(data, dict) and str(data.get("rest_id", "")).isdigit():
        # A durable reference must be saved before any later page-state failure.
        return data
    error = x_response_error(document, response.status)
    if error:
        raise error
    raise BackendError("XTweetReceiptUnavailable")


def dedicated_edge_signin_options():
    """Keep Playwright's default features and turn off unattended Edge sign-in."""
    import playwright

    library = Path(playwright.__file__).resolve().parent / "driver" / "package" / "lib"
    for filename in ("server/chromium/chromiumSwitches.js", "coreBundle.js"):
        source = library / filename
        if not source.is_file():
            continue
        block = re.search(
            r"\bdisabledFeatures\s*=\s*\[([^\]]+)\]", source.read_text(encoding="utf-8")
        )
        if not block:
            continue
        defaults = re.findall(
            r"""^\s*["']([A-Za-z][A-Za-z0-9_]*)["']\s*,?\s*$""", block[1], re.MULTILINE
        )
        if "msForceBrowserSignIn" in defaults:
            features = (
                "msImplicitSignin",
                "msImplicitSignInNetworkRetry",
                "msEdgeReauthAutoRefreshToken",
                "msLoadOneAuthInBackground",
            )
            return {
                "ignore_default_args": ["--disable-features=" + ",".join(defaults)],
                "args": ["--disable-features=" + ",".join(dict.fromkeys((*defaults, *features)))],
            }
    raise BackendError("DedicatedEdgeStartupOptionsUnavailable")


def launch_context(
    runtime,
    root,
    *,
    platform,
    browser_channel="chromium",
    headless,
    manual_login=False,
    allow_automatic=False,
    minimize_official=False,
):
    if browser_channel not in {"chromium", "msedge", "chrome"}:
        raise BackendError("UnsupportedBrowserChannel")
    is_x_edge = platform == "x" and browser_channel == "msedge"
    if is_x_edge and not manual_login and not allow_automatic:
        raise BackendError("XEdgeAutoLaunchDisabled")
    if minimize_official:
        if (
            not is_x_edge
            or not allow_automatic
            or manual_login
            or headless
            or root != profile_path("x", site.label("x_brand"))
        ):
            raise BackendError("OfficialEdgeWindowScopeMismatch")
        directory = root / "browser-msedge"
        for source in (directory / "Local State", directory / "Default" / "Preferences"):
            if not source.is_file() or source.resolve() != source:
                raise BackendError("ExistingOfficialEdgeProfileRequired")
    if is_x_edge and not manual_login and not headless and not minimize_official:
        raise BackendError("XEdgeHeadlessRequired")
    options = {"channel": browser_channel} if browser_channel != "chromium" else {}
    if platform == "x" and browser_channel in {"chrome", "msedge"}:
        options["chromium_sandbox"] = True
    directory = "browser" if browser_channel == "chromium" else "browser-" + browser_channel
    try:
        if browser_channel == "msedge":
            options.update(dedicated_edge_signin_options())
        if minimize_official:
            options.setdefault("args", []).append("--start-minimized")
        return runtime.chromium.launch_persistent_context(
            str(root / directory),
            headless=headless,
            locale="en-US",
            viewport={"width": 1440, "height": 1000},
            **options,
        )
    except Exception as exc:
        from ..execution_diagnostics import browser_read_failure_reason

        exc.execution_step = "browser_start"
        exc.browser_diagnostic = browser_read_failure_reason(
            exc, getattr(exc, "safe_code", "BrowserLaunchFailed")
        )
        exit_code = re.search(r"\bexitCode=(-?\d{1,10})\b", str(exc))
        if exit_code:
            exc.process_exit_code = int(exit_code[1])
        raise


def check_response(response):
    if response is not None and response.status == 429:
        raise BackendError("BrowserRateLimited")
    if response is not None and response.status == 403:
        raise BackendError("BrowserAccessDenied")
    return response


def navigate_home(page, platform, *, timeout):
    """Classify only the platform's main document, including aborted navigations."""
    document_status = None

    def observe(response):
        nonlocal document_status
        if (
            response.request.is_navigation_request()
            and response.frame == page.main_frame
            and urlparse(response.url).hostname == urlparse(HOME[platform]).hostname
            and isinstance(response.status, int)
        ):
            document_status = response.status

    def failure(status):
        if status in {401, 403}:
            return "BrowserNavigationAccessDenied"
        if status == 429:
            return "BrowserRateLimited"
        if status is not None and status >= 500:
            return "BrowserNavigationServerError"
        return None

    page.on("response", observe)
    try:
        try:
            response = page.goto(
                HOME[platform],
                wait_until="commit" if platform == "x" else "domcontentloaded",
                timeout=timeout,
            )
        except Exception as exc:
            code = failure(document_status)
            if code is None:
                code = (
                    "BrowserNavigationTimeout"
                    if type(exc).__name__ == "TimeoutError"
                    else "BrowserNavigationDownload"
                    if "Download is starting" in str(exc)
                    else "BrowserNavigationUnavailable"
                )
            raise BackendError(code) from None
        code = failure(response.status if response is not None else None)
        if code:
            raise BackendError(code)
        return response
    finally:
        page.remove_listener("response", observe)


def identity(platform, context, page, *, timeout=15000, composer_overlay=False):
    if platform == "reddit":
        response = context.request.get(HOME[platform] + "/api/me.json")
        check_response(response)
        if not response.ok:
            raise BackendError("RedditIdentityUnavailable")
        return str(response.json().get("data", {}).get("name", "")).casefold()
    switcher = page.get_by_test_id("SideNav_AccountSwitcher_Button")
    modern_menu = page.get_by_role("button", name="Account menu", exact=True)
    try:
        switcher.or_(modern_menu).first.wait_for(
            state="attached" if composer_overlay else "visible", timeout=timeout
        )
    except Exception:
        # An accessible public landing page is a signed-out session, not a
        # transport failure. Keep unknown failures and closed pages unchanged.
        try:
            signed_out = (
                "/i/flow/login" in page.url
                or ("/i/jf/onboarding/" in page.url and "mode=login" in page.url)
                or page.get_by_role("heading", name="Happening now.", exact=True).is_visible()
            )
        except Exception:
            signed_out = False
        if signed_out:
            raise BackendError("BrowserLoginRequired") from None
        raise
    if switcher.count() and (composer_overlay or switcher.first.is_visible()):
        switcher_text = (
            switcher.first.text_content() if composer_overlay else switcher.first.inner_text()
        )
        handles = set(re.findall(r"@\s*([A-Za-z0-9_]{1,15})\b", switcher_text or ""))
    else:
        if modern_menu.count() != 1 or not modern_menu.is_visible():
            raise BackendError("XIdentityUnavailable")
        menu_text = modern_menu.inner_text()
        handles = set(re.findall(r"@\s*([A-Za-z0-9_]{1,15})\b", menu_text or ""))
        profile = page.get_by_role("navigation", name="Primary", exact=True).get_by_role(
            "link", name="Profile", exact=True
        )
        if profile.count() != 1 or not profile.is_visible():
            raise BackendError("XIdentityUnavailable")
        path = urlparse(profile.get_attribute("href") or "").path.strip("/")
        if not re.fullmatch(r"[A-Za-z0-9_]{1,15}", path) or {h.casefold() for h in handles} != {
            path.casefold()
        }:
            raise BackendError("XIdentityUnavailable")
    if len(handles) != 1:
        raise BackendError("XIdentityUnavailable")
    return handles.pop().casefold()


def save_browser_login(platform, label, observed, browser_channel, *, accounts_dir=None):
    """Reconnect the same identity/channel without losing its local opt-ins."""
    settings = {"identity": observed, "browser_channel": browser_channel}
    root = profile_path(platform, label, accounts_dir=accounts_dir)
    if (root / "credentials.json").is_file():
        previous = read_profile(platform, label, accounts_dir=accounts_dir)
        if previous["identity"] != observed:
            raise BackendError("ChangedIdentityRequiresNewAccountLabel")
        if previous.get("browser_channel", "chromium") == browser_channel:
            settings.update(
                (key, previous[key])
                for key in ("automatic_actions", "browser_headless")
                if key in previous
            )
    save_profile(platform, label, settings, accounts_dir=accounts_dir)


def login(platform, label, *, browser_channel="chromium"):
    from playwright.sync_api import sync_playwright

    expected = input("Platform username (without @ or u/): ").strip().casefold()
    if not re.fullmatch(r"[a-z0-9_-]{1,40}", expected):
        raise BackendError("InvalidPlatformUsername")
    root = profile_path(platform, label)
    root.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as runtime:
        context = launch_context(
            runtime,
            root,
            platform=platform,
            browser_channel=browser_channel,
            headless=False,
            manual_login=True,
        )
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(
                HOME[platform] + ("/login" if platform == "reddit" else "/i/flow/login"),
                wait_until="domcontentloaded",
            )
            input("Finish login in the opened browser, then press Enter here: ")
            check_response(page.goto(HOME[platform], wait_until="domcontentloaded"))
            observed = identity(platform, context, page)
            if not observed or observed != expected:
                raise BackendError("BrowserIdentityMismatch")
            save_browser_login(platform, label, observed, browser_channel)
            return {"platform": platform, "account": label, "authenticated": True}
        finally:
            context.close()


def visible_one(locator):
    visible = [locator.nth(i) for i in range(locator.count()) if locator.nth(i).is_visible()]
    if len(visible) != 1:
        raise BackendError("BrowserControlNotUnambiguouslyAvailable")
    return visible[0]


def x_composer_ambiguous(reason, modern, legacy, modal=0):
    """Attach bounded structural counters only; never log page content or credentials."""
    exc = BackendError("BrowserReplyComposerAmbiguous")
    exc.browser_diagnostic = (
        f"XComposer_{reason}_Modern{min(modern, 99)}_Legacy{min(legacy, 99)}_Modal{min(modal, 99)}"
    )
    return exc


def x_inline_reply_mounted(page, article, *, activate=False):
    """Do not open a second composer over a mounted target form."""
    if page.locator('[role="dialog"]:visible,[aria-modal="true"]:visible').count():
        return False
    own = article.locator('form textarea[aria-label="Post your reply"]:visible')
    if own.count() > 1:
        raise x_composer_ambiguous("InlineCount", own.count(), 0)
    if not own.count() and activate:
        # Prefer the verified post's empty inline prompt to a global action
        # that overlays a second form. Never click tweet text or a link.
        prompt = article.get_by_text("Post your reply", exact=True)
        if (
            prompt.count() == 1
            and prompt.is_visible()
            and prompt.evaluate("""p=>
              !p.closest('a, [data-testid="tweetText"], [contenteditable=true]') &&
              (p.closest('form') || p.closest('[role="button"]') ||
               p.closest('button') || p.closest('[role="textbox"]') ||
               getComputedStyle(p).cursor==='text' || getComputedStyle(p).cursor==='pointer') ? true : false""")
        ):
            prompt.click(timeout=5000)
            return True
    return own.count() == 1


def x_reply_controls(page, target=None):
    """Resolve distinct visible editors, not nested dialog ancestors.

    A reply modal may sit above a still-visible inline editor and X may nest
    role=dialog containers around the same editor. More than one visible modal
    editor, or an ambiguous inline editor, remains a hard pre-submit stop.
    """
    editors = page.get_by_test_id("tweetTextarea_0")
    visible = [editors.nth(i) for i in range(editors.count()) if editors.nth(i).is_visible()]
    modern = page.locator('textarea[aria-label="Post your reply"]')
    modern_visible = [modern.nth(i) for i in range(modern.count()) if modern.nth(i).is_visible()]
    if modern_visible:
        if visible or not target:
            reason = "MixedEditors" if visible else "MissingTarget"
            raise x_composer_ambiguous(reason, len(modern_visible), len(visible))
        target_id = urlparse(target).path.rstrip("/").split("/")[-1]
        # A detached form can be the sibling of the quoted article. Its
        # enclosing dialog must identify exactly the requested author/post.
        dialogs = page.locator('[role="dialog"]:visible,[aria-modal="true"]:visible')
        if dialogs.count():
            modal = page.locator(
                '[role="dialog"] textarea[aria-label="Post your reply"]:visible,'
                '[aria-modal="true"] textarea[aria-label="Post your reply"]:visible'
            )
            if modal.count() != 1 or not dialogs.evaluate_all(
                "(ds,e)=>ds.every(d=>d.contains(e))", modal.element_handle()
            ):
                raise x_composer_ambiguous("ModalCount", len(modern_visible), 0, modal.count())
            dialog = modal.locator('xpath=ancestor::*[@role="dialog" or @aria-modal="true"][1]')
            links = dialog.locator('a[href*="/status/"]:visible').evaluate_all(
                "xs=>xs.map(x=>x.getAttribute('href'))"
            )
            form = modal.locator("xpath=ancestor::form[1]")
            if (
                not links
                or not all(verified_x_target_href(h, target) for h in links)
                or form.count() != 1
                or not dialog.evaluate("(d,f)=>d.contains(f)", form.element_handle())
                or form.locator('textarea:visible,[contenteditable="true"]:visible').count() != 1
            ):
                raise x_composer_ambiguous("ModalBinding", len(modern_visible), 0, 1)
            return modal, form.get_by_role("button", name="Reply", exact=True), form
        matches = []
        for candidate in modern_visible:
            article = candidate.locator("xpath=ancestor::article[1]")
            if article.count() != 1:
                # A separate, unfocused non-modal page composer cannot be the
                # target's inline form. Never ignore a focused or modal editor.
                if candidate.locator(
                    'xpath=ancestor::*[@role="dialog"]'
                ).count() or candidate.evaluate("e => e === document.activeElement"):
                    raise x_composer_ambiguous("ModernScope", len(modern_visible), len(visible))
                continue
            anchors = article.locator(f'a[href$="/status/{target_id}"]')
            if anchors.count():
                if anchors.count() != 1 or not verified_x_target_href(
                    anchors.first.get_attribute("href"), target
                ):
                    raise BackendError("XTargetAuthorMismatch")
                matches.append(candidate)
                continue
            # An unrelated inline editor is safe to ignore only when its own
            # enclosing article exposes a different, unambiguous post ID.
            links = article.locator('a[href*="/status/"]')
            ids = set()
            for i in range(links.count()):
                href = links.nth(i).get_attribute("href") or ""
                found = re.fullmatch(r"/[A-Za-z0-9_]+/status/([0-9]+)(?:/history)?/?", href)
                if found:
                    ids.add(found[1])
            if len(ids) != 1 or target_id in ids:
                raise x_composer_ambiguous("UnrelatedScope", len(modern_visible), len(visible))
        if len(matches) != 1:
            raise x_composer_ambiguous("TargetCount", len(modern_visible), len(visible))
        editor = matches[0]
        scope = editor.locator("xpath=ancestor::form[1]")
        if scope.count() != 1:
            raise x_composer_ambiguous("ModernScope", len(modern_visible), len(visible))
        # Some layouts render the submit control only after text is entered.
        # Keep this locator scoped to the verified target form; the existing
        # visible_one check immediately before the single click is mandatory.
        return editor, scope.get_by_role("button", name="Reply", exact=True), scope
    modal = [
        editor for editor in visible if editor.locator('xpath=ancestor::*[@role="dialog"]').count()
    ]
    if len(modal) > 1:
        raise x_composer_ambiguous("MultipleModal", len(modern_visible), len(visible), len(modal))
    if modal:
        editor = modal[0]
        scope = editor.locator(
            'xpath=ancestor::*[@role="dialog"][.//*[@data-testid="tweetButton"]][1]'
        )
        if scope.count() != 1:
            raise x_composer_ambiguous("ModalScope", len(modern_visible), len(visible), len(modal))
        return editor, visible_one(scope.get_by_test_id("tweetButton")), scope
    if len(visible) != 1:
        raise x_composer_ambiguous("InlineCount", len(modern_visible), len(visible), len(modal))
    return visible[0], visible_one(page.get_by_test_id("tweetButtonInline")), page


def x_editor_text(editor):
    if editor.evaluate("e => e.tagName === 'TEXTAREA'"):
        return editor.input_value()
    return editor.evaluate(EDITOR_TEXT_JS)


def bound_submit_control(page, scope, editor, button):
    """Bind the exact node in a form, dialog, or the legacy inline page."""
    node = visible_one(button).element_handle()
    if not node or not node.is_enabled():
        raise BackendError("BrowserControlNotUnambiguouslyAvailable")
    if scope is page:
        bound = editor.evaluate(
            """(e,b)=>e.isConnected && b.isConnected &&
            b.matches('[data-testid="tweetButtonInline"]') && !b.closest('[role=dialog]') &&
            !e.closest('[role=dialog]') && e.ownerDocument===b.ownerDocument""",
            node,
        )
    else:
        bound = scope.evaluate("(f,b)=>b.isConnected && f.contains(b)", node)
    if not bound:
        raise BackendError("BrowserControlNotUnambiguouslyAvailable")
    return node


def stable_x_reply_controls(page, target=None, *, timeout=5000):
    """Wait for transient duplicate editors to settle; never choose ambiguously."""
    deadline = time.monotonic() + timeout / 1000
    retries = 0
    while True:
        try:
            return x_reply_controls(page, target)
        except BackendError as exc:
            if exc.safe_code != "BrowserReplyComposerAmbiguous":
                raise
            if time.monotonic() >= deadline:
                diagnostic = getattr(exc, "browser_diagnostic", "XComposer_Unknown")
                exc.browser_diagnostic = f"{diagnostic}_Retries{min(retries, 999)}"
                raise
            retries += 1
            page.wait_for_timeout(200)


def prepare_modern_x_reply_editor(page, article, *, timeout=4000):
    """Allow a modern action bar to open either supported editor layout."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    try:
        page.wait_for_function(
            """() => {
              const visible=e=>!!(e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
              return [...document.querySelectorAll('textarea[aria-label="Post your reply"], [role="dialog"] [data-testid="tweetTextarea_0"]')].some(visible);
            }""",
            timeout=timeout,
        )
    except PlaywrightTimeoutError:
        placeholder = article.get_by_text("Post your reply", exact=True)
        visible_one(placeholder).click(timeout=10000)


def x_modern_reply_has_media(composer, identity):
    """Ignore only the signed-in avatar; every other image/video blocks text-only sends."""
    return composer.locator("img,video").evaluate_all(
        r"""(nodes, identity) => nodes.some(node => {
        if (node.tagName !== 'IMG' || !node.closest('.x-avatar')) return true;
        const link = node.closest('a[href]');
        const url = link ? new URL(link.href, location.href) : null;
        const path = url ? url.pathname.replace(/\/$/, '').toLowerCase() : '';
        return !url || url.origin !== 'https://x.com' || path !== '/' + identity.toLowerCase() || (node.getAttribute('alt') || '').toLowerCase() !== '@' + identity.toLowerCase();
    })""",
        identity,
    )


def x_reply_media_ready(composer, count, timeout):
    """Do not submit a reply until every approved image finishes uploading."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    from playwright.sync_api import expect

    try:
        expect(composer.locator('[data-testid="attachments"] img')).to_have_count(
            count, timeout=timeout
        )
        expect(composer.locator('[data-testid="attachments"] [role="progressbar"]')).to_have_count(
            0, timeout=timeout
        )
    except (AssertionError, PlaywrightTimeoutError):
        raise BackendError("XReplyMediaNotReady") from None


def x_tweet_text(locator):
    return locator.evaluate(TWEET_TEXT_JS)


def x_visible_reply_count(article):
    """Read an explicit count on the exact post's own engagement button."""
    labels = article.evaluate(r"""post => [...post.querySelectorAll('button.x-engagement-button[aria-label]')]
        .filter(b => b.getClientRects().length && getComputedStyle(b).visibility === 'visible' && b.closest('article') === post)
        .map(b => b.getAttribute('aria-label'))""")
    counts = []
    for label in labels:
        match = re.fullmatch(
            r"([0-9]{1,5}|[0-9]{1,2},[0-9]{3}) Repl(?:y|ies)\. Reply", label or "", re.I
        )
        if match:
            counts.append(int(match[1].replace(",", "")))
    return counts[0] if len(counts) == 1 else None


def x_legacy_reply_evidence(article):
    """Observe the target card's native reply control, without opening it."""
    button = article.get_by_test_id("reply")
    if button.count() != 1 or not button.is_visible():
        return {"reply_control": "unverified", "reported_reply_count": None}
    label = button.get_attribute("aria-label") or ""
    match = re.match(r"^([0-9][0-9,]*)\s+repl(?:y|ies)\b", label, re.I)
    count = int(match[1].replace(",", "")) if match else None
    available = button.is_enabled() and button.get_attribute("aria-disabled") != "true"
    return {
        "reply_control": "visible_enabled" if available else "visible_disabled",
        "reported_reply_count": count,
    }


def x_modern_thread_bounds(conversation):
    """Scope the read to visible conversation cards before X's recommendations."""
    return conversation.evaluate(r"""section => {
        const visible = e => e.getClientRects().length > 0 && getComputedStyle(e).visibility === 'visible';
        const boundary = [...section.querySelectorAll('h1,h2,h3,[role=heading]')]
            .find(h => !h.closest('article') && visible(h) && h.textContent.trim() === 'Discover more');
        const beforeBoundary = e => !boundary || !!(e.compareDocumentPosition(boundary) & Node.DOCUMENT_POSITION_FOLLOWING);
        const articles = [...section.querySelectorAll('article')];
        const visibleArticles = articles.map((e, index) => ({e, index}))
            .filter(({e}) => !e.parentElement.closest('article') && visible(e));
        const indices = visibleArticles.filter(({e}) => beforeBoundary(e)).map(({index}) => index);
        return {
            indices: indices.slice(0, 25),
            limited: indices.length > 25,
            recommendation_articles: Math.min(10000, visibleArticles.length - indices.length),
            loading_visible: [...section.querySelectorAll('[role=progressbar],[data-testid=spinner]')]
                .some(e => visible(e) && beforeBoundary(e) && !e.closest('article'))
        };
    }""")


def x_modern_context_post(article):
    links = article.locator('a[href*="/status/"]')
    found, dated = set(), set()
    for index in range(links.count()):
        link = links.nth(index)
        href = link.get_attribute("href") or ""
        match = re.fullmatch(
            r"(?:https://(?:www\.)?x\.com)?/([A-Za-z0-9_]{1,15})/status/([0-9]{1,25})(?:/history)?",
            href,
        )
        if match:
            identity = (match[1], match[2])
            found.add(identity)
            if link.locator("time").count() == 1:
                dated.add(identity)
    # A unique timestamp can disambiguate links to parent and quoted posts.
    own = dated if dated else found
    texts = article.locator('div[lang][dir="auto"]')
    if len(own) != 1 or texts.count() != 1:
        return None
    author, post_id = next(iter(own))
    content = texts.first.inner_text().strip()
    if not content:
        return None
    at = ((int(post_id) >> 22) + 1288834974657) / 1000
    return {
        "id": post_id,
        "url": HOME["x"] + "/" + author + "/status/" + post_id,
        "author_id": "@" + author,
        "text": content,
        "source_event_at": at,
        "query_visible_text": article.inner_text()[:2000],
        "context_status": "missing",
        "context": "",
    }


def reddit_record(tree, identifier):
    if isinstance(tree, list):
        for branch in tree:
            found = reddit_record(branch, identifier)
            if found:
                return found
    elif isinstance(tree, dict):
        if tree.get("kind") in {"t1", "t3"}:
            data = tree.get("data", {})
            if data.get("id") == identifier:
                return data
        for value in tree.values():
            if isinstance(value, (dict, list)):
                found = reddit_record(value, identifier)
                if found:
                    return found
    return None


def x_empty_search_diagnostics(page):
    """Describe an empty search UI without returning page or account content."""
    try:
        return page.evaluate(r"""() => {
            const column = document.querySelector('[data-testid="primaryColumn"]');
            const visible = (node) => !!node && node.getClientRects().length > 0;
            const text = (column?.innerText || '').toLowerCase();
            const buttons = column ? [...column.querySelectorAll('button,[role="button"]')] : [];
            return {
                available: true,
                document_ready: document.readyState,
                primary_column_present: !!column,
                tweet_elements: column ? column.querySelectorAll('[data-testid="tweet"]').length : 0,
                loading_visible: !!column && [...column.querySelectorAll('[role="progressbar"],[data-testid="spinner"]')].some(visible),
                retry_visible: buttons.some(b => visible(b) && /^(retry|try again|reload|重试|再試行)$/i.test((b.innerText || b.getAttribute('aria-label') || '').trim())),
                empty_message_visible: /no results for|no results found|try searching for something else|没有找到结果|結果はありません/i.test(text),
                error_message_visible: /something went wrong|please try again|try reloading|出了问题|問題が発生/i.test(text),
            };
        }""")
    except Exception:
        return {"available": False}


def x_home_feed_diagnostics(page):
    """Describe navigation labels only, without collecting personalized posts."""
    try:
        return page.evaluate(r"""() => {
          const visible = e => e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden';
          const safeLabel = e => (e.getAttribute('aria-label') || e.innerText || '').trim().replace(/\s+/g,' ').slice(0,80);
          const elements = [...document.querySelectorAll('[role=tab],nav a,main a,main button')].filter(visible);
          const tabs = elements.filter(e => e.getAttribute('role') === 'tab').map(e => ({label:safeLabel(e),selected:e.getAttribute('aria-selected')})).slice(0,20);
          const known = elements.map(e => ({label:safeLabel(e),role:e.getAttribute('role'),tag:e.tagName,href:e.getAttribute('href')}))
             .filter(e => /^(?:for you|following|为你推荐|為你推薦|推荐|推薦|关注|關注)$/i.test(e.label)).slice(0,12);
          return {ready:document.readyState,tabs,known,articles:document.querySelectorAll('main article').length};
        }""")
    except Exception:
        return {"available": False}


class BrowserBackend:
    def __init__(self, platform, label, context, page, settings):
        self.platform, self.label = platform, label
        self.context, self.page, self.settings = context, page, settings
        self.execution_step = "browser_start"
        self.submission_started = False
        self.progress = None
        self.response_failure = None

    def step(self, value, submission_started=None):
        self.execution_step, self.step_started_at = value, time.time()
        if submission_started is not None:
            self.submission_started = submission_started
        if self.progress:
            self.progress(value, self.submission_started)

    def diagnostics(self):
        return {
            "execution_step": self.execution_step,
            "step_started_at": self.step_started_at,
            "submission_started": self.submission_started,
        }

    def check_identity(self, *, timeout=None, composer_overlay=False):
        self.check_state()
        check_status(self.page)
        try:
            observed = identity(
                self.platform,
                self.context,
                self.page,
                timeout=self.read_timeout(15000 if timeout is None else timeout),
                composer_overlay=composer_overlay,
            )
        except Exception:
            # A challenge may appear while the identity control is loading.
            self.check_state()
            check_status(self.page)
            raise
        check_status(self.page)
        self.check_state()
        if not observed or observed != self.settings["identity"]:
            raise BackendError("BrowserIdentityMismatch")

    def check_send_identity(self, *, timeout=15000):
        """Retry only a timed-out, read-only identity check before submission."""
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        try:
            self.check_identity(timeout=timeout)
        except PlaywrightTimeoutError:
            self.check_state()
            check_status(self.page)
            self.check_identity(timeout=timeout)

    def read_timeout(self, cap=15000):
        scan = getattr(self, "read_scan", None)
        return scan.remaining(cap) if scan else cap

    def wait_read_results(self, locator, *, cap=15000):
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        deadline = time.monotonic() + self.read_timeout(cap) / 1000
        while time.monotonic() < deadline:
            self.check_state()
            try:
                locator.wait_for(timeout=min(250, self.read_timeout(cap)))
                if getattr(self, "read_scan", None):
                    self.read_scan.check()
                self.check_state()
                return True
            except PlaywrightTimeoutError:
                pass
        return False

    def check_state(self):
        if self.platform == "x":
            try:
                before = urlparse(self.page.url)
            except Exception:
                return check_x_context_state(self.context, self.page)
            try:
                check_x_context_state(self.context, self.page)
            except BackendError as exc:
                if exc.safe_code != "XStateObservationUnavailable":
                    raise
                after = urlparse(self.page.url)
                home_redirect = (
                    before.scheme == after.scheme == "https"
                    and before.hostname == after.hostname
                    and before.hostname in {"x.com", "www.x.com"}
                    and before.path in {"", "/"}
                    and after.path.rstrip("/") == "/home"
                )
                # X may replace /i/web/status/<id> with the author's route
                # while the page is loading. An unchanged status route can
                # likewise be observed during a transient page transition.
                # Retry only the same post, and run the complete context guard
                # again. A challenge, another post, or another incomplete
                # observation remains blocked.
                before_post = re.fullmatch(
                    r"/(?:i/web|[A-Za-z0-9_]+)/status/([0-9]{1,25})/?", before.path
                )
                after_post = re.fullmatch(
                    r"/(?:i/web|[A-Za-z0-9_]+)/status/([0-9]{1,25})/?", after.path
                )
                same_post = (
                    before.scheme == after.scheme == "https"
                    and before.hostname == after.hostname
                    and before.hostname in {"x.com", "www.x.com"}
                    and before_post is not None
                    and after_post is not None
                    and before_post.group(1) == after_post.group(1)
                )
                if not (home_redirect or same_post):
                    raise
                # A second failure stays blocked.
                check_x_context_state(self.context, self.page)

    def navigate_x(self, url, *, read_cap=15000):
        response = self.page.goto(
            url,
            wait_until="commit",
            **(
                {"timeout": self.read_timeout(read_cap)} if getattr(self, "read_scan", None) else {}
            ),
        )
        self.check_state()
        if getattr(self, "read_scan", None):
            self.read_scan.check()
        if response is not None and response.status in {401, 403, 429}:
            raise x_response_error({}, response.status)
        if response is not None and response.status >= 500:
            raise BackendError("BrowserNavigationServerError")
        return response

    def create_tweet_data(self, response):
        data = parse_create_tweet(response)
        # Even a partial GraphQL success can carry an account restriction.
        # Save its accepted ID before reporting that independent account state.
        try:
            error = x_response_error(response.json(), response.status)
        except Exception:
            error = None
        if error and error.account_block_reason:
            self.response_failure = error
        return data

    def run(self, operation, payload, checkpoint, authorize):
        self.read_scan = None
        self.read_guard_pending = False
        if self.platform != "x" or operation != "discover":
            return self._run_guarded(operation, payload, checkpoint, authorize)
        self.read_scan = BrowserReadScan(self.page, payload)
        self.read_scan.start()
        result = None
        try:
            try:
                result = self._run_guarded(operation, payload, checkpoint, authorize)
            except Exception as exc:
                if self.read_guard_pending:
                    raise
                result = self.read_scan.failure(exc)
                return result
            result = self.read_scan.decorate(result)
            return result
        finally:
            if not self.read_scan.close() and result is not None:
                result["read_cleanup_state"] = "incomplete"
            self.read_scan = None

    def _run_guarded(self, operation, payload, checkpoint, authorize):
        if self.platform == "x":
            # A receipt preserves delivery evidence, not a fresh observation of
            # account state. Replaying its guard event could keep an old recovery
            # token valid when this operation detects a new challenge.
            from ..account_blocks import LEGACY_X_REASONS

            payload = dict(payload)
            for key in ("receipt", "result"):
                if isinstance(payload.get(key), dict):
                    historical = payload[key]
                    payload[key] = {
                        field: value
                        for field, value in historical.items()
                        if not field.startswith("account_block_")
                        and field not in {"account_restriction", "browser_page_anomaly"}
                    }
                    if operation == "verify" and historical.get("reason") in {
                        *LEGACY_X_REASONS,
                        "XLoginRequired",
                        "XAccountRestricted",
                    }:
                        # Historical error labels are not current platform evidence.
                        # A newly observed challenge is produced by the guard below.
                        for field in (
                            "reason",
                            "failure_class",
                            "exception_type",
                            "diagnostic_traceback",
                        ):
                            payload[key].pop(field, None)
        self.progress = getattr(checkpoint, "progress", None) if operation == "execute" else None
        self.submission_started = bool(
            (payload.get("receipt") or payload.get("result") or {}).get("submission_started")
        )
        self.step("browser_ready")
        self.response_failure = None
        receipt = dict(payload.get("receipt") or payload.get("result") or {})
        for key in ("external_reference", "message_ids"):
            if payload.get(key) and not receipt.get(key):
                receipt[key] = payload[key]
        save = checkpoint

        def checkpoint(result):
            receipt.update(result)
            save(result)

        checkpoint.progress = self.progress
        try:
            result = self._run(operation, payload, checkpoint, authorize)
            if operation in {"execute", "verify"}:
                if result.get("verified") is True:
                    self.step("completed")
                result.update(self.diagnostics())
                if self.platform == "x" and operation == "verify":
                    receipt = payload.get("receipt") or payload.get("result") or {}
                    if receipt.get("submission_started") is True:
                        result["submission_started"] = True
            return result
        except Exception as exc:
            if self.platform == "x":
                exc = legacy_x_state_error(exc)
                # A challenge may have appeared while a control wait timed out.
                try:
                    self.check_state()
                except XStateError as state:
                    # Preserve an explicit CreateTweet refusal if both exist.
                    state.confirmed_rejected = getattr(exc, "confirmed_rejected", False)
                    exc = state
                except Exception:
                    # A closed page cannot provide new state evidence.
                    pass
                code = getattr(exc, "safe_code", type(exc).__name__)
                kind = getattr(exc, "failure_class", None)
                if kind is None:
                    if code == "BrowserNavigationAccessDenied":
                        kind = "http_forbidden"
                    elif code == "BrowserRateLimited":
                        kind = "rate_limited"
                    elif type(exc).__name__ == "TimeoutError":
                        kind = (
                            "network"
                            if self.execution_step == "submission_response"
                            else "page_anomaly"
                        )
                    elif (
                        isinstance(exc, OSError)
                        or "net::ERR_" in str(exc)
                        or code
                        in {
                            "BrowserNavigationUnavailable",
                            "BrowserNavigationDownload",
                            "BrowserNavigationServerError",
                        }
                    ):
                        kind = "network"
                    elif code in {"BrowserIdentityMismatch", "XIdentityUnavailable"}:
                        kind = "identity_mismatch"
                    elif isinstance(exc, BackendError) and code not in {
                        "BrowserReplyControlUnavailable",
                        "BrowserReplyComposerAmbiguous",
                        "BrowserControlNotUnambiguouslyAvailable",
                        "BrowserNavigationTimeout",
                        "BrowserReplyTargetTimeout",
                        "BrowserReplyEditorNotReady",
                        "BrowserReplyEditorFocusLost",
                        "XTweetReceiptUnavailable",
                    }:
                        kind = "preparation_failed"
                    else:
                        kind = "page_anomaly"
                block = getattr(exc, "account_block_reason", None)
                if operation != "execute" and not block and kind != "rate_limited":
                    exc.execution_step = self.execution_step
                    exc.submission_started = self.submission_started
                    raise exc
                durable = bool(receipt.get("external_reference") or receipt.get("message_ids"))
                not_submitted = (
                    operation == "execute" and not self.submission_started and not durable
                )
                rejected = (
                    operation == "execute"
                    and bool(getattr(exc, "confirmed_rejected", False))
                    and not durable
                )
                result = {
                    **receipt,
                    **exception_details(exc),
                    "status": "failed_known" if not_submitted or rejected else "unknown",
                    "verified": False,
                    "reason": code,
                    "failure_class": kind,
                    "confirmed_not_submitted": not_submitted,
                    "confirmed_rejected": rejected,
                    **self.diagnostics(),
                }
                if block:
                    result["account_block_reason"] = block
                    # Generate once at the actual detection boundary; native
                    # checkpoint and Engine then carry and deduplicate this ID.
                    result["account_block_event_id"] = uuid.uuid4().hex
                if kind == "page_anomaly" and operation == "execute":
                    result["browser_page_anomaly"] = True
                if kind == "rate_limited":
                    result.update(rate_limited=True, retry_after_seconds=3600)
                if operation == "health":
                    result.update(healthy=False, service_ready=False, identity_verified=False)
                elif operation == "preflight":
                    result["allowed"] = False
                if operation == "execute" or block:
                    self.read_guard_pending = bool(block)
                    checkpoint(result)
                return result
            exc.execution_step = self.execution_step
            exc.submission_started = self.submission_started
            if isinstance(exc, BackendError) and exc.safe_code == "BrowserRateLimited":
                return {
                    "status": "unknown",
                    "verified": False,
                    "rate_limited": True,
                    "retry_after_seconds": 3600,
                    "reason": "BrowserRateLimited",
                    **self.diagnostics(),
                }
            if (
                operation == "execute"
                and payload.get("payload", {}).get("action") == "post"
                and not self.submission_started
            ):
                return {
                    "status": "failed_known",
                    "verified": False,
                    "reason": getattr(exc, "safe_code", type(exc).__name__),
                    **self.diagnostics(),
                }
            raise

    def _run(self, operation, payload, checkpoint, authorize):
        self.step("account_state_check")
        self.check_state()
        self.step("home_navigation")
        read_timeout = (
            45000
            if operation in {"health", "preflight"}
            or (
                self.platform == "x"
                and operation == "discover"
                and payload.get("high_frequency") is True
                and payload.get("read_only") is True
            )
            or (operation == "execute" and payload.get("payload", {}).get("action") == "post")
            else 15000
        )
        self.navigation_timeout = read_timeout
        self.navigate_home()
        self.step("identity_check")
        if self.platform == "x" and operation == "execute":
            self.check_send_identity(timeout=read_timeout)
        else:
            self.check_identity(timeout=read_timeout)
        if operation == "health":
            from ..models import CAPABILITIES

            return {
                "healthy": True,
                "service_ready": True,
                "identity_verified": True,
                "account_identity": self.settings["identity"],
                "reason": "account_read_verified",
                "permissions": sorted(CAPABILITIES[self.platform]),
            }
        if operation == "preflight":
            if self.platform == "x" and payload.get("inspect_reply_only") is True:
                return self.inspect_reply_only(payload["payload"])
            return {"allowed": True}
        if operation == "discover":
            if payload.get("high_frequency"):
                if self.platform != "x" or payload.get("read_only") is not True:
                    raise BackendError("BrowserHighFrequencyReadOnlyRequired")
                return self.hf_discover(payload)
            return self.discover(payload["policy"])
        if operation == "verify":
            return self.verify(payload)
        if operation != "execute":
            raise BackendError("UnsupportedBrowserOperation")
        return (self.reddit_execute if self.platform == "reddit" else self.x_execute)(
            payload, checkpoint, authorize
        )

    def navigate_home(self):
        response = navigate_home(
            self.page,
            self.platform,
            timeout=self.read_timeout(getattr(self, "navigation_timeout", 15000)),
        )
        self.check_state()
        return response

    def discover(self, policy):
        records = {}
        maximum = policy["max_candidates"]
        for query in dict.fromkeys(policy["queries"]):
            if self.platform == "reddit":
                response = self.context.request.get(
                    HOME["reddit"]
                    + "/search.json?q="
                    + quote(query)
                    + f"&limit={maximum}&type=link"
                )
                check_response(response)
                if not response.ok:
                    raise BackendError("RedditSearchUnavailable")
                for wrapper in response.json().get("data", {}).get("children", []):
                    row = wrapper["data"]
                    if row.get("over_18"):
                        continue
                    text = row.get("selftext", "")
                    language, confidence = language_evidence(row.get("title", "") + " " + text)
                    target = HOME["reddit"] + row["permalink"]
                    records[target] = {
                        "target": target,
                        "title": row.get("title", ""),
                        "text": text,
                        "language": language,
                        "confidence": confidence,
                        "activity": row.get("num_comments", 0),
                        "is_public": True,
                    }
            else:
                self.navigate_x(HOME["x"] + "/search?q=" + quote(query) + "&src=typed_query&f=live")
                parsed = urlparse(self.page.url)
                if (
                    parsed.scheme != "https"
                    or parsed.hostname not in {"x.com", "www.x.com"}
                    or parsed.path != "/search"
                ):
                    raise BackendError("BrowserSearchUnavailable")
                articles = self.page.locator('[data-testid="primaryColumn"] [data-testid="tweet"]')
                if not self.wait_read_results(articles.first):
                    break
                for index in range(min(articles.count(), maximum)):
                    article = articles.nth(index)
                    links = article.locator('a[href*="/status/"]').filter(
                        has=self.page.locator("time")
                    )
                    if links.count() != 1:
                        continue
                    path = links.first.get_attribute("href")
                    if not re.fullmatch(r"/[A-Za-z0-9_]+/status/\d+", path or ""):
                        continue
                    text = article.get_by_test_id("tweetText").first.inner_text()
                    language, confidence = language_evidence(text)
                    target = HOME["x"] + path
                    records[target] = {
                        "target": target,
                        "text": text,
                        "language": language,
                        "confidence": confidence,
                        "activity": 0,
                        "is_public": True,
                    }
            if len(records) >= maximum:
                break
        return {
            "candidates": list(records.values())[:maximum],
            "source_note": "浏览器公开搜索；无法证明语言、活跃度或置信度时保守拒绝",
        }

    def hf_discover(self, payload):
        """Observe the visible live results only; never claim complete time coverage."""
        if payload.get("grok_action"):
            if payload["grok_action"] in {"new", "read"}:
                from ..grok_supplement import observe

                return observe(self, payload)
            from ..grok_session import observe

            return observe(self, payload)
        if payload.get("cursor"):
            raise BackendError("BrowserSearchCursorUnavailable")
        if payload.get("context_target"):
            return self.hf_context(payload)
        if payload.get("timeline_for_you") is True:
            return self.hf_for_you(payload)
        query = payload["query"]
        self.step("search_navigation")
        self.navigate_x(HOME["x"] + "/search?q=" + quote(query) + "&src=typed_query&f=live")
        parsed = urlparse(self.page.url)
        if (
            parsed.scheme != "https"
            or parsed.hostname not in {"x.com", "www.x.com"}
            or parsed.path != "/search"
        ):
            raise BackendError("BrowserSearchUnavailable")
        # Search results belong to the primary column. Other visible tweets can
        # appear in side panels and must not be admitted as query matches.
        articles = self.page.locator('[data-testid="primaryColumn"] [data-testid="tweet"]')
        self.step("search_results")
        if not self.wait_read_results(articles.first, cap=45000):
            return {
                "candidates": [],
                "next_cursor": None,
                "coverage_complete": False,
                "reason": "browser_results_not_observable",
                "search_diagnostics": x_empty_search_diagnostics(self.page),
            }
        observed = {}
        rounds, stagnant = 0, 0
        stop_reason = "scroll_limit"
        for scan_round in range(5):
            rounds += 1
            before = len(observed)
            for index in range(min(articles.count(), 100)):
                article = articles.nth(index)
                links = article.locator('a[href*="/status/"]').filter(has=self.page.locator("time"))
                if links.count() != 1:
                    continue
                path = links.first.get_attribute("href") or ""
                match = re.fullmatch(r"/([A-Za-z0-9_]+)/status/(\d+)(?:/history)?", path)
                texts = article.get_by_test_id("tweetText")
                times = links.first.locator("time")
                if not match or texts.count() != 1 or times.count() != 1:
                    continue
                when = times.first.get_attribute("datetime")
                if not when:
                    continue
                try:
                    at = epoch(when)
                except ValueError:
                    continue
                if not payload["lower_at"] <= at <= payload["upper_at"]:
                    continue
                content = texts.first.inner_text()
                if not content.strip():
                    continue
                language, _ = language_evidence(content)
                observed[match[2]] = {
                    "id": match[2],
                    "url": HOME["x"] + "/i/web/status/" + match[2],
                    "text": content,
                    "author_id": "@" + match[1],
                    "source_event_at": at,
                    "context_status": "missing",
                    "context": "",
                    "language": language,
                    "query_visible_text": article.inner_text()[:2000],
                }
            if len(observed) >= 100:
                stop_reason = "result_limit"
                break
            stagnant = stagnant + 1 if len(observed) == before else 0
            if stagnant >= 2:
                stop_reason = "no_new_visible_items"
                break
            if scan_round < 4:
                if getattr(self, "read_scan", None):
                    self.read_scan.check()
                self.check_state()
                self.page.mouse.wheel(0, 1100)
                self.page.wait_for_timeout(700)
        self.check_state()
        if getattr(self, "read_scan", None):
            self.read_scan.check()
        return {
            "candidates": list(observed.values())[:100],
            "next_cursor": None,
            "coverage_complete": False,
            "reason": "browser_window_not_exhaustive",
            "scan_rounds": rounds,
            "scan_stop_reason": stop_reason,
        }

    def hf_for_you(self, payload):
        """Read seven visible home-feed pages on the registered X account only."""
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        if self.platform != "x" or payload.get("read_only") is not True:
            raise BackendError("BrowserHighFrequencyReadOnlyRequired")
        self.step("timeline_navigation")
        self.navigate_x(HOME["x"] + "/home", read_cap=30000)
        actual = urlparse(self.page.url)
        if (
            actual.scheme != "https"
            or actual.hostname not in {"x.com", "www.x.com"}
            or actual.path not in {"/", "/home"}
        ):
            raise BackendError("BrowserTimelineUnavailable")
        tab = self.page.get_by_role(
            "tab", name=re.compile(r"^(?:For you|为你推荐|為你推薦|推荐|推薦)$", re.I)
        )
        if tab.count() == 0:
            try:
                tab.first.wait_for(state="visible", timeout=self.read_timeout(10000))
            except PlaywrightTimeoutError:
                pass
        if tab.count() != 1 or not tab.is_visible():
            return {
                "candidates": [],
                "reason": "for_you_tab_unobservable",
                "coverage_complete": False,
                "scan_rounds": 0,
                "timeline_diagnostics": x_home_feed_diagnostics(self.page),
            }
        if tab.get_attribute("aria-selected") != "true":
            self.check_state()
            tab.click(timeout=self.read_timeout(3000))
            if tab.get_attribute("aria-selected") != "true":
                return {
                    "candidates": [],
                    "reason": "for_you_tab_not_selected",
                    "coverage_complete": False,
                    "scan_rounds": 0,
                }
        articles = self.page.locator('[data-testid="primaryColumn"] article, main article')
        self.step("timeline_results")
        if not self.wait_read_results(articles.first, cap=45000):
            return {
                "candidates": [],
                "reason": "for_you_results_unobservable",
                "coverage_complete": False,
                "scan_rounds": 0,
            }
        observed = {}
        for scan_round in range(7):
            self.check_state()
            if getattr(self, "read_scan", None):
                self.read_scan.check()
            if not tab.is_visible() or tab.get_attribute("aria-selected") != "true":
                return {
                    "candidates": [],
                    "reason": "for_you_tab_not_selected",
                    "coverage_complete": False,
                    "scan_rounds": scan_round,
                }
            if hasattr(articles, "evaluate_all"):
                from ..x_visible_thread import feed_rows

                posts = feed_rows(articles)
            else:
                posts = (
                    x_modern_context_post(articles.nth(i))
                    for i in range(min(articles.count(), 100))
                    if articles.nth(i).is_visible()
                )
            for post in posts:
                if (
                    not post
                    or not payload["lower_at"] <= post["source_event_at"] <= payload["upper_at"]
                ):
                    continue
                post["lead_source"] = "for_you"
                post["feed_observed_round"] = scan_round + 1
                observed[post["id"]] = post
            if scan_round < 6:
                self.page.mouse.wheel(0, 1100)
                self.page.wait_for_timeout(self.read_timeout(700))
        self.check_state()
        return {
            "candidates": list(observed.values())[:100],
            "next_cursor": None,
            "reason": "for_you_seven_pages_observed",
            "coverage_complete": False,
            "scan_rounds": 7,
            "lead_source": "for_you",
        }

    def x_select_latest_replies(self, article):
        """Use only the exact post's native read ordering menu."""
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        sort = article.get_by_role("button", name=X_SORT_OPTIONS).and_(
            article.locator('[aria-haspopup="menu"][aria-label]')
        )
        if (
            sort.count() != 1
            or not sort.is_visible()
            or not sort.is_enabled()
            or sort.locator(
                'xpath=ancestor::form | ancestor::a | ancestor::*[@data-testid="quoteTweet"]'
            ).count()
        ):
            return "unavailable"
        latest = re.compile("^" + X_LATEST + "$", re.I)
        label = sort.get_attribute("aria-label", timeout=self.read_timeout(1200)) or ""
        if X_SORT_LATEST.fullmatch(label):
            return "latest"
        if (
            not re.fullmatch(X_SORT_PREFIX + X_RELEVANT, label, re.I)
            or self.page.get_by_role("menu").count()
        ):
            return "unavailable"
        self.check_state()
        try:
            sort.click(timeout=self.read_timeout(1200))
            opened = sort.and_(article.locator('[aria-expanded="true"]'))
            opened.wait_for(state="visible", timeout=self.read_timeout(1200))
            menu = self.page.get_by_role("menu")
            if menu.count() != 1 or not menu.is_visible():
                return "unavailable"
            option = menu.get_by_role("menuitem", name=latest).or_(
                menu.get_by_role("menuitemradio", name=latest)
            )
            if (
                option.count() != 1
                or not option.is_visible()
                or not option.is_enabled()
                or option.locator("xpath=ancestor::form | ancestor::a").count()
                or option.get_attribute("href") is not None
            ):
                return "unavailable"
            self.check_state()
            option.click(timeout=self.read_timeout(1200))
            article.get_by_role("button", name=X_SORT_LATEST).wait_for(
                state="visible", timeout=self.read_timeout(1200)
            )
        except PlaywrightTimeoutError:
            return "unavailable"
        return "latest"

    def x_modern_thread_snapshot(self, conversation, target, expected_author):
        bounds = x_modern_thread_bounds(conversation)
        articles = conversation.locator("article")
        parsed = [
            (index, x_modern_context_post(articles.nth(index))) for index in bounds["indices"]
        ]
        exact = [(index, post) for index, post in parsed if post and post["id"] == target]
        if len(exact) != 1 or (
            expected_author and exact[0][1]["author_id"].lstrip("@").casefold() != expected_author
        ):
            return None
        target_index = exact[0][0]
        after = [post for index, post in parsed if index > target_index]
        reply_ids = {post["id"] for post in after if post}
        visible_replies = len(reply_ids)
        unparsed = sum(post is None for post in after)
        diagnostics = {
            "thread_articles": len(bounds["indices"]),
            "recommendation_articles": bounds["recommendation_articles"],
            "visible_replies": visible_replies,
            "unparsed_reply_cards": unparsed,
            "loading_visible": bounds["loading_visible"],
            "scan_limited": bounds["limited"],
        }
        target_article = articles.nth(target_index)
        reported = x_visible_reply_count(target_article)
        if reported is not None:
            diagnostics["reported_reply_count"] = reported
        if (
            unparsed
            or bounds["loading_visible"]
            or bounds["limited"]
            or (reported is not None and visible_replies < reported)
        ):
            visibility = "partial_replies" if visible_replies else "replies_unavailable"
        elif visible_replies:
            visibility = "replies_visible"
        elif reported == 0:
            visibility = "zero_replies_reported"
        else:
            visibility = "no_reply_evidence"
        diagnostics["reply_visibility"] = visibility

        posts = [post for _, post in parsed if post]
        idx = next(i for i, post in enumerate(posts) if post["id"] == target)
        return target_article, posts[max(0, idx - 3) : idx + 5], diagnostics

    def x_read_modern_thread(self, conversation, target, expected_author):
        self.page.wait_for_timeout(self.read_timeout(1500))
        self.check_state()
        snapshot = self.x_modern_thread_snapshot(conversation, target, expected_author)
        if snapshot is None:
            return None
        article, _, first = snapshot
        latest_sort = "not_needed"
        if (
            first.get("reported_reply_count", 0)
            or first["visible_replies"]
            or first["loading_visible"]
        ):
            latest_sort = self.x_select_latest_replies(article)
            # Sorting or bringing the native control into view can load more cards.
            self.page.wait_for_timeout(self.read_timeout(750))
            self.check_state()
            snapshot = self.x_modern_thread_snapshot(conversation, target, expected_author)
            if snapshot is None:
                return None
        article, posts, diagnostics = snapshot
        if latest_sort == "latest":
            latest_label = X_SORT_LATEST
            control = article.get_by_role("button", name=latest_label)
            if control.count() != 1 or not control.is_visible():
                latest_sort = "unavailable"
        diagnostics["latest_sort"] = latest_sort
        return posts, diagnostics

    def hf_context(self, payload):
        target = str(payload.get("context_target", ""))
        if not re.fullmatch(r"[0-9]{1,25}", target):
            raise BackendError("InvalidXContextTarget")
        url = x_reply_navigation_target(
            HOME["x"] + "/i/web/status/" + target, payload.get("context_author")
        )
        self.step("context_navigation")
        # Identity controls can render before the initial home document commits all
        # of its markup. Do not cancel a monitored primary load by navigating early.
        self.page.wait_for_load_state("domcontentloaded", timeout=self.read_timeout(15000))
        self.check_state()
        self.navigate_x(url, read_cap=30000)
        route = re.compile(r"/(?:[A-Za-z0-9_]+/status|i/web/status)/" + target)

        def on_target_route():
            actual = urlparse(self.page.url)
            return (
                actual.scheme == "https"
                and actual.hostname in {"x.com", "www.x.com"}
                and bool(route.fullmatch(actual.path))
            )

        if not on_target_route():
            return {
                "candidates": [],
                "reason": "context_target_unobservable",
                "coverage_complete": False,
            }
        # Both interfaces render the target asynchronously. Do not mistake the
        # server-rendered heading or an unrelated recommendation for the post.
        target_link = self.page.locator(
            f'a[href$="/status/{target}"], a[href$="/status/{target}/history"]'
        )
        any_target = self.page.locator('[data-testid="tweet"], main article').filter(
            has=target_link
        )
        self.step("context_results")
        if not self.wait_read_results(
            any_target.first, cap=15000 if payload.get("context_author") else 45000
        ):
            self.check_state()
            check_status(self.page)
            scan = getattr(self, "read_scan", None)
            if scan:
                scan.check()
            # A stale handle can fail to resolve. One bounded ID-only navigation
            # in the same signed-in reader. Never bypass restrictions or switch accounts.
            fallback = HOME["x"] + "/i/web/status/" + target
            if (
                not on_target_route()
                or not payload.get("context_author")
                or url == fallback
                or self.read_timeout(20000) < 15000
                or self.page.locator(
                    '[data-testid="emptyState"], [data-testid="error-detail"], [data-testid="loginButton"]'
                ).count()
                or self.page.get_by_text(
                    re.compile(
                        r"protected posts|account suspended|post is unavailable|rate limit|确认你的身份|已封禁|受保护的帖子",
                        re.I,
                    )
                ).count()
            ):
                return {
                    "candidates": [],
                    "reason": "context_target_unobservable",
                    "coverage_complete": False,
                }
            self.step("context_permalink_retry")
            self.navigate_x(fallback, read_cap=14000)
            if not on_target_route() or not self.wait_read_results(any_target.first, cap=11500):
                return {
                    "candidates": [],
                    "reason": "context_target_unobservable",
                    "coverage_complete": False,
                }
        if not self.page.locator('[data-testid="primaryColumn"] [data-testid="tweet"]').count():
            conversation = self.page.locator("main section").filter(
                has=self.page.get_by_role(
                    "heading", name=re.compile(r"^(Conversation|对话|對話|会话|討論串)$", re.I)
                )
            )
            if conversation.count() != 1:
                return {
                    "candidates": [],
                    "reason": "context_layout_unrecognized",
                    "coverage_complete": False,
                }
            expected_author = (payload.get("context_author") or "").lstrip("@").casefold()
            snapshot = self.x_read_modern_thread(conversation, target, expected_author)
            self.check_state()
            if snapshot is None or not on_target_route():
                return {
                    "candidates": [],
                    "reason": "context_target_unobservable",
                    "coverage_complete": False,
                }
            posts, diagnostics = snapshot
            from ..x_visible_thread import scope, visible_edges

            facts = {}
            scope(
                posts,
                target,
                visible_edges(getattr(self, "read_scan", None), {p["id"] for p in posts}, facts),
                diagnostics,
                dict(
                    incomplete=bool(diagnostics.get("unparsed_reply_cards")),
                    busy=diagnostics.get("loading_visible"),
                ),
                facts,
            )
            reason = (
                "context_replies_unobservable"
                if diagnostics["reply_visibility"] == "replies_unavailable"
                else "context_review_required"
            )
            return {
                "candidates": posts,
                "reason": reason,
                "context_target": target,
                "coverage_complete": False,
                "context_layout_diagnostics": diagnostics,
            }
        articles = self.page.locator('[data-testid="primaryColumn"] [data-testid="tweet"]')
        timestamp = self.page.locator(
            f'a[href$="/status/{target}"] time:not([data-testid="quoteTweet"] time), '
            f'a[href$="/status/{target}/history"] time:not([data-testid="quoteTweet"] time)'
        )
        # Resolve only outer posts; a timestamp inside a quote cannot bind its enclosing card.
        exact_post = articles.filter(has=timestamp)
        self.step("context_results")
        if not self.wait_read_results(exact_post.first, cap=120000):
            if getattr(self, "read_scan", None):
                self.read_scan.check()
            return {"candidates": [], "reason": "context_unobservable", "coverage_complete": False}
        # Bind diagnostics while the exact target is still mounted. Subsequent
        # scrolls can virtualize it; nearby cards remain unverified observations.
        from ..x_visible_thread import BOUNDS, TWEET_TEXT, scope, visible_edges

        if exact_post.count() != 1:
            # Duplicated animated cards can briefly coexist during navigation.
            self.page.wait_for_timeout(self.read_timeout(550))
            self.check_state()
            if not on_target_route() or exact_post.count() != 1:
                return {
                    "candidates": [],
                    "reason": "context_target_unobservable",
                    "coverage_complete": False,
                }
        diagnostics = x_legacy_reply_evidence(exact_post.first)
        diagnostics["latest_sort"] = self.x_select_latest_replies(exact_post.first)
        self.page.wait_for_timeout(self.read_timeout(1150))
        evidence = {}
        mounted = set()
        observed = {}
        settled_empty = advances = 0
        stalled = False
        target_seen = False

        # Keep the proven, exact permalink reader independent from the
        # recommendation / ad boundary heuristic. Never borrow adjacent text.
        def recover_exact():
            if exact_post.count() != 1 or not on_target_route():
                return
            article = exact_post.first
            links = article.locator('a[href*="/status/"]:not([data-testid="quoteTweet"] a)').filter(
                has=self.page.locator("time")
            )
            texts = article.locator(
                '[data-testid="tweetText"]:not([data-testid="quoteTweet"] [data-testid="tweetText"])'
            )
            if links.count() != 1 or texts.count() > 1:
                return
            match = re.fullmatch(
                r"/([A-Za-z0-9_]+)/status/(\d+)(?:/history)?",
                links.first.get_attribute("href") or "",
            )
            if not match or match[2] != target:
                return
            when = links.first.locator("time").first.get_attribute("datetime")
            if not when:
                return
            body = texts.first.evaluate(TWEET_TEXT) if texts.count() else ""
            capture(
                {
                    "after": [],
                    "rows": [
                        dict(
                            id=target,
                            author=match[1],
                            text=body,
                            when=when,
                            context=article.inner_text()[:2000],
                        )
                    ],
                }
            )

        def capture(bounds):
            nonlocal target_seen
            if not bounds:
                return
            mounted.update(k for k in bounds["after"] if k)
            for row in bounds.get("rows", ()):
                key, body = row["id"], row["text"]
                if not re.fullmatch(r"[0-9]{1,25}", key):
                    continue
                try:
                    at = epoch(row["when"])
                except (TypeError, ValueError):
                    continue
                if key == target:
                    target_seen = True
                if not body.strip() and observed.get(key, {}).get("text"):
                    continue
                if key == target or len(observed) < 100 or key in observed:
                    observed[key] = dict(
                        id=key,
                        url=HOME["x"] + "/i/web/status/" + key,
                        author_id="@" + row["author"],
                        text=body,
                        source_event_at=at,
                        query_visible_text=row["context"],
                        context_status="missing",
                        context="",
                    )
                    if not body.strip():
                        observed[key]["media_only"] = True

        def observe():
            self.check_state()
            if getattr(self, "read_scan", None):
                self.read_scan.check()
            if not on_target_route():
                return None
            frame = self.page.evaluate(BOUNDS, target)
            capture(frame)
            return frame

        recover_exact()
        for scan_round in range(4):
            bounds = observe()
            if not on_target_route():
                return {
                    "candidates": [],
                    "reason": "context_target_unobservable",
                    "coverage_complete": False,
                }
            if not bounds:
                # Once virtualization removes the root we cannot bind more
                # cards to the current discussion. Keep the last exact view.
                if target_seen and evidence:
                    break
                self.page.wait_for_timeout(self.read_timeout(500))
                continue
            for _ in range(3):
                # IDs and timestamps may precede the content of a lazy card.
                # Re-read it in place before the timeline virtualizes it away.
                hydrating = any(k and k not in observed for k in bounds.get("after", ()))
                if not (bounds["busy"] or bounds["incomplete"] or hydrating):
                    break
                self.page.wait_for_timeout(self.read_timeout(450))
                settled = observe()
                if not settled:
                    bounds = {**bounds, "incomplete": True}
                    break
                bounds = settled
            if (
                bounds["collapsed"]
                and not bounds["busy"]
                and bounds["eligible_controls"]
                and not stalled
                and advances < 3
                and on_target_route()
            ):
                before = set(mounted)
                verified = []
                if bounds["eligible_controls"] > 1 and target in observed:
                    facts, conflicts, probe = {}, set(), {}
                    parents = visible_edges(
                        getattr(self, "read_scan", None), set(observed) | mounted, facts, conflicts
                    )
                    scope(
                        [dict(r) for r in observed.values()],
                        target,
                        parents,
                        probe,
                        bounds,
                        facts,
                        conflicts,
                    )
                    if not probe.get("conversation_conflict"):
                        verified = [target, *probe.get("visible_reply_ids", ())]
                if self.page.evaluate(
                    BOUNDS, {"target": target, "advance": True, "verified": verified}
                ):
                    advances += 1
                    stalled = True
                    for _ in range(8):
                        self.page.wait_for_timeout(self.read_timeout(400))
                        updated = observe()
                        if not updated:
                            break
                        bounds = updated
                        if not bounds["busy"] and (mounted - before).intersection(observed):
                            stalled = False
                            break
            # Let late reply rows settle while the root is still mounted. A positive
            # counter alone is never evidence that the reply text has been read.
            if (
                scan_round == 0
                and not mounted
                and diagnostics.get("reported_reply_count")
                and not bounds["collapsed"]
                and not bounds.get("recommendation_articles")
            ):
                for _ in range(3):
                    self.page.wait_for_timeout(self.read_timeout(550))
                    later = observe()
                    if not later:
                        break
                    bounds = later
                    if mounted or bounds["collapsed"]:
                        break
            if (
                not mounted
                and not bounds["busy"]
                and not bounds["incomplete"]
                and not bounds["collapsed"]
            ):
                settled_empty += 1
            else:
                settled_empty = 0
            evidence = {
                **bounds,
                "after": sorted(mounted),
                "stable_empty": settled_empty >= 2,
                "collapsed": bool(bounds["collapsed"] or stalled),
            }
            if (
                settled_empty >= 2
                and evidence.get("empty_boundary")
                and diagnostics.get("reported_reply_count") == 0
                and not evidence.get("collapsed")
            ):
                break
            if scan_round < 3:
                self.page.mouse.wheel(0, 570)
                self.page.wait_for_timeout(self.read_timeout(950))
        if not target_seen:
            return {
                "candidates": [],
                "reason": "context_target_unobservable",
                "coverage_complete": False,
            }
        if not evidence:
            evidence = dict(after=[], incomplete=True)
        if not observed[target]["text"].strip():
            return {
                "candidates": [],
                "reason": "XCaptionUnavailable",
                "coverage_complete": False,
                "read_state": "partial",
                "observed_target_id": target,
                "observed_author": observed[target]["author_id"],
                "source_event_at": observed[target]["source_event_at"],
                "context_layout_diagnostics": diagnostics,
            }
        self.check_state()
        if not on_target_route():
            return {
                "candidates": [],
                "reason": "context_target_unobservable",
                "coverage_complete": False,
            }
        posts = list(observed.values())
        idx = next(i for i, post in enumerate(posts) if post["id"] == target)
        # Cards can include recommendations or unrelated threads. Do not infer
        # a parent relationship or complete history from their screen position.
        for field in (
            "eligible_controls",
            "unknown_controls",
            "ambiguous_cards",
            "filtered_promotions",
        ):
            diagnostics[field] = evidence.get(field, 0)
        diagnostics.update(
            layout="legacy",
            nearby_cards=len(posts),
            expansion_attempts=advances,
            expansion_stalled=stalled,
            recommendation_articles=evidence.get("recommendation_articles", 0),
        )
        facts = {}
        conflicts = set()
        parents = visible_edges(
            getattr(self, "read_scan", None), set(observed) | mounted, facts, conflicts
        )
        scope(posts, target, parents, diagnostics, evidence, facts, conflicts)
        self.check_state()
        return {
            "candidates": posts[max(0, idx - 3) :],
            "reason": "context_review_required",
            "context_target": target,
            "coverage_complete": False,
            "context_layout_diagnostics": diagnostics,
        }

    def reddit_execute(self, payload, checkpoint, authorize):
        item = payload["payload"]
        page = self.page
        if item["action"] == "post":
            subreddit = item["target"].removeprefix("r/")
            if not re.fullmatch(r"[A-Za-z0-9_]{2,21}", subreddit):
                raise BackendError("InvalidSubreddit")
            check_response(page.goto(HOME["reddit"] + f"/r/{subreddit}/submit"))
            title = page.locator(
                'textarea[name="title"], input[name="title"], textarea[placeholder="Title"]'
            )
            visible_one(title).fill(item["title"])
            body = page.locator(
                'div[contenteditable="true"][role="textbox"], textarea[name="text"]'
            )
            visible_one(body).fill(item["text"])
            button = visible_one(page.get_by_role("button", name="Post", exact=True))
            self.check_identity()
            authorize()
            button.click()
            page.wait_for_url(
                re.compile(r"https://www\.reddit\.com/r/[^/]+/comments/[a-z0-9]+/.*"), timeout=25000
            )
            url = page.url.split("?")[0]
        elif item["action"] == "reply":
            parsed = urlparse(item["target"])
            if parsed.hostname not in {"www.reddit.com", "reddit.com"} or parsed.scheme != "https":
                raise BackendError("InvalidRedditTarget")
            check_response(page.goto(item["target"]))
            path_parts = parsed.path.strip("/").split("/")
            comment_id = path_parts[5] if len(path_parts) > 5 else None
            if comment_id:
                target = page.locator(f'shreddit-comment[thingid="t1_{comment_id}"]')
                visible_one(target.get_by_role("button", name="Reply", exact=True)).click()
                scope = target
            else:
                scope = page.locator("shreddit-comment-composer")
                if scope.count() != 1:
                    raise BackendError("RedditCommentComposerUnavailable")
            visible_one(scope.locator('div[contenteditable="true"], textarea')).fill(item["text"])
            button = visible_one(scope.get_by_role("button", name="Comment", exact=True))
            self.check_identity()
            authorize()
            with page.expect_response(
                lambda r: r.request.method == "POST" and "/api/comment" in r.url, timeout=25000
            ) as accepted:
                button.click()
            result = (
                check_response(accepted.value)
                .json()
                .get("json", {})
                .get("data", {})
                .get("things", [])
            )
            if len(result) != 1 or result[0].get("kind") != "t1":
                raise BackendError("RedditCommentReceiptUnavailable")
            data = result[0]["data"]
            expected_parent = "t1_" + comment_id if comment_id else "t3_" + path_parts[3]
            if data.get("parent_id") != expected_parent:
                raise BackendError("RedditReplyTargetMismatch")
            permalink = data.get("permalink")
            if not permalink or not permalink.startswith("/r/"):
                raise BackendError("RedditCommentReceiptUnavailable")
            url = HOME["reddit"] + permalink
        else:
            raise BackendError("UnsupportedRedditAction")
        result = {"status": "unknown", "verified": False, "external_reference": url}
        checkpoint(result)
        return self.verify({**payload, "receipt": result})

    def tweet(self, url, *, timeout=15000):
        status_id = urlparse(url).path.rstrip("/").split("/")[-1]
        if not status_id.isdigit():
            raise BackendError("InvalidXTarget")
        articles = self.page.get_by_test_id("tweet")
        legacy = articles.filter(
            has=self.page.locator(
                f'a[href$="/status/{status_id}"] time, a[href$="/status/{status_id}/history"] time'
            )
        )
        modern = self.page.locator('main article:not([data-testid="tweet"])').filter(
            has=self.page.locator(f'a[href$="/status/{status_id}"]')
        )
        article = legacy.or_(modern)
        article.first.wait_for(timeout=timeout)
        return visible_one(article)

    def reply_target(self, url):
        """One guarded read-only reload for a target that has not rendered yet."""
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        response_error = None

        def observed(response):
            nonlocal response_error
            parsed = urlparse(response.url)
            if (
                parsed.hostname
                in {"x.com", "www.x.com", "api.x.com", "twitter.com", "api.twitter.com"}
                and "TweetDetail" in parsed.path
                and response.status in {401, 403, 429}
            ):
                response_error = x_response_error({}, response.status)

        def guard():
            if self.submission_started:
                raise BackendError("ReplyPreparationAfterSubmissionBlocked")
            if response_error:
                raise response_error
            self.check_state()
            check_status(self.page)

        self.page.on("response", observed)
        try:
            for attempt in range(2):
                guard()
                self.step("target_navigation" if attempt == 0 else "target_reload")
                self.navigate_x(url)
                self.step("target_lookup" if attempt == 0 else "target_lookup_retry")
                deadline = time.monotonic() + X_REPLY_TARGET_WAIT_MS / 1000
                while time.monotonic() < deadline:
                    guard()
                    try:
                        article = self.tweet(
                            url, timeout=max(1, min(250, (deadline - time.monotonic()) * 1000))
                        )
                        guard()
                        return article
                    except PlaywrightTimeoutError:
                        pass
                guard()
            raise BackendError("BrowserReplyTargetTimeout")
        finally:
            self.page.remove_listener("response", observed)

    def ready_reply_editor(self, target=None):
        """Recover focus once before typing; never replay partial input."""
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        for attempt in range(2):
            if self.submission_started:
                raise BackendError("ReplyPreparationAfterSubmissionBlocked")
            self.step("reply_editor_ready")
            self.check_state()
            check_status(self.page)
            editor, submit, composer = stable_x_reply_controls(self.page, target)
            deadline = time.monotonic() + X_REPLY_EDITOR_READY_MS / 1000
            while not editor.evaluate(
                "e => (e.isContentEditable || (e.tagName === 'TEXTAREA' && !e.readOnly && !e.disabled)) && e.getAttribute('aria-readonly') !== 'true'"
            ):
                self.check_state()
                check_status(self.page)
                if time.monotonic() >= deadline:
                    raise BackendError("BrowserReplyEditorNotReady")
                self.page.wait_for_timeout(100)
            self.step("reply_editor_focus")
            try:
                editor.click(timeout=X_REPLY_EDITOR_FOCUS_MS)
            except PlaywrightTimeoutError:
                self.check_state()
                check_status(self.page)
                if attempt == 0:
                    continue
                raise
            current, submit, composer = stable_x_reply_controls(self.page, target)
            handle = editor.element_handle()
            same = handle and current.evaluate("(e, previous) => e === previous", handle)
            focused = same and current.evaluate(
                "e => e === document.activeElement || e.contains(document.activeElement)"
            )
            if focused:
                return current, submit, composer
            if attempt:
                raise BackendError("BrowserReplyEditorFocusLost")
        raise BackendError("BrowserReplyEditorFocusLost")

    def open_reply_editor(self, article, navigation_target):
        page = self.page
        self.step("reply_control")
        # The verified post can already contain its only reply editor even
        # when the action button never becomes clickable. Use the same
        # target-bound resolver, never a page-wide fallback or a modal.
        inline = (
            'textarea[aria-label="Post your reply"]:visible,[data-testid="tweetTextarea_0"]:visible'
        )
        own = article.locator(inline)

        def mounted_target():
            if not (
                own.count() == 1
                and page.locator(inline).count() == 1
                and not page.locator('[role="dialog"]:visible,[aria-modal="true"]:visible').count()
                and own.evaluate(
                    '(e,a)=>e.closest("article,[data-testid=tweet]")===a', article.element_handle()
                )
            ):
                return None
            current, button, container = stable_x_reply_controls(page, navigation_target)
            if (
                current.evaluate("(e,n)=>e===n", own.element_handle())
                and not x_editor_text(current).strip()
                and (
                    container is not page
                    or button.evaluate('(b,a)=>b.closest("article")===a', article.element_handle())
                )
            ):
                self.step("reply_composer")
                return current.evaluate('e=>e.tagName==="TEXTAREA"'), current, button, container

        mounted_now = mounted_target()
        if mounted_now:
            return mounted_now
        # X can render a second reply control far below the target tweet.
        # The first control belongs to the target article's action bar.
        is_modern = not article.get_by_test_id("reply").count()
        reply_control = (
            article.get_by_role("button", name=re.compile(r"^\d+ Repl(?:y|ies)\. Reply$"))
            if is_modern
            else article.get_by_test_id("reply").first
        )
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        try:
            # The article can render before its action bar. Wait for this
            # exact control once; do not retry a submission or pick another tweet.
            deadline = time.monotonic() + 15
            mounted = is_modern and x_inline_reply_mounted(page, article, activate=True)
            if not mounted:
                # Some posts hydrate the target form after the article. Wait
                # for either signal, then validate the exact form anew.
                reply_control.or_(own).first.wait_for(state="visible", timeout=15000)
                on_target = mounted_target()
                if on_target:
                    return on_target
                remaining = (deadline - time.monotonic()) * 1000
                if remaining <= 0:
                    raise BackendError("BrowserReplyControlUnavailable")
                if not is_modern or not x_inline_reply_mounted(page, article, activate=True):
                    reply_control.click(timeout=max(1, remaining))
        except PlaywrightTimeoutError:
            on_target = mounted_target()
            if on_target:
                return on_target
            raise BackendError("BrowserReplyControlUnavailable") from None
        self.step("reply_composer")
        if is_modern:
            # A modern action bar can open the legacy reply dialog.  Wait
            # for either genuine editor before trying the inline prompt;
            # never select a background editor by layout assumption alone.
            prepare_modern_x_reply_editor(page, article)
        # An inline editor can already be visible when a modal is still
        # opening. Prefer a focused editor or a visible modal before falling
        # back to a unique inline editor after a bounded wait.
        try:
            if not is_modern:
                page.wait_for_function(
                    """() => {
                      const visible=e=>!!(e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
                      return [...document.querySelectorAll('[data-testid="tweetTextarea_0"]')]
                        .some(e=>visible(e) && (e.closest('[role="dialog"]') || e.contains(document.activeElement)));
                    }""",
                    timeout=10000,
                )
        except PlaywrightTimeoutError:
            pass
        if not is_modern:
            page.locator('[data-testid="tweetTextarea_0"]:visible').first.wait_for(timeout=15000)
        editor, submit_button, composer = stable_x_reply_controls(page, navigation_target)
        return is_modern, editor, submit_button, composer

    def inspect_reply_only(self, item):
        """Normal target and editor lookup, without fill, permit or submission."""
        target = x_reply_navigation_target(item["target"], item.get("source_author_id", ""))
        article = self.reply_target(target)
        self.check_send_identity()
        sid = urlparse(target).path.rsplit("/", 1)[-1]
        links = article.locator(f'a[href$="/status/{sid}"],a[href$="/status/{sid}/history"]')
        if article.get_by_test_id("reply").count():
            links = links.filter(has=self.page.locator("time"))
        if links.count() != 1 or not verified_x_target_href(
            links.first.get_attribute("href"), target
        ):
            raise BackendError("XTargetAuthorMismatch")
        result = {"inspect_only": True, "submitted": False, "target_verified": True}
        try:
            self.open_reply_editor(article, target)
            editor, button, scope = self.ready_reply_editor(target)
            result.update(
                composer_ready=True,
                empty=not bool(x_editor_text(editor).strip()),
                layout="legacy_inline" if scope is self.page else scope.evaluate("e=>e.tagName"),
                visible_buttons=sum(b.is_visible() for b in button.all()),
            )
        except BackendError as exc:
            result.update(
                composer_ready=False,
                reason=exc.safe_code,
                diagnostic=getattr(exc, "browser_diagnostic", None),
            )
        selector = (
            'textarea[aria-label="Post your reply"]:visible,[data-testid="tweetTextarea_0"]:visible'
        )
        result["target_editors"] = article.locator(selector).count()
        result["visible_editors"] = self.page.locator(selector).count()
        result["legacy_action_count"] = article.get_by_test_id("reply").count()
        result["target_forms"] = article.locator("form:visible").count()
        result["visible_dialogs"] = self.page.locator(
            '[role="dialog"]:visible,[aria-modal="true"]:visible'
        ).count()
        result["inline_buttons"] = article.get_by_test_id("tweetButtonInline").count()
        result["target_textareas"] = article.locator(
            'textarea[aria-label="Post your reply"]:visible'
        ).count()
        return {
            "allowed": False,
            "target_verified": True,
            "reason": result.get("reason", "ReadOnlyComposerProbe"),
            "browser_diagnostic": result.get("diagnostic") or "ReadOnlyComposerProbe",
            "context_layout_diagnostics": result,
        }

    def x_execute(self, payload, checkpoint, authorize):
        item = payload["payload"]
        if item["action"] == "post":
            return self.x_original_post(payload, checkpoint, authorize)
        page = self.page
        parsed = urlparse(item["target"])
        if parsed.scheme != "https" or parsed.hostname not in {
            "x.com",
            "www.x.com",
            "twitter.com",
            "www.twitter.com",
        }:
            raise BackendError("InvalidXTarget")
        if item["action"] == "reply":
            navigation_target = x_reply_navigation_target(
                item["target"], item.get("source_author_id", "")
            )
            article = self.reply_target(navigation_target)
            if navigation_target != item["target"] or not article.get_by_test_id("reply").count():
                status_id = urlparse(navigation_target).path.rsplit("/", 1)[-1]
                anchors = article.locator(
                    f'a[href$="/status/{status_id}"], a[href$="/status/{status_id}/history"]'
                )
                if article.get_by_test_id("reply").count():
                    anchors = anchors.filter(has=self.page.locator("time"))
                if anchors.count() != 1 or not verified_x_target_href(
                    anchors.first.get_attribute("href"), navigation_target
                ):
                    raise BackendError("XTargetAuthorMismatch")
        else:
            self.step("target_navigation")
            self.navigate_x(item["target"])
            self.step("target_lookup")
            article = self.tweet(item["target"])
        self.step("identity_check")
        self.check_send_identity()
        action = item["action"]
        if action in {"like", "repost"}:
            done = "unlike" if action == "like" else "unretweet"
            if article.get_by_test_id(done).count() == 0:
                self.check_state()
                authorize()
                self.check_state()
                self.step("submit_click", True)
                visible_one(
                    article.get_by_test_id("like" if action == "like" else "retweet")
                ).click()
                if action == "repost":
                    self.check_state()
                    authorize()
                    self.check_state()
                    visible_one(page.get_by_test_id("retweetConfirm")).click()
            self.step("submission_response")
            article.get_by_test_id(done).wait_for(timeout=15000)
            result = {"status": "unknown", "verified": False, "external_reference": item["target"]}
            checkpoint(result)
            return self.verify({**payload, "receipt": result})
        if action == "reply":
            is_modern, editor, submit_button, composer = self.open_reply_editor(
                article, navigation_target
            )
        elif action == "quote":
            visible_one(article.get_by_test_id("retweet")).click()
            visible_one(page.get_by_role("menuitem", name="Quote", exact=True)).click()
            composer = visible_one(page.get_by_role("dialog"))
            submit_button = composer.get_by_test_id("tweetButton")
        else:
            raise BackendError("UnsupportedXAction")
        self.step("fill_reply")
        self.check_state()
        if action == "reply":
            editor, submit_button, composer = self.ready_reply_editor(navigation_target)
        else:
            editor = visible_one(composer.get_by_test_id("tweetTextarea_0"))
            editor.click()
        if action == "reply":
            self.step("reply_editor_select")
            self.check_state()
            draft = x_editor_text(editor)
            if (
                (draft.strip() and draft != item["text"])
                or composer.locator(
                    '[data-testid="attachments"] img, [data-testid="attachments"] video'
                ).count()
                or (
                    is_modern
                    and (
                        item["media"]
                        or x_modern_reply_has_media(composer, self.settings["identity"])
                    )
                )
            ):
                raise BackendError("XComposerNotEmpty")
            if draft != item["text"]:
                editor.press("Control+A")
                self.step("reply_editor_clear")
                self.check_state()
                editor.press("Backspace")
                self.step("reply_editor_type")
                for index, line in enumerate(item["text"].split("\n")):
                    self.check_state()
                    if index:
                        editor.press("Enter")
                    if line:
                        editor.press_sequentially(line, timeout=X_REPLY_TYPING_TIMEOUT_MS)
            self.step("reply_editor_validate")
            self.check_state()
            if x_editor_text(editor) != item["text"]:
                raise BackendError("ApprovedTextNotRetained")
        else:
            editor.press("Control+A")
            editor.press("Backspace")
            editor.press_sequentially(item["text"])
            if editor.inner_text() != item["text"]:
                raise BackendError("ApprovedTextNotRetained")
        media_editor = editor.element_handle() if action == "reply" and item["media"] else None
        if item["media"]:
            self.step("attach_media")
            composer.locator('input[type="file"]').set_input_files(
                [m["path"] for m in item["media"]]
            )
            if action == "reply":
                x_reply_media_ready(composer, len(item["media"]), X_REPLY_MEDIA_WAIT_MS)
        if action == "reply":
            # React can mount and enable the control after the final input.
            # Poll before authorization only. Rebind the exact form below.
            deadline = time.monotonic() + 4
            while True:
                self.check_state()
                visible_buttons = [b for b in submit_button.all() if b.is_visible()]
                if len(visible_buttons) > 1:
                    raise BackendError("BrowserControlNotUnambiguouslyAvailable")
                if visible_buttons and visible_buttons[0].is_enabled():
                    break
                if time.monotonic() >= deadline:
                    raise BackendError("BrowserControlNotUnambiguouslyAvailable")
                page.wait_for_timeout(150)
        self.step("submission_authorization")
        self.check_state()
        if action == "reply":
            # A modal can appear or be replaced while typing. Re-resolve the
            # unique active editor and refuse to submit if its text changed.
            current_editor, submit_button, current_composer = stable_x_reply_controls(
                page, navigation_target
            )
            if x_editor_text(current_editor) != item["text"]:
                raise BackendError("ApprovedTextNotRetained")
            if is_modern and x_modern_reply_has_media(current_composer, self.settings["identity"]):
                raise BackendError("XComposerNotEmpty")
            if item["media"]:
                current_handle = current_editor.element_handle()
                if (
                    not media_editor
                    or not current_handle
                    or not media_editor.evaluate("(a,b) => a === b", current_handle)
                ):
                    raise BackendError("BrowserReplyComposerAmbiguous")
                x_reply_media_ready(current_composer, len(item["media"]), 2000)
        authorize()
        self.check_state()
        if action == "reply":
            current_editor, submit_button, current_composer = stable_x_reply_controls(
                page, navigation_target
            )
            if x_editor_text(current_editor) != item["text"]:
                raise BackendError("ApprovedTextNotRetained")
            if is_modern and x_modern_reply_has_media(current_composer, self.settings["identity"]):
                raise BackendError("XComposerNotEmpty")
            if item["media"]:
                current_handle = current_editor.element_handle()
                if (
                    not media_editor
                    or not current_handle
                    or not media_editor.evaluate("(a,b) => a === b", current_handle)
                ):
                    raise BackendError("BrowserReplyComposerAmbiguous")
                x_reply_media_ready(current_composer, len(item["media"]), 2000)
        # Resolve the unique visible submit control before marking submission
        # started; a missing or ambiguous control must stay known-unsent.
        if action == "reply":
            submit_button = bound_submit_control(
                page, current_composer, current_editor, submit_button
            )
        else:
            submit_button = visible_one(submit_button)
        with page.expect_response(
            lambda r: r.request.method == "POST" and "/CreateTweet" in r.url, timeout=25000
        ) as accepted:
            self.step("submit_click", True)
            submission_at = time.time()
            submit_button.click()
            self.step("submission_response")
        self.step("parse_receipt")
        data = self.create_tweet_data(accepted.value)
        tweet_id = str(data.get("rest_id", ""))
        if not tweet_id.isdigit():
            raise BackendError("XTweetReceiptUnavailable")
        legacy = data.get("legacy", {})
        target_id = parsed.path.rstrip("/").split("/")[-1]
        relation = legacy.get(
            "in_reply_to_status_id_str" if action == "reply" else "quoted_status_id_str"
        )
        url = f"https://x.com/{self.settings['identity']}/status/{tweet_id}"
        result = {
            "status": "unknown",
            "verified": False,
            "external_reference": url,
            "target_verified": str(relation) == target_id,
            "submission_started": True,
        }
        if action == "reply" and str(relation).isdigit() and str(relation) != target_id:
            result["x_reply_parent_conflict"] = True
        checkpoint(result)
        self.step("receipt_saved")
        if self.response_failure:
            raise self.response_failure
        self.check_state()
        if action == "reply" and payload.get("_aurax_r73") is True:
            from ..r73_receipts import X_VISIBLE

            visible = False
            if not result.get("x_reply_parent_conflict"):
                try:
                    visible = (
                        page.evaluate(
                            X_VISIBLE,
                            {
                                "id": tweet_id,
                                "identity": self.settings["identity"],
                                "text": item["text"],
                                "submitted": int(submission_at * 1000),
                            },
                        )
                        is True
                    )
                except Exception:
                    pass  # Never discard a submitted receipt on a page observation error.
            return {**result, "reason": "R73XReceiptPending", "r73_page_visible": visible}
        return self.verify(
            {
                **payload,
                "receipt": result,
                "attempt_started_at": payload.get("attempt_started_at") or submission_at,
            }
        )

    def x_original_post(self, payload, checkpoint, authorize):
        from playwright.sync_api import expect

        item, page = payload["payload"], self.page
        if not item.get("target_owned") or not owned_x_target(
            item["target"], self.settings["identity"]
        ):
            raise BackendError("XOwnedTargetRequired")
        self.step("post_composer_navigation", False)
        check_response(
            page.goto("https://x.com/compose/post", wait_until="domcontentloaded", timeout=45000)
        )
        self.step("post_composer_identity", False)
        self.check_identity(timeout=45000, composer_overlay=True)
        self.step("post_composer_editor", False)
        dialogs = page.locator('[role="dialog"]:visible').filter(
            has=page.get_by_test_id("tweetTextarea_0")
        )
        dialogs.first.wait_for(state="visible", timeout=45000)
        composer = visible_one(dialogs)
        editor = visible_one(composer.get_by_test_id("tweetTextarea_0"))
        draft = x_editor_text(editor)
        if (draft.strip() and draft != item["text"]) or composer.locator(
            '[data-testid="attachments"] img, [data-testid="attachments"] video'
        ).count():
            raise BackendError("XComposerNotEmpty")
        if draft and draft != item["text"]:
            editor.fill("")
        button = composer.get_by_test_id("tweetButton" if dialogs.count() else "tweetButtonInline")
        self.step("post_composer_text", False)
        if draft != item["text"]:
            editor.click()
            editor.press("Control+A")
            editor.press("Backspace")
            for index, line in enumerate(item["text"].split("\n")):
                if index:
                    editor.press("Enter")
                if line:
                    editor.press_sequentially(line)
        if x_editor_text(editor) != item["text"]:
            raise BackendError("ApprovedTextNotRetained")
        if item["media"]:
            self.step("attach_media", False)
            composer.locator('input[type="file"]').set_input_files(
                [m["path"] for m in item["media"]]
            )
        expect(composer.locator('[data-testid="attachments"] img')).to_have_count(
            len(item["media"]), timeout=45000
        )
        expect(composer.locator('[data-testid="attachments"] [role="progressbar"]')).to_have_count(
            0, timeout=45000
        )
        expect(button).to_be_enabled(timeout=45000)
        self.check_identity(timeout=45000, composer_overlay=True)
        if x_editor_text(editor) != item["text"]:
            raise BackendError("ApprovedTextNotRetained")
        self.step("submission_authorization", False)
        self.check_state()
        authorize()
        self.check_state()
        with page.expect_response(
            lambda r: r.request.method == "POST" and "/CreateTweet" in r.url, timeout=25000
        ) as accepted:
            self.step("submit_click", True)
            visible_one(button).click()
        self.step("parse_receipt", True)
        data = self.create_tweet_data(accepted.value)
        tweet_id, legacy = str(data.get("rest_id", "")), data.get("legacy", {})
        if not tweet_id.isdigit():
            raise BackendError("XTweetReceiptUnavailable")
        media = legacy.get("extended_entities", legacy.get("entities", {})).get("media", [])
        original = bool(
            legacy.get("created_at")
            and "full_text" in legacy
            and not legacy.get("in_reply_to_status_id_str")
            and not legacy.get("quoted_status_id_str")
            and not legacy.get("is_quote_status")
            and len(media) == len(item["media"])
            and all(entry.get("type") == "photo" for entry in media)
        )
        result = {
            "status": "unknown",
            "verified": False,
            "external_reference": HOME["x"]
            + "/"
            + self.settings["identity"]
            + "/status/"
            + tweet_id,
            "target_verified": original,
        }
        checkpoint(result)
        self.step("receipt_saved", True)
        if self.response_failure:
            raise self.response_failure
        self.check_state()
        return self.verify({**payload, "receipt": result})

    def reconcile_modern_reply_parent(self, payload, receipt, url, published_at):
        """Read both permalinks for an already submitted reply with a saved reference."""
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        if (
            not payload.get("attempt_id")
            or receipt.get("submission_started") is not True
            or receipt.get("external_reference") != url
            or receipt.get("x_reply_parent_conflict") is True
        ):
            return False
        started_at = observed_timestamp(payload.get("attempt_started_at"))
        if started_at is None or not -5 <= published_at - started_at <= 600:
            return False
        item = payload["payload"]
        target = x_reply_navigation_target(item["target"], item.get("source_author_id"))
        expected = urlparse(target)
        if (
            expected.scheme != "https"
            or expected.netloc not in {"x.com", "www.x.com"}
            or expected.query
            or expected.fragment
            or not re.fullmatch(r"/[A-Za-z0-9_]{1,15}/status/[0-9]{1,25}", expected.path)
        ):
            return False
        from .x_reply_receipt import observed_pair

        pair = observed_pair(self.page, getattr(self, "_receipt_detail", ()), target, url)
        if pair is not None:
            return pair
        # A denied detail read must not trigger a follow-up navigation.
        if receipt.get("receipt_api_issue") == "HTTP403":
            return False
        if not direct_reply_visible(self.page, target, url, reply_view=True):
            return False
        post_id = urlparse(url).path.rsplit("/", 1)[-1]
        self.step("receipt_parent_navigation")
        self.navigate_x(target)
        child = self.page.locator("main section article").filter(
            has=self.page.locator(f'a[href$="/status/{post_id}"]')
        )
        try:
            child.first.wait_for(state="visible", timeout=7000)
        except PlaywrightTimeoutError:
            self.check_state()
            return False
        self.check_state()
        return direct_reply_visible(self.page, target, url, reply_view=False)

    def verify(self, payload):
        item = payload["payload"]
        result = payload.get("receipt") or payload.get("result", {})
        published = None
        url = result.get("external_reference") or payload.get("external_reference")
        if not url:
            return {"status": "unknown", "verified": False, "reason": "no_durable_receipt"}
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.hostname not in {
            "www.reddit.com",
            "reddit.com",
            "x.com",
            "www.x.com",
        }:
            raise BackendError("InvalidReceiptURL")
        if self.platform == "reddit":
            if parsed.hostname not in {"www.reddit.com", "reddit.com"}:
                raise BackendError("InvalidReceiptURL")
            response = self.context.request.get(url.rstrip("/") + ".json")
            check_response(response)
            if not response.ok:
                return {**result, "status": "unknown", "verified": False}
            parts = parsed.path.strip("/").split("/")
            identifier = parts[5] if len(parts) > 5 else parts[3]
            observed = reddit_record(response.json(), identifier)
            published = observed_timestamp(observed.get("created_utc")) if observed else None
            verified = bool(
                observed
                and observed.get("author", "").casefold() == self.settings["identity"]
                and observed.get("selftext" if item["action"] == "post" else "body") == item["text"]
                and (item["action"] != "post" or observed.get("title") == item["title"])
            )
            if observed and item["action"] == "post":
                verified &= (
                    observed.get("subreddit", "").casefold()
                    == item["target"].removeprefix("r/").casefold()
                )
            elif observed:
                target = urlparse(item["target"]).path.strip("/").split("/")
                parent = "t1_" + target[5] if len(target) > 5 else "t3_" + target[3]
                verified &= observed.get("parent_id") == parent
        else:
            if parsed.hostname not in {"x.com", "www.x.com"}:
                raise BackendError("InvalidReceiptURL")
            self.step("receipt_navigation")
            self._receipt_detail = []
            capture = (
                item["action"] == "reply"
                and result.get("submission_started") is True
                and not result.get("target_verified")
                and not result.get("x_reply_parent_conflict")
            )

            watch_receipt = item["action"] == "reply" and "r73_receipt" in result
            receipt_api_issue = None

            def on_detail(response):
                nonlocal receipt_api_issue
                u = urlparse(response.url)
                if (
                    u.scheme == "https"
                    and u.netloc in {"x.com", "www.x.com", "api.x.com"}
                    and u.path.rstrip("/").endswith("/TweetDetail")
                ):
                    if watch_receipt and response.status == 403:
                        receipt_api_issue = "HTTP403"
                    elif capture and response.status == 200 and len(self._receipt_detail) < 6:
                        self._receipt_detail.append(response)

            if capture or watch_receipt:
                self.page.on("response", on_detail)
            try:
                self.navigate_x(url)
                self.step("receipt_lookup")
                article = self.tweet(url)
                if capture:
                    from .x_reply_receipt import settle_pair

                    target = x_reply_navigation_target(item["target"], item.get("source_author_id"))
                    settle_pair(self, self._receipt_detail, target, url)
            finally:
                if capture or watch_receipt:
                    self.page.remove_listener("response", on_detail)
            if receipt_api_issue:
                result = {**result, "receipt_api_issue": receipt_api_issue}
            self.step("receipt_validation")
            if item["action"] in {"like", "repost"}:
                verified = (
                    article.get_by_test_id(
                        "unlike" if item["action"] == "like" else "unretweet"
                    ).count()
                    == 1
                )
            elif item["action"] == "reply" and not article.get_by_test_id("User-Name").count():
                status_id = parsed.path.rstrip("/").split("/")[-1]
                anchors = article.locator(f'a[href$="/status/{status_id}"]')
                texts = article.locator('div[lang][dir="auto"]')
                expected_path = f"/{self.settings['identity']}/status/{status_id}"
                matches_reply = bool(
                    status_id.isdigit()
                    and anchors.count() == 1
                    and texts.count() == 1
                    and (anchors.first.get_attribute("href") or "").casefold()
                    == expected_path.casefold()
                    and not item["media"]
                    and texts.first.inner_text() == item["text"]
                )
                verified = matches_reply and result.get("target_verified") is True
                if matches_reply:
                    visible_at = ((int(status_id) >> 22) + 1288834974657) / 1000
                    if not verified:
                        verified = self.reconcile_modern_reply_parent(
                            payload, result, url, visible_at
                        )
                        if verified:
                            result = {
                                **result,
                                "target_verified": True,
                                "reconciliation_source": "x_native_direct_reply_thread",
                            }
                        else:
                            result = {
                                **result,
                                "reason": "XReceiptParentNotVerified",
                                "r73_page_visible": True,
                            }
                    if verified:
                        published = visible_at
            else:
                authors = set(
                    re.findall(
                        r"@([A-Za-z0-9_]{1,15})\b",
                        article.get_by_test_id("User-Name").first.inner_text(),
                    )
                )
                verified = bool(
                    {author.casefold() for author in authors} == {self.settings["identity"]}
                    and result.get("target_verified")
                    and (
                        x_tweet_text(article.get_by_test_id("tweetText"))
                        if article.get_by_test_id("tweetText").count()
                        else ""
                    )
                    == item["text"]
                    and (
                        not item["media"]
                        or article.locator(
                            '[data-testid="tweetPhoto"], [data-testid="videoPlayer"]'
                        ).count()
                        > 0
                    )
                )
                timestamp = article.locator("time")
                # The direct-parent check may navigate. Keep the timestamp
                # from the exact reply, never a locator rebound on the parent.
                reply_time = (
                    observed_timestamp(timestamp.get_attribute("datetime"))
                    if (item["action"] == "reply" and timestamp.count() == 1)
                    else None
                )
                if (
                    not verified
                    and item["action"] == "reply"
                    and not item["media"]
                    and not result.get("target_verified")
                    and not result.get("x_reply_parent_conflict")
                    and authors
                    and {s.casefold() for s in authors} == {self.settings["identity"].casefold()}
                    and timestamp.count() == 1
                    and article.get_by_test_id("tweetText").count() == 1
                    and x_tweet_text(article.get_by_test_id("tweetText")) == item["text"]
                ):
                    visible_at = reply_time
                    if visible_at and self.reconcile_modern_reply_parent(
                        payload, result, url, visible_at
                    ):
                        verified = True
                        result = {
                            **result,
                            "target_verified": True,
                            "reconciliation_source": "x_native_direct_reply_thread",
                        }
                    else:
                        result = {
                            **result,
                            "reason": "XReceiptParentNotVerified",
                            "r73_page_visible": bool(visible_at),
                        }
                if verified and item["action"] == "reply":
                    published = reply_time
                elif verified and timestamp.count() == 1:
                    published = observed_timestamp(timestamp.get_attribute("datetime"))
                if item["action"] == "post":
                    verified &= bool(published) and article.locator(
                        '[data-testid="tweetPhoto"]'
                    ).count() >= len(item["media"])
        if (
            self.platform == "x"
            and item["action"] == "reply"
            and verified
            and result.get("target_verified")
            and result.get("reason") == "XReceiptParentNotVerified"
        ):
            result = {k: v for k, v in result.items() if k != "reason"}
        return {
            **result,
            "status": "confirmed" if verified else "unknown",
            "verified": verified,
            "external_reference": url,
            "published_at": published if verified else None,
        }


def _minimize_sender_window(context, page):
    """Only the window for this dedicated page. Do not activate or resize other windows."""
    session = None
    try:
        session = context.new_cdp_session(page)
        current = session.send("Browser.getWindowForTarget")
        if current["bounds"]["windowState"] != "minimized":
            session.send(
                "Browser.setWindowBounds",
                {"windowId": current["windowId"], "bounds": {"windowState": "minimized"}},
            )
            for _ in range(5):
                current = session.send("Browser.getWindowForTarget")
                if current["bounds"]["windowState"] == "minimized":
                    break
                time.sleep(0.05)
        return current["bounds"]["windowState"] == "minimized"
    except Exception:
        # Window management alone is best effort. Never retry a navigation or action.
        return False
    finally:
        if session is not None:
            try:
                session.detach()
            except Exception:
                pass


def allowed_grok_edge(platform, label, operation, payload, account_id):
    """One explicitly selected existing profile; only signed-in Grok read operations."""
    return (
        platform == "x"
        and label == site.label("x_delegated")
        and account_id == site.account("x_delegated")
        and operation == "discover"
        and payload.get("high_frequency") is True
        and payload.get("read_only") is True
        and payload.get("grok_action") in {"probe", "new", "read"}
    )


def call(platform, label, operation, payload, checkpoint, authorize, *, account_id=None):
    settings = read_profile(platform, label)
    if platform == "x" and settings.get("connection_type") == "x_api":
        from .x_api import call as api_call

        return api_call(label, operation, payload, checkpoint, authorize)
    if settings.get("browser_channel") == "browser_use":
        from .browser_use import call as browser_use_call

        return browser_use_call(platform, settings, operation)
    if settings.get("browser_channel") == "tabbit":
        from .tabbit import call as tabbit_call

        return tabbit_call(platform, settings, operation, payload, checkpoint, authorize)

    from playwright.sync_api import sync_playwright

    progress = getattr(checkpoint, "progress", None)
    if operation == "execute" and progress:
        progress("browser_start", False)
    # Only explicitly requested accounts may use
    # the dedicated, sandboxed sender. Discovery and other accounts remain
    # blocked from launching Edge automatically.
    safe_x_edge = (
        platform == "x"
        and settings.get("browser_channel") == "msedge"
        and any(
            account_id == site.account(k)
            and label == site.label(k)
            and settings.get("identity") == site.handle(k)
            for k in site.EDGE_ROLES
        )
        and (
            operation in {"health", "preflight", "verify"}
            or (operation == "execute" and payload.get("payload", {}).get("action") == "reply")
            or allowed_grok_edge(platform, label, operation, payload, account_id)
        )
    )
    # Local opt-in, 2026-12-15. Only the official account and existing reply route.
    # This choice is made before navigation. No fallback on a denial or challenge.
    official_window = (
        safe_x_edge
        and account_id == site.account("x_brand")
        and label == site.label("x_brand")
        and settings.get("identity") == site.handle("x_brand")
        and (
            operation == "health"
            or (
                operation in {"preflight", "execute", "verify"}
                and payload.get("payload", {}).get("action") == "reply"
            )
        )
    )
    with sync_playwright() as runtime:
        context = launch_context(
            runtime,
            profile_path(platform, label),
            platform=platform,
            browser_channel=settings.get("browser_channel", "chromium"),
            headless=not official_window
            if safe_x_edge
            else settings.get("browser_headless", True) is not False,
            allow_automatic=safe_x_edge,
            minimize_official=official_window,
        )
        try:
            if official_window:
                page = context.pages[0] if context.pages else context.new_page()
                minimized = _minimize_sender_window(context, page)
            if platform == "x":
                check_context_status(context)
            fresh_entry = (
                safe_x_edge
                and operation == "discover"
                and payload.get("grok_action") in {"probe", "new"}
            )
            if fresh_entry:
                if len(context.pages) >= X_STATE_PAGE_LIMIT:
                    raise BackendError("XStateObservationUnavailable")
                page = context.new_page()
            elif not official_window:
                page = context.pages[0] if context.pages else context.new_page()
            page.set_default_timeout(15000)
            result = BrowserBackend(platform, label, context, page, settings).run(
                operation, payload, checkpoint, authorize
            )
            if official_window and operation == "health" and result.get("healthy"):
                result["browser_diagnostic"] = (
                    "OfficialEdgeMinimized" if minimized else "OfficialEdgeWindowStateUnconfirmed"
                )
            return result
        finally:
            context.close()

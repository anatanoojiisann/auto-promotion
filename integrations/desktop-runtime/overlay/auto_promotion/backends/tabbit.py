"""X session checks and account-opted-in replies through Tabbit's stable launcher."""

import json
import math
import os
import re
import subprocess
import tempfile
import time
import uuid
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlparse

from ..models import digest, epoch
from .browser import read_limits, x_reply_navigation_target
from .browser_status import STATUS_JS
from .common import BackendError, language_evidence, observed_timestamp, owned_x_target
from .tabbit_result import read_object
from .x_text import EDITOR_TEXT_JS, TWEET_TEXT_JS


def read_counter(value):
    return value if type(value) is int and 0 <= value <= 1_000_000 else None


def resource_counters(value):
    if not isinstance(value, dict) or any(
        key not in {"image", "media", "font", "script", "stylesheet", "third_party"}
        or read_counter(count) is None
        for key, count in value.items()
    ):
        return None
    return dict(value)


def launcher_path():
    if os.name == "nt":
        return Path.home() / "AppData/Local/Tabbit/LocalAgent/bin/tabbit-cli.exe"
    return Path.home() / ".local/bin/tabbit-cli"


def cli_unavailable(diagnostic, exit_code=None):
    error = BackendError("TabbitConnectionUnavailable")
    error.execution_step = "browser_connect"
    error.browser_diagnostic = diagnostic
    error.process_exit_code = exit_code
    return error


def cli(arguments, instance, *, code=None, timeout_seconds=75):
    # New Tabbit launchers create a task on the first nodejs request. Preserve
    # the old create contract with a read-only inventory and a no-op request.
    # Never attach to an existing task: it may contain an unresolved send.
    if arguments and arguments[0] == "create":
        try:
            task = arguments[arguments.index("--task") + 1]
        except (ValueError, IndexError):
            raise BackendError("TabbitInventoryUnavailable") from None
        started = time.monotonic()
        inventory = cli(["diagnose"], instance, timeout_seconds=timeout_seconds)
        tasks = inventory.get("tasks")
        if not isinstance(tasks, list) or inventory.get("ok") is not True:
            raise BackendError("TabbitInventoryUnavailable")
        if any(isinstance(entry, dict) and entry.get("taskName") == task for entry in tasks):
            return {"task": {"reused": True}}
        remaining = timeout_seconds - (time.monotonic() - started)
        if remaining <= 0:
            raise BackendError("TabbitCheckPending")
        created = cli(
            [
                "nodejs",
                "--task",
                task,
                "--request-id",
                "init-" + uuid.uuid4().hex,
                "--timeout-ms",
                str(max(1, int(remaining * 1000))),
            ],
            instance,
            code="return {initialized: true};",
            timeout_seconds=remaining,
        )
        info = created.get("task")
        if not isinstance(info, dict) or info.get("reused") is not False:
            return {"task": {"reused": True}}
        if created.get("status") != "succeeded":
            raise BackendError("TabbitCheckPending")
        return {"task": {"reused": False}, "truncated": False}
    launcher = launcher_path()
    if not launcher.is_file():
        error = BackendError("TabbitLauncherUnavailable")
        error.execution_step = "browser_connect"
        raise error
    env = os.environ.copy()
    env["TABBIT_PLAYWRIGHT_INSTANCE"] = instance
    try:
        # File-backed UTF-8 stdin follows the documented Windows input recipe
        # without passing JavaScript through a shell's quoting rules.
        with ExitStack() as stack:
            source = None
            if code is not None:
                source = stack.enter_context(tempfile.TemporaryFile())
                source.write(code.encode("utf-8"))
                source.seek(0)
            result = subprocess.run(
                [str(launcher), *arguments],
                stdin=source,
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
                timeout=timeout_seconds,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    except subprocess.TimeoutExpired:
        raise cli_unavailable("TabbitCliTimeout") from None
    except PermissionError:
        raise cli_unavailable("TabbitCliAccessDenied") from None
    except (OSError, ValueError):
        raise cli_unavailable("TabbitCliLaunchFailed") from None
    if result.returncode not in {0, 70, 75}:
        raise cli_unavailable("TabbitCliExited", result.returncode)
    try:
        value = json.loads(result.stdout)
    except ValueError:
        raise cli_unavailable("TabbitCliInvalidResponse", result.returncode) from None
    if not isinstance(value, dict):
        raise cli_unavailable("TabbitCliInvalidResponse", result.returncode)
    if value.get("ok") is False:
        raise cli_unavailable("TabbitCliRejected", result.returncode)
    return value


def call(platform, settings, operation, payload=None, checkpoint=None, authorize=None):
    if platform != "x":
        raise BackendError("UnsupportedPlatformOperation")
    if operation == "discover" and payload and payload.get("high_frequency"):
        if payload.get("read_only") is not True:
            raise BackendError("TabbitHighFrequencyReadOnlyRequired")
        return hf_discover(settings, payload, checkpoint=checkpoint)
    if operation in {"execute", "verify", "preflight"} and "reply" in settings.get(
        "automatic_actions", []
    ):
        if operation == "preflight":
            return {"allowed": True}
        return reply(settings, operation, payload, checkpoint, authorize)
    # This connection verifies the existing login only. It never exports cookies
    # or executes interactions, even if another caller enables live writes.
    if operation == "preflight":
        return {"allowed": False, "reason": "TabbitReadOnlyConnection"}
    if operation != "health":
        raise BackendError("TabbitReadOnlyConnection")
    expected = settings.get("identity", "")
    instance = settings.get("tabbit_instance", "")
    if not re.fullmatch(r"[a-z0-9_]{1,15}", expected) or not re.fullmatch(
        r"[0-9A-F]{16}", instance
    ):
        raise BackendError("InvalidTabbitConfiguration")

    task = "Verify X " + expected
    inventory = cli(["create", "--task", task, "--limit", "200"], instance)
    if inventory.get("task", {}).get("reused"):
        # Preserve a previous unsettled request instead of bypassing its receipt.
        raise BackendError("TabbitCheckPending")
    settled = True
    health_result = None
    try:
        if inventory.get("truncated"):
            raise BackendError("TabbitInventoryTruncated")
        request_id = "identity-" + uuid.uuid4().hex
        arguments = ["nodejs", "--task", task, "--request-id", request_id, "--timeout-ms", "60000"]
        # A settled sender tab can still fail attachment before any health code
        # runs. A new task without --tab gets its own scratch page in the same
        # configured browser session; user tabs and their drafts stay untouched.
        # Account menu and Profile are observed controls on the authenticated X UI.
        code = (
            "await page.setViewportSize({width:1440,height:1000});\n"
            + READ_STATE_JS
            + "const readStatus = () => page.evaluate("
            + STATUS_JS
            + ");\n"
            + r"""
try {
let blocked = await readOnlyState();
if (blocked) return {...blocked,read_contract:'repo_x_scan_v1',read_observed_at:Date.now()/1000};
if (!/^https:\/\/(www\.)?x\.com\//.test(page.url())) {
  await page.goto("https://x.com/home", {waitUntil: "domcontentloaded"});
}
blocked = await readOnlyState();
if (blocked) return {...blocked,read_contract:'repo_x_scan_v1',read_observed_at:Date.now()/1000};
let blocked_reason = await readStatus();
if (blocked_reason) return {blocked_reason};
const menu = page.getByTestId("SideNav_AccountSwitcher_Button");
try {await menu.waitFor({state: "attached", timeout: 45000});} catch (error) {
  blocked = await readOnlyState();
  if (blocked) return {...blocked,read_contract:'repo_x_scan_v1',read_observed_at:Date.now()/1000};
  blocked_reason = await readStatus();
  if (blocked_reason) return {blocked_reason};
  throw error;
}
blocked_reason = await readStatus();
if (blocked_reason) return {blocked_reason};
const text = await menu.textContent();
const handles = [...new Set([...text.matchAll(/@([A-Za-z0-9_]{1,15})\b/g)]
  .map(m => m[1].toLowerCase()))];
const profile = await page.getByRole("link", {name: "Profile", exact: true, includeHidden: true})
  .getAttribute("href");
blocked = await readOnlyState();
return {...(blocked || {handles,profile}),read_contract:'repo_x_scan_v1',read_observed_at:Date.now()/1000};
} finally {
  await page.close();
}
"""
        )
        settled = False
        response = cli(arguments, instance, code=code)
        status = response.get("status")
        if status in {"queued", "running"}:
            response = cli(
                ["receipt", "--task", task, "--request-id", request_id, "--wait-ms", "60000"],
                instance,
            )
            status = response.get("status")
        settled = status in {"succeeded", "failed", "interrupted"}
        if not settled:
            raise BackendError("TabbitCheckPending")
        if status != "succeeded":
            raise BackendError("TabbitIdentityUnavailable")
        observed = response.get("result", {}).get("value", {})
        if observed.get("blocked_reason") in {
            "BrowserVerificationRequired",
            "BrowserAccountRestricted",
        }:
            return {
                "healthy": False,
                "service_ready": True,
                "identity_verified": False,
                "permissions": [],
                "reason": observed["blocked_reason"],
            }
        handles = observed.get("handles", [])
        verified = (
            handles == [expected] and str(observed.get("profile", "")).casefold() == "/" + expected
        )
        health_result = {
            "healthy": verified,
            "service_ready": True,
            "identity_verified": verified,
            "account_identity": expected if verified else None,
            "permissions": [],
            "reason": "tabbit_session_identity_verified" if verified else "TabbitIdentityMismatch",
            "read_observed_at": observed.get("read_observed_at")
            if observed.get("read_contract") == "repo_x_scan_v1"
            else None,
            "read_observation_source": "tabbit_identity_dom",
            "live_probe": False,
        }
        blocked = observed.get("account_block_reason")
        if observed.get("read_contract") == "repo_x_scan_v1" and blocked in {
            "x_challenge",
            "x_login_required",
            "x_account_restricted",
        }:
            health_result.update(
                healthy=False,
                identity_verified=False,
                account_identity=None,
                account_block_reason=blocked,
                account_block_event_id=uuid.uuid4().hex,
                reason={
                    "x_challenge": "XChallengeRequired",
                    "x_login_required": "XLoginRequired",
                    "x_account_restricted": "XAccountRestricted",
                }[blocked],
            )
            if checkpoint:
                checkpoint(health_result)
        return health_result
    finally:
        if settled:
            try:
                finished = cli(["finish", "--task", task], instance)
                if finished.get("forcedCleanup") or finished.get("ok") is False:
                    raise BackendError("TabbitFinishIncomplete")
            except BackendError:
                if health_result and health_result.get("account_block_reason"):
                    health_result["read_cleanup_state"] = "incomplete"
                else:
                    raise


IDENTITY_JS = (
    "const editorText = async locator => await locator.evaluate("
    + EDITOR_TEXT_JS
    + ");\n"
    + "const tweetText = async locator => await locator.evaluate("
    + TWEET_TEXT_JS
    + ");\n"
    + r"""
async function checkIdentity() {
  const menu = page.getByTestId("SideNav_AccountSwitcher_Button");
  await menu.waitFor({state: "attached", timeout: 45000});
  const handles = [...new Set([...(await menu.textContent()).matchAll(/@([A-Za-z0-9_]{1,15})\b/g)]
    .map(m => m[1].toLowerCase()))];
  const profile = await page.getByRole("link", {name: "Profile", exact: true, includeHidden: true}).getAttribute("href");
  assert(handles.length === 1 && handles[0] === expected && profile.toLowerCase() === "/" + expected,
    "XIdentityMismatch");
}
async function targetArticle(url) {
  const id = new URL(url).pathname.split("/").pop();
  const article = page.getByTestId("tweet").filter({has: page.locator(
    `a[href$="/status/${id}"] time, a[href$="/status/${id}/history"] time`)});
  await expect(article).toHaveCount(1, {timeout: 15000});
  return article;
}
async function composerControls() {
  const dialogs = page.locator('[role="dialog"]:visible').filter({has:page.getByTestId("tweetTextarea_0")});
  const count = await dialogs.count();
  assert(count <= 1, "XReplyComposerAmbiguous");
  const scope = count === 1 ? dialogs : item.action === "reply"
    ? (await targetArticle(item.target)).locator('xpath=..') : page;
  const editor = scope.getByTestId("tweetTextarea_0");
  await expect(editor).toHaveCount(1);
  const button = item.action === "reply"
    ? scope.getByRole("button", {name:"Reply", exact:true})
    : scope.getByTestId(count === 1 ? "tweetButton" : "tweetButtonInline");
  return {editor, scope, button};
}
"""
)


READ_STATE_JS = r"""
async function readOnlyState() {
  const url = new URL(page.url());
  if (url.protocol !== 'https:' || !['x.com','www.x.com','twitter.com','www.twitter.com'].includes(url.hostname)) return null;
  const path = url.pathname.replace(/\/$/,'').toLowerCase();
  if (['/account/access','/i/flow/arkose','/i/flow/challenge'].includes(path))
    return {account_block_reason:'x_challenge',read_state:'challenge',reason:'XChallengeRequired'};
  if (['/login','/i/flow/login'].includes(path))
    return {account_block_reason:'x_login_required',read_state:'login_required',reason:'XLoginRequired'};
  if (['/account/suspended','/account/locked'].includes(path))
    return {account_block_reason:'x_account_restricted',read_state:'restricted',reason:'XAccountRestricted'};
  for (const selector of ['iframe[src^="https://client-api.arkoselabs.com/"]',
    'iframe[src^="https://iframe.arkoselabs.com/"]','iframe[src^="https://challenges.cloudflare.com/"]',
    '#arkoseFrame','[data-testid="arkoseChallenge"]','[data-testid="accountSuspended"]','[data-testid="accountLocked"]']) {
    const matches = page.locator(selector);
    for (let i=0; i<await matches.count(); i++) if (await matches.nth(i).isVisible()) {
      const restricted = selector.includes('account');
      return {account_block_reason:restricted?'x_account_restricted':'x_challenge',
        read_state:restricted?'restricted':'challenge',reason:restricted?'XAccountRestricted':'XChallengeRequired'};
    }
  }
  return null;
}
"""

READ_ONLY_SCAN_JS = (
    READ_STATE_JS
    + r"""
const deadline = Date.now() + scanTimeoutMs;
const scan = {read_contract:'repo_x_scan_v1',read_primary_request_count:0,
  read_primary_response_count:0,read_primary_requests_blocked:0,read_resource_failures:{}};
const resourceSeen = new Set();
function primary(request) {
  const url = new URL(request.url());
  if (url.protocol !== 'https:' || !['x.com','www.x.com','api.x.com','twitter.com','www.twitter.com','api.twitter.com'].includes(url.hostname)) return false;
  if (request.isNavigationRequest()) return request.frame()===page.mainFrame() && (['/','/home','/search'].includes(url.pathname) || (contextTarget && new RegExp('/(?:[A-Za-z0-9_]+/status|i/web/status)/'+contextTarget+'$').test(url.pathname)));
  if (!['xhr','fetch'].includes(request.resourceType())) return false;
  const parts = url.pathname.replace(/\/$/,'').split('/');
  return (parts.includes('graphql') && (contextTarget?['SearchTimeline','SearchTimelineV2','TweetDetail']:['SearchTimeline','SearchTimelineV2']).includes(parts.at(-1))) ||
    ['/i/api/2/search/adaptive.json','/2/search/adaptive.json','/1.1/search/tweets.json','/i/api/1.1/search/tweets.json'].includes(url.pathname);
}
function resourceFailure(request) {
  if (resourceSeen.has(request)) return;
  resourceSeen.add(request);
  const resource = request.resourceType();
  const kind = ['image','media','font','script','stylesheet'].includes(resource) ? resource : 'third_party';
  scan.read_resource_failures[kind] = (scan.read_resource_failures[kind] || 0) + 1;
}
function stop() {
  if (scan.read_state) throw new Error(scan.reason);
  if (Date.now() >= deadline) {
    scan.read_state='timeout';scan.reason='BrowserReadDeadlineExceeded';throw new Error(scan.reason);
  }
}
function remaining(cap=15000) {stop();return Math.max(1,Math.min(cap,deadline-Date.now()));}
const onRoute = async route => {
  if (primary(route.request())) {
    if (scan.read_state || (requestLimit !== null && scan.read_primary_request_count >= requestLimit)) {
      scan.read_primary_requests_blocked++;
      if (!scan.read_state) {scan.read_state='budget_exhausted';scan.reason='BrowserReadBudgetExhausted';}
      await route.abort('aborted');return;
    }
    scan.read_primary_request_count++;
  }
  await route.fallback();
};
const onResponse = response => {
  if (primary(response.request())) {
    scan.read_primary_response_count++;
    if (response.status() === 429) {
      const value = response.headers()['retry-after'] || '';
      const parsed = /^\d+$/.test(value) ? Number(value) : (Date.parse(value)-Date.now())/1000;
      scan.retry_after_seconds = Number.isFinite(parsed) && parsed>0 ? Math.ceil(parsed) : 900;
      scan.rate_limited=true;scan.read_primary_rate_limited=true;
      scan.read_state='rate_limited';scan.reason='BrowserRateLimited';scan.read_observed_at=Date.now()/1000;
    }
  } else if (response.status() >= 400) resourceFailure(response.request());
};
const onFailed = request => {
  if (primary(request)) {
    if (!scan.read_state) {scan.read_state='network_error';scan.reason='BrowserSearchRequestFailed';}
  } else resourceFailure(request);
};
async function check() {const state=await readOnlyState();if(state) {Object.assign(scan,state);throw new Error(state.reason);}stop();}
async function wait(locator) {
  while (true) {
    await check();
    try {await locator.waitFor({state:'visible',timeout:remaining(250)});await check();return;}
    catch(error) {if (error.name !== 'TimeoutError') throw error;}
  }
}
async function identity() {
  const menu = page.getByTestId('SideNav_AccountSwitcher_Button');
  await wait(menu);
  const handles = [...new Set([...(await menu.textContent()).matchAll(/@([A-Za-z0-9_]{1,15})\b/g)].map(m=>m[1].toLowerCase()))];
  const profile = await page.getByRole('link',{name:'Profile',exact:true,includeHidden:true}).getAttribute('href');
  assert(handles.length===1 && handles[0]===expected && profile.toLowerCase()==='/'+expected,'XIdentityMismatch');
  await check();
}
await page.route('**/*',onRoute);
page.on('response',onResponse);page.on('requestfailed',onFailed);
try {
  await check();
  await page.goto('https://x.com/home',{waitUntil:'domcontentloaded',timeout:remaining(30000)});
  await identity();
  await page.goto(contextTarget?contextUrl:'https://x.com/search?q='+encodeURIComponent(query)+'&src=typed_query&f=live',
    {waitUntil:'domcontentloaded',timeout:remaining(30000)});
  await check();
  const observedUrl = new URL(page.url());
  assert(observedUrl.protocol==='https:' && ['x.com','www.x.com'].includes(observedUrl.hostname) && (contextTarget?new RegExp('/(?:[A-Za-z0-9_]+/status|i/web/status)/'+contextTarget+'$').test(observedUrl.pathname):observedUrl.pathname==='/search'),'TabbitSearchUnavailable');
  const articles = page.locator('[data-testid="primaryColumn"] [data-testid="tweet"]');
  const ready = contextTarget ? articles.filter({has:page.locator(
    `a[href$="/status/${contextTarget}"] time, a[href$="/status/${contextTarget}/history"] time`
  )}).filter({has:page.getByTestId('tweetText')}) : articles;
  await wait(ready.first());
  const seen = new Map();
  let rounds=0, stagnant=0, scanStopReason='scroll_limit';
  for (let round=0; round<5; round++) {
  await check(); rounds++;
  const before=seen.size;
  const posts = await page.evaluate(() => [...document.querySelectorAll(
    '[data-testid="primaryColumn"] [data-testid="tweet"]')].slice(0,100).flatMap(article => {
      const links=[...article.querySelectorAll('a[href*="/status/"]')].filter(a=>a.querySelector('time'));
      const texts=article.querySelectorAll('[data-testid="tweetText"]');
      if (links.length!==1 || texts.length!==1) return [];
      // Edited posts attach the timestamp to the edit-history URL. Keep the
      // author and post ID, while refusing unrelated status subpaths.
      const match=new URL(links[0].href).pathname.match(/^\/([A-Za-z0-9_]+)\/status\/(\d+)(?:\/history)?$/);
      const datetime=links[0].querySelector('time')?.getAttribute('datetime');
      const text=texts[0].innerText || '';
      return match && datetime && text.trim() ? [{id:match[2],author_id:'@'+match[1],datetime,text,
        query_visible_text:(article.innerText || '').slice(0,2000)}] : [];
  }));
  for (const post of posts) seen.set(post.id,post);
  if (contextTarget) {scanStopReason='context_review_required';break;}
  if (seen.size>=100) {scanStopReason='result_limit';break;}
  stagnant=seen.size===before?stagnant+1:0;
  if (stagnant>=2) {scanStopReason='no_new_visible_items';break;}
  if (round<4) {await check();await page.mouse.wheel(0,1100);await page.waitForTimeout(remaining(700));}
  }
  await check();
  const allPosts=[...seen.values()];
  const targetIndex=contextTarget?allPosts.findIndex(p=>p.id===contextTarget):-1;
  const selected=contextTarget?(targetIndex>=0?allPosts.slice(Math.max(0,targetIndex-3),targetIndex+5):[]):allPosts.slice(0,100);
  return {...scan,url:page.url(),posts:selected,scan_rounds:rounds,scan_stop_reason:scanStopReason,read_state:'partial',read_page_complete:!contextTarget || targetIndex>=0,
    read_observed_at:Date.now()/1000};
} catch(error) {
  const state=await readOnlyState().catch(()=>null);
  if (state) Object.assign(scan,state);
  return {...scan,url:page.url(),posts:[],read_state:scan.read_state ||
    (error.name==='TimeoutError'?'timeout':'unobservable'),read_page_complete:false,
    reason:scan.reason || (/^[A-Za-z][A-Za-z0-9_]{0,79}$/.test(error.message)?error.message:'TabbitReadOnlySearchUnavailable')};
} finally {
  await page.unroute('**/*',onRoute);
  page.removeListener('response',onResponse);page.removeListener('requestfailed',onFailed);
  if (scratch) {try {await page.close();} catch (_) {}}
}
"""
)


def hf_discover(settings, payload, *, checkpoint=None):
    """Observe public X search results in the authenticated Tabbit tab only."""
    if payload.get("cursor"):
        raise BackendError("TabbitSearchCursorUnavailable")
    context_target = str(payload.get("context_target") or "")
    if context_target and not re.fullmatch(r"[0-9]{1,25}", context_target):
        raise BackendError("InvalidXContextTarget")
    context_url = (
        x_reply_navigation_target(
            "https://x.com/i/web/status/" + context_target, payload.get("context_author")
        )
        if context_target
        else ""
    )
    seconds, request_limit = read_limits(payload)
    deadline = time.monotonic() + seconds

    def remaining():
        value = deadline - time.monotonic()
        if value <= 0:
            raise BackendError("TabbitReadOnlyDeadlineExceeded")
        return value

    def bounded_cli(arguments, instance, **kwargs):
        return cli(arguments, instance, timeout_seconds=max(0.001, min(75, remaining())), **kwargs)

    expected, instance = settings.get("identity", ""), settings.get("tabbit_instance", "")
    if not re.fullmatch(r"[a-z0-9_]{1,15}", expected) or not re.fullmatch(
        r"[0-9A-F]{16}", instance
    ):
        raise BackendError("InvalidTabbitConfiguration")
    task = "X read-only scan " + expected
    inventory = bounded_cli(["create", "--task", task, "--limit", "200"], instance)
    if inventory.get("task", {}).get("reused") or inventory.get("truncated"):
        raise BackendError("TabbitInventoryUnavailable")
    # As with health and replies, use a task-owned page in the existing session.
    # Attaching settled user tabs can fail before dispatch and must not navigate drafts.
    selected = None

    code = (
        "const expected = "
        + json.dumps(expected)
        + "; const query = "
        + json.dumps(payload["query"], ensure_ascii=False)
        + "; const contextTarget = "
        + json.dumps(context_target)
        + "; const contextUrl = "
        + json.dumps(context_url)
        + "; const scratch = "
        + json.dumps(selected is None)
        + ";\n"
        + "const scanTimeoutMs = "
        + json.dumps(max(1, int(remaining() * 1000)))
        + "; const requestLimit = "
        + json.dumps(request_limit)
        + ";\n"
        + "await page.setViewportSize({width:1440,height:1000});\n"
        + READ_ONLY_SCAN_JS
    )
    settled = False
    scan_result = None
    try:
        request_id = "observe-" + uuid.uuid4().hex
        arguments = ["nodejs", "--task", task]
        if selected:
            arguments.extend(["--tab", str(selected["tabId"])])
        arguments.extend(
            ["--request-id", request_id, "--timeout-ms", str(max(60000, int(remaining() * 1000)))]
        )
        response = bounded_cli(arguments, instance, code=code)
        initial_task = (inventory.get("task") or {}).get("taskId") or (
            response.get("task") or {}
        ).get("taskId")
        if response.get("status") in {"queued", "running"}:
            response = bounded_cli(
                [
                    "receipt",
                    "--task",
                    task,
                    "--request-id",
                    request_id,
                    "--wait-ms",
                    str(max(1, int(remaining() * 1000))),
                ],
                instance,
            )
        settled = response.get("status") in {"succeeded", "failed", "interrupted"}
        if not settled:
            raise BackendError("TabbitReadOnlyPending")
        if response.get("status") != "succeeded":
            raise BackendError("TabbitReadOnlySearchUnavailable")
        result = read_object(response, request_id, initial_task=initial_task)
        parsed = urlparse(result.get("url", ""))
        trusted = result.get("read_contract") == "repo_x_scan_v1"
        blocked = result.get("account_block_reason") if trusted else None
        if blocked not in {"x_challenge", "x_login_required", "x_account_restricted"}:
            blocked = None
        stopped = trusted and result.get("read_state") in {
            "rate_limited",
            "budget_exhausted",
            "timeout",
            "network_error",
            "unobservable",
        }
        if (
            not blocked
            and not stopped
            and (
                parsed.scheme != "https"
                or parsed.hostname not in {"x.com", "www.x.com"}
                or (
                    not re.fullmatch(
                        r"/(?:[A-Za-z0-9_]+/status|i/web/status)/" + re.escape(context_target),
                        parsed.path,
                    )
                    if context_target
                    else parsed.path != "/search"
                )
            )
        ):
            raise BackendError("TabbitSearchUnavailable")
        observed = []
        for post in result.get("posts", [])[:100]:
            if not isinstance(post, dict) or not re.fullmatch(r"\d+", str(post.get("id", ""))):
                continue
            try:
                at = epoch(post["datetime"])
            except (KeyError, TypeError, ValueError):
                continue
            if not payload["lower_at"] <= at <= payload["upper_at"]:
                continue
            content = str(post.get("text", ""))
            if not content.strip():
                continue
            language, _ = language_evidence(content)
            observed.append(
                {
                    "id": str(post["id"]),
                    "url": "https://x.com/i/web/status/" + str(post["id"]),
                    "text": content,
                    "author_id": post.get("author_id", ""),
                    "source_event_at": at,
                    "context_status": "missing",
                    "context": "",
                    "language": language,
                    "query_visible_text": str(post.get("query_visible_text", ""))[:2000],
                }
            )
        primary_limited = (
            trusted
            and result.get("rate_limited") is True
            and result.get("read_primary_rate_limited") is True
        )
        if primary_limited or blocked or stopped:
            observed = []
        observed_at = result.get("read_observed_at") if trusted else None
        if (
            type(observed_at) not in {int, float}
            or not math.isfinite(observed_at)
            or observed_at < 0
        ):
            observed_at = None
        state = result.get("read_state") if trusted else None
        if state not in {
            "partial",
            "unobservable",
            "rate_limited",
            "budget_exhausted",
            "timeout",
            "network_error",
            "challenge",
            "login_required",
            "restricted",
        }:
            state = None
        scan_result = {
            "candidates": observed,
            "read_page_complete": bool(
                not (primary_limited or blocked or stopped)
                and (result.get("read_page_complete") is True or observed)
            ),
            "read_state": state or ("partial" if observed else "unobservable"),
            "read_observed_at": observed_at,
            "read_observation_source": "tabbit_repository_primary_response"
            if primary_limited
            else "tabbit_repository_dom"
            if observed_at is not None
            else "tabbit_unstamped_receipt",
            "read_page_fingerprint": digest(sorted(row["id"] for row in observed))
            if observed
            else None,
            "read_resource_failures": resource_counters(result.get("read_resource_failures"))
            if trusted
            else None,
            "read_primary_request_count": read_counter(result.get("read_primary_request_count"))
            if trusted
            else None,
            "read_primary_response_count": read_counter(result.get("read_primary_response_count"))
            if trusted
            else None,
            "read_primary_requests_blocked": read_counter(
                result.get("read_primary_requests_blocked")
            )
            if trusted
            else None,
            "read_request_count_source": "tabbit_repository_navigation_and_search_attempts"
            if trusted
            else "unavailable",
            "next_cursor": None,
            "scan_rounds": result.get("scan_rounds") if trusted else None,
            "scan_stop_reason": result.get("scan_stop_reason") if trusted else None,
            "coverage_complete": False,
            "reason": "browser_window_not_exhaustive"
            if result.get("posts")
            else "browser_results_not_observable",
        }
        if context_target:
            scan_result["context_target"] = context_target
            scan_result["reason"] = (
                "context_review_required"
                if any(p["id"] == context_target for p in observed)
                else "context_target_unobservable"
            )
        if primary_limited:
            delay = result.get("retry_after_seconds", 900)
            scan_result.update(
                rate_limited=True,
                retry_after_seconds=delay if type(delay) is int and delay > 0 else 900,
                reason="BrowserRateLimited",
            )
        if blocked:
            scan_result.update(
                account_block_reason=blocked,
                account_block_event_id=uuid.uuid4().hex,
                reason={
                    "x_challenge": "XChallengeRequired",
                    "x_login_required": "XLoginRequired",
                    "x_account_restricted": "XAccountRestricted",
                }[blocked],
            )
            if checkpoint:
                checkpoint(scan_result)
        return scan_result
    finally:
        if settled:
            try:
                finished = cli(["finish", "--task", task], instance, timeout_seconds=5)
                if finished.get("forcedCleanup") or finished.get("ok") is False:
                    raise BackendError("TabbitFinishIncomplete")
            except BackendError:
                if scan_result and (
                    scan_result.get("rate_limited") or scan_result.get("account_block_reason")
                ):
                    scan_result["read_cleanup_state"] = "incomplete"
                else:
                    raise


PREPARE_JS = r"""
await page.setViewportSize({width: 1440, height: 1000});
await page.goto(item.action === "post" ? "https://x.com/compose/post" : item.target, {waitUntil: "commit", timeout:45000});
await checkIdentity();
if (item.action === "post") await page.locator('[role="dialog"]:visible')
  .filter({has:page.getByTestId("tweetTextarea_0")}).waitFor({state:"visible",timeout:45000});
if (item.action === "reply") {
const article = await targetArticle(item.target);
const reply = article.getByTestId("reply").first();
await expect(reply).toBeVisible();
await expect(reply).toBeEnabled();
const inline = article.locator('xpath=..').getByTestId("tweetTextarea_0");
const inlineReady = await inline.count() === 1 && await inline.isVisible() &&
  await page.locator('[role="dialog"]:visible').count() === 0;
if (!inlineReady) {
await reply.click();
// Clicking Reply mounts a modal while the background inline editor also
// appears. The background editor must never win that transition.
await page.locator('[role="dialog"]:visible').filter({has:page.getByTestId("tweetTextarea_0")})
  .waitFor({state:"visible",timeout:15000});
}
}
const {editor, scope, button} = await composerControls();
await editor.waitFor({state: "visible", timeout: 45000});
if (item.action === "post") {
  const draft = await editorText(editor);
  assert((!draft.trim() || draft === item.text) &&
    await scope.locator('[data-testid="attachments"] img, [data-testid="attachments"] video').count() === 0, "XComposerNotEmpty");
  if (draft !== item.text) {
    await editor.click(); await editor.press("Control+A"); await editor.press("Backspace");
    const lines = item.text.split(String.fromCharCode(10));
    for (let i=0;i<lines.length;i++) {
      if (i) await editor.press("Enter");
      if (lines[i]) await editor.pressSequentially(lines[i]);
    }
  }
  assert(await editorText(editor) === item.text, "ApprovedTextNotRetained");
} else {
  const draft = await editorText(editor);
  assert((!draft.trim() || draft === item.text) &&
    await scope.locator('[data-testid="attachments"] img, [data-testid="attachments"] video').count() === 0, "XComposerNotEmpty");
  if (draft !== item.text) {
    await editor.click(); await editor.press("Control+A"); await editor.press("Backspace");
    const lines = item.text.split(String.fromCharCode(10));
    for (let i=0;i<lines.length;i++) {
      if (i) await editor.press("Enter");
      if (lines[i]) await editor.pressSequentially(lines[i]);
    }
  }
  assert(await editorText(editor) === item.text, "ApprovedTextNotRetained");
}
if (item.media.length) await scope.locator('input[type="file"]').setInputFiles(item.media.map(m => m.path));
if (item.action === "post") {
  await expect(scope.locator('[data-testid="attachments"] img')).toHaveCount(item.media.length, {timeout:45000});
  await expect(scope.locator('[data-testid="attachments"] [role="progressbar"]')).toHaveCount(0, {timeout:45000});
}
await expect(button).toBeEnabled({timeout: 45000});
return {prepared: true};
"""

SUBMIT_JS = r"""
await checkIdentity();
const targetUrl = new URL(item.target);
const currentUrl = new URL(page.url());
const alias = /^\/i\/web\/status\/(\d+)$/.exec(targetUrl.pathname);
const currentStatus = /^\/(?:[A-Za-z0-9_]+\/status|i\/web\/status)\/(\d+)$/.exec(currentUrl.pathname);
const aliasResolved = alias && currentUrl.protocol === "https:" && currentUrl.hostname === "x.com" &&
  currentStatus && currentStatus[1] === alias[1];
assert(page.url().split("?")[0] === item.target || aliasResolved || page.url().includes("/compose/"), "XTargetChanged");
if (item.action === "reply") await targetArticle(item.target);
const {editor, button, scope} = await composerControls();
assert(await editorText(editor) === item.text, "ApprovedTextNotRetained");
if (item.action === "post") {
  await expect(scope.locator('[data-testid="attachments"] img')).toHaveCount(item.media.length);
  await expect(scope.locator('[data-testid="attachments"] [role="progressbar"]')).toHaveCount(0);
}
await expect(button).toBeVisible();
await expect(button).toBeEnabled();
const submitted = Date.now();
const receiptPromise = page.waitForResponse(r => r.request().method() === "POST" && r.url().includes("/CreateTweet"), {timeout: 25000});
await button.click();
const response = await receiptPromise;
if (typeof r73Snapshot === "function" && response.status() === 403)
  return {status:"unknown", verified:false, reason:"XCreateTweetHTTP403", submission_started:true};
if (response.status() === 429) return {status: "unknown", verified: false, rate_limited: true,
  retry_after_seconds: 3600, reason: "BrowserRateLimited", submission_started: true};
const data = (await response.json())?.data?.create_tweet?.tweet_results?.result;
const tweet = data?.tweet || data;
const id = tweet?.rest_id;
const parent = tweet?.legacy?.in_reply_to_status_id_str;
if (!/^\d+$/.test(id || "")) return {status: "unknown", verified: false,
  reason: "XTweetReceiptUnavailable", submission_started: true};
const legacy = tweet.legacy || {};
const media = (legacy.extended_entities || legacy.entities || {}).media || [];
const targetVerified = item.action === "post" ? !!(legacy.created_at && "full_text" in legacy &&
  !parent && !legacy.quoted_status_id_str && !legacy.is_quote_status && media.length === item.media.length && media.every(m=>m.type === "photo"))
  : parent === new URL(item.target).pathname.split("/").pop();
const details = {};
if (typeof r73Snapshot === "function") {
  if (!targetVerified && /^\d+$/.test(parent || "")) details.x_reply_parent_conflict = true;
  else try { details.r73_page_visible = await page.evaluate(r73Snapshot, {identity:expected,id,text:item.text,submitted}); }
    catch (_) { details.r73_page_visible = false; }
}
return {...details, status: "unknown", verified: false, external_reference: `https://x.com/${expected}/status/${id}`,
  target_verified: targetVerified, submission_started: true};
"""

VERIFY_JS = r"""
await page.goto(receipt.external_reference, {waitUntil: "commit"});
await checkIdentity();
const article = await targetArticle(receipt.external_reference);
const showOriginal = article.getByRole("button", {name:"Show original", exact:true});
if (await showOriginal.count() === 1) await showOriginal.click();
const authors = [...new Set([...(await article.getByTestId("User-Name").first().innerText())
  .matchAll(/@([A-Za-z0-9_]{1,15})\b/g)].map(m => m[1].toLowerCase()))];
const text = await article.getByTestId("tweetText").count() ? await tweetText(article.getByTestId("tweetText")) : "";
const stamp = await article.locator("time").getAttribute("datetime");
const mediaVerified = item.action !== "post" || await article.getByTestId("tweetPhoto").count() >= item.media.length;
const verified = receipt.target_verified === true && authors.length === 1 && authors[0] === expected && text === item.text && mediaVerified && !!stamp;
return {...receipt, status: verified ? "confirmed" : "unknown", verified, published_at: verified ? stamp : null};
"""


def reply(settings, operation, payload, checkpoint, authorize):
    """Prepare without posting, reauthorize, submit once, and retain uncertain receipts."""
    item = payload["payload"]
    if item["action"] not in {"reply", "post"} or (item["action"] == "reply" and item.get("media")):
        raise BackendError("TabbitReplyOnly")
    expected, instance = settings.get("identity", ""), settings.get("tabbit_instance", "")
    if not re.fullmatch(r"[a-z0-9_]{1,15}", expected) or not re.fullmatch(
        r"[0-9A-F]{16}", instance
    ):
        raise BackendError("InvalidTabbitConfiguration")
    if item["action"] == "post":
        if not item.get("target_owned") or not owned_x_target(item["target"], expected):
            raise BackendError("XOwnedTargetRequired")
        if len(item.get("media", [])) > 4 or any(
            m.get("mime_type") not in {"image/png", "image/jpeg"} for m in item.get("media", [])
        ):
            raise BackendError("XPostMediaInvalid")
    elif not re.fullmatch(
        r"https://x\.com/(?:[A-Za-z0-9_]+/status|i/web/status)/[0-9]+", item["target"]
    ):
        raise BackendError("InvalidXTarget")
    prior = payload.get("receipt") or payload.get("result") or {}
    if (
        operation == "verify"
        and prior.get("reason") == "TabbitReplyUnavailable"
        and prior.get("execution_step") == "reply_composer"
        and prior.get("submission_started") is False
        and not prior.get("external_reference")
    ):
        # PREPARE_JS contains no submit action. Its settled failure is conclusive
        # negative evidence, and reconciliation never makes this item retryable.
        return {
            **prior,
            "status": "failed_known",
            "verified": True,
            "reason": "TabbitPreparationFailedBeforeSubmission",
        }
    task = "X " + item["action"] + " " + payload["item_id"]
    inventory = cli(["create", "--task", task], instance)
    if inventory.get("task", {}).get("reused"):
        raise BackendError("TabbitCheckPending")
    settled = True
    completed_result = None
    prefix = (
        "const expected = "
        + json.dumps(expected)
        + "; const item = "
        + json.dumps(item)
        + ";\n"
        + IDENTITY_JS
    )

    def program(name, code):
        nonlocal settled
        request_id = name + "-" + uuid.uuid4().hex
        settled = False
        response = cli(
            ["nodejs", "--task", task, "--request-id", request_id, "--timeout-ms", "60000"],
            instance,
            code=prefix + code,
        )
        if response.get("status") in {"queued", "running"}:
            response = cli(
                ["receipt", "--task", task, "--request-id", request_id, "--wait-ms", "60000"],
                instance,
            )
        settled = response.get("status") in {"succeeded", "failed", "interrupted"}
        if not settled:
            raise BackendError("TabbitCheckPending")
        if response.get("status") != "succeeded":
            failure = BackendError("TabbitReplyUnavailable")
            raw = response.get("result", {})
            failure.preparation_diagnostic = {
                "error_name": str(raw.get("errorName", ""))[:80],
                "error_code": str(raw.get("errorCode", ""))[:80],
                "message": str(raw.get("error", ""))[:2000],
            }
            raise failure
        if response.get("result", {}).get("resourceId"):
            raise BackendError("TabbitUnexpectedResource")
        return response.get("result", {}).get("value", {})

    progress = getattr(checkpoint, "progress", lambda *args: None)
    try:
        receipt = payload.get("receipt") or payload.get("result") or {}
        if operation == "execute":
            progress("reply_composer", False)
            try:
                prepared = program("prepare", PREPARE_JS)
            except BackendError as exc:
                if exc.safe_code != "TabbitReplyUnavailable":
                    raise
                return {
                    "status": "failed_known",
                    "verified": False,
                    "reason": "TabbitPreparationFailedBeforeSubmission",
                    "submission_started": False,
                    "confirmed_not_submitted": True,
                    # Private receipt only; deliberately outside RESULT_FIELDS.
                    "preparation_diagnostic": getattr(exc, "preparation_diagnostic", {}),
                }
            if prepared.get("prepared") is not True:
                raise BackendError("TabbitReplyUnavailable")
            authorize()
            progress("submit_click", True)
            submit = SUBMIT_JS
            if payload.get("_aurax_r73") is True and item["action"] == "reply":
                from ..r73_receipts import X_VISIBLE

                submit = "const r73Snapshot = " + X_VISIBLE + ";\n" + SUBMIT_JS
            receipt = program("submit", submit)
            checkpoint(receipt)
        reference = receipt.get("external_reference", "")
        if not reference:
            return {**receipt, "status": "unknown", "verified": False}
        if not re.fullmatch(
            r"https://x\.com/" + re.escape(expected) + r"/status/[0-9]+", reference
        ):
            raise BackendError("InvalidReceiptURL")
        if (
            operation == "execute"
            and item["action"] == "reply"
            and payload.get("_aurax_r73") is True
        ):
            return {**receipt, "reason": "R73XReceiptPending"}
        progress("receipt_lookup", True)
        result = program("verify", "const receipt = " + json.dumps(receipt) + ";\n" + VERIFY_JS)
        result["published_at"] = observed_timestamp(result.get("published_at"))
        if result.get("status") == "confirmed" and result.get("verified") is True:
            result["publish_id"] = reference.rsplit("/", 1)[-1]
        checkpoint(result)
        if result.get("status") == "confirmed" and result.get("verified") is True:
            completed_result = result
        return result
    finally:
        if settled:
            # This route only creates task pages: it never acquires a user tab
            # with --tab/--group. Close them after the independent receipt has
            # been saved. Pending requests, drafts and unknown outcomes stay open.
            arguments = ["finish", "--task", task]
            if completed_result is not None:
                arguments.append("--discard")
            try:
                finished = cli(arguments, instance)
                if finished.get("forcedCleanup") or finished.get("ok") is False:
                    raise BackendError("TabbitFinishIncomplete")
            except BackendError:
                if completed_result is None:
                    raise
                # Cleanup cannot turn an already verified publication into a
                # failed send. Expose the incomplete cleanup for diagnostics.
                completed_result["browser_cleanup_state"] = "incomplete"
            else:
                if completed_result is not None:
                    completed_result["browser_cleanup_state"] = "closed"

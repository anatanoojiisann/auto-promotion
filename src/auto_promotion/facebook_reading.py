"""Bounded read-only Facebook discovery through a registered Tabbit session."""

import json
import logging
import re
import uuid
from pathlib import Path
from urllib.parse import urlparse

from .backends.tabbit import cli
from .backends.common import BackendError
from .meta_browser import MetaBrowser, identity_matches
from .routing import route_for

READ_LANE_WAIT_SECONDS = 20
LOG = logging.getLogger(__name__)


def tabbit_read_call(stage, arguments, instance, **kwargs):
    from .core import Conflict

    try:
        return cli(arguments, instance, **kwargs)
    except (RuntimeError, OSError) as error:
        code = error.safe_code if isinstance(error, BackendError) else type(error).__name__
        diagnostic = getattr(error, "browser_diagnostic", "")
        if diagnostic in {
            "TabbitCliTimeout", "TabbitCliAccessDenied", "TabbitCliLaunchFailed",
            "TabbitCliExited", "TabbitCliInvalidResponse", "TabbitCliRejected",
        }:
            code = f"{code}/{diagnostic}"
        raise Conflict(f"FacebookRead{stage}: {code}") from None


def read(engine, account_id, instance, query="", target="", group=""):
    from .core import Conflict

    if not re.fullmatch(r"[0-9A-F]{16}", instance or ""):
        raise Conflict("FacebookTabbitInstanceRequired")
    if sum(bool(value) for value in (query, target, group)) != 1 or len(query) > 200:
        raise Conflict("FacebookReadTargetOrQueryRequired")
    if group:
        group_url = urlparse(group)
        if (group_url.scheme != "https" or group_url.netloc != "www.facebook.com"
                or group_url.query or group_url.fragment
                or not re.fullmatch(r"/groups/[A-Za-z0-9._-]+/?", group_url.path)):
            raise Conflict("FacebookInvalidGroupTarget")
    if target:
        url = urlparse(target)
        if (url.scheme != "https" or url.netloc != "www.facebook.com" or url.fragment
                or not re.fullmatch(r"/groups/[A-Za-z0-9._-]+/(?:posts|permalink)/[0-9]+/?", url.path)):
            raise Conflict("FacebookInvalidContextTarget")
    account = engine.account(account_id)
    if account["platform"] != "facebook" or account["mode"] != "live":
        raise Conflict("LiveFacebookAccountRequired")
    meta = MetaBrowser(engine)
    connection = meta.connection(account_id)
    if connection["browser"] != "tabbit" or not identity_matches(connection, connection["observation"], engine.clock()):
        raise Conflict("FacebookIdentityRecheckRequired")
    task = "Facebook read " + uuid.uuid4().hex
    request_id = "read-" + uuid.uuid4().hex
    payload = json.dumps({"query": query, "target": target, "group": group, "profile": connection["profile_url"],
                          "identity": connection["identity"]}, ensure_ascii=False)
    script = r'''
const input = INPUT;
let step = "profile_navigation";
try {
  await page.goto(input.profile, {waitUntil: "domcontentloaded", timeout: 30000});
  step = "identity_check";
  let verified = false;
  for (let attempt = 0; attempt < 15 && !verified; attempt++) {
    verified = await page.evaluate(({identity}) => {
      const visible = n => n.getClientRects().length > 0 && getComputedStyle(n).visibility === "visible";
      return [...document.querySelectorAll('[data-pagelet="ProfileActions"]')].some(group => {
        const links = [...group.querySelectorAll('a[href]')].filter(visible).map(a => new URL(a.href));
        return links.some(u => u.origin === location.origin && u.pathname === '/profile.php' && u.searchParams.get('id') === identity && u.searchParams.has('fb_profile_edit_entry_point')) && links.some(u => u.origin === location.origin && /^\/stories\/create\/?$/.test(u.pathname));
      });
    }, input);
    if (!verified) await page.waitForTimeout(600);
  }
  if (!verified) return {read_state:"identity_unverified", observations:[], external_interactions:0};
  const url = input.target || input.group || 'https://www.facebook.com/search/posts/?q=' + encodeURIComponent(input.query);
  step = "target_navigation";
  await page.goto(url, {waitUntil:"domcontentloaded", timeout:30000});
  step = "extract_results";
  await page.waitForTimeout(3500);
  if (input.target) {
    const more = page.getByRole('button', {name:/^(查看更多评论|查看之前的评论|View more comments|View previous comments)$/i});
    for (let i = 0; i < 2; i++) {
      if (!await more.count() || !await more.first().isVisible()) break;
      await more.first().click({timeout:3000}).catch(() => {});
      await page.waitForTimeout(1000);
    }
  }
  const snapshots = [];
  const rounds = input.group ? 5 : input.target ? 3 : 1;
  for (let round = 0; round < rounds; round++) {
  const data = await page.evaluate((target) => {
    const dialogs = [...document.querySelectorAll('[role="dialog"]')].filter(node => node.getClientRects().length);
    const text = (target && dialogs.length ? dialogs[dialogs.length - 1].innerText : document.body?.innerText) || '';
    const articles = [...document.querySelectorAll('[role="article"]')].filter(a => a.getClientRects().length).slice(0,25).map(a => ({
      text: (a.innerText || '').slice(0,2800),
      links: [...a.querySelectorAll('a[href]')].map(a => {
        const u = new URL(a.href);
        const group = u.pathname.match(/^\/groups\/([A-Za-z0-9._-]+)\/$/);
        const post = u.searchParams.get('multi_permalinks');
        return {text:(a.innerText || '').slice(0,120), href: group && /^\d+$/.test(post || '') ? u.origin + '/groups/' + group[1] + '/posts/' + post + '/' : u.origin + u.pathname};
      }).filter(a => /^https:\/\/www\.facebook\.com\//.test(a.href)).slice(0,16)
    }));
    const controls = [...document.querySelectorAll('button,[role="button"],[role="menuitem"]')].filter(a => a.getClientRects().length).map(a => (a.innerText || a.getAttribute('aria-label') || '').trim()).filter(Boolean).slice(0,100);
    return {url:location.href, title:document.title, body_excerpt:text.slice(0,4000), controls, articles};
  }, input.target);
  snapshots.push(data);
  if (round + 1 < rounds) {
    await page.mouse.wheel(0, 1800);
    await page.waitForTimeout(1800);
  }
  }
  const articles = [...new Map(snapshots.flatMap(s => s.articles).filter(a => a.text).map(a => [a.text, a])).values()];
  const controls = [...new Set(snapshots.flatMap(s => s.controls))];
  const context = [...new Set(snapshots.map(s => s.body_excerpt).filter(Boolean))];
  return {...snapshots[0], context, controls, articles, read_state:"observed", observed_at:Date.now()/1000, coverage_complete:false, chronological_order_verified:false, pages_observed:rounds, external_interactions:0};
} catch (error) {
  return {read_state:"error", failure_step:step, reason:error?.name === "TimeoutError" ? "BrowserTimeout" : "BrowserReadFailed", external_interactions:0};
} finally { await page.close().catch(() => {}); }
'''.replace("INPUT", payload, 1)
    settled = False
    with engine.lanes.acquire(
        account_id, resource=route_for(account, {}).resource, read_wait_seconds=READ_LANE_WAIT_SECONDS,
    ):
        current = meta.connection(account_id)
        if (
            any(current[key] != connection[key] for key in ("browser", "profile_url", "identity"))
            or not identity_matches(current, current["observation"], engine.clock())
        ):
            raise Conflict("FacebookIdentityRecheckRequired")
        try:
            result = tabbit_read_call(
                "Launch", ["nodejs", "--task", task, "--request-id", request_id, "--timeout-ms", "75000"],
                instance, code=script, timeout_seconds=85,
            )
            if result.get("status") in {"queued", "running"}:
                result = tabbit_read_call(
                    "Receipt", ["receipt", "--task", task, "--request-id", request_id, "--wait-ms", "60000"],
                    instance, timeout_seconds=65,
                )
            settled = result.get("status") in {"succeeded", "failed", "interrupted"}
            if result.get("status") != "succeeded":
                raise Conflict("FacebookReadFailedOrPending")
            body = result.get("result", {})
            value = body.get("value")
            if value is None and body.get("type") == "inline":
                value = body.get("value")
            if value is None and body.get("type") == "file" and body.get("path"):
                path = Path(body["path"])
                if path.is_file() and path.stat().st_size <= 1_000_000:
                    value = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                raise Conflict("FacebookReadResultUnavailable")
            return value
        finally:
            if settled:
                try:
                    tabbit_read_call("Cleanup", ["finish", "--task", task], instance)
                except Conflict as error:
                    LOG.warning("%s", error)

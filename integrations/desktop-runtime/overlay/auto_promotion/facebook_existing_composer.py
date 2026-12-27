"""Read a known diagnostic draft in an already-open Facebook page; never type or send."""

import json
import re
import uuid
from urllib.parse import urlparse

from .backends.tabbit_result import read_object
from .facebook_reading import tabbit_read_call
from .meta_browser import MetaBrowser
from .routing import route_for


def inspect(engine, account_id, instance, target, author):
    from .core import Conflict

    url = urlparse(target)
    if (
        url.scheme != "https"
        or url.netloc != "www.facebook.com"
        or url.query
        or url.fragment
        or not re.fullmatch(r"/groups/[A-Za-z0-9._-]+/posts/[0-9]+/?", url.path)
    ):
        raise Conflict("FacebookInvalidContextTarget")
    if not re.fullmatch(r"[0-9A-F]{16}", instance or "") or not author.strip():
        raise Conflict("FacebookComposerInputInvalid")
    account = engine.account(account_id)
    connection = MetaBrowser(engine).connection(account_id)
    if (
        account["platform"] != "facebook"
        or account["mode"] != "live"
        or account.get("disabled")
        or connection["browser"] != "tabbit"
    ):
        raise Conflict("FacebookIdentityRecheckRequired")
    payload = json.dumps(
        {
            "profile": connection["profile_url"],
            "identity": connection["identity"],
            "target": target,
            "author": author.strip(),
        },
        ensure_ascii=False,
    )
    script = r"""
const input = INPUT;
let step = 'identity';
try {
  await page.goto(input.profile, {waitUntil:'domcontentloaded', timeout:30000});
  let verified = false;
  for (let i=0; i<15 && !verified; i++) {
    verified = await page.evaluate(({identity}) => {
      const visible = n => n.getClientRects().length && getComputedStyle(n).visibility === 'visible';
      return [...document.querySelectorAll('[data-pagelet="ProfileActions"]')].some(group => {
        const links=[...group.querySelectorAll('a[href]')].filter(visible).map(a=>new URL(a.href));
        return links.some(u=>u.origin===location.origin && u.pathname==='/profile.php' && u.searchParams.get('id')===identity && u.searchParams.has('fb_profile_edit_entry_point')) &&
          links.some(u=>u.origin===location.origin && /^\/stories\/create\/?$/.test(u.pathname));
      });
    }, input);
    if (!verified) await page.waitForTimeout(600);
  }
  if (!verified) return {read_state:'identity_unverified', external_interactions:0};
  step='existing_pages';
  const wanted = new URL(input.target).pathname.replace(/\/$/,'');
  const browser = page.context().browser();
  const contexts = browser ? browser.contexts() : [page.context()];
  const pages = contexts.flatMap(context => context.pages()).filter(p => { try {const u=new URL(p.url()); return u.origin==='https://www.facebook.com' && u.pathname.replace(/\/$/,'')===wanted;} catch {return false;} });
  const observed=[];
  for (const p of pages) observed.push(await p.evaluate(({author}) => {
    const visible=n=>n.getClientRects().length && getComputedStyle(n).visibility!=='hidden';
    const dialogs=[...document.querySelectorAll('[role="dialog"]')].filter(visible);
    const leaves=dialogs.filter(d=>!dialogs.some(o=>o!==d && d.contains(o)));
    const hits=leaves.filter(d=>(d.innerText||'').includes(author)).flatMap(d=>
      [...d.querySelectorAll('textarea,[role="textbox"][contenteditable]')].filter(visible).filter(e=>(e.value??e.innerText??'').trim()==='temporary composer check').map(editor=>({d,editor})));
    if(hits.length!==1) return {matches:0};
    const {d,editor}=hits[0], form=editor.closest('form');
    const attrs=n=>Object.fromEntries(['role','aria-label','title','type','tabindex','aria-disabled','data-testid'].map(k=>[k,n.getAttribute(k)]).filter(([,v])=>v!==null));
    const icons=[...(form||d).querySelectorAll('svg')].filter(visible).slice(-30).map(svg=>({
      markup:svg.outerHTML.slice(0,2000),
      chain:[svg,svg.parentElement,svg.parentElement?.parentElement,svg.parentElement?.parentElement?.parentElement].filter(Boolean).map(n=>({tag:n.tagName,attrs:attrs(n)}))
    }));
    const controls=[...d.querySelectorAll('button,[role="button"],input[type="submit"]')].filter(visible).slice(-60).map(n=>({tag:n.tagName,attrs:attrs(n),in_form:!!form&&form.contains(n)}));
    return {matches:1,editor_in_form:!!form,controls,icons};
  }, {author:input.author}));
  return {read_state:'observed',contexts_considered:contexts.length,pages_considered:pages.length,observations:observed,external_interactions:0,typed:false,submitted:false};
} catch (error) {
  return {read_state:'error',failure_step:step,reason:error?.name==='TimeoutError'?'BrowserTimeout':'BrowserReadFailed',external_interactions:0};
} finally {await page.close().catch(()=>{});}
""".replace("INPUT", payload, 1)
    task = "Facebook existing composer " + uuid.uuid4().hex
    request_id = "inspect-" + uuid.uuid4().hex
    settled = False
    with engine.lanes.acquire(
        account_id, resource=route_for(account, {}).resource, read_wait_seconds=20
    ):
        current = MetaBrowser(engine).connection(account_id)
        if any(current[k] != connection[k] for k in ("browser", "profile_url", "identity")):
            raise Conflict("FacebookIdentityRecheckRequired")
        try:
            result = tabbit_read_call(
                "Launch",
                ["nodejs", "--task", task, "--request-id", request_id, "--timeout-ms", "75000"],
                instance,
                code=script,
                timeout_seconds=85,
            )
            initial_task = (result.get("task") or {}).get("taskId")
            if result.get("status") in {"queued", "running"}:
                result = tabbit_read_call(
                    "Receipt",
                    ["receipt", "--task", task, "--request-id", request_id, "--wait-ms", "60000"],
                    instance,
                    timeout_seconds=65,
                )
            settled = result.get("status") in {"succeeded", "failed", "interrupted"}
            if result.get("status") != "succeeded":
                raise Conflict("FacebookComposerReadFailedOrPending")
            return read_object(result, request_id, initial_task=initial_task)
        finally:
            if settled:
                tabbit_read_call("Cleanup", ["finish", "--task", task], instance)

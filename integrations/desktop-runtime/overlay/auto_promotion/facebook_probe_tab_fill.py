"""Clear only our known diagnostic draft in one explicitly selected existing tab."""

import json
import logging
import re
import uuid
from urllib.parse import urlparse

from .backends.tabbit_result import read_object
from .facebook_reading import tabbit_read_call
from .meta_browser import MetaBrowser
from .routing import route_for


def clean(engine, account_id, instance, target, author, tab_id):
    from .core import Conflict

    url = urlparse(target)
    if (
        not re.fullmatch(r"[0-9A-F]{16}", instance or "")
        or type(tab_id) is not int
        or tab_id <= 0
        or url.scheme != "https"
        or url.netloc != "www.facebook.com"
        or url.query
        or url.fragment
        or not re.fullmatch(r"/groups/[A-Za-z0-9._-]+/posts/[0-9]+/?", url.path)
        or not author.strip()
    ):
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
    payload = json.dumps({"target": target, "author": author.strip()}, ensure_ascii=False)
    script = r"""
const input=INPUT;
const guard=await page.evaluate(({target,author})=>{
 const visible=n=>n.getClientRects().length&&getComputedStyle(n).visibility!=='hidden';
 const norm=s=>String(s||'').replace(/\s+/g,' ').trim();
 if(location.origin!=='https://www.facebook.com'||location.pathname.replace(/\/$/,'')!==new URL(target).pathname.replace(/\/$/,'')) return {ok:false,reason:'ExactTargetRequired'};
 const ds=[...document.querySelectorAll('[role="dialog"]')].filter(visible), leaves=ds.filter(d=>!ds.some(o=>o!==d&&d.contains(o)));
 if(leaves.length!==1) return {ok:false,reason:'UniqueDialogRequired'};
 const d=leaves[0];
 const articles=[...d.querySelectorAll('article,[role="article"]')].filter(visible).filter(a=>norm(a.innerText).includes(author)&&[...a.querySelectorAll('a[href]')].some(x=>new URL(x.href).pathname.replace(/\/$/,'')===new URL(target).pathname.replace(/\/$/,'')));
 const editors=[...d.querySelectorAll('textarea,[role="textbox"][contenteditable]')].filter(visible);
 if(articles.length!==1||editors.length!==1) return {ok:false,reason:'UniqueEditorRequired'};
 const e=editors[0], value=(e.value??e.innerText??'').trim();
 if(value!=='temporary composer check') return {ok:false,reason:value?'DifferentDraftPreserved':'AlreadyEmpty'};
 const form=e.closest('form'), region=form&&d.contains(form)?form:d;
 const buttons=[...region.querySelectorAll('button,[role="button"],input[type="submit"]')].filter(visible).map(n=>({label:n.getAttribute('aria-label')||'',disabled:!!n.disabled||n.getAttribute('aria-disabled')==='true'}));
 return {ok:true,buttons,editor_in_form:!!form};
},input);
if(!guard.ok) return {...guard,submitted:false,typed:false,cleared:false};
const editor=page.locator('[role="dialog"]:visible textarea:visible, [role="dialog"]:visible [role="textbox"][contenteditable]:visible');
if(await editor.count()!==1) return {ok:false,reason:'UniqueEditorRequired',submitted:false,typed:false,cleared:false};
const before=await editor.evaluate(e=>(e.value??e.innerText??'').trim());
if(before!=='temporary composer check') return {ok:false,reason:'DraftChanged',submitted:false,typed:false,cleared:false};
try {
 await editor.fill('',{timeout:5000});
 await page.waitForTimeout(300);
 const after=await editor.evaluate(e=>(e.value??e.innerText??'').trim());
 return {ok:!after,reason:after?'CleanupUnverified':'Cleared',submitted:false,typed:false,cleared:!after,buttons:guard.buttons,editor_in_form:guard.editor_in_form};
} catch {return {ok:false,reason:'CleanupUnverified',submitted:false,typed:false,cleared:false,buttons:guard.buttons};}
""".replace("INPUT", payload, 1)
    task = "Facebook clear diagnostic " + uuid.uuid4().hex
    request_id = "clear-" + uuid.uuid4().hex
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
                [
                    "nodejs",
                    "--task",
                    task,
                    "--claim",
                    "tab:" + str(tab_id),
                    "--request-id",
                    request_id,
                    "--timeout-ms",
                    "75000",
                ],
                instance,
                code=script,
                timeout_seconds=85,
            )
            initial = (result.get("task") or {}).get("taskId")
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
            return read_object(result, request_id, initial_task=initial)
        finally:
            if settled:
                try:
                    tabbit_read_call("Cleanup", ["finish", "--task", task], instance)
                except Conflict as error:
                    logging.getLogger(__name__).warning("%s", error)

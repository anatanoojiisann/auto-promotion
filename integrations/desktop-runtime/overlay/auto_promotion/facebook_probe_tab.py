"""Inspect a specific unowned tab and remove only our exact diagnostic draft."""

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
return await page.evaluate(async ({target,author})=>{
 const visible=n=>n.getClientRects().length&&getComputedStyle(n).visibility!=='hidden';
 const norm=s=>String(s||'').replace(/\s+/g,' ').trim();
 const expected='temporary composer check';
 const result={read_state:'blocked',submitted:false,typed:false,cleared:false};
 if(location.origin!=='https://www.facebook.com'||location.pathname.replace(/\/$/,'')!==new URL(target).pathname.replace(/\/$/,'')){result.reason='ExactTargetRequired';return result;}
 const dialogs=[...document.querySelectorAll('[role="dialog"]')].filter(visible);
 const leaves=dialogs.filter(d=>!dialogs.some(o=>o!==d&&d.contains(o)));
 if(leaves.length!==1){result.reason='UniqueDialogRequired';return result;}
 const dialog=leaves[0];
 const articles=[...dialog.querySelectorAll('article,[role="article"]')].filter(visible).filter(a=>norm(a.innerText).includes(author)&&[...a.querySelectorAll('a[href]')].some(x=>new URL(x.href).pathname.replace(/\/$/,'')===new URL(target).pathname.replace(/\/$/,'')));
 const editors=[...dialog.querySelectorAll('textarea,[role="textbox"][contenteditable]')].filter(visible);
 if(articles.length!==1||editors.length!==1){result.reason='UniqueEditorRequired';return result;}
 const editor=editors[0], value=(editor.value??editor.innerText??'').trim();
 if(value!==expected){result.reason=value?'DifferentDraftPreserved':'AlreadyEmpty';return result;}
 const form=editor.closest('form');
 const attrs=n=>Object.fromEntries(['role','aria-label','title','type','tabindex','aria-disabled','data-testid'].map(k=>[k,n.getAttribute(k)]).filter(([,v])=>v!==null));
 const rect=n=>{const r=n.getBoundingClientRect();return {x:Math.round(r.x),y:Math.round(r.y),w:Math.round(r.width),h:Math.round(r.height)};};
 result.controls=[...dialog.querySelectorAll('button,[role="button"],input[type="submit"]')].filter(visible).slice(-50).map(n=>({tag:n.tagName,attrs:attrs(n),in_form:!!form&&form.contains(n),rect:rect(n),svgs:[...n.querySelectorAll('svg')].slice(0,3).map(s=>({markup:s.outerHTML.slice(0,1500),color:getComputedStyle(s).color,fill:getComputedStyle(s).fill}))}));
 result.icons=[...dialog.querySelectorAll('svg')].filter(visible).slice(-30).map(s=>({markup:s.outerHTML.slice(0,1500),rect:rect(s),color:getComputedStyle(s).color,fill:getComputedStyle(s).fill,chain:[s.parentElement,s.parentElement?.parentElement,s.parentElement?.parentElement?.parentElement].filter(Boolean).map(n=>({tag:n.tagName,attrs:attrs(n),in_form:!!form&&form.contains(n)}))}));
 result.editor_rect=rect(editor);result.form_rect=form?rect(form):null;
 if(!editor.isConnected||(editor.value??editor.innerText??'').trim()!==expected){result.reason='DraftChanged';return result;}
 editor.focus();
 if(document.activeElement!==editor){result.reason='EditorFocusUnavailable';return result;}
 if(editor.tagName==='TEXTAREA') editor.select();
 else {const range=document.createRange();range.selectNodeContents(editor);const selection=getSelection();selection.removeAllRanges();selection.addRange(range);}
 document.execCommand('delete');
 await new Promise(resolve=>setTimeout(resolve,250));
 result.cleared=!(editor.value??editor.innerText??'').trim();
 result.read_state=result.cleared?'observed':'cleanup_unverified';
 return result;
},input);
""".replace("INPUT", payload, 1)
    task = "Facebook clean diagnostic " + uuid.uuid4().hex
    request_id = "clean-" + uuid.uuid4().hex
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
                try:
                    tabbit_read_call("Cleanup", ["finish", "--task", task], instance)
                except Conflict as error:
                    logging.getLogger(__name__).warning("%s", error)

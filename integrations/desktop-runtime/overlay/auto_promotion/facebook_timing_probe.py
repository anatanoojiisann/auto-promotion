"""Measure composer readiness in one scratch tab; clear the exact draft, never submit."""

import json
import logging
import re
import uuid
from urllib.parse import urlparse

from .backends.tabbit_result import read_object
from .facebook_reading import tabbit_read_call
from .meta_browser import MetaBrowser
from .routing import route_for


def inspect(engine, account_id, instance, target, author, tab_id):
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
const input=INPUT, marker='temporary composer check';
const selector='[role="dialog"]:visible textarea:visible, [role="dialog"]:visible [role="textbox"][contenteditable]:visible';
const out={submitted:false,typed:false,cleared:false,samples:[]};
const guard=await page.evaluate(({target,author})=>{
 const visible=n=>n.getClientRects().length&&getComputedStyle(n).visibility!=='hidden';
 if(location.origin!=='https://www.facebook.com'||location.pathname.replace(/\/$/,'')!==new URL(target).pathname.replace(/\/$/,'')) return 'ExactTargetRequired';
 const ds=[...document.querySelectorAll('[role="dialog"]')].filter(visible), leaves=ds.filter(d=>!ds.some(o=>o!==d&&d.contains(o)));
 if(leaves.length!==1)return 'UniqueDialogRequired';
 const articles=[...leaves[0].querySelectorAll('article,[role="article"]')].filter(visible).filter(a=>(a.innerText||'').includes(author)&&[...a.querySelectorAll('a[href]')].some(x=>new URL(x.href).pathname.replace(/\/$/,'')===new URL(target).pathname.replace(/\/$/,'')));
 return articles.length===1?'ok':'UniqueTargetArticleRequired';
},input);
if(guard!=='ok') return {...out,reason:guard};
const editor=page.locator(selector);
if(await editor.count()!==1) return {...out,reason:'UniqueEditorRequired'};
const initial=await editor.evaluate(e=>(e.value??e.innerText??'').trim());
if(initial) return {...out,reason:'ExistingDraftPreserved'};
try {
 const initialResult=await page.evaluate((marker)=>{
  const visible=n=>n.getClientRects().length&&getComputedStyle(n).visibility!=='hidden';
  const editors=[...document.querySelectorAll('[role="dialog"] textarea,[role="dialog"] [role="textbox"][contenteditable]')].filter(visible);
  if(editors.length!==1)return {inserted:false,reason:'UniqueEditorRequired'};
  const e=editors[0];if((e.value??e.innerText??'').trim())return {inserted:false,reason:'ExistingDraftPreserved'};
  e.focus();if(document.activeElement!==e)return {inserted:false,reason:'EditorFocusUnavailable'};
  if(e.tagName==='TEXTAREA')e.setSelectionRange(0,0);else {const r=document.createRange();r.selectNodeContents(e);r.collapse(true);const s=getSelection();s.removeAllRanges();s.addRange(r);}
  const inserted=document.execCommand('insertText',false,marker);
  return {inserted,retained:(e.value??e.innerText??'').trim()===marker,connected:e.isConnected,focused:document.hasFocus(),visibility:document.visibilityState};
 },marker);
 out.typed=!!(initialResult.inserted||initialResult.retained);out.initial=initialResult;
 if(!initialResult.inserted){out.reason=initialResult.reason||'InsertionUnavailable';return out;}
 for(let i=0;i<8;i++){
  if(i)await page.waitForTimeout(500);
  const sample=await page.evaluate((marker)=>{
   const visible=n=>n.getClientRects().length&&getComputedStyle(n).visibility!=='hidden';
   const dialogs=[...document.querySelectorAll('[role="dialog"]')].filter(visible);
   const leaves=dialogs.filter(d=>!dialogs.some(o=>o!==d&&d.contains(o)));
   if(leaves.length!==1)return {dialog_count:leaves.length};
   const editors=[...leaves[0].querySelectorAll('textarea,[role="textbox"][contenteditable]')].filter(visible);
   if(editors.length!==1)return {editor_count:editors.length};
   const e=editors[0],d=leaves[0],form=e.closest('form'),region=form&&d.contains(form)?form:d;
   const buttons=[...region.querySelectorAll('button,[role="button"],input[type="submit"]')].filter(visible).filter(n=>/^(post|send|comment|post comment|发布|发布评论|发布留言|發佈|發佈留言|發佈評論|发表|发表评论|發表|發表留言|發表評論|发送|發送)$/i.test((n.getAttribute('aria-label')||n.innerText||'').trim()));
   return {editor_count:1,retained:(e.value??e.innerText??'').trim()===marker,button_count:buttons.length,disabled:buttons.map(n=>!!n.disabled||n.getAttribute('aria-disabled')==='true'),focused:document.hasFocus(),visibility:document.visibilityState};
  },marker);
  out.samples.push(sample);
 }
 out.reason='Observed';
} catch {out.reason='ProbeReadFailed';}
finally {
 if(out.typed){
  try {
   if(await editor.count()===1 && await editor.evaluate(e=>(e.value??e.innerText??'').trim())===marker){
    await editor.fill('',{timeout:5000});await page.waitForTimeout(300);
    out.cleared=!(await editor.evaluate(e=>(e.value??e.innerText??'').trim()));
   }
  } catch {out.cleared=false;}
 }
}
return out;
""".replace("INPUT", payload, 1)
    task = "Facebook readiness diagnostic " + uuid.uuid4().hex
    request_id = "readiness-" + uuid.uuid4().hex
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

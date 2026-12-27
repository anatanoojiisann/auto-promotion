"""Inspect a Facebook composer in a scratch tab, clearing an exact test draft in-page."""

import json
import logging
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
const input=INPUT;
let step='identity';
try {
  await page.goto(input.profile,{waitUntil:'domcontentloaded',timeout:30000});
  let verified=false;
  for(let i=0;i<15 && !verified;i++) {
    verified=await page.evaluate(({identity})=>{
      const visible=n=>n.getClientRects().length && getComputedStyle(n).visibility==='visible';
      return [...document.querySelectorAll('[data-pagelet="ProfileActions"]')].some(group=>{
        const links=[...group.querySelectorAll('a[href]')].filter(visible).map(a=>new URL(a.href));
        return links.some(u=>u.origin===location.origin && u.pathname==='/profile.php' && u.searchParams.get('id')===identity && u.searchParams.has('fb_profile_edit_entry_point')) && links.some(u=>u.origin===location.origin && /^\/stories\/create\/?$/.test(u.pathname));
      });
    },input);
    if(!verified) await page.waitForTimeout(600);
  }
  if(!verified) return {read_state:'identity_unverified',submitted:false};
  step='target';
  await page.goto(input.target,{waitUntil:'domcontentloaded',timeout:30000});
  await page.waitForTimeout(3000);
  step='probe';
  const result=await page.evaluate(async ({target,author})=>{
    const visible=n=>n.getClientRects().length && getComputedStyle(n).visibility!=='hidden';
    const norm=s=>String(s||'').replace(/\s+/g,' ').trim();
    const marker='temporary composer check';
    const output={read_state:'blocked',submitted:false,draft_edited:false,restored:false};
    const dialogs=[...document.querySelectorAll('[role="dialog"]')].filter(visible);
    const leaves=dialogs.filter(d=>!dialogs.some(o=>o!==d&&d.contains(o)));
    if(location.origin!=='https://www.facebook.com'||location.pathname.replace(/\/$/,'')!==new URL(target).pathname.replace(/\/$/,'')||leaves.length!==1) {output.reason='ExactDialogRequired';return output;}
    const dialog=leaves[0];
    const articles=[...dialog.querySelectorAll('article,[role="article"]')].filter(visible).filter(a=>norm(a.innerText).includes(author)&&[...a.querySelectorAll('a[href]')].some(x=>new URL(x.href).pathname.replace(/\/$/,'')===new URL(target).pathname.replace(/\/$/,'')));
    const editors=[...dialog.querySelectorAll('textarea,[role="textbox"][contenteditable]')].filter(visible);
    if(articles.length!==1||editors.length!==1){output.reason='UniqueEditorRequired';return output;}
    const editor=editors[0], initial=(editor.value??editor.innerText??'').trim();
    if(initial){output.reason='ExistingDraftPreserved';return output;}
    let inserted=false;
    try {
      editor.focus();
      if(document.activeElement!==editor){output.reason='EditorFocusUnavailable';return output;}
      if(editor.tagName==='TEXTAREA') editor.setSelectionRange(0,0);
      else {const range=document.createRange();range.selectNodeContents(editor);range.collapse(true);const selection=getSelection();selection.removeAllRanges();selection.addRange(range);}
      inserted=document.execCommand('insertText',false,marker);
      output.draft_edited=inserted;
      if(!inserted || (editor.value??editor.innerText??'').trim()!==marker){output.reason='InsertionUnavailable';return output;}
      await new Promise(resolve=>setTimeout(resolve,800));
      if(!editor.isConnected || (editor.value??editor.innerText??'').trim()!==marker){output.reason='EditorChanged';return output;}
      const form=editor.closest('form');
      const attrs=n=>Object.fromEntries(['role','aria-label','title','type','tabindex','aria-disabled','data-testid'].map(k=>[k,n.getAttribute(k)]).filter(([,v])=>v!==null));
      const rect=n=>{const r=n.getBoundingClientRect();return {x:Math.round(r.x),y:Math.round(r.y),w:Math.round(r.width),h:Math.round(r.height)};};
      output.controls=[...dialog.querySelectorAll('button,[role="button"],input[type="submit"]')].filter(visible).slice(-50).map(n=>({tag:n.tagName,attrs:attrs(n),in_form:!!form&&form.contains(n),rect:rect(n),svgs:[...n.querySelectorAll('svg')].slice(0,3).map(s=>({markup:s.outerHTML.slice(0,1500),color:getComputedStyle(s).color,fill:getComputedStyle(s).fill}))}));
      output.icons=[...dialog.querySelectorAll('svg')].filter(visible).slice(-30).map(s=>({markup:s.outerHTML.slice(0,1500),rect:rect(s),color:getComputedStyle(s).color,fill:getComputedStyle(s).fill,chain:[s.parentElement,s.parentElement?.parentElement,s.parentElement?.parentElement?.parentElement].filter(Boolean).map(n=>({tag:n.tagName,attrs:attrs(n),in_form:!!form&&form.contains(n)}))}));
      output.editor_rect=rect(editor);output.form_rect=form?rect(form):null;
      output.read_state='observed';
    } catch {output.reason='ProbeReadFailed';}
    finally {
      if(inserted && editor.isConnected && (editor.value??editor.innerText??'').trim()===marker){
        editor.focus();
        if(editor.tagName==='TEXTAREA') editor.select();
        else {const range=document.createRange();range.selectNodeContents(editor);const selection=getSelection();selection.removeAllRanges();selection.addRange(range);}
        document.execCommand('delete');
        await new Promise(resolve=>setTimeout(resolve,250));
        output.restored=!(editor.value??editor.innerText??'').trim();
      }
    }
    return output;
  },{target:input.target,author:input.author});
  return {...result,external_interactions:0};
} catch(error) {return {read_state:'error',failure_step:step,reason:error?.name==='TimeoutError'?'BrowserTimeout':'BrowserReadFailed',submitted:false};}
finally {await page.close().catch(()=>{});}
""".replace("INPUT", payload, 1)
    task = "Facebook atomic composer " + uuid.uuid4().hex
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
                ["nodejs", "--task", task, "--request-id", request_id, "--timeout-ms", "90000"],
                instance,
                code=script,
                timeout_seconds=100,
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


def inspect_pending_probe_tasks(engine, account_id, instance):
    from .core import Conflict

    if not re.fullmatch(r"[0-9A-F]{16}", instance or ""):
        raise Conflict("FacebookComposerInputInvalid")
    account = engine.account(account_id)
    connection = MetaBrowser(engine).connection(account_id)
    if account["platform"] != "facebook" or connection["browser"] != "tabbit":
        raise Conflict("FacebookIdentityRecheckRequired")
    result = tabbit_read_call("Diagnose", ["diagnose"], instance, timeout_seconds=30)
    tasks = result.get("tasks")
    if not isinstance(tasks, list):
        raise Conflict("FacebookProbeInventoryUnavailable")
    selected = [
        item
        for item in tasks
        if isinstance(item, dict)
        and str(item.get("taskName", "")).startswith("Facebook atomic composer ")
    ]
    return {"read_only": True, "tasks": selected}


def inspect_target_tabs(engine, account_id, instance, target):
    from .core import Conflict

    url = urlparse(target)
    if (
        not re.fullmatch(r"[0-9A-F]{16}", instance or "")
        or url.scheme != "https"
        or url.netloc != "www.facebook.com"
        or url.query
        or url.fragment
        or not re.fullmatch(r"/groups/[A-Za-z0-9._-]+/posts/[0-9]+/?", url.path)
    ):
        raise Conflict("FacebookComposerInputInvalid")
    account = engine.account(account_id)
    connection = MetaBrowser(engine).connection(account_id)
    if account["platform"] != "facebook" or connection["browser"] != "tabbit":
        raise Conflict("FacebookIdentityRecheckRequired")
    result = tabbit_read_call("Inventory", ["diagnose"], instance, timeout_seconds=30)
    available = result.get("available")
    claimed = result.get("claimed", [])
    if not isinstance(available, dict) or not isinstance(claimed, list):
        raise Conflict("FacebookProbeInventoryUnavailable")
    target_path = url.path.rstrip("/")
    selected = []
    partial = bool(result.get("truncated") or result.get("partial"))
    for section in [available, *claimed]:
        if not isinstance(section, dict):
            partial = True
            continue
        tabs = list(section.get("tabs") or [])
        for group in section.get("groups") or []:
            if isinstance(group, dict):
                tabs.extend(group.get("tabs") or [])
                partial = partial or bool(group.get("partial"))
        for tab in tabs:
            if not isinstance(tab, dict):
                continue
            observed = urlparse(tab.get("url") or "")
            if (
                observed.scheme == "https"
                and observed.netloc == "www.facebook.com"
                and observed.path.rstrip("/") == target_path
            ):
                selected.append(
                    {
                        "tabId": tab.get("tabId"),
                        "owner": section.get("taskName"),
                        "url": tab.get("url"),
                    }
                )
    return {"read_only": True, "truncated": partial, "target_tabs": selected}

"""Read the signed-in X account and its account-switcher menu via the local MCP."""

import json
import re
import uuid

from .backends.common import BackendError, read_profile
from .backends.tabbit import READ_STATE_JS, cli
from .core import Conflict
from .routing import route_for


def inspect(engine, account_id, target_account_id=None):
    account = engine.account(account_id)
    if account["platform"] != "x" or account["mode"] != "live":
        raise Conflict("LiveXAccountRequired")
    settings = read_profile("x", account["backend_label"])
    expected, instance = settings.get("identity", ""), settings.get("tabbit_instance", "")
    if (
        settings.get("browser_channel") != "tabbit"
        or not re.fullmatch(r"[a-z0-9_]{1,15}", expected)
        or not re.fullmatch(r"[0-9A-F]{16}", instance)
    ):
        raise Conflict("InvalidTabbitConfiguration")
    target = ""
    if target_account_id:
        other = engine.account(target_account_id)
        other_settings = read_profile("x", other["backend_label"])
        target = other_settings.get("identity", "")
        if (
            other["platform"] != "x"
            or other["mode"] != "live"
            or other_settings.get("browser_channel") != "tabbit"
            or other_settings.get("tabbit_instance") != instance
            or not re.fullmatch(r"[a-z0-9_]{1,15}", target)
        ):
            raise Conflict("TabbitAccountBindingMismatch")
    task = "Inspect X switcher " + uuid.uuid4().hex[:12]
    request = "inspect-" + uuid.uuid4().hex
    code = (
        "const expected="
        + json.dumps(expected)
        + "; const target="
        + json.dumps(target)
        + ";\n"
        + READ_STATE_JS
        + r"""
try {
  await page.goto('https://x.com/home', {waitUntil:'domcontentloaded', timeout:45000});
  const blocked=await readOnlyState();
  if (blocked) return {blocked_reason:blocked.reason};
  const button=page.getByTestId('SideNav_AccountSwitcher_Button');
  await button.waitFor({state:'visible', timeout:45000});
  const text=await button.textContent();
  const handles=[...new Set([...text.matchAll(/@([A-Za-z0-9_]{1,15})\b/g)].map(m=>m[1].toLowerCase()))];
  const href=await page.getByRole('link',{name:'Profile',exact:true,includeHidden:true}).getAttribute('href');
  if (handles.length!==1 || handles[0]!==expected || String(href).toLowerCase()!=='/'+expected)
    return {identity_verified:false,current_handles:handles,profile:href};
  await button.click();
  const targetLabel=target ? page.getByText('@'+target,{exact:true}) : null;
  if(targetLabel) await targetLabel.first().waitFor({state:'visible',timeout:5000}).catch(()=>{});
  const targetCount=targetLabel ? await targetLabel.count() : 0;
  const targetAncestors=[];
  for(let i=0;i<Math.min(targetCount,3);i++) {
    const label=targetLabel.nth(i);
    if(await label.isVisible()) targetAncestors.push((await label.locator('xpath=../../..').ariaSnapshot()).slice(0,3000));
  }
  const menus=page.locator('[role="menu"]:visible');
  const candidates=[];
  for (const selector of ['[role="menu"]','[role="dialog"]','[data-testid="Dropdown"]','[data-testid="UserCell"]']) {
    const list=page.locator(selector);
    for(let i=0;i<Math.min(await list.count(),12);i++) {
      const element=list.nth(i);
      if(await element.isVisible()) candidates.push({selector,text:(await element.innerText()).slice(0,800),snapshot:(await element.ariaSnapshot()).slice(0,2000)});
    }
  }
  const bodySnapshot=await page.locator('body').ariaSnapshot();
  return {identity_verified:true,current_handles:handles,profile:href,menu_count:await menus.count(),target_count:targetCount,target_ancestors:targetAncestors,candidates,body_snapshot:bodySnapshot.slice(-18000)};
} finally { await page.close().catch(()=>{}); }
"""
    )
    settled = True
    with engine.lanes.acquire(
        account_id, resource=route_for(account).resource, read_wait_seconds=20
    ):
        try:
            inventory = cli(["create", "--task", task], instance)
            if inventory.get("task", {}).get("reused"):
                raise BackendError("TabbitCheckPending")
            settled = False
            result = cli(
                ["nodejs", "--task", task, "--request-id", request, "--timeout-ms", "60000"],
                instance,
                code=code,
            )
            if result.get("status") in {"queued", "running"}:
                result = cli(
                    ["receipt", "--task", task, "--request-id", request, "--wait-ms", "60000"],
                    instance,
                )
            settled = result.get("status") in {"succeeded", "failed", "interrupted"}
            if not settled:
                raise BackendError("TabbitCheckPending")
            if result.get("status") != "succeeded":
                raise BackendError("TabbitSwitcherInspectionFailed")
            return result.get("result", {}).get("value", {})
        finally:
            if settled:
                cli(["finish", "--task", task], instance)

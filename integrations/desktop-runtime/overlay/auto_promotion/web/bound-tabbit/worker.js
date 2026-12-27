"use strict";
const ENDPOINT = "http://127.0.0.1:8780/api/meta-browser/local-executor";
let running = false;
let config;
const WORKER_BUILD = "0fcb82630a4dff54bcb292407d8dc80c7f355d407e6af1cf69b96014876b321d";
let verifiedBuild = "";
async function verifyTabBuild(tab) {
  const b = await chrome.tabs.sendMessage(tab, {type:"ap-build"}, {frameId:0}).catch(() => null);
  if (!b) return false;
  if (b.content !== WORKER_BUILD || b.profile !== WORKER_BUILD) {
    verifiedBuild = "";
    throw new Error("DesktopScriptBuildMismatch");
  }
  verifiedBuild = WORKER_BUILD;
  return true;
}
async function exchange(operation, data = {}) {
  const response = await fetch(ENDPOINT, {
    method: "POST", credentials: "omit", redirect: "error",
    headers: {"Content-Type": "application/json", Authorization: "Bearer " + config.executorToken},
    body: JSON.stringify({account_id: config.accountId, executor_id: config.executorId,
                          protocol: 1, client_version: chrome.runtime.getManifest().version, operation, worker_build:WORKER_BUILD, content_build:verifiedBuild, ...data}),
    signal: AbortSignal.timeout(20000),
  });
  if (!response.ok) throw new Error("ExecutorRequestUnavailable");
  return response.json();
}
async function message(tab, value, waitMs = 15000) {
  const deadline = Date.now() + waitMs;
  let lastReason;
  while (Date.now() < deadline) {
    const input = ["ap-read-instagram", "ap-read-facebook"].includes(value.type) && deadline - Date.now() <= 1500
      ? {...value, finalPass: true} : value;
    if (!await verifyTabBuild(tab)) {
      if (input.type === "ap-submit") throw new Error("DesktopBuildUnverified");
      if (input.type === "ap-read-instagram" || input.type === "ap-read-facebook") lastReason="DesktopContentBuildNotReady";
      await new Promise(resolve => setTimeout(resolve, 300));
      continue;
    }
    const result = await chrome.tabs.sendMessage(tab, input, {frameId: 0}).catch(() => null);
    if (result && !result.waiting) return result;
    if (config?.platform === "facebook" || value.type==="ap-read-instagram") {
      // A later failed message or unlabelled wait supersedes earlier DOM observations.
      // Do not report an old missing-button observation as the current failure.
      lastReason = result ? (result.reason || (value.type === "ap-fill"
        ? "DesktopEditorUnavailable" : "DesktopContextUnavailable")) : "DesktopContentMessageUnavailable";
    } else if (result?.reason) lastReason = result.reason;
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
  const defaultReason = value.type === "ap-fill" ? "DesktopEditorUnavailable" : "DesktopContextUnavailable";
  throw new Error(lastReason || defaultReason);
}
const facebookComposerWaits = new Set([
  "DesktopEditorFocusUnavailable", "DesktopEditorValueNotRetained",
  "SubmitControlUnavailable", "SubmitControlDisabled",
]);
async function focusFacebookTab(tab, failure) {
  try {
    const active = await chrome.tabs.update(tab, {active: true});
    if (!active?.active) throw new Error(failure);
    const browserWindow = await chrome.windows.get(active.windowId);
    if (browserWindow.state === "minimized") {
      await chrome.windows.update(active.windowId, {state: "normal"});
    }
    if (!browserWindow.focused) {
      const focused = await chrome.windows.update(active.windowId, {focused: true});
      if (!focused?.focused) throw new Error(failure);
    }
  } catch {
    throw new Error(failure);
  }
}
async function prepareEditor(tab, job) {
  const input = {type: "ap-fill", job, config};
  try {
    return await message(tab, input);
  } catch (error) {
    if (config.platform !== "facebook" || !facebookComposerWaits.has(error.message)) throw error;
    // Retry the same scratch tab if a hidden editor hasn't finished mounting.
    await focusFacebookTab(tab, "FacebookComposerWindowFocusFailed");
    return message(tab, input);
  }
}
async function inspectTargetContext(tab, job, rememberPrevious) {
  try {
    return await message(tab, {type: "ap-inspect-context", job, config});
  } catch (error) {
    if (config.platform !== "facebook" ||
        !["FacebookOriginalPostNotReady","FacebookReelMainUnavailable","FacebookReelThreadPending",
          "FacebookCommentEditorNotReady","FacebookReelAuthorUnverified"].includes(error.message)) throw error;
    // Some Facebook layouts mount the original post only in an active tab.
    // Retain the original identity, target, author and submit checks.
    const scratch = await chrome.tabs.get(tab).catch(() => null);
    if (!Number.isInteger(scratch?.windowId)) throw error;
    const previous = (await chrome.tabs.query({active: true, windowId: scratch.windowId}).catch(() => []))[0];
    if (!Number.isInteger(previous?.id) || previous.id === tab) throw error;
    const active = await chrome.tabs.update(tab, {active: true}).catch(() => null);
    if (!active?.active) throw error;
    rememberPrevious(previous);
    return message(tab, {type: "ap-inspect-context", job, config});
  }
}
async function restoreTargetTab(tab, previous) {
  if (!previous || !Number.isInteger(tab)) return;
  const scratch = await chrome.tabs.get(tab).catch(() => null);
  if (!scratch?.active) return;
  const prior = await chrome.tabs.get(previous.id).catch(() => null);
  if (prior?.windowId === scratch.windowId) await chrome.tabs.update(previous.id, {active: true}).catch(() => {});
}
// Reels are a read-only branch. No composer, send guard, fill, or submit messages here.
function isReelComment(payload) {
  return config.platform === "facebook" && payload?.action === "comment" &&
    /^https:\/\/www\.facebook\.com\/reel\/[1-9]\d{0,24}\/?$/.test(payload.target);
}
async function reelProbe(tab, type, spec, limit) {
  const end=Date.now()+limit;
  let last;
  for (;;) {
    const finalPass=Date.now()+1000>=end;
    if (await verifyTabBuild(tab)) {
      last=await chrome.tabs.sendMessage(tab,{type,spec,config:{identity:config.identity,profileUrl:config.profileUrl},finalPass},
                                        {frameId:0}).catch(()=>null);
      if (last && (!last.waiting || finalPass)) return last;
    }
    if (finalPass) return last || {reason:"ContentUnavailable"};
    await new Promise(resolve=>setTimeout(resolve,450));
  }
}
async function reelTab(url, fn) {
  const opts={url,active:false};
  const tabs=await chrome.tabs.query({url:"https://www.facebook.com/*"});
  const host=tabs.find(t=>t.active)||tabs[0];
  if (Number.isInteger(host?.windowId) && host.windowId>=0) opts.windowId=host.windowId;
  const tab=await chrome.tabs.create(opts);
  let previous;
  try {
    const active=(await chrome.tabs.query({windowId:tab.windowId,active:true}))[0];
    if (Number.isInteger(active?.id) && active.id!==tab.id) {
      previous=active;
      await chrome.tabs.update(tab.id,{active:true});
    }
    return await fn(tab.id);
  } finally {
    await restoreTargetTab(tab.id, previous).catch(()=>{});
    await chrome.tabs.remove(tab.id).catch(()=>{});
  }
}
async function reviewedReel(spec) {
  if (!isReelComment(spec) || spec.comment_id && !/^[1-9]\d{0,24}$/.test(spec.comment_id)) throw Error("InvalidReelReview");
  const owner=await identity();
  const permalink=spec.comment_id ? spec.target.replace(/\/$/,'')+'/?comment_id='+spec.comment_id : spec.target;
  let row=await reelTab(permalink,tab=>reelProbe(tab,'ap-reel-row',spec,20000));
  if (spec.comment_id && ['CommentNotVisible','TextNotVisible'].includes(row.reason))
    row=await reelTab(spec.target,tab=>reelProbe(tab,'ap-reel-row',spec,14000));
  let activity=null;
  if (spec.activity && row.reason==='Observed' && row.comment_id) {
    activity=await reelTab('https://www.facebook.com/me/allactivity?category_key=COMMENTSCLUSTER',
      tab=>reelProbe(tab,'ap-reel-activity',{...spec,comment_id:row.comment_id},12000));
    if (activity?.reason==='OwnCommentActivity') await identity();
  }
  return {row,activity,owner,observed_at:Date.now()/1000};
}
async function reelReceipt(tab, job) {
  const base={status:"unknown",observed_at:Date.now()/1000,identity:config.identity};
  try {
    const owner=await identity();
    const {target,text}=job.payload;
    const row=await reelProbe(tab,'ap-reel-row',{target,text},20000);
    return {...base,observed_at:Date.now()/1000,reel_row:row,owner_proof:owner};
  } catch { return base; }
}

async function readReceipt(tab, job) {
  if (isReelComment(job.payload)) return reelReceipt(tab,job);
  const deadline = Date.now() + 15000;
  // A new document can have the right URL before its comment list mounts.
  // Keep checking for a native receipt within this read-only budget.
  while (Date.now() < deadline) {
    const result = await chrome.tabs.sendMessage(tab, {type: "ap-read-receipt", job, config}, {frameId: 0}).catch(() => null);
    if (result?.status === "confirmed") return result;
    await new Promise(resolve => setTimeout(resolve, 500));
  }
  return {status: "unknown", observed_at: Date.now() / 1000, identity: config.identity};
}
async function identity() {
  const facebook = config.platform === "facebook";
  let tab;
  try {
    const options = {url: config.profileUrl, active: false};
    if (facebook) {
      // Tabbit can have no current window for a background extension event.
      // Prefer the window that already hosts the registered browser's Facebook session.
      const tabs = await chrome.tabs.query({url: "https://www.facebook.com/*"});
      const existing = tabs.find(candidate => candidate.active) || tabs[0];
      if (Number.isInteger(existing?.windowId) && existing.windowId >= 0) options.windowId = existing.windowId;
    }
    tab = await chrome.tabs.create(options);
    if (!Number.isInteger(tab?.id)) throw new Error("DesktopIdentityTabOpenFailed");
  } catch {
    throw new Error("DesktopIdentityTabOpenFailed");
  }
  try {
    let observed;
    const deadline = Date.now() + 15000;
    const input = {type: "observe-auto-promotion-identity", profileUrl: config.profileUrl, identity: config.identity};
    do {
      try {
        observed = await message(tab.id, input, facebook ? 5000 : 15000);
      } catch (error) {
        if (!facebook || !["DesktopContentMessageUnavailable", "DesktopContextUnavailable"].includes(error.message)) throw error;
        await focusFacebookTab(tab.id, "FacebookIdentityWindowFocusFailed");
        observed = await message(tab.id, input);
      }
      if (observed.status !== "identity_unverified") break;
      await new Promise(resolve => setTimeout(resolve, 600));
    } while (Date.now() < deadline);
    if (observed.status !== "verified") {
      const reason = {login_required: "DesktopLoginRequired", platform_verification: "DesktopPlatformVerification",
                      account_mismatch: "DesktopIdentityMismatch"}[observed.status];
      throw new Error(reason || "DesktopIdentityUnverified");
    }
    return {identity: config.identity, profile_url: config.profileUrl, browser: config.browser,
            identity_verified: true, observed_at: Date.now() / 1000,
            evidence: "Enrolled browser owner profile controls observed"};
  } finally {
    await chrome.tabs.remove(tab.id).catch(() => {});
  }
}
async function reconcile(saved) {
  if (!saved.guardRequested) {
    return exchange("result", {item_id: saved.item_id, owner: saved.owner,
      receipt: {status: "failed_known", confirmed_not_submitted: true}});
  }
  const tab = await chrome.tabs.create({url: saved.target, active: false});
  try {
    const receipt = await readReceipt(tab.id, saved.job);
    return await exchange("result", {item_id: saved.item_id, owner: saved.owner, receipt});
  } finally {
    await chrome.tabs.remove(tab.id).catch(() => {});
  }
}
async function settle(saved, result) {
  const unresolved = (await chrome.storage.local.get("unresolved")).unresolved || [];
  const next = unresolved.filter(entry => entry.item_id !== saved.item_id);
  if (result.status === "unknown") next.push({...saved, nextCheckAt: Date.now() + 3 * 3600 * 1000});
  await chrome.storage.local.set({unresolved: next.slice(-100), lastResult: result, lastCheckedAt: Date.now()});
  await chrome.storage.local.remove("pending");
}
async function cycle() {
  if (running) return;
  running = true;
  let targetTab;
  let reservation;
  let stage;
  let activeRead;
  let readStage;
  let targetPrevious;
  try {
    config = config || await (await fetch(chrome.runtime.getURL("config.json"))).json();
    const saved = (await chrome.storage.local.get("pending")).pending;
    if (saved) {
      const result = await reconcile(saved);
      // A successful unknown receipt is durable. This item remains read-only.
      await settle(saved, result);
      return;
    }
    const unresolved = (await chrome.storage.local.get("unresolved")).unresolved || [];
    const dueReceipt = unresolved.find(entry => entry.nextCheckAt <= Date.now());
    if (dueReceipt) {
      await settle(dueReceipt, await reconcile(dueReceipt));
      return;
    }
    // Passive check on an existing tab only. Fresh tasks check each new tab.
    if (!verifiedBuild) {
      const tabs = await chrome.tabs.query({url:new URL(config.profileUrl).origin + "/*"});
      for (const t of tabs.slice(0,3)) {
        if (Number.isInteger(t.id) && await verifyTabBuild(t.id).catch(() => false)) break;
      }
    }
    const {job, read_job, reel_review} = await exchange("poll");
    if (reel_review && !job && !read_job) {
      let observation;
      try { observation=await reviewedReel(reel_review); }
      catch (e) {
        observation={error:/^[A-Za-z]{1,64}$/.test(e.message)?e.message:"ReelReaderUnavailable"};
      }
      await exchange("reel_result",{read_id:reel_review.id,observation});
      return;
    }
    if (!job && read_job && (config.platform === "instagram" ||
        (config.platform === "facebook" && config.browser === "tabbit" && config.accountId === config.boundTabbitAccountId && !!config.boundTabbitAccountId))) {
      activeRead = read_job;
      readStage = "identity";
      const fb = config.platform === "facebook";
      if (fb && new URL(read_job.url).origin !== "https://www.facebook.com") throw new Error("FacebookInvalidReadUrl");
      const observation = await identity();
      readStage = "open_post";
      const options = {url:read_job.url, active:false};
      const open = await chrome.tabs.query({url:"https://www.facebook.com/*"});
      const host = open.find(t=>t.active) || open[0];
      if (Number.isInteger(host?.windowId) && host.windowId>=0) options.windowId=host.windowId;
      targetTab = await chrome.tabs.create(options);
      readStage = "observe_content";
      if (fb) {
        const previous = (await chrome.tabs.query({active:true, windowId:targetTab.windowId}))[0];
        if (Number.isInteger(previous?.id) && previous.id !== targetTab.id) {
          targetPrevious = previous;
          await chrome.tabs.update(targetTab.id, {active:true});
        }
      }
      const budget = Math.max(500, Math.min(65000, read_job.expires_at * 1000 - Date.now() - 6000));
      const source = await message(targetTab.id, {type:fb ? "ap-read-facebook" : "ap-read-instagram", targetUrl:read_job.url}, budget);
      readStage = "return_result";
      await exchange("read_result", {read_id:read_job.id, identity_observation:observation, observation:source});
      return;
    }
    if (!job) return;
    reservation = job;
    stage = "identity";
    const observation = await identity();
    stage = "open_target";
    targetTab = await chrome.tabs.create({url: job.payload.target, active: false});
    stage = "review_context";
    const inspected = await inspectTargetContext(targetTab.id, job, previous => {targetPrevious = previous;});
    if (!inspected.ready) throw new Error(inspected.reason || "DesktopContextUnavailable");
    stage = "prepare_editor";
    const filled = await prepareEditor(targetTab.id, job);
    if (!filled.ready) throw new Error(filled.reason || "DesktopEditorUnavailable");
    const proof = {observed_at: Date.now() / 1000, identity: config.identity, browser: config.browser,
                   identity_verified: true, context_verified: true, can_reply: true, no_duplicate: true,
                   payload_hash: job.payload_hash, target: job.payload.target, source_quote: inspected.source_quote,
                   identity_observation: observation, evidence: "Exact target, editor and enabled submit control observed"};
    stage = "begin";
    const begun = await exchange("begin", {item_id: job.item_id, proof});
    stage = null;
    const pending = {item_id: job.item_id, owner: begun.owner, target: job.payload.target, job, guardRequested: false};
    await chrome.storage.local.set({pending});
    pending.guardRequested = true;
    await chrome.storage.local.set({pending});
    const guarded = await exchange("guard", {item_id: job.item_id, owner: begun.owner});
    if (!guarded.allowed || !guarded.submit_once) throw new Error("DesktopGuardDenied");
    // The content script pins the exact DOM controls and permits this item once.
    await message(targetTab.id, {type: "ap-submit", job, config});
    await new Promise((resolve) => setTimeout(resolve, 2500));
    let result;
    if (config.platform === "instagram") {
      result = await reconcile(pending);
    } else {
      await chrome.tabs.reload(targetTab.id);
      const receipt = await readReceipt(targetTab.id, job);
      result = await exchange("result", {item_id: job.item_id, owner: begun.owner, receipt});
    }
    await settle(pending, result);
  } catch (error) {
    if (activeRead && readStage && readStage !== "return_result") {
      const reason = /^[A-Za-z0-9_]{1,80}$/.test(error.message) ? error.message : "InstagramReadUnavailable";
      await exchange("read_error", {read_id:activeRead.id,stage:readStage,reason}).catch(() => {});
    }
    if (reservation && stage) {
      const reason = /^[A-Za-z0-9_]{1,80}$/.test(error.message) ? error.message : "DesktopPreflightFailed";
      await exchange("preflight_error", {item_id: reservation.item_id, reservation_at: reservation.reservation_at,
                     stage, reason}).catch(() => {});
    }
    await chrome.storage.local.set({lastError: error.message, lastCheckedAt: Date.now()});
  } finally {
    if (targetTab) {
      await restoreTargetTab(targetTab.id, targetPrevious);
      await chrome.tabs.remove(targetTab.id).catch(() => {});
    }
    running = false;
  }
}
chrome.runtime.onInstalled.addListener(() => {
  chrome.alarms.create("ap-desktop-executor", {periodInMinutes: 0.5});
  void cycle();
});
chrome.runtime.onStartup.addListener(() => void cycle());
chrome.alarms.onAlarm.addListener(({name}) => {if (name === "ap-desktop-executor") void cycle();});

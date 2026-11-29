"use strict";
const ENDPOINT = "http://127.0.0.1:8780/api/meta-browser/local-executor";
let running = false;
let config;
async function exchange(operation, data = {}) {
  const response = await fetch(ENDPOINT, {
    method: "POST", credentials: "omit", redirect: "error",
    headers: {"Content-Type": "application/json", Authorization: "Bearer " + config.executorToken},
    body: JSON.stringify({account_id: config.accountId, executor_id: config.executorId,
                          protocol: 1, operation, ...data}),
    signal: AbortSignal.timeout(20000),
  });
  if (!response.ok) throw new Error("ExecutorRequestUnavailable");
  return response.json();
}
async function message(tab, value) {
  const deadline = Date.now() + 15000;
  while (Date.now() < deadline) {
    const result = await chrome.tabs.sendMessage(tab, value, {frameId: 0}).catch(() => null);
    if (result && !result.waiting) return result;
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
  throw new Error("DesktopContextUnavailable");
}
async function identity() {
  const tab = await chrome.tabs.create({url: config.profileUrl, active: false});
  try {
    let observed;
    const deadline = Date.now() + 15000;
    do {
      observed = await message(tab.id, {type: "observe-auto-promotion-identity", profileUrl: config.profileUrl, identity: config.identity});
      if (observed.status !== "identity_unverified") break;
      await new Promise(resolve => setTimeout(resolve, 600));
    } while (Date.now() < deadline);
    if (observed.status !== "verified") throw new Error("DesktopIdentityUnverified");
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
    const receipt = await message(tab.id, {type: "ap-read-receipt", job: saved.job, config});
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
    const {job} = await exchange("poll");
    if (!job) return;
    const observation = await identity();
    targetTab = await chrome.tabs.create({url: job.payload.target, active: false});
    const inspected = await message(targetTab.id, {type: "ap-inspect-context", job, config});
    if (!inspected.ready) throw new Error(inspected.reason || "DesktopContextUnavailable");
    const proof = {observed_at: Date.now() / 1000, identity: config.identity, browser: config.browser,
                   identity_verified: true, context_verified: true, can_reply: true, no_duplicate: true,
                   payload_hash: job.payload_hash, target: job.payload.target, source_quote: inspected.source_quote,
                   identity_observation: observation, evidence: "Exact target and unique visible editor observed"};
    const begun = await exchange("begin", {item_id: job.item_id, proof});
    const pending = {item_id: job.item_id, owner: begun.owner, target: job.payload.target, job, guardRequested: false};
    await chrome.storage.local.set({pending});
    const filled = await message(targetTab.id, {type: "ap-fill", job, config});
    if (!filled.ready) throw new Error("DesktopEditorMismatch");
    pending.guardRequested = true;
    await chrome.storage.local.set({pending});
    const guarded = await exchange("guard", {item_id: job.item_id, owner: begun.owner});
    if (!guarded.allowed || !guarded.submit_once) throw new Error("DesktopGuardDenied");
    // The content script pins the exact DOM controls and permits this item once.
    await message(targetTab.id, {type: "ap-submit", job, config});
    await new Promise((resolve) => setTimeout(resolve, 2500));
    await chrome.tabs.reload(targetTab.id);
    const receipt = await message(targetTab.id, {type: "ap-read-receipt", job, config});
    const result = await exchange("result", {item_id: job.item_id, owner: begun.owner, receipt});
    await settle(pending, result);
  } catch (error) {
    await chrome.storage.local.set({lastError: error.message, lastCheckedAt: Date.now()});
  } finally {
    if (targetTab) await chrome.tabs.remove(targetTab.id).catch(() => {});
    running = false;
  }
}
chrome.runtime.onInstalled.addListener(() => {
  chrome.alarms.create("ap-desktop-executor", {periodInMinutes: 0.5});
  void cycle();
});
chrome.runtime.onStartup.addListener(() => void cycle());
chrome.alarms.onAlarm.addListener(({name}) => {if (name === "ap-desktop-executor") void cycle();});

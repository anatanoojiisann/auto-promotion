import {accountId, observerToken, profileUrl} from "./config.mjs";

const ENDPOINT = "http://127.0.0.1:8780/api/meta-browser/local-identity";
const ALARM = "auto-promotion-identity";
let running = false;

async function exchange(message) {
  const response = await fetch(ENDPOINT, {
    method: "POST",
    headers: {"Content-Type": "application/json", Authorization: "Bearer " + observerToken},
    body: JSON.stringify({account_id: accountId, ...message}),
    credentials: "omit",
    redirect: "error",
    signal: AbortSignal.timeout(5000),
  });
  if (!response.ok) throw new Error("Local observer unavailable");
  return response.json();
}

async function inspectProfile() {
  // Always use the enrolled browser profile's own session and a newly loaded page.
  const tab = await chrome.tabs.create({url: profileUrl, active: false});
  try {
    const deadline = Date.now() + 16000;
    let diagnostic = "profile_no_response";
    let previousMismatch;
    while (Date.now() < deadline) {
      const result = await chrome.tabs.sendMessage(
        tab.id, {type: "observe-auto-promotion-identity", profileUrl}, {frameId: 0},
      ).catch(() => null);
      if (result?.status === "account_mismatch") {
        const fingerprint = result.observed_identity || result.diagnostic || "account_mismatch";
        if (fingerprint === previousMismatch) return result;
        previousMismatch = fingerprint;
        diagnostic = "profile_evidence_unstable";
      } else {
        previousMismatch = undefined;
        if (result?.status && result.status !== "identity_unverified") return result;
        if (result?.diagnostic) diagnostic = result.diagnostic;
      }
      await new Promise((resolve) => setTimeout(resolve, 600));
    }
    return {status: "identity_unverified", diagnostic, observed_at: Date.now() / 1000};
  } finally {
    const current = await chrome.tabs.get(tab.id).catch(() => null);
    if (current && !current.active) await chrome.tabs.remove(tab.id).catch(() => {});
  }
}

async function run() {
  if (running || !observerToken) return;
  running = true;
  try {
    const {check} = await exchange({});
    if (check?.profile_url !== profileUrl || !/^[a-f0-9]{32}$/.test(check.id)) return;
    await exchange({ticket: check.id, ...await inspectProfile()});
  } catch {
    // A transport or navigation failure cannot establish an account identity.
  } finally {
    running = false;
  }
}

async function start() {
  if (!await chrome.alarms.get(ALARM)) {
    await chrome.alarms.create(ALARM, {periodInMinutes: 0.5});
  }
  await run();
}

chrome.runtime.onInstalled.addListener(() => void start());
chrome.runtime.onStartup.addListener(() => void start());
chrome.alarms.onAlarm.addListener(({name}) => {
  if (name === ALARM) void run();
});

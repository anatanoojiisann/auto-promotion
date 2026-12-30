"""Deterministic R73 Meta worker assets. Existing enrolled profiles are untouched."""

import hashlib
import json
from pathlib import Path

from . import desktop_site as site
from .executor_version import BOUND_BUILDS, REEL_BUILDS

VERSION = "1.3.12"
SOURCES = {
    site.account("fb_secondary"): "reel-chrome",
    site.account("fb_primary"): "bound-tabbit",
    site.account("ig_primary"): "bound-instagram",
}
BUILDS = {
    site.account(
        "fb_secondary"
    ): "5808e44fc12168c748b25d40b8af06f7a2910897cd4d0ffc4d8391da963a1864",
    site.account("fb_primary"): "8dba1163ce38136474f0e837298a2486205d758490ff2eaec66bf197bfff3de1",
    site.account("ig_primary"): "6a33c7f7b7f095b1e53ed9b397e410a0fcb7760e31515af4ed27770cb777c788",
}

HANDOFF = """async function reconcile(saved) {
  if (saved.guardRequested && saved.job?.r73_defer_receipt === true) {
    return exchange("result", {item_id: saved.item_id, owner: saved.owner,
      receipt: {status:"unknown", r73_deferred:true}});
  }"""

SUBMIT = """    const sent = await message(targetTab.id, {type: "ap-submit", job, config});
    if (job.r73_defer_receipt === true) {
      // Keep the submitting tab alive for its existing post-click settle period.
      // Do not navigate, reload, or open a second tab on the delivery path.
      await new Promise(resolve => setTimeout(resolve, 2500));
      const receipt = {status:"unknown", r73_deferred:true};
      if (sent?.submitted && sent.r73_no_prior && await verifyTabBuild(targetTab.id)) {
        const seen = await chrome.tabs.sendMessage(targetTab.id,
            {type:"ap-read-receipt", job, config}, {frameId:0}).catch(() => null);
        if (seen?.status === "confirmed") receipt.r73_visible = seen;
      }
      const result = await exchange("result", {item_id: job.item_id, owner: begun.owner, receipt});
      await settle(pending, result);
      return;
    }"""

CLICK = """        let noPrior = false;
        if (job.r73_defer_receipt === true) {
          try { noPrior = receipt(job, config).status === "unknown"; } catch (_) {}
        }
        prepared.button.click();
        return respond({submitted:true, r73_no_prior:noPrior});"""


def _replace(source, needle, value):
    if source.count(needle) != 1:
        raise ValueError("R73ExecutorSourceChanged")
    return source.replace(needle, value)


def _build(account):
    base = Path(__file__).parent / "web" / SOURCES[account]
    previous = BOUND_BUILDS.get(account) or REEL_BUILDS[account]
    manifest = json.loads((base / "manifest.json").read_text(encoding="utf-8"))
    host = (
        "https://www."
        + ("instagram" if SOURCES[account] == "bound-instagram" else "facebook")
        + ".com/*"
    )
    manifest["version"] = VERSION
    manifest["host_permissions"] = ["http://127.0.0.1/*", host]
    manifest["content_scripts"][0]["matches"] = [host]
    files = {"manifest.json": json.dumps(manifest, separators=(",", ":"), sort_keys=True)}
    for name in ["worker.js", *manifest["content_scripts"][0]["js"]]:
        if name not in {"worker.js", "profile.js", "executor.js", "image.js"}:
            raise ValueError("R73ExecutorUnexpectedAsset")
        files[name] = (base / name).read_text(encoding="utf-8").replace(previous, "__R73_BUILD__")
    worker = _replace(files["worker.js"], "async function reconcile(saved) {", HANDOFF)
    files["worker.js"] = _replace(
        worker, '    await message(targetTab.id, {type: "ap-submit", job, config});', SUBMIT
    )
    files["executor.js"] = _replace(
        files["executor.js"],
        "        prepared.button.click();\n        return respond({submitted: true});",
        CLICK,
    )
    digest = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
    return digest, {key: data.replace("__R73_BUILD__", digest) for key, data in files.items()}


def assets(account):
    digest, files = _build(account)
    if digest != BUILDS[account]:
        raise ValueError("R73ExecutorBuildMismatch")
    return files

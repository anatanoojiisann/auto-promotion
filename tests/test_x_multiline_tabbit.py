"""Run the actual Tabbit reply programs against an intercepted local fixture."""
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

from auto_promotion.backends.tabbit import IDENTITY_JS, PREPARE_JS, SUBMIT_JS


@unittest.skipUnless(os.getenv("AP_TEST_BROWSER_BACKENDS") == "1", "offline browser tests are opt-in")
class TabbitMultilineTests(unittest.TestCase):
    def run_program(self, mode):
        import playwright

        package = Path(playwright.__file__).parent / "driver" / "package"
        node = shutil.which("node")
        self.assertIsNotNone(node)
        approved = "① 먼저 기준 만들기\n\n얼굴과 의상을 정리해요.\n\n한 장씩 비교하세요."
        html = """<button data-testid="SideNav_AccountSwitcher_Button">Brand @brand</button>
        <a aria-label="Profile" href="/brand">Profile</a>
        <article data-testid="tweet"><a href="/target/status/456"><time>now</time></a>
          <button data-testid="reply" onclick="document.getElementById('composer').hidden=false">Reply</button></article>
        <div id="composer" role="dialog" hidden>
          <div contenteditable="true" data-testid="tweetTextarea_0">DRAFT</div>
          <button onclick="fetch('/CreateTweet',{method:'POST'})">Reply</button></div>"""
        html = html.replace("DRAFT", "Unrelated draft" if mode == "existing" else "")
        prefix = """
const {chromium} = require(PACKAGE);
(async () => {
  const browser = await chromium.launch({executablePath: EXECUTABLE, headless:true});
  const context = await browser.newContext();
  let posts = 0;
  await context.route('**/*', async route => {
    const req = route.request(), u = new URL(req.url());
    if (u.hostname !== 'x.com') throw new Error('External network blocked');
    if (u.pathname === '/CreateTweet' && req.method() === 'POST') {
      posts++;
      return route.fulfill({contentType:'application/json', body:JSON.stringify({data:{create_tweet:{tweet_results:{result:{rest_id:'123',legacy:{in_reply_to_status_id_str:'456'}}}}}})});
    }
    if (req.method() !== 'GET' || u.pathname !== '/target/status/456') throw new Error('Unexpected request');
    return route.fulfill({contentType:'text/html; charset=utf-8',body:HTML});
  });
  const page = await context.newPage();
  const item = {action:'reply', target:'https://x.com/target/status/456', text:APPROVED, media:[]};
  const expected = 'brand';
  const assert = (ok, code) => {if (!ok) throw new Error(code);};
  const expect = locator => ({
    toHaveCount: async n => assert((await locator.count()) === n, 'CountMismatch'),
    toBeVisible: async () => {await locator.waitFor({state:'visible',timeout:5000});},
    toBeEnabled: async () => assert(await locator.isEnabled(), 'NotEnabled')
  });
"""
        prefix = (prefix.replace("PACKAGE", json.dumps(str(package)))
                  .replace("EXECUTABLE", json.dumps(os.environ["AP_BROWSER_EXECUTABLE"]))
                  .replace("HTML", json.dumps(html)).replace("APPROVED", json.dumps(approved)))
        suffix = """
  let result = null, error = null;
  try {
    await (async () => { PREPARE })();
    if (MODE === 'tamper') await page.getByTestId('tweetTextarea_0').fill('changed');
    result = await (async () => { SUBMIT })();
  } catch (e) {error = e.message;}
  const text = await editorText(page.getByTestId('tweetTextarea_0'));
  await context.close(); await browser.close();
  console.log(JSON.stringify({posts,result,error,text}));
})().catch(e => {console.error(e.stack);process.exit(1);});
"""
        script = (prefix + IDENTITY_JS + suffix.replace("PREPARE", PREPARE_JS)
                  .replace("SUBMIT", SUBMIT_JS).replace("MODE", json.dumps(mode)))
        result = subprocess.run([node, "-e", script], capture_output=True, text=True, encoding="utf-8", timeout=45)
        self.assertEqual(result.returncode, 0, result.stderr)
        return approved, json.loads(result.stdout.strip().splitlines()[-1])

    def test_exact_multiline_reply_is_submitted_once(self):
        approved, result = self.run_program("normal")
        self.assertIsNone(result["error"])
        self.assertEqual(result["text"], approved)
        self.assertEqual(result["posts"], 1)
        self.assertTrue(result["result"]["target_verified"])

    def test_unrelated_draft_is_preserved(self):
        _, result = self.run_program("existing")
        self.assertEqual(result["error"], "XComposerNotEmpty")
        self.assertEqual(result["text"], "Unrelated draft")
        self.assertEqual(result["posts"], 0)

    def test_changed_text_never_submits(self):
        _, result = self.run_program("tamper")
        self.assertEqual(result["error"], "ApprovedTextNotRetained")
        self.assertEqual(result["posts"], 0)

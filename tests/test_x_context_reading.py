import unittest
from unittest.mock import patch

from auto_promotion.backends import browser, tabbit


class ContextReadingTests(unittest.TestCase):
    def test_waits_for_target_and_includes_visible_followups(self):
        from playwright.sync_api import sync_playwright

        def article(author, post_id, text):
            return (
                f'<article data-testid="tweet"><a href="/{author}/status/{post_id}">'
                '<time datetime="2026-11-26T00:00:00Z">Nov 26</time></a>'
                f'<div data-testid="tweetText">{text}</div></article>'
            )

        with sync_playwright() as playwright, playwright.chromium.launch(headless=True) as engine:
            page = engine.new_page()
            parent = article("parent", 122, "Parent post")
            target_and_reply = article("writer", 123, "Exact post") + article("other", 124, "New reply")
            page.route("https://x.com/writer/status/123", lambda route: route.fulfill(
                content_type="text/html",
                body=f'<main data-testid="primaryColumn">{parent}</main><script>'
                     f'setTimeout(() => document.querySelector("main").innerHTML += {target_and_reply!r}, 350)</script>',
            ))
            backend = browser.BrowserBackend("x", "test", page.context, page, {})
            with patch.object(backend, "wait_read_results", wraps=backend.wait_read_results) as wait:
                result = backend.hf_context({"context_target": "123", "context_author": "@writer"})
            self.assertEqual(wait.call_args.kwargs["cap"], 45000)
            self.assertEqual([post["id"] for post in result["candidates"]], ["122", "123", "124"])
            self.assertFalse(result["coverage_complete"])

    def test_tabbit_context_uses_the_observed_author_and_exact_id(self):
        inventory = {"task": {"reused": False}, "truncated": False}
        settled = {"status": "succeeded", "result": {"value": {
            "url": "https://x.com/writer/status/123", "read_contract": "repo_x_scan_v1",
            "posts": [{"id": "123", "author_id": "@writer", "text": "Exact post",
                       "datetime": "2026-11-26T00:00:00Z"}],
        }}}
        with patch.object(tabbit, "cli", side_effect=[inventory, settled, {"ok": True}]) as cli:
            result = tabbit.hf_discover({"identity": "brand", "tabbit_instance": "0123456789ABCDEF"}, {
                "query": "", "context_target": "123", "context_author": "@writer",
                "lower_at": 0, "upper_at": 9999999999,
            })
        self.assertIn('const contextUrl = "https://x.com/writer/status/123"', cli.call_args_list[1].kwargs["code"])
        self.assertEqual(result["candidates"][0]["id"], "123")

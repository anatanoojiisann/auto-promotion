import json
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

from auto_promotion import native_bridge
from auto_promotion.backends import browser


class SearchDiagnosticsTests(unittest.TestCase):
    def test_search_wait_can_continue_past_15_seconds_within_its_budget(self):
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        backend = browser.BrowserBackend("x", "test", None, None, {})
        backend.check_state = Mock()
        backend.read_timeout = Mock(return_value=45000)
        locator = Mock()
        locator.wait_for.side_effect = [PlaywrightTimeoutError("still loading"), None]
        with patch.object(browser.time, "monotonic", side_effect=[0, 0, 16]):
            self.assertTrue(backend.wait_read_results(locator, cap=45000))
        self.assertEqual(locator.wait_for.call_count, 2)

    def test_x_readonly_discovery_waits_longer_but_remains_budgeted(self):
        backend = browser.BrowserBackend("x", "test", None, None, {})
        backend.check_state = Mock()
        backend.navigate_home = Mock()
        backend.check_identity = Mock()
        backend.hf_discover = Mock(return_value={"candidates": []})
        payload = {"high_frequency": True, "read_only": True, "timeout_seconds": 30}
        backend._run("discover", payload, Mock(), Mock())
        backend.check_state.assert_called_once()
        backend.check_identity.assert_called_once_with(timeout=45000)
        self.assertEqual(backend.navigation_timeout, 45000)
        backend.read_scan = browser.BrowserReadScan(None, {"timeout_seconds": 3})
        self.assertLessEqual(backend.read_timeout(45000), 3000)

    def test_other_discovery_keeps_existing_identity_timeout(self):
        backend = browser.BrowserBackend("x", "test", None, None, {})
        backend.check_state = Mock()
        backend.navigate_home = Mock()
        backend.check_identity = Mock()
        backend.discover = Mock(return_value={"candidates": []})
        backend._run("discover", {"policy": {}}, Mock(), Mock())
        backend.check_identity.assert_called_once_with(timeout=15000)

    def test_empty_search_returns_only_categorical_indicators(self):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright, playwright.chromium.launch(headless=True) as engine:
            page = engine.new_page()
            page.set_content(
                '<main data-testid="primaryColumn"><div>Something went wrong.</div>'
                '<button>Try again</button><div>private-marker-123</div></main>'
            )
            result = browser.x_empty_search_diagnostics(page)
            self.assertTrue(result["primary_column_present"])
            self.assertEqual(result["tweet_elements"], 0)
            self.assertTrue(result["error_message_visible"])
            self.assertTrue(result["retry_visible"])
            self.assertNotIn("private-marker-123", json.dumps(result))

    def test_failure_reports_only_allowlisted_step(self):
        scan = browser.BrowserReadScan(None, {"timeout_seconds": 30})
        error = TimeoutError("page text must not escape")
        error.execution_step = "identity_check"
        result = scan.failure(error)
        self.assertEqual(result["reason"], "TimeoutError")
        self.assertEqual(result["read_failure_step"], "identity_check")
        self.assertNotIn("page text must not escape", json.dumps(result))

        scan = browser.BrowserReadScan(None, {"timeout_seconds": 30})
        error.execution_step = "untrusted text"
        self.assertNotIn("read_failure_step", scan.failure(error))

    def test_no_results_keep_incomplete_state_and_attach_diagnostics(self):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright, playwright.chromium.launch(headless=True) as engine:
            page = engine.new_page()
            page.route("https://x.com/search**", lambda route: route.fulfill(
                content_type="text/html",
                body='<main data-testid="primaryColumn">No results found</main>',
            ))
            backend = browser.BrowserBackend("x", "test", page.context, page, {})
            with patch.object(backend, "check_state"), patch.object(backend, "wait_read_results", return_value=False) as wait:
                result = backend.hf_discover({"query": "example"})
            self.assertEqual(wait.call_args.kwargs["cap"], 45000)
            self.assertEqual(result["reason"], "browser_results_not_observable")
            self.assertFalse(result["coverage_complete"])
            self.assertTrue(result["search_diagnostics"]["empty_message_visible"])
            self.assertEqual(backend.execution_step, "search_results")

    def test_native_bridge_transmits_only_bounded_diagnostics(self):
        backend_result = {
            "reason": "browser_results_not_observable", "candidates": [],
            "coverage_complete": False, "read_failure_step": "identity_check",
            "search_diagnostics": {
                "available": True, "document_ready": "complete", "tweet_elements": 0,
                "error_message_visible": True, "private": "private-marker-123",
                "retry_visible": "private-marker-123",
            },
        }
        request = {"platform": "x", "account": "test", "operation": "discover", "payload": {}}
        with patch.object(native_bridge, "account_lock", return_value=nullcontext()), \
             patch.object(browser, "call", return_value=backend_result):
            result = native_bridge.dispatch(request)
        self.assertEqual(result["read_failure_step"], "identity_check")
        self.assertTrue(result["search_diagnostics"]["error_message_visible"])
        self.assertNotIn("private-marker-123", json.dumps(result))
        self.assertNotIn("retry_visible", result["search_diagnostics"])
        self.assertFalse(result["coverage_complete"])

        malformed = native_bridge.x_search_diagnostics({
            "read_failure_step": {}, "search_diagnostics": {"document_ready": [], "tweet_elements": True}
        }, "x", "discover")
        self.assertNotIn("read_failure_step", malformed)
        self.assertNotIn("search_diagnostics", malformed)


if __name__ == "__main__":
    unittest.main()

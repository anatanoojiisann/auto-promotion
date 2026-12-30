"""Browser stubs never visit a URL or submit a request."""

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from auto_promotion.grok_session import ENTRY, stable_edge_entry

from auto_promotion.backends.browser import BrowserBackend


class Entry(TestCase):
    def setUp(self):
        self.browser = Mock()
        self.browser.page.url = ENTRY
        self.main = self.browser.page.locator.return_value
        self.main.count.return_value = 1
        self.main.locator.return_value.count.return_value = 0
        self.field = Mock()
        self.field.count.return_value = 1

    def test_three_consecutive_clean_observations(self):
        self.field.evaluate.side_effect = ["blank", "disabled", "blank", "blank", "blank"]
        self.assertTrue(stable_edge_entry(self.browser, self.field))
        self.assertEqual(self.field.evaluate.call_count, 5)
        self.field.fill.assert_not_called()
        self.browser.page.reload.assert_not_called()

    def test_restored_composer_or_route_change_stops(self):
        self.field.evaluate.return_value = "nonempty"
        self.assertFalse(stable_edge_entry(self.browser, self.field))
        self.field.evaluate.return_value = "blank"
        self.browser.page.url = ENTRY + "?conversation=existing"
        self.assertFalse(stable_edge_entry(self.browser, self.field))
        self.browser.page.url = ENTRY
        self.main.locator.return_value.count.return_value = 1
        self.assertFalse(stable_edge_entry(self.browser, self.field))
        self.field.fill.assert_not_called()


class ReadFailure(TestCase):
    def test_detail_403_is_observation_only(self):
        backend = Mock(platform="x", settings={"identity": "owner"})
        backend.tweet.return_value.get_by_test_id.return_value.count.return_value = 0
        backend.tweet.return_value.locator.return_value.count.return_value = 0

        def navigate(url):
            listener = backend.page.on.call_args.args[1]
            listener(
                SimpleNamespace(url="https://x.com/i/api/graphql/example/TweetDetail", status=403)
            )

        backend.navigate_x.side_effect = navigate
        payload = dict(
            payload=dict(
                action="reply", target="https://x.com/author/status/101", text="fixture", media=[]
            ),
            result=dict(
                external_reference="https://x.com/owner/status/555",
                submission_started=True,
                target_verified=True,
                r73_receipt={"state": "pending"},
            ),
        )
        result = BrowserBackend.verify(backend, payload)
        self.assertFalse(result["verified"])
        self.assertEqual(result["receipt_api_issue"], "HTTP403")
        backend.navigate_x.assert_called_once()
        backend.page.remove_listener.assert_called_once()

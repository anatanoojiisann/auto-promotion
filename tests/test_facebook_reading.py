import unittest
from contextlib import nullcontext
from unittest.mock import patch

from auto_promotion.backends.tabbit import cli_unavailable
from auto_promotion.facebook_reading import read, tabbit_read_call
from auto_promotion.core import Conflict


class Engine:
    def account(self, account_id):
        return {"id": account_id, "platform": "facebook", "mode": "live", "backend_label": "fb", "identity_hash": "x"}

    def clock(self):
        return 123

    class lanes:
        @staticmethod
        def acquire(*args, **kwargs):
            return nullcontext()


class FacebookReadTests(unittest.TestCase):
    def test_tabbit_failure_keeps_stage_and_sanitized_detail(self):
        with patch("auto_promotion.facebook_reading.cli", side_effect=cli_unavailable("TabbitCliRejected")):
            with self.assertRaisesRegex(Conflict, "FacebookReadLaunch: TabbitConnectionUnavailable/TabbitCliRejected"):
                tabbit_read_call("Launch", ["nodejs"], "0123456789ABCDEF")

    def test_rejects_unsafe_and_ambiguous_inputs(self):
        for args in (
            {"instance": "bad", "query": "test"},
            {"instance": "0123456789ABCDEF", "query": "test", "target": "https://www.facebook.com/groups/1/posts/2/"},
            {"instance": "0123456789ABCDEF", "target": "https://www.facebook.com.evil.test/groups/1/posts/2/"},
            {"instance": "0123456789ABCDEF", "group": "https://www.facebook.com/groups/123/?sorting_setting=x"},
            {"instance": "0123456789ABCDEF", "group": "https://example.com/groups/123/"},
            {"instance": "0123456789ABCDEF", "group": "https://www.facebook.com/groups/123/", "query": "test"},
        ):
            with self.assertRaises(Conflict):
                read(Engine(), "acc-1", **args)

    def test_read_requires_fresh_registered_identity(self):
        connection = {"browser": "tabbit", "observation": {}, "identity": "1", "profile_url": "https://www.facebook.com/user/"}
        with patch("auto_promotion.facebook_reading.MetaBrowser") as meta, patch("auto_promotion.facebook_reading.identity_matches", return_value=False):
            meta.return_value.connection.return_value = connection
            with self.assertRaisesRegex(Conflict, "FacebookIdentityRecheckRequired"):
                read(Engine(), "acc-1", "0123456789ABCDEF", query="test")

    def test_success_closes_reader_task(self):
        connection = {"browser": "tabbit", "observation": {}, "identity": "1", "profile_url": "https://www.facebook.com/user/"}
        with patch("auto_promotion.facebook_reading.MetaBrowser") as meta, patch("auto_promotion.facebook_reading.identity_matches", return_value=True), patch("auto_promotion.facebook_reading.cli") as call:
            meta.return_value.connection.return_value = connection
            call.side_effect = [{"status": "succeeded", "result": {"value": {"read_state": "observed"}}}, {"finished": True}]
            result = read(Engine(), "acc-1", "0123456789ABCDEF", query="test")
            self.assertEqual(result["read_state"], "observed")
            self.assertEqual(call.call_args_list[-1].args[0][0], "finish")

    def test_group_read_passes_registered_group_without_outbound_action(self):
        connection = {"browser": "tabbit", "observation": {}, "identity": "1", "profile_url": "https://www.facebook.com/user/"}
        with patch("auto_promotion.facebook_reading.MetaBrowser") as meta, patch("auto_promotion.facebook_reading.identity_matches", return_value=True), patch("auto_promotion.facebook_reading.cli") as call:
            meta.return_value.connection.return_value = connection
            call.side_effect = [{"status": "succeeded", "result": {"value": {"read_state": "observed", "external_interactions": 0}}}, {"finished": True}]
            result = read(Engine(), "acc-1", "0123456789ABCDEF", group="https://www.facebook.com/groups/123/")
            self.assertEqual(result["external_interactions"], 0)
            self.assertIn('https://www.facebook.com/groups/123/', call.call_args_list[0].kwargs['code'])


if __name__ == "__main__":
    unittest.main()

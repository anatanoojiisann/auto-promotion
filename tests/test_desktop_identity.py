import hashlib
import json
from types import SimpleNamespace

import tempfile
import unittest
from pathlib import Path

from auto_promotion.desktop_identity import DesktopIdentity
from auto_promotion.meta_browser import MetaBrowser
from auto_promotion.store import Store


def enrolled(tmp_path):
    clock = [1800000000.0]
    store = Store(tmp_path / "test.db")
    browser = DesktopIdentity(store, lambda: clock[0])
    account_id = "acc-1234"
    token = "M" * 43
    url = "https://www.instagram.com/example/"
    with store.connect(write=True) as db:
        db.execute(
            "INSERT INTO accounts (id,platform,label,backend_label,mode,daily_limit,hourly_limit,min_interval) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (account_id, "instagram", "Example", "meta-desktop-example", "live", 3, 1, 0),
        )
        db.execute(
            "INSERT INTO meta_browser_accounts "
            "(account_id,external_id,identity,profile_url,connector,browser,updated_at) VALUES (?,?,?,?,?,?,?)",
            (account_id, "instagram:example", "example", url, "edge_browser_use", "edge", clock[0]),
        )
    browser.directory.mkdir()
    file = browser.directory / (account_id + ".json")
    file.write_text(json.dumps({
        "profile_url": url, "identity": "example", "connector": "edge_browser_use",
        "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
    }))
    request = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={"authorization": "Bearer " + token})
    return browser, clock, file, account_id, request


class DesktopIdentityTests(unittest.TestCase):
    def setUp(self):
        with_dir = tempfile.TemporaryDirectory()
        self.addCleanup(with_dir.cleanup)
        self.enrolled = enrolled(Path(with_dir.name))

    def test_restarts_restore_pairing_but_not_an_expired_identity(self):
        enrolled = self.enrolled
        browser, clock, _, aid, request = enrolled
        ticket = browser.exchange(request, {"account_id": aid})["check"]["id"]
        clock[0] += 1
        browser.exchange(request, {"account_id": aid, "ticket": ticket, "observed_at": clock[0], "status": "verified"})
        browser = DesktopIdentity(browser.store, browser.clock)
        assert browser.status(aid)["state"] == "connected"
        clock[0] += 301
        assert browser.status(aid)["state"] == "browser_offline"
        assert browser.exchange(request, {"account_id": aid}) == {"check": None}
        assert browser.request(aid) == clock[0]
        assert browser.exchange(request, {"account_id": aid})["check"]


    def test_replay_cross_account_and_revoked_pairing_rejected(self):
        enrolled = self.enrolled
        browser, clock, pairing, aid, request = enrolled
        ticket = browser.exchange(request, {"account_id": aid})["check"]["id"]
        report = {"account_id": aid, "ticket": ticket, "observed_at": clock[0], "status": "verified"}
        browser.exchange(request, report)
        with self.assertRaisesRegex(ValueError, "Expired"):
            browser.exchange(request, report)
        with self.assertRaises(PermissionError):
            browser.exchange(request, {**report, "account_id": "acc-5678"})
        pairing.unlink()
        with self.assertRaises(PermissionError):
            browser.exchange(request, {"account_id": aid})


    def test_bad_identity_clears_older_evidence_and_reports_reason(self):
        enrolled = self.enrolled
        status = "account_mismatch"
        browser, clock, _, aid, request = enrolled
        ticket = browser.exchange(request, {"account_id": aid})["check"]["id"]
        browser.exchange(request, {
            "account_id": aid, "ticket": ticket, "observed_at": clock[0], "status": "verified",
        })
        clock[0] += 301
        browser.request(aid)
        ticket = browser.exchange(request, {"account_id": aid})["check"]["id"]
        clock[0] += 1
        browser.exchange(request, {
            "account_id": aid, "ticket": ticket, "observed_at": clock[0], "status": status,
        })
        result = browser.status(aid)
        assert result["state"] == status
        assert result["last_verified_at"] < result["last_checked_at"]
        assert browser.store.one("SELECT observation FROM meta_browser_accounts WHERE account_id=?", (aid,))["observation"] == "{}"
        assert not browser.exchange(request, {"account_id": aid})["check"]


    def test_public_request_cannot_poll_the_observer(self):
        enrolled = self.enrolled
        browser, _, _, aid, request = enrolled
        request.client.host = "192.0.2.1"
        with self.assertRaises(PermissionError):
            browser.exchange(request, {"account_id": aid})

    def test_observer_endpoint_does_not_accept_operator_or_grant_operator_access(self):
        from fastapi.testclient import TestClient
        from auto_promotion.api import create_app
        from auto_promotion.desktop_identity import API_PATH

        browser, _, _, aid, request = self.enrolled
        app = create_app(db_path=browser.store.path, clock=browser.clock, token="test-operator",
                         disable_live_writes=True)
        with TestClient(app, client=("127.0.0.1", 45678)) as client:
            headers = {**request.headers, "Origin": "chrome-extension://" + "a" * 32}
            response = client.post(API_PATH, json={"account_id": aid}, headers=headers)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIsNotNone(response.json()["check"])
            response = client.post(API_PATH, json={"account_id": aid},
                                   headers={"Authorization": "Bearer test-operator"})
            self.assertEqual(response.status_code, 401)
            response = client.get("/api/meta-browser/status", headers=request.headers)
            self.assertEqual(response.status_code, 401)

    def test_newer_mismatch_invalidates_an_inflight_positive_observation(self):
        observer, clock, _, aid, request = self.enrolled
        ticket = observer.exchange(request, {"account_id": aid})["check"]["id"]
        earlier = clock[0]
        clock[0] += 1
        observer.exchange(request, {"account_id": aid, "ticket": ticket,
                                    "observed_at": clock[0], "status": "account_mismatch"})
        browser = MetaBrowser(store=observer.store)
        browser.clock = observer.clock
        with observer.store.connect(write=True) as db:
            with self.assertRaisesRegex(ValueError, "ObservationChanged"):
                browser.save_identity_observation(db, aid, {
                    "browser": "edge", "identity": "example",
                    "profile_url": "https://www.instagram.com/example/",
                    "identity_verified": True, "observed_at": earlier,
                })

import asyncio
import json
import os
import shutil
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from anyio import ClosedResourceError
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError

from auto_promotion.queue_store import JobQueue
from auto_promotion.store import Store

RELEASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RELEASE / "scripts"))
from local_release_control import outbound_blocker, request, save, state
from local_release_launcher import Launcher, Releases, Sender, initialize, transaction


class LocalReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=RELEASE / "tests", prefix="launcher-test-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / "queue.db")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.releases = Releases(self.store.path, port, root=self.root / "releases")

    def read(self):
        with transaction(self.store.path) as db:
            return state(db)

    def select(self, action, target=None, *, now=None):
        with patch.dict(os.environ, {"AP_MANAGED_RELEASE": self.read()["active"]}):
            with transaction(self.store.path, write=True) as db:
                return request(db, self.store.path, action, target, now=now)

    def test_drain_times_out_without_changing_queue_or_stop(self):
        with transaction(self.store.path, write=True) as db:
            save(db, {"phase": "idle", "active": "v1", "previous": None, "target": None})
            db.execute(
                "INSERT INTO execution_jobs(id,kind,reference_id,pool,route,version,available_at,expires_at,"
                "state,created_at,updated_at) VALUES ('held','send','a','meta','local','1',1,9999999999,'leased',1,1),"
                "('next','send','b','meta','local','1',1,9999999999,'pending',1,1)"
            )
        with self.assertRaisesRegex(ValueError, "LocalReleaseNotSealed"):
            self.select("activate", "v2")
        self.releases.catalog.mkdir(parents=True)
        (self.releases.catalog / "v2.json").touch()
        self.select("activate", "v2", now=time.time() - 65)
        with patch.dict(os.environ, {"AP_MANAGED_RELEASE": "v1"}):
            queue = JobQueue(SimpleNamespace(store=self.store, clock=time.time))
            self.assertIsNone(queue.claim("meta", "other"))
        sender = Sender(self.releases)
        with patch.object(sender, "child", object()), patch.object(sender, "exited", return_value=False), \
             patch.object(self.releases, "verify", return_value="a" * 64):
            Launcher(self.releases, sender).step()
        self.assertEqual(self.read()["reason"], "LocalReleaseDrainTimedOut")
        self.assertEqual(self.read()["drain_blockers"], {"leased_jobs": 1})
        self.assertEqual(self.store.one("SELECT state FROM execution_jobs WHERE id='next'")["state"], "pending")
        self.assertEqual(self.store.one("SELECT value FROM meta WHERE key='global_stop'")["value"], "1")

    def test_interrupted_activation_recovers_committed_release(self):
        with transaction(self.store.path, write=True) as db:
            save(db, {"phase": "starting", "active": "v1", "previous": "v0", "target": "v2"})
        Launcher(self.releases, Sender(self.releases)).recover_interrupted()
        self.assertEqual(self.read(), {"phase": "reverting", "active": "v1", "previous": "v0", "target": None,
                                      "reason": "LocalReleaseInterrupted"})
        with transaction(self.store.path) as db:
            self.assertEqual(outbound_blocker(db), "LocalReleaseSwitchInProgress")

    def wait_until(self, supervisor, condition):
        until = time.monotonic() + 45
        while time.monotonic() < until:
            supervisor.step()
            if condition():
                return
            time.sleep(0.15)
        log = self.releases.folder / "sender.log"
        self.fail(f"Supervisor timed out in {self.read()}: {log.read_text(encoding='utf-8', errors='replace')[-3000:] if log.exists() else ''}")

    def test_real_sender_mcp_activation_failed_candidate_and_rollback(self):
        for version in ("v1", "v2", "broken"):
            target = self.releases.root / version
            shutil.copytree(RELEASE / "src", target / "app" / "src", ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copy2(RELEASE / "scripts" / "local_release_entrypoint.py", target / "launch.py")
            if version == "broken":
                launch = target / "launch.py"
                source = launch.read_text(encoding="utf-8")
                launch.write_text(source.replace('if mode in {"managed-sender", "managed-probe"}:',
                                                 'if mode == "managed-sender":\n    raise SystemExit(51)\n'
                                                 'if mode == "managed-probe":'), encoding="utf-8")
            self.releases.seal(version)

        initialize(self.releases, "v1")
        sender = Sender(self.releases)
        supervisor = Launcher(self.releases, sender)

        def stop():
            if sender.child and not sender.stop():
                sender.child.wait(timeout=20)
                sender.exited()

        self.addCleanup(stop)
        self.wait_until(supervisor, lambda: self.read()["phase"] == "idle" and sender.healthy())
        original_pid = sender.runtime["pid"]
        self.select("activate", "v2")
        self.wait_until(supervisor, lambda: self.read()["active"] == "v2" and sender.healthy())
        self.assertNotEqual(sender.runtime["pid"], original_pid)
        self.assertEqual(self.read()["previous"], "v1")
        with patch.dict(os.environ, {"AP_MANAGED_RELEASE": "v1"}), transaction(self.store.path) as db:
            self.assertEqual(outbound_blocker(db), "LocalReleaseReconnectRequired")

        self.select("activate", "broken")
        self.wait_until(supervisor, lambda: self.read()["phase"] == "idle" and self.read()["active"] == "v2"
                        and self.read().get("reason") == "LocalReleaseCandidateExited" and sender.healthy())
        self.assertEqual(self.read()["previous"], "v1")

        async def inspect_mcp():
            run = (
                f"import sys; sys.path.insert(0, {str(RELEASE / 'scripts')!r}); "
                "from local_release_launcher import Releases, run_mcp; "
                f"raise SystemExit(run_mcp(Releases({self.store.path!r}, {self.releases.port}, "
                f"root={str(self.releases.root)!r})))"
            )
            params = StdioServerParameters(command=sys.executable, args=["-B", "-c", run])
            async with asyncio.timeout(45):
                async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as mcp:
                    await mcp.initialize()
                    response = await mcp.call_tool("local_release_status")
                    self.assertFalse(response.isError)
                    result = response.structuredContent or json.loads(response.content[0].text)
                    self.assertEqual(result["loaded_release"], "v2")
                    response = await mcp.call_tool("local_release_request", {"action": "rollback"})
                    self.assertFalse(response.isError)
                    await asyncio.to_thread(self.wait_until, supervisor,
                                            lambda: self.read()["active"] == "v1" and sender.healthy())
                    for _ in range(10):
                        await asyncio.sleep(0.25)
                        try:
                            await mcp.list_tools()
                        except (McpError, ClosedResourceError):
                            break
                    else:
                        self.fail("MCP still serves the previous release")
                async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as mcp:
                    await mcp.initialize()
                    response = await mcp.call_tool("local_release_status")
                    self.assertFalse(response.isError)
                    result = response.structuredContent or json.loads(response.content[0].text)
                    self.assertEqual(result["loaded_release"], "v1")

        asyncio.run(inspect_mcp())

        self.assertEqual(self.read()["previous"], "v2")
        (self.releases.path("v2") / "launch.py").write_text("# Changed after sealing.\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "LocalReleaseSourceChanged"):
            self.releases.verify("v2")


if __name__ == "__main__":
    unittest.main()

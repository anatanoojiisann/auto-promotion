"""Offline installation and MCP contract check. Uses only a new temporary workspace."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from install import VERSION, install
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = Path(__file__).resolve().parent
DELIVERY = HERE.parent / "desktop-delivery"


async def probe(data, env, reader=None):
    project = data / "service"
    server = StdioServerParameters(
        command=sys.executable,
        args=["-B", str(project / "scripts/local_release_launcher.py"), "mcp"],
        cwd=str(project),
        env=env,
    )
    checks = {
        "local_release_status": {},
        "system_status": {},
        "list_accounts": {},
        "promotion_readiness": {},
        "daily_promotion_board": {},
        "promotion_discussion_bindings": {"keys": []},
        "get_aurax_promotion_policy": {"platform": "x"},
    }
    async with stdio_client(server) as (rd, wr), ClientSession(rd, wr) as client:
        await client.initialize()
        tools = {t.name: t.inputSchema for t in (await client.list_tools()).tools}
        required = set(checks) | {
            "inspect_x_grok_entry",
            "x_grok_supplement",
            "inspect_x_reply_controls",
            "instagram_read",
            "read_x_public_post",
            "record_instagram_outbound_review",
            "request_local_account_identity",
            "prepare_task",
            "start_task",
            "list_tasks",
            "get_task",
            "facebook_read",
        }
        if missing := required - tools.keys():
            raise ValueError(sorted(missing))
        if "register_reader" not in tools["connect_x_chrome_account"]["properties"]["step"]["enum"]:
            raise ValueError("Missing read-only enrollment")
        if "expected_manifest_hash" not in tools["start_task"]["properties"]:
            raise ValueError("Unbound start contract")
        for tool, args in checks.items():
            result = await client.call_tool(tool, args)
            if result.isError:
                raise RuntimeError(tool + ": " + result.content[0].text[:350])
            payload = result.structuredContent or json.loads(result.content[0].text)
            if tool == "local_release_status" and payload["loaded_release"] != VERSION:
                raise ValueError("Wrong MCP version")
            if tool == "local_release_status":
                sys.path.insert(0, str(DELIVERY / "operator_src"))
                from read_public import check_reader_release

                check_reader_release(payload)
            if tool == "system_status" and (
                payload["live_writes_enabled"] is not False or payload["global_stop"] is not True
            ):
                raise ValueError("Unexpected writes enabled")
            if tool in {"list_accounts", "promotion_readiness"}:
                if [a["id"] for a in payload["accounts"]] != ([reader] if reader else []):
                    raise ValueError("Unexpected role mapping")
            if tool == "list_accounts" and reader and payload["accounts"][0]["automatic_actions"]:
                raise ValueError("Unexpected reader write actions")
            if tool == "daily_promotion_board" and reader and payload["review"]["total"] != 0:
                raise ValueError("Unexpected ledger contents")
            print("OK", tool, flush=True)


def check_reader(data):
    """Mock Chrome's identity observation only. No browser or real profiles."""
    project = data / "service"
    database = project / "var/auto-promotion.db"
    source = project / "releases" / VERSION / "app/src"
    config = data / "desktop.json"
    username = "example_reader"
    sys.path.insert(0, str(source))
    with patch.dict(
        os.environ,
        dict(
            AP_DB=str(database),
            AP_SERVICE_PROJECT_DIR=str(project),
            AP_ACCOUNTS_DIR=str(project / "var/accounts"),
            AP_DESKTOP_DELIVERY_CONFIG=str(config),
            AUTO_PROMOTION_WORKSPACE=str(data),
            AUTO_PROMOTION_LIVE_WRITES="0",
        ),
    ):
        from auto_promotion import grok_supplement
        from auto_promotion import x_chrome_registration as chrome
        from auto_promotion.adapters import AdapterRegistry
        from auto_promotion.core import Engine
        from auto_promotion.store import Store

        engine = Engine(
            Store(database, initialize=False), AdapterRegistry(data), live_enabled=False
        )
        profile = chrome.profile_path("x", "x-" + username) / "browser-chrome"
        if not profile.resolve().is_relative_to(data):
            raise ValueError("Unexpected profile path")
        profile.mkdir(parents=True)
        (profile / "Local State").touch()
        with patch.object(chrome, "read_identity", return_value=username):
            registration = chrome.connect(engine, username, "register_reader")
        if registration["automatic_actions"] or registration["publication_authorized"]:
            raise ValueError("Unexpected reader permissions")
        aid = registration["account_id"]
        prompt = grok_supplement.search_prompt(engine, aid, {"brand": "aurax"}, "XR" + "a" * 16, [])
        if "TARGET_COUNT: 100" not in prompt or "reach_v1" not in prompt:
            raise ValueError("Single reader prompt unavailable")
        mapping = json.loads(config.read_text("utf-8"))
        mapping.update(roles={"x_reader_a": aid}, x_handles={"x_reader_a": username})
        config.write_text(json.dumps(mapping), "utf-8")
        return aid


def main():
    os.environ.pop("AP_DESKTOP_DELIVERY_CONFIG", None)
    with tempfile.TemporaryDirectory(prefix="desktop-check-") as tmp:
        data = Path(tmp).resolve()
        install(data)
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("AP_", "AUTO_PROMOTION_", "PYTHONPATH"))
        }
        config = data / "desktop.json"
        env.update(
            AP_DESKTOP_DELIVERY_CONFIG=str(config), PYTHONUTF8="1", AUTO_PROMOTION_LIVE_WRITES="0"
        )
        asyncio.run(asyncio.wait_for(probe(data, env), 120))
        reader = check_reader(data)
        from datetime import datetime, timedelta, timezone

        day = (datetime.now(timezone.utc) - timedelta(hours=15)).date().isoformat()
        subprocess.run(
            [
                sys.executable,
                "-B",
                str(DELIVERY / "review.py"),
                "init",
                "--round",
                day,
                "--roles",
                "x_reader_a",
            ],
            check=True,
            env=env,
        )
        asyncio.run(asyncio.wait_for(probe(data, env, reader), 120))
        print("Empty and simulated reader MCP contracts passed. No sender or remote calls.")


if __name__ == "__main__":
    main()

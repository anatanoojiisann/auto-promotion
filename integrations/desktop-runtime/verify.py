"""Offline installation and MCP contract check. Uses only a new temporary workspace."""

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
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
        "list_tasks": {"limit": 1},
        "list_account_pools": {},
        "list_campaigns": {},
        "promotion_readiness": {},
        "daily_promotion_board": {},
        "promotion_discussion_bindings": {"keys": []},
        "get_aurax_promotion_policy": {"platform": "x"},
    }
    async with stdio_client(server) as (rd, wr), ClientSession(rd, wr) as client:
        await client.initialize()
        tools = {t.name: t.inputSchema for t in (await client.list_tools()).tools}
        required = set(checks) | {
            "r73_retime",
            "r73_mark_manual",
            "r73_reconcile_once",
            "inspect_x_grok_entry",
            "x_grok_supplement",
            "inspect_x_reply_controls",
            "instagram_read",
            "read_x_public_post",
            "record_instagram_outbound_review",
            "request_local_account_identity",
            "prepare_task",
            "start_task",
            "connect_x_chrome_account",
            "get_account_profile",
            "get_campaign",
            "search_x_content",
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
    """Mock identity and the browser response. No browser or real profiles."""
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
        return aid, check_x_context(engine, aid)


def check_x_context(engine, aid):
    from auto_promotion.core import Conflict
    from auto_promotion.x_reading import context

    number = "2" * 18
    url = "https://x.com/i/web/status/" + number
    now = time.time()
    response = dict(
        candidates=[
            dict(
                id=number,
                url=url,
                text="A clock in winter",
                author_id="maker",
                source_event_at=now - 300,
            )
        ],
        read_state="partial",
        read_observation_source="playwright_visible_dom",
        read_observed_at=now,
        context_layout_diagnostics=dict(reply_scope="visible_empty", reported_reply_count=0),
    )
    with patch.object(engine, "call", return_value=dict(response)):
        observation = context(engine, aid, number, source_author="maker")
    if observation["url"] != "https://x.com/maker/status/" + number:
        raise ValueError("Missing verified author permalink")
    with patch.object(engine, "call", return_value=dict(response)):
        if context(engine, aid, number, source_author="other").get("read_id"):
            raise ValueError("Mismatched author accepted")
    if observation["account_id"] != aid or not observation["read_id"].startswith("x-read-"):
        raise ValueError("Missing X observation identity")
    with patch.object(engine, "call", return_value=dict(response, candidates=[])):
        if context(engine, aid, number).get("read_id"):
            raise ValueError("No observation ID expected for a missing post")
    with patch.object(engine, "call", return_value=dict(response, account_id="other")):
        try:
            context(engine, aid, number)
        except Conflict as exc:
            if "XContextBindingMismatch" not in str(exc):
                raise
        else:
            raise ValueError("Unexpected reader accepted")
    return observation


def check_intake(data, env, day, reader, observation):
    from datetime import datetime, timezone

    stamp = datetime.fromtimestamp(observation["candidates"][0]["source_event_at"], timezone.utc)
    lead = dict(
        url=observation["url"],
        account_id=reader,
        brand="aurax",
        published_at=stamp.isoformat(),
        reach_bucket="discussion",
        source="offline-example",
    )
    for op, payload in (
        ("intake", dict(candidates=[lead], search_strategy="reach_v1")),
        ("observe", dict(root="x.com#" + observation["context_target"], observation=observation)),
    ):
        path = data / (op + ".json")
        path.write_text(json.dumps(dict(planning_date=day, **payload)), "utf-8")
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                str(DELIVERY / "review.py"),
                op,
                "--round",
                day,
                "--file",
                str(path),
            ],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        if json.loads(result.stdout)["reviewed"]:
            raise ValueError("An observation must not authorize a draft")
    print("Synthetic native X observation recorded for manual review.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--all",
        action="store_true",
        help="Also run the delivery suite, review setup and simulated crash recovery",
    )
    args = parser.parse_args()
    for name in list(os.environ):
        if name.startswith(("AP_", "AUTO_PROMOTION_", "PYTHONPATH")):
            os.environ.pop(name)
    os.environ.update(AUTO_PROMOTION_LIVE_WRITES="0", PYTHONUTF8="1")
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
        if args.all:
            source = data / "service" / "releases" / VERSION / "app/src"
            subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-X",
                    "utf8",
                    "-m",
                    "unittest",
                    "discover",
                    "-s",
                    str(HERE / "tests"),
                ],
                env=dict(
                    env,
                    PYTHONPATH=os.pathsep.join([str(source), str(DELIVERY / "operator_src")]),
                    AP_SERVICE_PROJECT_DIR=str(data / "service"),
                ),
                cwd=data,
                check=True,
            )
        reader, observation = check_reader(data)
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
        check_intake(data, env, day, reader, observation)
        print(
            "Empty and simulated reader MCP contracts passed. No sender or remote calls.",
            flush=True,
        )

    if args.all:
        for script, extra in (
            ("operate.py", ["test"]),
            ("tests/verify_review_setup.py", []),
            ("tests/verify_delivery_recovery.py", []),
        ):
            print("Checking", script, flush=True)
            subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(DELIVERY / script), *extra],
                cwd=DELIVERY,
                check=True,
            )
        print("Desktop offline checks passed. No live platform access tested.")


if __name__ == "__main__":
    main()

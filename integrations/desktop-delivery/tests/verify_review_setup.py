"""Executable single-account example. Only temporary offline databases and invented data."""

import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def probe_worker(env):
    # Exercise the real interpreter/venv boundary, without launching a delivery worker.
    proc = subprocess.Popen(
        [sys.executable, "-B", "-X", "utf8", __file__, "--child"],
        env=env,
        stdin=subprocess.PIPE,
        text=True,
    )
    proc.communicate(str(proc.pid), timeout=30)
    if proc.returncode:
        raise RuntimeError("Wrong Python environment or venv worker registration")


def verify(data):
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("AP_", "AUTO_PROMOTION_", "PYTHONPATH"))
    }
    aid = "acc-" + "z" * 12
    cfg = data / "desktop.json"
    cfg.write_text(
        json.dumps(
            dict(
                service_root=str(data / "service"),
                data_root=str(data),
                roles=dict(x_reader_a=aid),
                x_handles=dict(x_reader_a="demo_reader"),
            )
        ),
        "utf-8",
    )
    env.update(AP_DESKTOP_DELIVERY_CONFIG=str(cfg), AUTO_PROMOTION_LIVE_WRITES="0", PYTHONUTF8="1")
    probe_worker(env)
    now = datetime.now(timezone.utc)
    day = (now + timedelta(hours=8 - 23)).date().isoformat()
    stamp = (now - timedelta(minutes=15)).isoformat()
    path = data / "input.json"

    def run(op, *args, fail=None, **fields):
        if fields:
            path.write_text(json.dumps(dict(planning_date=day, **fields)), "utf-8")
            args = ["--file", str(path)]
        script = "operate.py" if op == "prepare" else "review.py"
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / script), op, "--round", day, *args],
            env=env,
            capture_output=True,
            encoding="utf-8",
            timeout=45,
        )
        if fail and result.returncode and fail in result.stderr:
            return
        if result.returncode or fail:
            raise AssertionError((op, fail, result.stderr))
        return json.loads(result.stdout)

    run("prepare", fail="Existing operations ledger required")
    run("init", "--roles", "x_reader_a")
    run("init", "--roles", "x_reader_a", fail="already selected")
    for n in range(1, 4):
        result = run("reserve-grok", "--role", "x_reader_a")
        if not result["ticket"].endswith("0" + str(n)) or result["submitted"]:
            raise ValueError("Unexpected reservation")
    run("reserve-grok", "--role", "x_reader_a", fail="No further")
    number = "1" * 18
    root = "x.com#" + number
    url = "https://x.com/maker/status/" + number
    lead = dict(
        url=url,
        source="offline-example",
        account_id=aid,
        brand="aurax",
        reach_bucket="discussion",
        published_at=stamp,
    )
    run("intake", candidates=[lead], search_strategy="reach_v1")
    run("intake", candidates=[lead], search_strategy="reach_v1", fail="already recorded")
    observation = dict(
        account_id=aid,
        url=url,
        read_id="synthetic",
        read_state="observed",
        observed_at=time.time(),
        external_interactions=0,
        target_visible=True,
        context_target=number,
        comment_state="empty",
        body_excerpt="A clock in winter",
        context_layout_diagnostics=dict(reply_control="visible_enabled"),
        candidates=[
            dict(
                id=number,
                text="A clock in winter",
                author_id="maker",
                source_event_at=datetime.fromisoformat(stamp).timestamp(),
            )
        ],
    )
    decision = dict(
        root=root,
        url=url,
        brand="aurax",
        account_id=aid,
        author="maker",
        published_at=stamp,
        decision="drafts",
        priority="P2",
        kind="conversation",
        interest_evidence="animation timing",
        contribution="hold on the clock",
        draft="A short hold before the minute hand moves would make the cut land.",
        discussion="No comments visible in the verified empty thread",
        note="Offline example",
        permission_evidence="enabled reply control",
        source_evidence="clock animation",
        personal_experience=False,
        checked_original=True,
        checked_permissions=True,
        checked_dedup=True,
        voice_reviewed=True,
        eligible=True,
        no_aurax_in_thread=True,
        reply_allowed=True,
    )
    run("decide", decision=decision, fail="native observation first")
    run("observe", root=root, observation=dict(observation, url=url + "7"), fail="exact native")
    run("observe", root=root, observation=dict(observation, read_id=""), fail="exact native")
    run(
        "observe", root=root, observation=dict(observation, account_id="other"), fail="exact native"
    )
    run(
        "observe", root=root, observation=dict(observation, context_target="2"), fail="exact native"
    )
    run("observe", root=root, observation=observation)
    run("decide", decision=dict(decision, author="other"), fail="Author")
    run("decide", decision=dict(decision, published_at=now.isoformat()), fail="publication time")
    run("decide", decision=dict(decision, checked_permissions=False), fail="Missing checks")
    if run("preview", decision=decision)["recorded"]:
        raise AssertionError("Unexpected write")
    run("decide", decision=decision)
    status = run("prepare")
    if status["created_tasks"] or status["started"] or aid not in status["accounts"]:
        raise AssertionError("Expected an offline preview")
    run("close")
    run("prepare", fail="Not the selected plan")
    print(
        "Offline plan, ticket limits, duplicate checks, observation, review, preview and worker OK"
    )


if __name__ == "__main__":
    if sys.argv[1:] == ["--child"]:
        sys.path.insert(0, str(ROOT / "operator_src"))
        from delivery_worker import registered_worker
        from playwright.sync_api import sync_playwright

        if (
            not callable(sync_playwright)
            or not registered_worker(int(sys.stdin.read()))
            or registered_worker(-1)
        ):
            raise RuntimeError("Interpreter or worker identity mismatch")
    else:
        with tempfile.TemporaryDirectory() as tmp:
            verify(Path(tmp).resolve())

"""Invoke only installed, read-only public page programs in a scoped browser task."""

import json
import os
import subprocess
from pathlib import Path
from uuid import uuid4


def read_receipt_page(platform, payload):
    scripts = {
        "instagram": "instagram_comment_reader.js",
        "x": "x_reply_reader.js",
        "facebook": "facebook_comment_reader.js",
    }
    if platform not in scripts:
        raise ValueError("Unknown browser receipt platform")
    executable = Path(os.environ.get("LOCALAPPDATA", "")) / "Tabbit/LocalAgent/bin/tabbit-cli.exe"
    if not executable.is_absolute() or not executable.is_file():
        raise ValueError("Read-only receipt browser unavailable")
    program = "const input = " + json.dumps(payload, ensure_ascii=True) + ";\n"
    program += (Path(__file__).parent / "data" / scripts[platform]).read_text(encoding="utf-8")
    task = platform + " receipt " + uuid4().hex[:12]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        run = subprocess.run(
            [
                str(executable),
                "nodejs",
                "--task",
                task,
                "--request-id",
                "read",
                "--timeout-ms",
                "60000",
            ],
            input=program.encode(),
            capture_output=True,
            timeout=65,
            creationflags=flags,
            check=True,
        )
        data = json.loads(run.stdout)
        if data.get("status") != "succeeded":
            raise ValueError("Platform browser read incomplete")
        return data["result"]["value"]
    finally:
        subprocess.run(
            [str(executable), "finish", "--task", task],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8,
            creationflags=flags,
            check=False,
        )

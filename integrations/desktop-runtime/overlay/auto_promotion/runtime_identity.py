"""Capture safe startup evidence once, never infer running code from a later HEAD."""

import hashlib
import os
import subprocess
import sys
import time
from pathlib import Path


def source_files():
    package = Path(__file__).resolve().parent
    return sorted(
        p.relative_to(package).as_posix()
        for p in package.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts
    )


FINGERPRINT_FILES = source_files()


def capture_runtime(component):
    root = Path(__file__).resolve().parents[2]
    digest = hashlib.sha256()
    for name in FINGERPRINT_FILES:
        path = Path(__file__).parent / name
        digest.update(name.encode())
        digest.update(path.read_bytes())
    commit = None
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode == 0 and len(result.stdout.strip()) == 40:
            commit = result.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return {
        "component": component,
        "release_id": os.getenv("AP_MANAGED_RELEASE", "local-meta-recovery-20261129"),
        "desktop_protocol": 1,
        "source_root": str(Path(__file__).resolve().parent),
        "pid": os.getpid(),
        "started_at": time.time(),
        "python": sys.version.split()[0],
        "git_commit_at_start": commit,
        "source_fingerprint": digest.hexdigest(),
    }


def result_runtime(component):
    observed = capture_runtime(component)
    return {
        "runtime_git_commit_at_start": observed["git_commit_at_start"],
        "runtime_source_fingerprint": observed["source_fingerprint"],
        "runtime_started_at": observed["started_at"],
    }

"""Fixed, user-session entry point for Auto Promotion sender releases and MCP."""

import argparse
import contextlib
import errno
import hashlib
import http.client
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from uuid import uuid4

from local_release_control import busy, connect, save, state, valid_release

WORKSPACE = Path(__file__).resolve().parents[2]
PROJECT = Path(__file__).resolve().parents[1]
DEFAULT_DB = PROJECT / "var" / "auto-promotion.db"
DRAIN_SECONDS = 60
START_SECONDS = 35
PROBE_SECONDS = 60
MCP_STATE_LOCK_SECONDS = 20
OWNER_PULSE_SECONDS = 3


@contextlib.contextmanager
def transaction(path, write=False):
    with contextlib.closing(connect(path, readonly=not write)) as db, db:
        if write:
            db.execute("BEGIN IMMEDIATE")
        yield db


@contextlib.contextmanager
def supervisor_lock(path):
    with path.open("a+b") as stream:
        if not stream.tell():
            stream.write(b"\0")
            stream.flush()
        stream.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def atomic_json(path, value):
    temporary = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class Releases:
    def __init__(self, db, port, *, root=PROJECT / "releases"):
        self.db, self.port, self.root = Path(db).resolve(), port, Path(root).resolve()
        self.folder = self.db.parent / "local-release"
        self.catalog = self.folder / "sealed"

    def path(self, name):
        if not valid_release(name):
            raise ValueError("LocalReleaseTargetUnavailable")
        path = self.root / name
        if not path.is_dir() or path.resolve() != path:
            raise ValueError("LocalReleaseTargetUnavailable")
        return path

    def manifest(self, name):
        root = self.path(name)
        app = root / "app" / "src"
        if not (app / "auto_promotion" / "local_release_control.py").is_file():
            raise ValueError("LocalReleaseProtocolUnavailable")
        files = [root / "launch.py", *app.rglob("*"), *(root / "browser-observer").rglob("*")]
        digests = {}
        for path in files:
            if "__pycache__" in path.parts:
                continue
            if path.resolve() != path:
                raise ValueError("LocalReleaseSourcePathChanged")
            if path.is_file():
                digests[path.relative_to(root).as_posix()] = hashlib.sha256(
                    path.read_bytes()
                ).hexdigest()
        if "launch.py" not in digests:
            raise ValueError("LocalReleaseTargetUnavailable")
        return digests

    def command(self, name, role):
        python = Path(sys.executable)
        if python.name.lower() == "pythonw.exe":
            python = python.with_name("python.exe")
        return [
            str(python),
            "-B",
            "-X",
            f"pycache_prefix={self.folder / 'pycache'}",
            str(self.path(name) / "launch.py"),
            role,
        ]

    def env(self, name):
        env = dict(os.environ)
        if self.db != DEFAULT_DB.resolve():
            env = {
                key: value
                for key, value in env.items()
                if not key.startswith(("AP_", "AUTO_PROMOTION_"))
            }
            env.update(
                AP_MANAGED_ISOLATED="1",
                AUTO_PROMOTION_LIVE_WRITES="0",
                AUTO_PROMOTION_WORKSPACE=str(self.db.parent),
            )
        env.update(
            AP_MANAGED_RELEASE=name, AP_MANAGED_DB=str(self.db), AP_MANAGED_PORT=str(self.port)
        )
        return env

    def proof(self, name):
        result = subprocess.run(
            self.command(name, "managed-probe"),
            env=self.env(name),
            cwd=PROJECT,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=PROBE_SECONDS,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode:
            raise ValueError("LocalReleaseSchemaOrMcpCheckFailed")
        data = json.loads(result.stdout)
        if (
            data.get("release") != name
            or data.get("mcp_ready") is not True
            or data.get("schema_ready") is not True
            or not re.fullmatch(r"[a-f0-9]{64}", data.get("fingerprint", ""))
        ):
            raise ValueError("LocalReleaseSchemaOrMcpCheckFailed")
        return data["fingerprint"]

    def seal(self, name):
        files = self.manifest(name)
        fingerprint = self.proof(name)
        if self.manifest(name) != files:
            raise ValueError("LocalReleaseSourceChanged")
        self.catalog.mkdir(parents=True, exist_ok=True)
        record = {"files": files, "fingerprint": fingerprint}
        path = self.catalog / (name + ".json")
        with supervisor_lock(self.folder / "seal.lock"):
            if path.exists():
                if json.loads(path.read_text(encoding="utf-8")) != record:
                    raise ValueError("LocalReleaseNameAlreadySealed")
            else:
                atomic_json(path, record)
        return record

    def verify(self, name):
        if not valid_release(name):
            raise ValueError("LocalReleaseTargetUnavailable")
        path = self.catalog / (name + ".json")
        if not path.is_file():
            raise ValueError("LocalReleaseNotSealed")
        record = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(record, dict) or self.manifest(name) != record.get("files"):
            raise ValueError("LocalReleaseSourceChanged")
        if not re.fullmatch(r"[a-f0-9]{64}", str(record.get("fingerprint", ""))):
            raise ValueError("LocalReleaseFingerprintChanged")
        return record["fingerprint"]


def require_free_port(port):
    try:
        with socket.socket() as probe:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", port))
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE or getattr(exc, "winerror", None) == 10048:
            raise ValueError("LocalSenderPortOccupied") from exc
        raise


def initialize(releases, name):
    releases.verify(name)
    with transaction(releases.db, write=True) as db:
        existing = state(db)
        if existing and existing["active"] == name:
            return
        if existing:
            raise ValueError("FixedLauncherAlreadyInstalled")
        require_free_port(releases.port)
        if busy(db, time.time()):
            raise ValueError("LocalReleaseWorkInFlight")
        save(db, {"phase": "reverting", "active": name, "previous": None, "target": None})


def recover_startup_timeout(releases, name):
    """Retry a sealed build after a probe or initial worker health timeout."""
    fingerprint = releases.verify(name)
    if releases.proof(name) != fingerprint:
        raise ValueError("LocalReleaseFingerprintChanged")
    with transaction(releases.db, write=True) as db:
        current = state(db)
        if (
            not current
            or current["phase"] != "blocked"
            or current.get("target")
            or current.get("reason") not in {"TimeoutExpired", "LocalReleaseHealthTimedOut"}
        ):
            raise ValueError("LocalReleaseStartupTimeoutNotBlocked")
        if busy(db, time.time()):
            raise ValueError("LocalReleaseWorkInFlight")
        require_free_port(releases.port)
        current.pop("drain_blockers", None)
        current.update(phase="starting", target=name, reason=None, requested_at=time.time())
        save(db, current)
        return current


def children(child):
    # The Windows venv redirector's child runs the Python application.
    if os.name != "nt" or child.poll() is not None:
        return []
    import psutil

    try:
        return psutil.Process(child.pid).children()
    except psutil.NoSuchProcess:
        return []


def terminate_owned(child):
    descendants = children(child)
    if descendants:
        import psutil

        for process in descendants:
            with contextlib.suppress(psutil.NoSuchProcess):
                process.terminate()
    elif child.poll() is None:
        child.terminate()


class Sender:
    def __init__(self, releases):
        self.releases = releases
        self.child = self.name = self.fingerprint = self.stop_path = None
        self.owner = releases.folder / (uuid4().hex + ".owner")
        self.started = self.stop_at = 0
        self.runtime = None

    def heartbeat(self):
        self.owner.touch(exist_ok=True)

    @contextlib.contextmanager
    def keep_owner_alive(self, interval=OWNER_PULSE_SECONDS):
        """Keep the child tied to the launcher lock, independent of DB and HTTP stalls."""
        stopped = threading.Event()

        def pulse():
            while not stopped.wait(interval):
                try:
                    self.heartbeat()
                except OSError as exc:
                    # A persistent failure still expires the child's ownership fence.
                    print(
                        f"LocalLauncher: owner pulse {type(exc).__name__}",
                        file=sys.stderr,
                        flush=True,
                    )

        self.heartbeat()
        thread = threading.Thread(target=pulse, name="local-sender-owner", daemon=True)
        thread.start()
        try:
            yield
        finally:
            stopped.set()
            thread.join()

    def start(self, name):
        require_free_port(self.releases.port)
        self.fingerprint = self.releases.verify(name)
        if self.releases.proof(name) != self.fingerprint:
            raise ValueError("LocalReleaseFingerprintChanged")
        self.name, self.started, self.stop_at = name, time.monotonic(), 0
        self.stop_path = self.owner.with_name(uuid4().hex + ".stop")
        env = {
            **self.releases.env(name),
            "AP_MANAGED_OWNER": str(self.owner),
            "AP_MANAGED_STOP": str(self.stop_path),
        }
        self.heartbeat()
        with (self.releases.folder / "sender.log").open("ab") as log:
            self.child = subprocess.Popen(
                self.releases.command(name, "managed-sender"),
                env=env,
                cwd=PROJECT,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )

    def exited(self):
        if self.child is None or self.child.poll() is None:
            return False
        if self.stop_path is not None:
            self.stop_path.unlink(missing_ok=True)
        self.child = self.name = self.fingerprint = self.stop_path = None
        return True

    def stop(self):
        if self.child is None or self.exited():
            return True
        if not self.stop_at:
            self.stop_path.touch(exist_ok=True)
            self.stop_at = time.monotonic()
        elif time.monotonic() - self.stop_at >= 12:
            with transaction(self.releases.db, write=True) as db:
                if not busy(db, time.time()) and self.child.poll() is None:
                    terminate_owned(self.child)
                    self.stop_at = time.monotonic()
        # Do not replace a child until its exit has actually been observed.
        return False

    def healthy(self):
        if not self.child or self.child.poll() is not None:
            return False
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(
                f"http://127.0.0.1:{self.releases.port}/health", timeout=1
            ) as response:
                health = json.load(response)
        except (OSError, ValueError, http.client.HTTPException):
            return False
        if not isinstance(health, dict) or not isinstance(health.get("runtime"), dict):
            return False
        runtime = health.get("runtime", {})
        owned_pids = {self.child.pid, *(process.pid for process in children(self.child))}
        self.runtime = runtime if runtime.get("pid") in owned_pids else None
        background = health.get("background")
        worker = background.get("sender") if isinstance(background, dict) else None
        if not isinstance(worker, dict):
            return False
        return (
            health.get("status") == "ok"
            and health.get("worker") is True
            and self.runtime is not None
            and runtime.get("source_fingerprint") == self.fingerprint
            and health.get("managed_release") == self.name
            and worker.get("alive") is True
            and isinstance(worker.get("last_success_at"), (int, float))
            and 0 <= time.time() - worker["last_success_at"] < START_SECONDS
        )


class Launcher:
    def __init__(self, releases, sender):
        self.releases, self.sender = releases, sender
        self.candidate_started = False
        self.restart_count = 0
        self.restart_after = 0

    def defer_restart(self, reason):
        self.restart_count = min(self.restart_count + 1, 6)
        delay = min(30, 2 ** (self.restart_count - 1))
        self.restart_after = time.monotonic() + delay
        print(f"LocalLauncher: {reason}, retry in {delay}s", file=sys.stderr, flush=True)

    def read(self):
        with transaction(self.releases.db) as db:
            return state(db)

    def update(self, expected, **changes):
        with transaction(self.releases.db, write=True) as db:
            value = state(db)
            if value != expected:
                return False
            save(db, {**value, **changes})
            return True

    def recover_interrupted(self):
        value = self.read()
        if value and value["phase"] == "reverting" and not value.get("target"):
            return
        if value and value["phase"] in {"draining", "starting", "reverting"}:
            self.update(value, phase="reverting", target=None, reason="LocalReleaseInterrupted")

    def publish_status(self):
        value = self.read()
        if self.sender.child is not None and value and value["phase"] == "idle":
            ready = self.sender.healthy()
        else:
            ready = False
        atomic_json(
            self.releases.db.parent / f"sender-service-{self.releases.port}.json",
            {
                "updated_at": time.time(),
                "state": "running" if ready else (value or {}).get("phase", "unconfigured"),
                "port": self.releases.port,
                "supervisor_pid": os.getpid(),
                "sender_pid": self.sender.runtime["pid"] if ready else None,
                "sender_runtime": self.sender.runtime if ready else None,
                "release_switch": value,
            },
        )

    def step(self):
        value = self.read()
        if value is None:
            raise ValueError("FixedLauncherNotInstalled")
        phase, active = value["phase"], value["active"]
        exited = self.sender.exited()
        if phase == "idle":
            self.candidate_started = False
            now = time.monotonic()
            if exited:
                if now - self.sender.started >= 120:
                    self.restart_count = 0
                self.defer_restart("sender exited")
            if self.sender.child is None and now >= self.restart_after:
                try:
                    self.sender.start(active)
                except (OSError, ValueError, subprocess.TimeoutExpired):
                    self.defer_restart("sender start failed")
                    raise
            return
        self.restart_after = self.restart_count = 0
        if phase == "blocked":
            if self.sender.child is not None:
                self.sender.stop()
            return
        if phase == "draining":
            if self.sender.child is None:
                self.update(
                    value, phase="reverting", target=None, reason="LocalSenderExitedDuringDrain"
                )
                return
            try:
                self.releases.verify(value["target"])
            except (OSError, ValueError):
                self.update(value, phase="idle", target=None, reason="LocalReleasePreflightFailed")
                return
            with transaction(self.releases.db, write=True) as db:
                if state(db) != value:
                    return
                blocked = busy(db, time.time())
                if not blocked:
                    save(db, {**value, "phase": "starting"})
                elif time.time() - value["requested_at"] >= DRAIN_SECONDS:
                    save(
                        db,
                        {
                            **value,
                            "phase": "idle",
                            "target": None,
                            "reason": "LocalReleaseDrainTimedOut",
                            "drain_blockers": blocked,
                        },
                    )
            return
        target = value["target"] if phase == "starting" else active
        if self.sender.child is not None and self.sender.name != target:
            self.sender.stop()
            return
        if exited and phase == "starting" and self.candidate_started:
            self.update(value, phase="reverting", target=None, reason="LocalReleaseCandidateExited")
            return
        if self.sender.child is None:
            try:
                self.sender.start(target)
                self.candidate_started = phase == "starting"
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                if isinstance(exc, ValueError) and str(exc) == "LocalSenderPortOccupied":
                    return  # The previous process may still be shutting down after restart.
                reason = (
                    str(exc)
                    if isinstance(exc, ValueError) and str(exc).isidentifier()
                    else type(exc).__name__
                )
                self.update(
                    value,
                    phase="reverting" if phase == "starting" else "blocked",
                    target=None,
                    reason=reason,
                )
            return
        if self.sender.healthy():
            if phase == "starting":
                self.update(
                    value, phase="idle", active=target, previous=active, target=None, reason=None
                )
            else:
                self.update(value, phase="idle", target=None)
        elif time.monotonic() - self.sender.started >= START_SECONDS:
            self.update(
                value,
                phase="reverting" if phase == "starting" else "blocked",
                target=None,
                reason="LocalReleaseHealthTimedOut",
            )


def mcp_release_state(path):
    deadline = time.monotonic() + MCP_STATE_LOCK_SECONDS
    while True:
        try:
            with transaction(path) as db:
                return state(db)
        except sqlite3.OperationalError as exc:
            code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
            if (
                code not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
                or time.monotonic() >= deadline
            ):
                raise
            time.sleep(0.2)


def run_mcp(releases, provisional_release=None):
    value = mcp_release_state(releases.db)
    if value is None and provisional_release is None:
        raise ValueError("FixedLauncherNotInstalled")
    # The MCP can load the sealed build before the first Windows handoff.
    # Release requests still require the durable sender version record.
    name = value["active"] if value else provisional_release
    releases.verify(name)
    child = subprocess.Popen(releases.command(name, "mcp"), cwd=PROJECT, env=releases.env(name))
    try:
        while child.poll() is None:
            current = mcp_release_state(releases.db)
            if current and current["phase"] == "idle" and current["active"] != name:
                # Close the old transport without replaying interrupted calls.
                return 0
            time.sleep(0.5)
        return child.returncode
    finally:
        if child.poll() is None:
            terminate_owned(child)
            child.wait(timeout=5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=[
            "preflight",
            "seal",
            "initialize",
            "register-empty",
            "recover-startup-timeout",
            "sender",
            "mcp",
            "status",
        ],
    )
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--port", type=int, default=8780)
    parser.add_argument("--release")
    parser.add_argument(
        "--provisional-release", help="MCP build before the sender is first enrolled"
    )
    args = parser.parse_args()
    if args.provisional_release is not None and args.action != "mcp":
        parser.error("--provisional-release requires the mcp action")
    releases = Releases(args.db, args.port)
    if args.action == "preflight":
        releases.manifest(args.release)
        fingerprint = releases.proof(args.release)
        with transaction(releases.db) as db:
            print(
                json.dumps(
                    {
                        "target": args.release,
                        "fingerprint": fingerprint,
                        "release": state(db),
                        "drain_blockers": busy(db, time.time()),
                    },
                    ensure_ascii=False,
                )
            )
    elif args.action == "seal":
        print(
            json.dumps(
                {"release": args.release, "fingerprint": releases.seal(args.release)["fingerprint"]}
            )
        )
    elif args.action == "register-empty":
        # Register verified code only. No port, sender heartbeat, account or write grant.
        releases.verify(args.release)
        with transaction(releases.db, write=True) as db:
            if (
                state(db)
                or db.execute("SELECT 1 FROM accounts LIMIT 1").fetchone()
                or db.execute("SELECT 1 FROM tasks LIMIT 1").fetchone()
                or db.execute("SELECT value FROM meta WHERE key='global_stop'").fetchone() != ("1",)
                or busy(db, time.time())
            ):
                raise ValueError("ExpectedFreshStoppedDatabase")
            save(db, {"phase": "idle", "active": args.release, "previous": None, "target": None})
    elif args.action == "initialize":
        initialize(releases, args.release)
    elif args.action == "recover-startup-timeout":
        print(json.dumps(recover_startup_timeout(releases, args.release), ensure_ascii=False))
    elif args.action == "status":
        with transaction(releases.db) as db:
            print(json.dumps(state(db), ensure_ascii=False))
    elif args.action == "mcp":
        return run_mcp(releases, args.provisional_release)
    else:
        releases.folder.mkdir(parents=True, exist_ok=True)
        sender = Sender(releases)
        with supervisor_lock(releases.folder / "launcher.lock"), sender.keep_owner_alive():
            supervisor = Launcher(releases, sender)
            supervisor.recover_interrupted()
            while True:
                try:
                    supervisor.step()
                    supervisor.publish_status()
                except (OSError, sqlite3.Error, ValueError, subprocess.TimeoutExpired) as exc:
                    print(f"LocalLauncher: {type(exc).__name__}", file=sys.stderr, flush=True)
                time.sleep(1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

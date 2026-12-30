"""Build a fresh, sealed desktop installation. Never opens a real account or starts a sender."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
VERSION = "desktop-r73-portable-v1"


def install(data, wheel=None):
    data = data.expanduser().resolve()
    if data.is_relative_to(REPO):
        raise ValueError("Use a private data directory outside this checkout")
    if data.exists() and any(data.iterdir()):
        raise ValueError(
            "Choose an empty directory. Existing installs and ledgers are never replaced."
        )
    sources = {}
    for line in (HERE / "sources.txt").read_text("utf-8").splitlines():
        digest, location, name = line.split(" ", 2)
        root = {"base": REPO / "src", "desktop": HERE / "overlay"}[location]
        path = root / "auto_promotion" / name
        if path.resolve() != path or not path.is_relative_to(root) or name in sources:
            raise ValueError("Unexpected source path")
        body = path.read_bytes().replace(b"\r\n", b"\n")
        if hashlib.sha256(body).hexdigest() != digest:
            raise ValueError("Source does not match the release manifest: " + name)
        sources[name] = body
    if wheel:
        spec = sources["reel_metadata_worker.py"].decode()
        if (
            wheel.name != spec.split('WHEEL = Path(__file__).with_name("')[1].split('"')[0]
            or hashlib.sha256(wheel.read_bytes()).hexdigest()
            != spec.split('DIGEST = "')[1].split('"')[0]
        ):
            raise ValueError("Unexpected optional Facebook parser")
        sources[wheel.name] = wheel.read_bytes()

    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    service = data / "service"
    scripts = service / "scripts"
    scripts.mkdir(parents=True)
    launcher = scripts / "local_release_launcher.py"
    shutil.copyfile(HERE / "scripts" / launcher.name, launcher)
    (scripts / "local_release_control.py").write_bytes(sources["local_release_control.py"])
    release = service / "releases" / VERSION
    package = release / "app/src/auto_promotion"
    for name, body in sources.items():
        target = package / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
    shutil.copyfile(HERE / "launch.py", release / "launch.py")
    database = service / "var/auto-promotion.db"
    database.parent.mkdir()
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("AP_", "AUTO_PROMOTION_", "PYTHONPATH"))
    }
    env.update(
        AP_MANAGED_RELEASE=VERSION,
        AP_MANAGED_DB=str(database),
        AUTO_PROMOTION_LIVE_WRITES="0",
        PYTHONUTF8="1",
    )
    for script, args in [
        (release / "launch.py", ["bootstrap"]),
        (launcher, ["seal", "--release", VERSION]),
        (launcher, ["register-empty", "--release", VERSION]),
    ]:
        subprocess.run([sys.executable, "-B", str(script), *args], env=env, cwd=service, check=True)
    config = data / "desktop.json"
    config.write_text(
        json.dumps(
            dict(
                service_root=str(service), data_root=str(data), roles={}, instances={}, x_handles={}
            ),
            indent=2,
        )
        + "\n",
        "utf-8",
    )
    print("Installed with no accounts or sender. Private configuration:", config)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data_root", type=Path)
    parser.add_argument("--wheel", type=Path, help="Optional pinned Facebook metadata parser")
    args = parser.parse_args()
    install(args.data_root, args.wheel)

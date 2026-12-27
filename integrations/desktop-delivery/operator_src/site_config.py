"""Local role mapping. Only explicit host configuration can open a live transport."""

import json
import os
from pathlib import Path

ROLES = (
    "x_reader_a",
    "x_reader_b",
    "x_delegated",
    "x_brand",
    "x_secondary",
    "fb_primary",
    "fb_secondary",
    "ig_primary",
)
CONFIG_PATH = os.getenv("AP_DESKTOP_DELIVERY_CONFIG")


def load_config(path):
    if not path:
        return {}
    source = Path(path)
    if not source.is_absolute():
        raise ValueError("Use an absolute path to the private configuration")
    data = json.loads(source.read_text("utf-8-sig"))
    roles = data["roles"]
    if not isinstance(roles, dict) or not roles or set(roles) - set(ROLES):
        raise ValueError("Unknown or missing roles")
    for name in ("data_root", "service_root"):
        if not Path(data[name]).is_absolute():
            raise ValueError("Local roots must be absolute paths")
    if any(not isinstance(v, str) or not v.strip() for v in roles.values()) or len(
        set(roles.values())
    ) != len(roles):
        raise ValueError("Roles must name distinct registered accounts")
    instances = data.get("instances", {})
    if not isinstance(instances, dict):
        raise ValueError("Expected named Facebook instances")
    for name in ("fb_primary", "fb_secondary"):
        if name in roles and (
            not isinstance(instances.get(name), str) or not instances[name].strip()
        ):
            raise ValueError("Missing Facebook instance")
    return data


CONFIG = load_config(CONFIG_PATH)
DATA_ROOT = Path(CONFIG["data_root"]) if CONFIG else Path(__file__).resolve().parents[1] / "var"
# Unconfigured identifiers are synthetic, used by the isolated test suite only.
ROSTER = CONFIG["roles"] if CONFIG else {role: "fixture-" + role for role in ROLES}
X = {ROSTER[k] for k in ("x_reader_a", "x_reader_b") if k in ROSTER}
X_DELEGATED, X_BRAND, X_SECONDARY, FB_PRIMARY, FB_SECONDARY, IG_PRIMARY = (
    ROSTER.get(k) for k in ROLES[2:]
)
FB = {
    ROSTER[k]: CONFIG.get("instances", {}).get(k, k)
    for k in ("fb_primary", "fb_secondary")
    if k in ROSTER
}
IG = {IG_PRIMARY} if IG_PRIMARY else set()
POOL = {
    "x": {v for k, v in ROSTER.items() if k.startswith("x_")},
    "facebook": set(FB),
    "instagram": IG,
}
NS_CAP = {v: int(k not in ("x_brand", "x_secondary")) for k, v in ROSTER.items()}


def require_local_service():
    if not CONFIG:
        raise ValueError("No private desktop delivery configuration")
    project = Path(CONFIG["service_root"])
    if not (project / "scripts" / "local_release_launcher.py").is_file():
        raise ValueError("Compatible local desktop MCP launcher required")
    return project

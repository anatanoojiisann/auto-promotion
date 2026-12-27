"""Private role assignments for an installed desktop service. No grants or defaults."""

import json
import os
import re
from pathlib import Path

X_KEYS = ("x_reader_a", "x_reader_b", "x_delegated", "x_secondary", "x_brand")
META_KEYS = ("fb_primary", "fb_secondary", "ig_primary")


def load():
    path = os.getenv("AP_DESKTOP_DELIVERY_CONFIG")
    if not path:
        return {}
    if not Path(path).is_absolute():
        raise ValueError("Absolute desktop configuration path required")
    config = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    project = Path(os.environ["AP_SERVICE_PROJECT_DIR"]).resolve()
    if (
        Path(config["service_root"]).resolve() != project
        or Path(config["data_root"]).resolve() != project.parent
    ):
        raise ValueError("Service and ledger roots do not match this installation")
    roles = config["roles"]
    if (
        not isinstance(roles, dict)
        or set(roles) - set(X_KEYS + META_KEYS)
        or any(
            not isinstance(v, str) or not re.fullmatch("acc-[a-z0-9]{12}", v)
            for v in roles.values()
        )
        or len(set(roles.values())) != len(roles)
    ):
        raise ValueError("Use unique registered account IDs for desktop roles")
    instances = config.get("instances", {})
    if ("fb_primary" in roles and not instances.get("fb_primary")) or (
        "fb_secondary" in roles and instances.get("fb_secondary") != "chrome"
    ):
        raise ValueError("Check Facebook instance bindings")
    handles = config.get("x_handles", {})
    names = [handles.get(k, "") for k in X_KEYS if k in roles]
    if (
        any(not isinstance(n, str) or not re.fullmatch("[a-z0-9_]{1,15}", n) for n in names)
        or len(set(names)) != len(names)
        or any(k != "x_brand" and handles.get(k) == "auraxailab" for k in roles)
    ):
        raise ValueError("Use distinct lowercase X usernames and reserve the official role")
    return config


CONFIG = load()
ROLES = CONFIG.get("roles", {})
AURAX_ONLY = [ROLES[k] for k in ("x_brand", "x_secondary") if k in ROLES]
GROK_ROLES = [k for k in ("x_reader_a", "x_reader_b", "x_delegated") if k in ROLES]
EDGE_ROLES = [k for k in ("x_brand", "x_delegated", "x_secondary") if k in ROLES]
TABBIT_INSTANCE = CONFIG.get("instances", {}).get("fb_primary", "")
TABBIT_PATH = Path(CONFIG.get("tabbit_executable", ""))
TABBIT_DIGEST = CONFIG.get("tabbit_sha256", "")
REFRESH_IG = CONFIG.get("refresh_ig_identity") is True and "ig_primary" in ROLES


def account(role):
    # Distinct sentinels cannot match IDs issued by the service.
    return ROLES.get(role, "unconfigured:" + role)


def handle(role):
    return CONFIG.get("x_handles", {}).get(role, "unconfigured:" + role)


def channel(role):
    return "chrome" if role in ("x_reader_a", "x_reader_b") else "msedge"


def label(role):
    prefix = "x-edge-" if role in ("x_delegated", "x_secondary") else "x-"
    return prefix + handle(role)

"""Entrypoint for a local installation. No implicit .env or shared workspace."""

import os
import sys
from pathlib import Path

release = Path(__file__).resolve().parent
project = release.parents[1]
source = release / "app" / "src"
database = Path(os.environ["AP_MANAGED_DB"]).resolve()
if release.name != os.environ["AP_MANAGED_RELEASE"]:
    raise ValueError("Unexpected desktop release")
sys.path.insert(0, str(source))
os.chdir(project)
os.environ.update(
    AP_SERVICE_PROJECT_DIR=str(project),
    AP_DB=str(database),
    AP_ACCOUNTS_DIR=str(database.parent / "accounts"),
    AUTO_PROMOTION_WORKSPACE=str(project.parent),
    PYTHONPATH=str(source),
    PYTHONIOENCODING="utf-8",
    PYTHONUTF8="1",
)
os.environ.setdefault("AUTO_PROMOTION_LIVE_WRITES", "0")
mode = sys.argv[1]
if mode == "bootstrap":
    from auto_promotion.store import Store

    if database.exists():
        raise ValueError("Existing database refused")
    Store(database)
elif mode == "managed-probe":
    from auto_promotion.managed_sender import probe

    probe(database)
elif mode == "mcp":
    from auto_promotion.mcp_server import main

    sys.argv = [
        "auto-promotion-mcp",
        "--no-env",
        "--project-dir",
        str(project),
        "--db",
        str(database),
    ]
    main()
elif mode == "managed-sender":
    from auto_promotion.managed_sender import serve

    serve(database)
else:
    raise ValueError("Unsupported desktop service mode")

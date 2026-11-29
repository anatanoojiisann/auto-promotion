"""Use one frozen source tree for the sender, content API and MCP."""
import os
import sys
from pathlib import Path

RELEASE = Path(__file__).resolve().parent
WORKSPACE = RELEASE.parents[1]
SOURCE = RELEASE / "app" / "src"
if not SOURCE.is_dir():
    SOURCE = RELEASE.parent / "src"
if sys.argv[1:2] == ["round-simulation"]:
    sys.path.insert(0, str(SOURCE))
    del sys.argv[1]
    from auto_promotion.aurax_round_simulation import main

    raise SystemExit(main())

isolated = os.getenv("AP_MANAGED_ISOLATED") == "1"
PROJECT = (
    Path(os.environ["AP_MANAGED_DB"]).resolve().parent
    if isolated
    else Path(os.environ.get("AP_SERVICE_PROJECT_DIR", WORKSPACE / "auto-promotion")).resolve()
)
sys.path.insert(0, str(SOURCE))
os.environ["PYTHONPATH"] = str(SOURCE)
os.environ["PYTHONUTF8"] = "1"
os.environ["PYTHONIOENCODING"] = "utf-8"
from auto_promotion.config import load_environment

if not isolated:
    load_environment(PROJECT / ".env")
    load_environment(PROJECT / "var" / "cloud-node.env")
os.environ["AP_DB"] = os.environ.get("AP_MANAGED_DB") or str(PROJECT / "var" / "auto-promotion.db")
os.environ["AP_SERVICE_PROJECT_DIR"] = str(PROJECT)
os.environ.setdefault("AUTO_PROMOTION_WORKSPACE", str(WORKSPACE))
os.chdir(PROJECT)

mode = sys.argv[1]
if mode in {"managed-sender", "managed-probe"}:
    from auto_promotion.managed_sender import probe, serve
    (probe if mode == "managed-probe" else serve)(Path(os.environ["AP_DB"]).resolve())
    raise SystemExit(0)
elif mode == "sender":
    # Reuse the supervised startup; these content services have no sender.
    import socket
    import subprocess
    for port, args in [(8791, [str(RELEASE / "launch.py"), "content"]), (8788, [str(PROJECT / "scripts" / "launch_content_workflow.py")])]:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                pass
        except OSError:
            if port == 8788 and not (WORKSPACE / "content-workflow-go" / "bin" / "workflow.exe").is_file():
                continue
            logs = PROJECT / "var" / "logs"
            logs.mkdir(parents=True, exist_ok=True)
            with (logs / f"{port}.out.log").open("ab") as out, (logs / f"{port}.err.log").open("ab") as err:
                subprocess.Popen([sys.executable, *args], cwd=PROJECT, stdout=out, stderr=err,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    sys.argv = ["auto-promotion-service", "--db", os.environ["AP_DB"], "--port", "8780"]
    from auto_promotion.service_host import main
elif mode == "mcp":
    sys.argv = ["auto-promotion-mcp", "--project-dir", str(PROJECT), "--db", os.environ["AP_DB"]]
    if isolated:
        sys.argv.append("--no-env")
    from auto_promotion.mcp_server import main
elif mode == "content":
    sys.argv = ["auto-promotion", "--db", os.environ["AP_DB"], "serve", "--no-worker", "--port", "8791"]
    from auto_promotion.cli import main
elif mode == "cli":
    sys.argv = ["auto-promotion", *sys.argv[2:]]
    from auto_promotion.cli import main
elif mode == "reports":
    sys.argv = ["auto-promotion-service", "--db", os.environ["AP_DB"], "--port", "8782", "--reports-only"]
    from auto_promotion.service_host import main
elif mode in {"effects", "alerts", "alerts-once", "bridge"}:
    if mode == "effects":
        sys.argv = ["auto-promotion-effects", "--db", os.environ["AP_DB"], "--config", str(PROJECT / "var" / "effects-cloud-sync.json")]
        from auto_promotion.effects_sync import main
    elif mode.startswith("alerts"):
        sys.argv = ["auto-promotion-alerts", "--db", os.environ["AP_DB"], "--env-file", os.environ.get("AP_ALERT_ENV_FILE", str(PROJECT / ".env")), "--enable", "once" if mode == "alerts-once" else "serve"]
        from auto_promotion.alert_service import main
    else:
        sys.argv = ["auto-promotion-bridge"]
        from auto_promotion.native_bridge import main
else:
    raise SystemExit("Unknown service role")
main()

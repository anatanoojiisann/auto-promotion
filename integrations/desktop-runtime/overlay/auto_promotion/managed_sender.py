"""Launch the existing workbench/sender in the owning user session."""

import asyncio
import json
import logging
import os
import time
from contextlib import closing, suppress
from pathlib import Path

from .local_release_control import connect
from .runtime_identity import capture_runtime
from .store import Store


def schema_ready(database):
    with closing(connect(database, readonly=True)) as db:
        return Store._schema_ready(db)


def probe(database):
    from .adapters import AdapterRegistry
    from .config import workspace_path
    from .core import Engine
    from .mcp_server import create_server

    if not schema_ready(database):
        raise ValueError("LocalReleaseMigrationRequired")
    # Construct the actual MCP tool registry against the existing store without
    # starting a transport, initializing the schema, or connecting to providers.
    create_server(
        Engine(
            Store(database, initialize=False), AdapterRegistry(workspace_path()), live_enabled=False
        )
    )
    print(
        json.dumps(
            {
                "release": os.environ["AP_MANAGED_RELEASE"],
                "schema_ready": True,
                "mcp_ready": True,
                "fingerprint": capture_runtime("mcp")["source_fingerprint"],
            }
        )
    )


async def watch_owner(server, owner, stop):
    while not server.should_exit:
        try:
            owner_ready = time.time() - owner.stat().st_mtime < 30
        except OSError:
            owner_ready = False
        requested = stop.is_file()
        if requested or not owner_ready:
            logging.getLogger(__name__).warning(
                "managed_sender_shutdown reason=%s",
                "stop_requested" if requested else "owner_expired",
            )
            server.should_exit = True
            return
        await asyncio.sleep(1)


def managed_server(app, port, *, http_grace_seconds=10):
    import uvicorn

    class LocalServer(uvicorn.Server):
        async def shutdown(self, sockets=None):
            # Browser sleep can strand an HTTP request. Stop taking work
            # before draining sockets. Only ASGI transport tasks have a
            # deadline. The app lifespan still waits for in-flight jobs.
            app.state.signal_managed_shutdown()
            await super().shutdown(sockets=sockets)

    return LocalServer(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            access_log=False,
            timeout_graceful_shutdown=http_grace_seconds,
        )
    )


def serve(database):

    from .api import create_app

    if not schema_ready(database):
        raise ValueError("LocalReleaseMigrationRequired")
    owner, stop = (Path(os.environ[key]) for key in ("AP_MANAGED_OWNER", "AP_MANAGED_STOP"))
    folder = Path(database).parent / "local-release"
    if owner.resolve().parent != folder or stop.resolve().parent != folder:
        raise ValueError("InvalidLocalLauncherBoundary")
    # Reuse the original sender/workbench lifespan and queue worker.
    app = create_app(
        db_path=database, worker=True, report_worker=os.getenv("AP_MANAGED_ISOLATED") != "1"
    )
    server = managed_server(app, int(os.environ["AP_MANAGED_PORT"]))

    async def run():
        watcher = asyncio.create_task(watch_owner(server, owner, stop))
        try:
            await server.serve()
        finally:
            watcher.cancel()
            with suppress(asyncio.CancelledError):
                await watcher

    asyncio.run(run())

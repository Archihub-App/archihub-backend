"""ASGI entrypoint for the FastAPI backend.

Run with::

    uvicorn main:app --host 0.0.0.0 --port 5001                     # dev
    uvicorn main:app --host 0.0.0.0 --port 5001 --workers 4         # prod

NOT ``gunicorn -k uvicorn.workers.UvicornWorker``: that shim is deprecated and
has moved to the separate ``uvicorn-worker`` distribution, so depending on it
ties the deployment to something already on its way out. uvicorn runs its own
worker processes.

In a container this is started by ``start.sh``, which waits for Elasticsearch
and then supervises the server - it restarts uvicorn on SIGHUP, which is how a
restart requested from the admin screen takes effect.
"""

from __future__ import annotations

import logging
import os
import signal
import sys

from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import JSONResponse

from archihub.core.app_factory import create_app

logger = logging.getLogger(__name__)


def _install_local_uvicorn_restart_handler() -> None:
    """Allow bare single-process ``uvicorn main:app`` to restart in place in a local terminal.

    Runs only when no external supervisor (``start.sh``), reloader
    (``--reload``), or multiprocess manager (``--workers``) is active.
    """
    if sys.platform != "linux" or not hasattr(signal, "SIGUSR2"):
        return

    argv = list(sys.argv)
    if not argv or "uvicorn" not in " ".join(argv):
        return
    if "--reload" in argv or "--workers" in argv or "-w" in argv:
        return

    from archihub.core import runtime_restart

    if runtime_restart.has_external_supervisor():
        return
    if runtime_restart._is_uvicorn_reloader(runtime_restart._process_cmdline(os.getppid())):
        return

    main_pid = os.getpid()
    restart_cmd = runtime_restart.restart_argv(sys.executable, argv, "uvicorn")
    restart_requested = {"flag": False}

    def _handle_sigterm(_signum, _frame) -> None:
        if restart_requested["flag"] and os.getpid() == main_pid:
            # Uvicorn's Server.capture_signals restores this handler and
            # re-raises SIGTERM only after lifespan shutdown and socket close.
            # Unblock signals before execv so the replacement process inherits
            # a clean signal mask.
            if hasattr(signal, "pthread_sigmask"):
                signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM, signal.SIGUSR2})
            os.execv(sys.executable, restart_cmd)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.raise_signal(signal.SIGTERM)

    def _handle_restart_signal(_signum, _frame) -> None:
        if os.getpid() != main_pid:
            return
        restart_requested["flag"] = True
        os.kill(main_pid, signal.SIGTERM)

    try:
        signal.signal(signal.SIGTERM, _handle_sigterm)
        signal.signal(signal.SIGUSR2, _handle_restart_signal)
        runtime_restart.register_self_restart_signal(signal.SIGUSR2)
    except ValueError:
        # Not on the main thread (e.g. imported from a worker thread in tests).
        logger.debug("Skipping local uvicorn restart handler outside main thread")


_install_local_uvicorn_restart_handler()

app = create_app()


# ---------------------------------------------------------------------------
# Aliases for the documentation URLs of ArchiHUB 1.x.
#
# /apidocs/ (the UI) and /apispec_1.json (the raw spec) appear in the docs site
# and in operator bookmarks at every deployment, so they keep working.
# ---------------------------------------------------------------------------


@app.get("/apidocs/", include_in_schema=False)
@app.get("/apidocs", include_in_schema=False)
def swagger_ui_alias():
    return get_swagger_ui_html(openapi_url="/openapi.json", title=f"{app.title} - Swagger UI")


@app.get("/apispec_1.json", include_in_schema=False)
def openapi_spec_alias() -> JSONResponse:
    return JSONResponse(app.openapi())

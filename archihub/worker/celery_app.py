"""The Celery application.

The Celery app is a module of its own, so anything that needs the task queue can
import it without booting the web application. Hanging it off the web app object
instead makes the queue unreachable except through a full application start.

It imports no web framework at all. That is what lets ``scheduleSystemTasks``
ask the broker which tasks are registered (``celery_app.control.inspect()``),
and what lets a worker start without constructing an ASGI app. Task bodies need
no ambient context: the translator (``archihub.core.i18n``) resolves the
instance-wide locale straight from Mongo, so they just call ``_()``.

Run with::

    celery --app archihub.worker.celery_app worker
    celery --app archihub.worker.celery_app beat
"""

from __future__ import annotations

import atexit
import logging
import os
import signal
import sys

from celery import Celery
from celery.signals import (
    celeryd_init,
    task_failure,
    task_success,
    worker_process_init,
    worker_ready,
)

from archihub.core.settings import get_settings

logger = logging.getLogger(__name__)

settings = get_settings()

celery_app = Celery("archihub")

celery_app.conf.update(
    broker_url=settings.celery_broker_url,
    result_backend=settings.celery_broker_url,
    broker_connection_retry_on_startup=True,
    # Results are polled through AsyncResult by the tasks API, so keep them.
    task_ignore_result=False,
    enable_utc=False,
    timezone=settings.celery_timezone,
    worker_prefetch_multiplier=1,
    task_acks_late=True,
    broker_transport_options={"visibility_timeout": 43200},
    # 12h ceilings: transcription, OCR and media processing genuinely run long.
    task_time_limit=43200,
    task_soft_time_limit=43000,
    beat_max_loop_interval=settings.celery_beat_refresh_interval,
    # The outcome is also written to the task's document as it finishes (see
    # `_record_success`); this only bounds how long the backend copy is kept.
    result_expires=7 * 24 * 3600,
)

# macOS cannot fork the default pool safely.
_worker_pool = settings.celery_worker_pool or ("solo" if sys.platform == "darwin" else None)
if _worker_pool:
    celery_app.conf.worker_pool = _worker_pool
celery_app.conf.worker_concurrency = 1 if _worker_pool == "solo" else settings.celeryd_concurrency

# Hot-reloading beat scheduler: re-reads plugin schedules from MongoDB so a
# settings change takes effect without restarting beat. See worker/scheduler.py.
celery_app.conf.beat_scheduler = "archihub.worker.scheduler:MongoPluginScheduler"

# Housekeeping that runs on every instance with a scheduler, whatever plugins
# are active: staged uploads nobody attached are removed after a day.
celery_app.conf.beat_schedule = {
    "core:cleanup_temporary_records": {
        "task": "records.cleanup_temporary_records",
        "schedule": 3600.0,
    },
}

# Claim Celery's process-global default app slot. Our own code always passes the
# app explicitly (see api/tasks/services._result), but plugin and third-party
# code commonly constructs a bare `AsyncResult(task_id)`, which resolves against
# this default - and an unclaimed default carries a DisabledBackend whose every
# state query raises.
celery_app.set_default()

# Task modules. `autodiscover_tasks` imports `<package>.<related_name>`, so this
# resolves to `archihub.worker.tasks` - the package whose `__init__` imports each
# task module and therefore runs every `@shared_task` decorator. Pointing it at
# `archihub.worker.tasks` instead would look for a `tasks.tasks` submodule that
# does not exist, and the worker would start with nothing registered.
celery_app.autodiscover_tasks(["archihub.worker"], force=False)


@celeryd_init.connect
def _init_worker(**_kwargs) -> None:
    """Prepare the worker's MAIN process, before it forks or consumes anything.

    Three jobs, and the order is the point.

    1. Enforce the unported-plugin guard here as well as in the web process. A
       worker that started while the web process refused would execute tasks
       against an instance whose configuration the application has rejected.
    2. Configure logging, so task output keeps the structured format and the
       correlation ids rather than falling back to Celery's default.
    3. **Build the plugins, which is what registers their Celery tasks.**

    THE THIRD ONE MUST HAPPEN IN THE PARENT, and it is worth being explicit
    about why. Celery's consumer runs in the main process: it looks each
    incoming message's task name up in ``app.tasks`` and dispatches to a child
    only if it finds one. A name the parent does not know is answered
    ``NotRegistered`` and the message is dropped - **before any child sees it**.

    An earlier version of this hooked ``worker_process_init``, which fires per
    forked child. The nine plugin tasks were then absent from the parent's
    registry, so every plugin job would have been discarded on arrival while the
    worker looked perfectly healthy - it would even have reported ``ready``. The
    symptom is the startup banner: ``[tasks]`` listed six names instead of
    fifteen.
    """
    from archihub.core.logging import configure_logging

    configure_logging(level="DEBUG" if settings.is_dev else "INFO", json_output=not settings.is_dev)

    try:
        from archihub.plugins.framework.discovery import assert_active_plugins_are_mountable

        assert_active_plugins_are_mountable()
    except Exception:
        # Log before re-raising: Celery's own startup error reporting is terse,
        # and the guard's message is the actionable part.
        logging.getLogger(__name__).critical(
            "Worker refusing to start - see the plugin guard message below", exc_info=True
        )
        raise

    _load_plugins()

    # The worker is a separate process from the one that serves the admin
    # screen, so a plugin toggled there changes nothing here until this process
    # restarts - its task registry and hook registrations are both built above,
    # once. Watching the shared revision counter is what makes the change reach
    # the workers, including workers on other machines.
    try:
        from archihub.core.runtime_restart import start_runtime_restart_monitor

        start_runtime_restart_monitor()
    except Exception:
        logging.getLogger(__name__).exception(
            "Could not start the restart monitor; this worker will need restarting by hand"
        )


@worker_ready.connect
def _install_local_worker_restart_handler(**_kwargs) -> None:
    """Allow an unsupervised local Celery worker to warm-restart in place.

    In containers ``start_celery.sh`` supervises the worker and restarts it on
    ``SIGHUP``. When a developer runs ``celery ... worker`` directly in a
    terminal there is no external supervisor, so ``SIGTERM`` simply exits.
    Installing a warm-restart handler on ``SIGUSR2`` keeps the worker in the
    same terminal and PID after a clean shutdown, without interfering with
    ``SIGHUP`` (closing the terminal) or ``SIGINT`` (Ctrl+C).
    """
    if sys.platform in ("win32", "darwin") or not hasattr(signal, "SIGUSR2"):
        return
    if os.environ.get("CELERY_RDBSIG"):
        return

    from archihub.core import runtime_restart

    if runtime_restart.has_external_supervisor():
        return

    main_pid = os.getpid()
    restart_cmd = runtime_restart.restart_argv(sys.executable, sys.argv, "celery")
    restart_registered = {"done": False}

    def _exec_restart() -> None:
        if os.getpid() != main_pid:
            return
        from celery import platforms

        platforms.close_open_fds([sys.__stdin__, sys.__stdout__, sys.__stderr__])
        os.execv(sys.executable, restart_cmd)

    def _handle_restart_signal(*_args) -> None:
        if os.getpid() != main_pid:
            return
        from celery.platforms import EX_OK
        from celery.worker import state

        if not restart_registered["done"]:
            restart_registered["done"] = True
            atexit.register(_exec_restart)
        state.should_stop = EX_OK

    signal.signal(signal.SIGUSR2, _handle_restart_signal)
    runtime_restart.register_self_restart_signal(signal.SIGUSR2)


@worker_process_init.connect
def _init_worker_process(**_kwargs) -> None:
    """Prepare a freshly forked child.

    Re-runs the plugin load rather than trusting inheritance. Under the default
    prefork pool a child inherits the parent's module state and this is a no-op;
    under a ``spawn`` start method it inherits nothing, and without this the
    child would have no hook registrations - so automatic file processing would
    silently never fire. Both ``mount_plugins`` and ``hooks.register`` are
    idempotent, which is what makes running it twice safe.
    """
    _load_plugins()


def _load_plugins() -> None:
    """Build the active plugins and register their hooks. Never fatal.

    Building is what imports each plugin module and therefore what runs its
    ``@shared_task`` decorators. ``activate_settings`` then registers the hooks
    that fire those tasks on resource and file events - worker-side only,
    because registering them in the web process would dispatch the chains from
    whichever process happened to serve the request.
    """
    try:
        from archihub.plugins.framework.mounting import (
            activate_plugin_settings,
            mount_plugins,
        )

        mount_plugins(_NoRouterApp())
        activate_plugin_settings()

        # The worker fires `resource_update` too - `plugins.framework.data`
        # does it whenever a plugin task writes back to a resource - so it needs
        # the indexing registrations as much as the web process does.
        from archihub.api.search.write_hooks import register_index_hooks

        register_index_hooks()
    except Exception:
        logging.getLogger(__name__).exception(
            "Could not load plugins; their tasks and automatic processing will not run"
        )


class _NoRouterApp:
    """Stands in for the FastAPI app when mounting inside a worker.

    ``mount_plugins`` builds each plugin and then includes its router. A worker
    has no router table, but building the plugin is what imports its module and
    therefore what registers its Celery tasks - so the build has to happen, and
    only the include is a no-op here.
    """

    def __init__(self) -> None:
        from types import SimpleNamespace

        self.routes: list = []
        # `core.routing.include_router` records what it mounted on app.state.
        self.state = SimpleNamespace()

    def include_router(self, *args, **kwargs) -> None:
        return None


@task_success.connect
def _record_success(sender=None, result=None, **_kwargs) -> None:
    """Store a finished task's result on its document, where it outlives the
    result backend."""
    task_id = getattr(getattr(sender, "request", None), "id", None)
    if not task_id:
        return
    try:
        from archihub.api.tasks.services import record_outcome

        record_outcome(task_id, succeeded=True, value=result)
    except Exception:
        logger.exception("Could not record the outcome of task %s", task_id)


@task_failure.connect
def _record_failure(task_id=None, **_kwargs) -> None:
    if not task_id:
        return
    try:
        from archihub.api.tasks.services import record_outcome

        record_outcome(task_id, succeeded=False)
    except Exception:
        logger.exception("Could not record the outcome of task %s", task_id)

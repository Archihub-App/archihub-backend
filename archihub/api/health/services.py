"""Readiness checks.

The response shape is a contract: ``ArchiHUBTestRunner`` preflight and container
health checks read it::

    {"ready": bool, "checks": {"<dep>": {"status": "ok"|"error"|"disabled",
                                         "error": "<only when failing>"}}}

Elasticsearch and Qdrant report ``disabled`` rather than failing when their
feature flags are off in the ``system`` collection, so an instance that never
enabled indexing is still "ready".

**A readiness probe must not mutate anything.** Docker calls it every 30
seconds, so a check that creates an index when none exists would keep recreating
one. ``SearchClient`` performs no I/O on construction and the check is a plain
cluster-health read.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait

logger = logging.getLogger(__name__)

#: What a failed check reports. This route answers anonymous callers, so the
#: driver's own message - which names hosts, ports and sometimes credentials -
#: goes to the process log and never into the response.
UNREACHABLE = "unreachable"

# status value meaning "the feature is switched off, don't count it against readiness"
DISABLED = "disabled"


def _find_by_id(data_array: list | None, id_value: str) -> dict | None:
    """The entry of ``data_array`` whose ``id`` is ``id_value``."""
    for item in data_array or []:
        if item.get("id") == id_value:
            return item
    return None


def load_index_management() -> dict | None:
    """Fetch the ``index_management`` settings document, or None if unavailable.

    Read ONCE per readiness call and passed into both feature checks. Fetching
    it per check made an unreachable MongoDB cost three separate connection
    timeouts instead of one, pushing /health/ready past 40 seconds - long enough
    for a Docker healthcheck to time out and report the container unhealthy for
    the wrong reason.
    """
    from archihub.infra.mongo import get_mongo

    return get_mongo().get_record("system", {"name": "index_management"})


def _feature_enabled(index_management: dict | None, flag_id: str) -> bool:
    flag = _find_by_id((index_management or {}).get("data"), flag_id)
    return bool(flag and flag.get("value"))


def check_mongo() -> tuple[bool | str, str | None]:
    try:
        from archihub.infra.mongo import get_mongo

        get_mongo().ping()
        return True, None
    except Exception:
        logger.warning("Mongo readiness check failed", exc_info=True)
        return False, UNREACHABLE


def check_redis() -> tuple[bool | str, str | None]:
    try:
        from archihub.infra.cache import get_cache

        get_cache().ping()
        return True, None
    except Exception:
        logger.warning("Redis readiness check failed", exc_info=True)
        return False, UNREACHABLE


def check_elasticsearch(index_management: dict | None = None) -> tuple[bool | str, str | None]:
    if not _feature_enabled(index_management, "index_activation"):
        return DISABLED, None

    try:
        from archihub.infra.search import get_search

        get_search().ping()
        return True, None
    except Exception:
        logger.warning("Elasticsearch readiness check failed", exc_info=True)
        return False, UNREACHABLE


def check_qdrant(index_management: dict | None = None) -> tuple[bool | str, str | None]:
    if not _feature_enabled(index_management, "vector_activation"):
        return DISABLED, None

    try:
        from archihub.infra.vectors import get_vectors

        # load_model=False: readiness must not trigger a multi-hundred-MB
        # sentence-transformers load.
        get_vectors(load_model=False).ping()
        return True, None
    except Exception:
        logger.warning("Qdrant readiness check failed", exc_info=True)
        return False, UNREACHABLE


#: Running, but some declared work has nowhere to run.
DEGRADED = "degraded"


def _queues_without_workers(celery_app) -> list[str]:
    """Queues a registered task is sent to that no running worker consumes."""
    declared = {
        task.queue
        for task in celery_app.tasks.values()
        if isinstance(getattr(task, "queue", None), str) and task.queue
    }
    if not declared:
        return []
    active = celery_app.control.inspect(timeout=1.0).active_queues() or {}
    consumed = {queue.get("name") for queues in active.values() for queue in queues or []}
    return sorted(declared - consumed)


def check_celery() -> tuple[bool | str, str | None]:
    try:
        from archihub.worker.celery_app import celery_app

        pings = celery_app.control.ping(timeout=1.0)
        if not pings:
            return False, "No Celery worker responded"
        unconsumed = _queues_without_workers(celery_app)
        if unconsumed:
            # A job sent to one of these waits forever - and so does every task
            # chained after it, the search index included.
            return DEGRADED, "No worker consumes the queue(s): " + ", ".join(unconsumed)
        return True, None
    except Exception:
        logger.warning("Celery readiness check failed", exc_info=True)
        return False, UNREACHABLE


def _run_parallel(jobs: dict[str, object], timeout: float) -> dict[str, tuple]:
    """Run independent checks concurrently, bounding the total wait.

    The dependencies do not depend on one another, so probing them in sequence
    just adds up their timeouts: with everything down this endpoint took 41s
    (later 21s), well past the point where a Docker healthcheck or an
    orchestrator's readiness probe gives up and blames the container. Run
    together, the cost is the slowest single check rather than their sum.

    A job that overruns ``timeout`` is reported as an error instead of being
    waited on - a readiness probe that hangs is useless.
    """
    results: dict[str, tuple] = {}
    pool = ThreadPoolExecutor(max_workers=max(len(jobs), 1))
    try:
        futures = {pool.submit(job): name for name, job in jobs.items()}  # type: ignore[arg-type]
        finished, _overrun = wait(futures, timeout=timeout)
        for future, name in futures.items():
            if future not in finished:
                results[name] = (False, f"check timed out after {timeout}s")
                continue
            try:
                results[name] = future.result()
            except Exception:  # a check itself blew up
                logger.warning("Readiness check %s raised", name, exc_info=True)
                results[name] = (False, UNREACHABLE)
    finally:
        # Not waited for: a check that overran would hold the answer it missed.
        pool.shutdown(wait=False, cancel_futures=True)
    return results


def get_readiness(timeout: float = 15.0) -> tuple[dict, int]:
    # Stage 1: everything that needs no prior information.
    stage_one = _run_parallel(
        {"mongo": check_mongo, "redis": check_redis, "celery": check_celery},
        timeout=timeout,
    )

    # The Elasticsearch and Qdrant checks are gated on flags stored in Mongo. If
    # Mongo is unreachable those flags are unknowable, so report both as
    # 'disabled' rather than paying another connection timeout each to
    # rediscover the outage check_mongo already reported.
    index_management: dict | None = None
    if stage_one.get("mongo", (False, None))[0] is True:
        try:
            index_management = load_index_management()
        except Exception:
            logger.warning("Could not read index_management settings", exc_info=True)

    # Stage 2: the flag-gated checks, also concurrent with each other. Both
    # return immediately when their feature is switched off.
    stage_two = _run_parallel(
        {
            "elasticsearch": lambda: check_elasticsearch(index_management),
            "qdrant": lambda: check_qdrant(index_management),
        },
        timeout=timeout,
    )

    checks = {
        "mongo": stage_one["mongo"],
        "redis": stage_one["redis"],
        "elasticsearch": stage_two["elasticsearch"],
        "qdrant": stage_two["qdrant"],
        "celery": stage_one["celery"],
    }

    result: dict[str, dict] = {}
    all_ready = True
    for name, (state, error) in checks.items():
        result[name] = {"status": state if isinstance(state, str) else ("ok" if state else "error")}
        if error:
            result[name]["error"] = error
        # A queue nobody consumes holds every job sent to it, so the instance is
        # not ready even though each service answers.
        if state is False or state == DEGRADED:
            all_ready = False

    return {"ready": all_ready, "checks": result}, (200 if all_ready else 503)


#: Seconds a readiness answer is reused. The route is unauthenticated and each
#: answer opens a connection to every service.
READINESS_MAX_AGE = 5.0

_readiness_lock = threading.Lock()
_readiness_cache: dict = {}


def cached_readiness(max_age: float = READINESS_MAX_AGE) -> tuple[dict, int]:
    """:func:`get_readiness`, reused for ``max_age`` seconds within this process.

    Concurrent callers wait for the one check in progress instead of each
    starting their own.
    """
    with _readiness_lock:
        stored = _readiness_cache.get("value")
        if stored is not None and time.monotonic() - _readiness_cache["at"] < max_age:
            return stored
        value = get_readiness()
        _readiness_cache.update(value=value, at=time.monotonic())
        return value

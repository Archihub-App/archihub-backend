"""Health endpoints and the live-route inventory.

The readiness payload shape is a contract: ``ArchiHUBTestRunner`` preflight reads
it, and the container healthcheck depends on the status codes.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from archihub.api.health import services


@pytest.fixture(autouse=True)
def fresh_readiness():
    """Each test sees its own readiness answer, not one reused from another."""
    services._readiness_cache.clear()
    yield
    services._readiness_cache.clear()


@pytest.fixture
def client() -> TestClient:
    from main import app

    return TestClient(app, raise_server_exceptions=False)


def test_live_is_unauthenticated_and_cheap(client: TestClient):
    """/health/live must not touch any dependency - it answers even when
    MongoDB, Redis and everything else is down."""
    response = client.get("/health/live")
    assert response.status_code == 200
    assert response.json() == {"alive": True}


def test_ready_reports_503_when_a_dependency_is_down(client: TestClient, monkeypatch):
    monkeypatch.setattr(services, "check_mongo", lambda: (False, "connection refused"))
    monkeypatch.setattr(services, "check_redis", lambda: (True, None))
    monkeypatch.setattr(services, "check_elasticsearch", lambda *a: (services.DISABLED, None))
    monkeypatch.setattr(services, "check_qdrant", lambda *a: (services.DISABLED, None))
    monkeypatch.setattr(services, "check_celery", lambda: (True, None))

    response = client.get("/health/ready")
    assert response.status_code == 503

    body = response.json()
    assert body["ready"] is False
    assert body["checks"]["mongo"] == {"status": "error", "error": "connection refused"}
    assert body["checks"]["redis"] == {"status": "ok"}


def test_disabled_features_do_not_block_readiness(client: TestClient, monkeypatch):
    """An instance that never enabled indexing is still ready.

    Elasticsearch and Qdrant report 'disabled' rather than failing, so their
    absence must not produce a 503.
    """
    monkeypatch.setattr(services, "check_mongo", lambda: (True, None))
    monkeypatch.setattr(services, "load_index_management", lambda: {"data": []})
    monkeypatch.setattr(services, "check_redis", lambda: (True, None))
    monkeypatch.setattr(services, "check_elasticsearch", lambda *a: (services.DISABLED, None))
    monkeypatch.setattr(services, "check_qdrant", lambda *a: (services.DISABLED, None))
    monkeypatch.setattr(services, "check_celery", lambda: (True, None))

    response = client.get("/health/ready")
    assert response.status_code == 200

    body = response.json()
    assert body["ready"] is True
    assert body["checks"]["elasticsearch"]["status"] == "disabled"
    assert body["checks"]["qdrant"]["status"] == "disabled"


def test_unreachable_mongo_is_not_probed_repeatedly(monkeypatch):
    """A dead MongoDB must cost exactly one connection timeout, not three.

    The Elasticsearch and Qdrant checks are gated on flags stored in Mongo. An
    earlier version read that document inside each check, so an unreachable
    database was dialled three times and /health/ready took over 40 seconds -
    long enough for a Docker healthcheck to time out and blame the wrong thing.
    """
    calls: list[str] = []

    def _record_and_fail():
        calls.append("mongo")
        return False, "connection refused"

    def _must_not_be_called():
        calls.append("settings")
        raise AssertionError("index_management must not be read when Mongo is down")

    monkeypatch.setattr(services, "check_mongo", _record_and_fail)
    monkeypatch.setattr(services, "load_index_management", _must_not_be_called)
    monkeypatch.setattr(services, "check_redis", lambda: (True, None))
    monkeypatch.setattr(services, "check_celery", lambda: (True, None))

    payload, status_code = services.get_readiness()

    assert status_code == 503
    assert calls == ["mongo"]
    assert payload["checks"]["elasticsearch"]["status"] == "disabled"
    assert payload["checks"]["qdrant"]["status"] == "disabled"


def test_readiness_payload_keys_match_the_contract(monkeypatch):
    monkeypatch.setattr(services, "check_mongo", lambda: (True, None))
    monkeypatch.setattr(services, "load_index_management", lambda: {"data": []})
    monkeypatch.setattr(services, "check_redis", lambda: (True, None))
    monkeypatch.setattr(services, "check_elasticsearch", lambda *a: (True, None))
    monkeypatch.setattr(services, "check_qdrant", lambda *a: (True, None))
    monkeypatch.setattr(services, "check_celery", lambda: (True, None))

    payload, status_code = services.get_readiness()
    assert status_code == 200
    assert set(payload) == {"ready", "checks"}
    assert set(payload["checks"]) == {"mongo", "redis", "elasticsearch", "qdrant", "celery"}


def test_route_inventory_matches_openapi_spec():
    """The inventory must agree with the generated spec, exactly.

    This is the property ArchiHUBTestRunner's swagger-inventory suite asserts.
    It is also a regression guard for the routing trap documented in
    archihub/core/routing.py: walking app.routes naively silently under-reports
    on modern FastAPI, which would make this comparison vacuous.
    """
    from main import app

    from archihub.api.health.testcontrol_services import get_routes

    payload, status_code = get_routes(app)
    assert status_code == 200

    live = {(route["path"], method) for route in payload["routes"] for method in route["methods"]}
    spec = {
        (path, method.upper())
        for path, operations in app.openapi()["paths"].items()
        for method in operations
    }

    assert live == spec
    # Guard against the wrapper bug returning a near-empty inventory that
    # happens to match an equally empty spec.
    assert len(live) >= 6


def test_starting_a_reset_queues_it_and_returns_something_to_poll(monkeypatch):
    from archihub.api.health import testcontrol_services
    from archihub.worker.tasks import testcontrol as task_module

    queued = {}

    class Queued:
        id = "task-1"

    def fake_delay(run_id):
        queued["run_id"] = run_id
        return Queued()

    monkeypatch.setattr(task_module.reset_task, "delay", fake_delay)
    monkeypatch.setattr(
        "archihub.api.tasks.services.add_task", lambda *args, **kwargs: None
    )

    payload, status_code = testcontrol_services.start_reset()

    assert status_code == 202
    assert payload["task_id"] == "task-1"
    # The run id is generated here and handed to the task, so the caller can
    # correlate the result it eventually reads with the reset it asked for.
    assert payload["run_id"] == queued["run_id"]


def test_a_reset_that_cannot_be_queued_says_so_rather_than_returning_an_id(monkeypatch):
    """A task id that will never resolve makes a runner wait for its timeout."""
    from archihub.api.health import testcontrol_services
    from archihub.worker.tasks import testcontrol as task_module

    def explode(run_id):
        raise ConnectionError("broker down")

    monkeypatch.setattr(task_module.reset_task, "delay", explode)

    payload, status_code = testcontrol_services.start_reset()

    assert status_code == 503
    assert "task_id" not in payload


def test_a_reset_still_starts_when_its_bookkeeping_row_cannot_be_written(monkeypatch):
    """The destructive part is already queued; failing the request now would
    tell the caller it had not started, and they would start it again."""
    from archihub.api.health import testcontrol_services
    from archihub.worker.tasks import testcontrol as task_module

    class Queued:
        id = "task-2"

    monkeypatch.setattr(task_module.reset_task, "delay", lambda run_id: Queued())

    def explode(*args, **kwargs):
        raise RuntimeError("mongo down")

    monkeypatch.setattr("archihub.api.tasks.services.add_task", explode)

    payload, status_code = testcontrol_services.start_reset()

    assert (status_code, payload["task_id"]) == (202, "task-2")


SECRET = "mongodb://admin:hunter2@db-internal:27017"


def test_a_failing_driver_never_reaches_the_anonymous_response(client: TestClient, monkeypatch):
    """The driver's message names hosts, ports and sometimes credentials; this
    route answers anyone, so it reports only that the dependency is unreachable."""

    class Broken:
        def ping(self):
            raise ConnectionError(SECRET)

    monkeypatch.setattr("archihub.infra.mongo.get_mongo", lambda: Broken())
    monkeypatch.setattr(services, "check_redis", lambda: (True, None))
    monkeypatch.setattr(services, "check_celery", lambda: (True, None))
    monkeypatch.setattr(services, "check_elasticsearch", lambda *a: (services.DISABLED, None))
    monkeypatch.setattr(services, "check_qdrant", lambda *a: (services.DISABLED, None))

    response = client.get("/health/ready")

    assert response.json()["checks"]["mongo"] == {"status": "error", "error": "unreachable"}
    assert "hunter2" not in response.text and "db-internal" not in response.text


def test_a_check_that_crashes_is_reported_without_its_message(client: TestClient, monkeypatch):
    def crash():
        raise RuntimeError(SECRET)

    monkeypatch.setattr(services, "check_mongo", lambda: (True, None))
    monkeypatch.setattr(services, "load_index_management", lambda: None)
    monkeypatch.setattr(services, "check_redis", crash)
    monkeypatch.setattr(services, "check_celery", lambda: (True, None))
    monkeypatch.setattr(services, "check_elasticsearch", lambda *a: (services.DISABLED, None))
    monkeypatch.setattr(services, "check_qdrant", lambda *a: (services.DISABLED, None))

    response = client.get("/health/ready")

    assert response.json()["checks"]["redis"] == {"status": "error", "error": "unreachable"}
    assert "hunter2" not in response.text


def test_a_readiness_answer_is_reused_briefly(monkeypatch):
    calls = []
    monkeypatch.setattr(services, "get_readiness", lambda: calls.append(1) or ({"ready": True}, 200))

    services.cached_readiness()
    services.cached_readiness()
    assert len(calls) == 1

    services.cached_readiness(max_age=0)
    assert len(calls) == 2


def test_a_queue_no_worker_consumes_is_reported(monkeypatch):
    from types import SimpleNamespace

    from archihub.worker import celery_app as worker

    class Control:
        def ping(self, timeout):
            return [{"w1": "pong"}]

        def inspect(self, timeout):
            return SimpleNamespace(active_queues=lambda: {"w1": [{"name": "celery"}]})

    fake = SimpleNamespace(
        control=Control(),
        tasks={"a": SimpleNamespace(queue="high"), "b": SimpleNamespace(queue=None)},
    )
    monkeypatch.setattr(worker, "celery_app", fake)

    state, error = services.check_celery()

    assert state == services.DEGRADED
    assert "high" in error


def test_an_unconsumed_queue_makes_the_instance_not_ready(monkeypatch):
    monkeypatch.setattr(services, "check_mongo", lambda: (True, None))
    monkeypatch.setattr(services, "check_redis", lambda: (True, None))
    monkeypatch.setattr(
        services, "check_celery", lambda: (services.DEGRADED, "No worker consumes: high")
    )
    monkeypatch.setattr(services, "load_index_management", lambda: {})
    monkeypatch.setattr(services, "check_elasticsearch", lambda cfg: (services.DISABLED, None))
    monkeypatch.setattr(services, "check_qdrant", lambda cfg: (services.DISABLED, None))

    payload, status = services.get_readiness()

    assert status == 503
    assert payload["ready"] is False
    assert payload["checks"]["celery"]["status"] == services.DEGRADED


def test_a_check_that_never_answers_does_not_hold_the_others():
    """A probe that waits for a hung service is as useless as no probe."""
    import threading
    import time

    release = threading.Event()
    started = time.monotonic()
    try:
        results = services._run_parallel(
            {"hung": lambda: release.wait(5), "fine": lambda: (True, None)}, timeout=0.2
        )
    finally:
        release.set()

    assert time.monotonic() - started < 2
    assert results["fine"] == (True, None)
    assert results["hung"][0] is False

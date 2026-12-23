"""Shared pytest fixtures.

Every fixture here avoids real infrastructure: these tests must run in CI with
no MongoDB, Redis, Elasticsearch or Qdrant available.

It sits at the repository root so that it also applies to the plugins' own
tests, which live beside each plugin in ``archihub/plugins/<slug>/tests/``.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

# Secrets must exist before archihub.core.settings is imported, because the
# model treats them as required. Values are dummies; nothing here talks to a
# real service.
os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET_KEY", "test-jwt-secret-key")
os.environ.setdefault("FERNET_KEY", "kC5s3s1ZQ0dGmZ6l8Xh9Yq2vN4bP7tR0uW1xA3cE5gI=")

# Building the app runs the unported-plugin guard, which would otherwise refuse
# to start (correctly - the plugins genuinely are not ported yet) and would need
# a database to make that decision. The guard itself is tested directly in
# tests/test_plugin_guard.py.
os.environ.setdefault("ARCHIHUB_ALLOW_UNPORTED_PLUGINS", "true")

# The memoisation layer reaches Redis, and this suite must run with nothing
# running. Forced rather than `setdefault`: a developer with a local Redis would
# otherwise get a DIFFERENT suite from CI, and worse, cache keys are shared
# across processes - a run would read entries left by the application and leave
# its own behind for the next one. The cache is covered directly in
# tests/test_cache.py against an in-memory client.
os.environ["CACHE_ENABLED"] = "false"

# Every datastore points at an address nothing listens on. Forced for the same
# reason: a test that forgets a stub has to fail here, not read or write the
# database the developer's own settings name.
os.environ.update(
    MONGO_IP_SERVER="127.0.0.9",
    MONGO_DATABASE="archihub-unit-tests",
    MONGO_SERVER_SELECTION_TIMEOUT_MS="10",
    ELASTIC_DOMAIN="http://127.0.0.9",
    CELERY_BROKER_URL="redis://127.0.0.9",
    CELERY_BROKER_HOST="127.0.0.9",
    VECTOR_HOST="127.0.0.9",
)


@pytest.fixture
def settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Isolate settings so each test can set its own environment."""
    from archihub.core.settings import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


#: Where `no_process_restarts` stashes the real terminator, so
#: `tests/test_runtime_restart.py` - which tests it - can put it back.
REAL_TERMINATE_ATTR = "archihub.core.runtime_restart._real_terminate_runtime"


@pytest.fixture(autouse=True)
def no_process_restarts(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Stop the restart machinery from acting on the process running the tests.

    Two separate hazards, and the second one is not theoretical - it is how this
    fixture came to exist.

    ``start_runtime_restart_monitor`` starts a thread that polls the ``system``
    collection. With no database running every poll is a connection timeout, and
    the thread outlives the test that created it, so the suite would accumulate
    one poller per ``create_app()`` call.

    ``schedule_local_restart`` **sends SIGTERM to the current process** a second
    after it is called - which is correct under a supervisor whose whole job is
    to start the replacement, and fatal anywhere else. Any test touching plugin
    activation reaches it, so without this the run is killed part-way through
    with no failure reported: it presents as the suite hanging, and the exit
    code is the only evidence of what happened.

    The wiring is asserted in ``tests/test_runtime_restart.py`` by checking that
    the service calls these functions, not by letting them run.
    """
    from archihub.core import runtime_restart

    # Stashed where a test that needs the real thing can reach it - the same
    # arrangement `pinned_locale` uses below. Without it, a test exercising this
    # module would silently exercise the stub and pass whatever it asserted.
    monkeypatch.setattr(
        REAL_TERMINATE_ATTR, runtime_restart.terminate_runtime, raising=False
    )
    monkeypatch.setattr(runtime_restart, "start_runtime_restart_monitor", lambda: None)
    monkeypatch.setattr(runtime_restart, "schedule_local_restart", lambda *a, **k: None)
    monkeypatch.setattr(runtime_restart, "terminate_runtime", lambda: None)
    yield


#: Where `pinned_locale` stashes the real resolver, so `tests/test_i18n.py` -
#: which tests that resolver itself, against a fake Mongo - can put it back.
REAL_GET_LOCALE_ATTR = "archihub.core.i18n._real_get_locale"


@pytest.fixture(autouse=True)
def pinned_locale(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin the translation locale to English for every test.

    User-facing strings go through ``_()``, so assertions that compare against
    the English source text only hold while the active locale is English. The
    locale is an instance-wide setting read from MongoDB, which means without
    this the result depends on whether a database happens to be reachable from
    the test machine and what language that instance is configured for - tests
    that pass on a laptop with nothing running fail on one with a Spanish-
    configured stack up. (Exactly that happened during development.)

    ``tests/test_i18n.py`` clears this in its own autouse fixture, which runs
    after this one, so translation itself is still tested properly.

    Pinning the *cache* is not enough on its own. Any code path that calls
    ``reset_locale_cache`` - ``system.services.update_settings`` does, through
    ``clear_system_cache`` - drops the pinned value, and the next ``_()`` then
    resolves the locale from MongoDB for real. With no database running that is
    a 10-second connection timeout per test; with one running it is a silent
    dependency on live infrastructure. So the resolver itself is replaced, and
    the cache is pinned as well for anything reading it directly.
    """
    import time

    from archihub.core import i18n

    i18n._locale_cache = ("en", time.monotonic())

    # The replacement still reads the pinned cache, so the several tests that
    # switch locale by assigning `_locale_cache` keep working unchanged. What it
    # does not do is fall through to MongoDB when the cache is empty.
    monkeypatch.setattr(REAL_GET_LOCALE_ATTR, i18n.get_locale, raising=False)
    monkeypatch.setattr(
        i18n, "get_locale", lambda: (i18n._locale_cache or (i18n.DEFAULT_LOCALE,))[0]
    )
    yield
    i18n.reset_locale_cache()


class _AuditSink:
    """Stands in for the database behind ``register_log``; keeps what it is given."""

    def __init__(self) -> None:
        self.entries: list[dict] = []

    def insert_record(self, collection: str, document: dict) -> None:
        self.entries.append(dict(document))


@pytest.fixture(autouse=True)
def audit_log(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[dict]]:
    """Capture audit entries in memory instead of writing them anywhere.

    ``register_log`` is reached from almost every write path, and it resolves its
    database lazily, so a test that does not stub it would write into whatever
    MongoDB the local settings name - on a developer machine, a real one. The
    entries are yielded so a test can assert on what was recorded; a test that
    needs the real write path replaces ``logs.services._mongo`` itself, which
    runs after this and wins.
    """
    from archihub.api.logs import services as logs

    sink = _AuditSink()
    monkeypatch.setattr(logs, "_mongo", lambda: sink)
    yield sink.entries


class _RoleMappingsStore:
    """Stands in for the database behind the permission points' configured roles."""

    def __init__(self, mappings: dict) -> None:
        self.mappings = mappings

    def get_record(self, collection: str, filters: dict, fields: dict | None = None):
        return {"name": "role_mappings", "data": self.mappings}

    def upsert_record(self, collection: str, filters: dict, document: dict) -> None:
        self.mappings.clear()
        self.mappings.update(document["data"])


@pytest.fixture(autouse=True)
def role_mappings(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict]:
    """The roles configured on permission points, held in memory and empty by default.

    Every permission check reads them, so without this a test would read the
    ``system`` collection of whatever MongoDB the local settings name. A test
    adds roles by mutating the yielded dict: ``role_mappings["forms.manage"] =
    ["curator"]``.
    """
    from archihub.api.system import role_mappings as service
    from archihub.core import permissions

    mappings: dict = {}
    store = _RoleMappingsStore(mappings)
    monkeypatch.setattr(permissions, "_mongo", lambda: store)
    monkeypatch.setattr(service, "_mongo", lambda: store)
    yield mappings


@pytest.fixture(autouse=True)
def session_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every account at session version 0.

    Every authenticated request compares the token's version with the account's,
    so without this a test that sends a real token would read the ``users``
    collection of whatever MongoDB the local settings name. A test of
    revocation sets its own.
    """
    from archihub.api.users import services

    original = services.session_version

    def at_version_zero(username: str) -> int:
        return 0

    # What the cache tests read off the real function.
    at_version_zero.cache_collections = getattr(original, "cache_collections", None)
    monkeypatch.setattr(services, "session_version", at_version_zero)

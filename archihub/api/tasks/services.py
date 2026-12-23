"""Background task records.

``has_task`` answers "is this work already in flight for this user?" - True only
when a pending record exists and Celery agrees the task has not finished. Hooks
use it to avoid launching the same job twice.
"""

from __future__ import annotations

import logging
from typing import Any

from bson.errors import InvalidDocument, InvalidStringData
from celery.result import AsyncResult
from pymongo.errors import DocumentTooLarge

from archihub.core.clock import utcnow
from archihub.core.i18n import gettext as _
from archihub.core.pagination import page_number

logger = logging.getLogger(__name__)


def serialise(result):
    """Mongo types into their extended-JSON forms.

    ``_id`` becomes ``{"$oid": ...}`` and a ``datetime`` becomes
    ``{"$date": ...}``. Which of the two date conventions a route uses is a
    decision rather than an accident - see ``core.responses._flask_default`` -
    and the tasks panel reads this one.
    """
    import json

    from bson import json_util

    return json.loads(json_util.dumps(result))


def _result(task_id: str) -> AsyncResult:
    """An AsyncResult bound to THIS application's broker and backend.

    A bare ``AsyncResult(task_id)`` resolves against Celery's *default* app,
    which is process-global state. If nothing has claimed that slot the default
    carries a ``DisabledBackend`` and every state query raises
    ``AttributeError: 'DisabledBackend' object has no attribute
    '_get_task_meta_for'``.

    Passing the app explicitly means task polling does not depend on which module
    happened to be imported first.
    """
    from archihub.worker.celery_app import celery_app

    return AsyncResult(task_id, app=celery_app)

STATUS_PENDING = "pending"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"

# Celery states that mean "not finished".
IN_FLIGHT_STATES = {"PENDING", "STARTED", "RETRY", "PROGRESS", "RECEIVED"}

SYSTEM_USERS = {"automatic", "system"}


def _mongo():
    from archihub.infra.mongo import get_mongo

    return get_mongo()


def add_task(
    task_id: str,
    task_name: str,
    username: str,
    result_type: str,
    params: dict | None = None,
) -> None:
    """Record a queued task so it can be polled and reported.

    Unknown users are rejected, except the reserved ``automatic``/``system``
    identities used by hooks and the scheduler.
    """
    mongo = _mongo()

    user = mongo.get_record("users", {"username": username}, fields={"username": 1})
    if not user and username not in SYSTEM_USERS:
        # Raised rather than returned, so a task is never silently left unrecorded.
        logger.error("Refusing to record task %s for unknown user %r", task_id, username)
        raise ValueError(f"Unknown user: {username}")

    mongo.insert_record(
        "tasks",
        {
            "taskId": task_id,
            "user": user["username"] if user else "automatic",
            "status": STATUS_PENDING,
            "name": task_name,
            "resultType": result_type,
            "date": utcnow(),
            "params": params or {},
        },
    )
    logger.debug("Recorded task %s (%s) for %s", task_id, task_name, username)


def _sync_finished_task(task_id: str, result: AsyncResult) -> None:
    """Write a terminal Celery state back to the task document."""
    if result.successful():
        record_outcome(task_id, succeeded=True, value=result.result)
    else:
        logger.warning("Task %s failed", task_id, exc_info=result.result if result.failed() else None)
        record_outcome(task_id, succeeded=False)


def record_outcome(task_id: str, *, succeeded: bool, value: Any = None) -> None:
    """Store how a task ended on its document.

    Called by the worker as each task finishes, so the outcome outlives the
    result backend's expiry, and again when a listing finds a task still marked
    pending.
    """
    if succeeded:
        # Mongo cannot store arbitrary objects; keep dict/list/str as-is and
        # stringify anything else rather than raising on insert.
        if not isinstance(value, (str, dict, list, int, float, bool, type(None))):
            value = str(value)
        update = {"status": STATUS_COMPLETED, "result": value}
    else:
        # Never the exception: its string form can carry connection strings,
        # file paths and other internals into a record the frontend renders.
        update = {"status": STATUS_FAILED, "result": ""}

    mongo = _mongo()
    try:
        mongo.update_record("tasks", {"taskId": task_id}, update)
    except (InvalidDocument, InvalidStringData, DocumentTooLarge, OverflowError):
        # A value Mongo cannot hold must not leave the task pending for ever.
        logger.warning("The result of task %s could not be stored", task_id, exc_info=True)
        mongo.update_record("tasks", {"taskId": task_id}, {**update, "result": ""})


def has_task(username: str, task_name: str) -> bool:
    """Whether ``username`` has ``task_name`` genuinely in flight.

    Returns True only when a pending record exists AND Celery agrees the task
    has not finished. Finished tasks are reconciled into the database on the way
    past, which is what stops a crashed or completed job from blocking the user
    forever.

    Errors resolve to False (allow the work) rather than True (block it), so a
    transient broker hiccup never silently locks the user out of a feature.
    """
    try:
        task = _mongo().get_record(
            "tasks", {"user": username, "name": task_name, "status": STATUS_PENDING}
        )
        if not task:
            return False

        task_id = task.get("taskId")
        if not task_id:
            logger.warning("Task record for %s/%s has no taskId", username, task_name)
            return False

        result = _result(task_id)

        if result.state in IN_FLIGHT_STATES and not result.ready():
            return True

        if result.ready():
            _sync_finished_task(task_id, result)
            return False

        # Unknown state: treat as not running so the user is never stuck.
        logger.info("Task %s in unexpected state %r", task_id, result.state)
        return False

    except Exception:
        logger.exception("Could not determine task state for %s/%s", username, task_name)
        return False


def get_task_status(task_id: str) -> dict[str, Any]:
    """Current state of one task, for polling endpoints."""
    result = _result(task_id)

    if result.state in IN_FLIGHT_STATES and not result.ready():
        payload: dict[str, Any] = {"status": STATUS_PENDING}
        if result.state == "PROGRESS" and isinstance(result.info, dict):
            payload["result"] = dict(result.info)
        return payload

    if result.successful():
        return {"status": STATUS_COMPLETED, "result": result.result}

    if result.failed():
        # Message withheld deliberately - see _sync_finished_task.
        return {"status": STATUS_FAILED, "result": ""}

    return {"status": result.state.lower()}


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------

PAGE_SIZE = 10


def may_read_tasks_of(current_user: str, requested_user: str, is_admin: bool) -> bool:
    """Whether ``current_user`` may read ``requested_user``'s task list.

    A user may read their own tasks. Administrators may read anyone's, including
    the ``automatic`` pseudo-user that hooks and the scheduler own.

    Stated as an allow-rule on purpose: it is checkable at a glance.
    """
    if is_admin:
        return True
    return current_user == requested_user


def get_tasks(user: str, body: dict) -> tuple[list | dict, int]:
    """One user's tasks, newest first, reconciling any that have since finished."""
    try:
        mongo = _mongo()
        page = page_number(body.get("page"))
        if page is None:
            return {"msg": _('"{field}" must be a number', field="page")}, 400

        tasks = list(
            mongo.get_all_records(
                "tasks",
                {"user": {"$in": [user]}},
                sort=[("date", -1)],
                limit=PAGE_SIZE,
                skip=page * PAGE_SIZE,
            )
        )

        resolved = []
        for task in tasks:
            entry = dict(task)
            # `{"$date": ...}`, NOT an ISO string. `TasksResults.tsx` renders
            # the column as `getSimpleDate(resource.date.$date)`, unguarded, so
            # a bare string leaves `.$date` undefined and every row in the panel
            # reads "Invalid Date" - a 200 with a full body and a wrong screen.
            # `serialise` produces that shape.
            entry = serialise(entry)
            # The stored status is a snapshot; Celery is the authority on
            # whether the work has since finished.
            if entry.get("status") == STATUS_PENDING and entry.get("taskId"):
                current = get_task_status(entry["taskId"])
                if current.get("status") != STATUS_PENDING:
                    _sync_finished_task(entry["taskId"], _result(entry["taskId"]))
                entry.update(current)
            # 'automatic' is an internal identity; present it as the system.
            if entry.get("user") == "automatic":
                entry["user"] = "system"
            resolved.append(entry)

        return resolved, 200
    except Exception:
        logger.exception("Could not list tasks for %s", user)
        return {"msg": _("Error while processing the request")}, 500


def get_tasks_total(user: str) -> int:
    return _mongo().count("tasks", {"user": user})


def owns_task(task_id: str, username: str) -> bool:
    """Whether ``username`` started this task."""
    task = _mongo().get_record("tasks", {"taskId": task_id}, fields={"user": 1})
    owner = (task or {}).get("user")
    if isinstance(owner, list):
        return username in owner
    return bool(owner) and owner == username


def stop_task(task_id: str, current_user: str) -> tuple[dict, int]:
    """Revoke a running task and mark it failed.

    ``terminate=True`` kills the worker process handling it. That is the only
    thing that stops the long-running media and AI jobs this exists for - they
    do not check for revocation between steps - but it does mean the task is
    interrupted wherever it happens to be, so anything it was midway through
    writing is left as it was.
    """
    from archihub.core.i18n import gettext as _

    try:
        from archihub.worker.celery_app import celery_app

        celery_app.control.revoke(task_id, terminate=True)
    except Exception:
        logger.exception("Could not revoke task %s", task_id)
        return {"msg": _("Error while processing the request")}, 500

    # Only while it is pending: a task that finished first keeps its result.
    _mongo().update_record(
        "tasks",
        {"taskId": task_id, "status": STATUS_PENDING},
        {"status": STATUS_FAILED, "result": ""},
    )
    logger.info("Task %s revoked by %s", task_id, current_user)
    _audit(current_user, "task_cancel", {"taskId": task_id})
    return {"msg": _("Task stopped successfully")}, 200


def _audit(user: str | None, action: str, details: dict) -> None:
    from archihub.api.logs.services import register_log

    register_log(user, action, details)

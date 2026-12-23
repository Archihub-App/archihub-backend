"""Writes a plugin makes into the core collections.

Module-level functions, so a task imports what it uses and never constructs a
plugin object to reach them.

WHY A PROCESSING RESULT IS NOT WRITTEN THROUGH THE RECORDS ROUTE'S UPDATE

``records.services.update_record_by_id`` is the *user-facing* update: it accepts
a display name and an access right and nothing else. A plugin writing an OCR
result or a transcript is doing something different, and giving it the same
entry point would mean widening what a user can submit to that route. So it has
its own, narrow one.

The narrowness is what prevents a lost update. Two plugins finishing different
processings on the same record — the normal case, since a file is OCR'd and
transcribed and thumbnailed by different tasks — must not each write back the
whole `processing` block as they last read it. ``store_processing_result``
`$set`s one dotted path instead, as ``records/blocks.py`` does.
"""

from __future__ import annotations

import copy
import logging
from typing import Any

from archihub.core.clock import utcnow
from archihub.core.i18n import gettext as _

logger = logging.getLogger(__name__)


def _mongo():
    from archihub.infra.mongo import get_mongo

    return get_mongo()


def _object_id(value: Any):
    from bson.errors import InvalidId
    from bson.objectid import ObjectId

    try:
        return ObjectId(str(value))
    except (InvalidId, TypeError):
        return None


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


def store_processing_result(record_id: str, key: str, result: dict) -> bool:
    """Record one processing result against a record.

    ``key`` names the processing (``liquidText``, ``fileProcessing``, ...) and
    becomes a Mongo field path, so it is validated: it comes from plugin code
    today, but a field name built from data is how a `$`-prefixed key ends up in
    a document that nothing can then query.

    Returns whether a record was matched.
    """
    if not key or not key.replace("_", "").isalnum():
        raise ValueError(f"Invalid processing key {key!r}")

    object_id = _object_id(record_id)
    if object_id is None:
        logger.warning("Not a record id: %r", record_id)
        return False

    outcome = _mongo().update_record_operator(
        "records",
        {"_id": object_id},
        {
            "$set": {
                f"processing.{key}": result,
                "updatedBy": "system",
                "updatedAt": utcnow(),
            }
        },
    )

    matched = bool(getattr(outcome, "matched_count", 0))
    if not matched:
        logger.warning("No record %s to store %s result against", record_id, key)
        return False

    _call_hook("record_update", {"_id": str(record_id), "processing": {key: result}})
    return True


def get_processing(record_id: str) -> dict:
    """A record's processing block, or ``{}``."""
    object_id = _object_id(record_id)
    if object_id is None:
        return {}
    record = _mongo().get_record("records", {"_id": object_id}, fields={"processing": 1})
    return (record or {}).get("processing") or {}


# ---------------------------------------------------------------------------
# Resources
# ---------------------------------------------------------------------------


def update_resource(resource_id: str, update: dict) -> tuple[dict, int]:
    """Apply a plugin's update to a resource.

    Validates against the content type's form exactly as a user edit does: a
    plugin writing a malformed date would leave the resource unindexable, and the
    error would surface much later somewhere unrelated.

    A field the update does not carry keeps its stored value; clearing the
    access right is an explicit ``accessRights: None``. What is filed below
    follows a change of parent or of access right, as it does for a user edit.

    ``updatedBy`` is ``system``, not the operator who started the job: the
    change was made by a program.
    """
    from archihub.api.resources import hierarchy
    from archihub.api.resources.validation import validate_fields
    from archihub.api.resources.write import _rewrite_descendant_ancestry
    from archihub.api.types.services import get_metadata
    from archihub.core.errors import BusinessError

    object_id = _object_id(resource_id)
    if object_id is None:
        return {"msg": _("Invalid resource id")}, 400
    resource_id = str(object_id)

    post_type = update.get("post_type")
    if not post_type:
        return {"msg": _("The update must state the content type")}, 400

    metadata = get_metadata(post_type)
    if not metadata:
        return {"msg": _("Unknown content type")}, 400

    existing = _mongo().get_record("resources", {"_id": object_id})
    if not existing:
        return {"msg": _("Resource does not exist")}, 404

    # The form is applied to the resource as it will be: which fields it
    # requires, and which are hidden, depends on the ones not being changed.
    kept = [name for name in ("status", "metadata", "accessRights") if name not in update]
    body = copy.deepcopy({**{k: existing[k] for k in kept if k in existing}, **update})
    body["_id"] = resource_id

    moved = "parent" in body and hierarchy.has_changed_parent(resource_id, body["parent"])
    if "parent" in body and "parents" not in body:
        try:
            body = hierarchy.validate_parent(body, update=True)
        except BusinessError as exc:
            return {"msg": exc.message}, exc.status_code

    body, errors = validate_fields(body, metadata)
    if errors:
        return {"msg": errors}, 400

    for name in ("_id", *kept):
        body.pop(name, None)
    body["updatedAt"] = utcnow()
    body["updatedBy"] = "system"

    _mongo().update_record("resources", {"_id": object_id}, body)
    if moved:
        _rewrite_descendant_ancestry(resource_id, "system")
    _call_hook("resource_update", {**body, "_id": resource_id})

    rights_changed = "accessRights" in body and (
        (body["accessRights"] or None) != (existing.get("accessRights") or None)
    )
    if moved or rights_changed:
        # What is filed below carries the inherited right and ancestry in the index.
        _call_hook(
            "resources_update_by_filter",
            {"parents.id": resource_id, "status": {"$ne": "deleted"}},
        )

    return {"msg": _("Resource updated")}, 200


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


def broadcast_cache_clear() -> None:
    """Ask the master node to flush its cache.

    Fire-and-forget by design — a plugin task must not fail because a peer is
    unreachable — but always with a **timeout**. Without one, an unresponsive
    master holds the worker for the full socket timeout, and a handler that
    swallows the error makes that wait indistinguishable from success.
    """
    from archihub.core.settings import get_settings

    settings = get_settings()
    master = (settings.master_host or "").rstrip("/")
    if not master or not settings.node_token:
        return

    try:
        import requests

        requests.get(
            f"{master}/system/node-clear-cache",
            headers={"Authorization": f"Bearer {settings.node_token}"},
            timeout=5,
        )
    except Exception:
        logger.debug("Cache-clear broadcast to %s failed", master, exc_info=True)


def _call_hook(name: str, payload: dict) -> None:
    from archihub.core.hooks import get_hook_handler

    try:
        get_hook_handler().call(name, payload)
    except Exception:
        logger.exception("%s hook failed", name)

"""Creating, listing and deleting snaps.

A snap stores *coordinates* into a record, never pixels: a bounding box and a
page for a document or image, a start and end time for a recording. Rendering
happens on every read (``render.py``), which is what keeps a snap correct when
the underlying derivative is regenerated - and what makes the record's access
rule the thing that governs it.

**A SNAP IS NOT A CAPABILITY.** Both sides check: creating one requires the
record to be visible to the creator, and reading one requires ownership *and*
that the record is still visible.

**The stored data is validated at creation.** It is read back much later, by a
different code path, and sometimes on another user's screen — article blocks
embed snaps — so a malformed box or a missing page is not the creator's problem
alone.
"""

from __future__ import annotations

import datetime
import logging

from bson.objectid import ObjectId

from archihub.core.i18n import gettext as _
from archihub.core.security.jwt import ROLE_FAILURE_STATUS

logger = logging.getLogger(__name__)

COLLECTION = "snaps"
PAGE_SIZE = 20

#: The kinds of source a snap can be taken from. Anything else is refused at
#: creation rather than discovered at render time.
SNAP_TYPES = ("document", "image", "video", "audio")

#: Snap kinds addressed by a rectangle on a page, versus by a time range.
SPATIAL_TYPES = ("document", "image")
TEMPORAL_TYPES = ("video", "audio")

MSG_NOT_FOUND = "Snap not found"
MSG_UNAUTHORIZED = "You don't have the required authorization"


def _mongo():
    from archihub.infra.mongo import get_mongo

    return get_mongo()


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _to_object_id(value):
    try:
        return ObjectId(value)
    except Exception:
        return None


def parse_result(result):
    import json

    from bson import json_util

    return json.loads(json_util.dumps(result))


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def validate_data(snap_type: str, data) -> tuple[dict | None, str | None]:
    """``(data, error)``. What a snap of this kind must carry to be renderable.

    Written as validation rather than trusted because the values become
    arithmetic on an image (``width * data['bbox']['x']``) and arguments to
    ffmpeg: a bad value is refused when it is saved, not discovered at render
    time by whoever happens to be looking at the page.
    """
    if not isinstance(data, dict):
        return None, _("data is missing")

    if snap_type in SPATIAL_TYPES:
        return _validate_box(snap_type, data)
    return _validate_range(data)


def _validate_box(snap_type: str, data: dict) -> tuple[dict | None, str | None]:
    box = data.get("bbox")
    if not isinstance(box, dict):
        return None, _("bbox is missing")

    cleaned = {}
    for key in ("x", "y", "width", "height"):
        value = box.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None, _("bbox is missing")
        # Coordinates are fractions of the rendered image, so they live in
        # [0, 1]. Out-of-range values crop outside the picture, which PIL
        # happily pads with black rather than refusing.
        if not 0 <= float(value) <= 1:
            return None, _("bbox is outside the image")
        cleaned[key] = float(value)

    if cleaned["width"] <= 0 or cleaned["height"] <= 0:
        return None, _("bbox is outside the image")
    if cleaned["x"] + cleaned["width"] > 1 or cleaned["y"] + cleaned["height"] > 1:
        return None, _("bbox is outside the image")

    result = {"bbox": cleaned}

    if snap_type == "document":
        page = data.get("page")
        if isinstance(page, bool) or not isinstance(page, int) or page < 1:
            # Pages are 1-indexed here; page 0 is refused rather than wrapping to
            # the last page.
            return None, _("You must specify a page")
        result["page"] = page

    return result, None


def _validate_range(data: dict) -> tuple[dict | None, str | None]:
    begin, end = data.get("begin"), data.get("end")
    for value in (begin, end):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None, _("Invalid start_ms or end_ms")

    begin, end = float(begin), float(end)
    if begin < 0 or end <= begin:
        return None, _("Invalid start_ms or end_ms")

    return {"begin": begin, "end": end}, None


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


def create(user: str, body: dict) -> tuple[dict, int]:
    """Save a snap of a record the caller can actually see."""
    from archihub.api.records.services import load_visible

    record_id = body.get("record_id")
    snap_type = body.get("type")

    if not record_id:
        return {"msg": _("id is missing")}, 400
    if snap_type not in SNAP_TYPES:
        return {"msg": _("Unsupported snap type")}, 400

    # `load_visible` answers 404 for
    # a record that does not exist and a role failure for one this caller may
    # not open, so neither confirms anything the caller should not know.
    record, error = load_visible(record_id, user)
    if error is not None:
        return error

    data, message = validate_data(snap_type, body.get("data"))
    if message is not None:
        return {"msg": message}, 400

    if not _source_matches(record, snap_type):
        return {"msg": _("Unsupported snap type")}, 400

    folders: list[str] = []
    if body.get("folders") is not None:
        from archihub.api.users import folders as folder_services

        validated_folders, folder_err = folder_services.validate_folder_ids(
            user, body.get("folders")
        )
        if folder_err is not None:
            return folder_err
        folders = validated_folders

    snap = {
        "user": user,
        "record_id": record_id,
        "record_name": record.get("displayName") or record.get("name"),
        "type": snap_type,
        "mime": record.get("mime"),
        "data": data,
        "folders": folders,
        "createdAt": _now(),
    }
    inserted = _mongo().insert_record(COLLECTION, snap)

    _audit(user, "snap_create", {"snap": {"id": str(inserted.inserted_id)}})
    return {"msg": _("Snap created successfully"), "id": str(inserted.inserted_id)}, 201


def _source_matches(record: dict, snap_type: str) -> bool:
    """Whether the record is the kind of thing this snap claims to cut from.

    A time range out of a scanned page is not renderable, and finding that out
    at read time would mean a stored snap that can never display.
    """
    processing = record.get("processing") or {}
    entry = processing.get("fileProcessing") if isinstance(processing, dict) else None
    kind = entry.get("type") if isinstance(entry, dict) else None
    if kind is None:
        return False
    return kind == snap_type


# ---------------------------------------------------------------------------
# Read and delete
# ---------------------------------------------------------------------------


def load_own(snap_id: str, user: str) -> tuple[dict | None, tuple[dict, int] | None]:
    """``(snap, error)``. A snap belongs to the person who made it.

    Not even an administrator reads someone else's - a snap is a personal
    working note. Stated here so every caller applies it identically.
    """
    object_id = _to_object_id(snap_id)
    if object_id is None:
        return None, ({"msg": _(MSG_NOT_FOUND)}, 404)

    snap = _mongo().get_record(
        COLLECTION,
        {"_id": object_id},
        fields={"user": 1, "record_id": 1, "data": 1, "type": 1, "mime": 1, "record_name": 1},
    )
    if not snap:
        return None, ({"msg": _(MSG_NOT_FOUND)}, 404)

    if snap.get("user") != user:
        logger.info("Denied %s access to snap %s", user, snap_id)
        return None, ({"msg": _(MSG_UNAUTHORIZED)}, ROLE_FAILURE_STATUS)

    return snap, None


def delete(snap_id: str, user: str) -> tuple[dict, int]:
    snap, error = load_own(snap_id, user)
    if error is not None:
        return error

    _mongo().delete_record(COLLECTION, {"_id": ObjectId(snap_id)})
    _audit(user, "snap_delete", {"snap": {"id": snap_id}})
    return {"msg": _("Snap deleted successfully")}, 200


def update_folders(snap_id: str, user: str, body: dict) -> tuple[dict, int]:
    """Replace the folder tags on one of the caller's own snaps."""
    snap, error = load_own(snap_id, user)
    if error is not None:
        return error

    from archihub.api.users import folders as folder_services

    validated_folders, folder_err = folder_services.validate_folder_ids(
        user, body.get("folders")
    )
    if folder_err is not None:
        return folder_err

    _mongo().update_record(COLLECTION, {"_id": snap["_id"]}, {"folders": validated_folders})
    return {
        "msg": _("Snap folders updated successfully"),
        "folders": validated_folders,
    }, 200


def list_for_user(user: str, body: dict) -> tuple[dict, int]:
    """One page of a user's snaps of a given kind, folder, or source resource.

    Backs ``POST /users/snaps``.
    """
    from bson.objectid import ObjectId

    snap_type = body.get("type")
    folder_id = body.get("folder_id")
    resource_id = body.get("resource_id")

    if resource_id is not None and (not isinstance(resource_id, str) or not resource_id.strip()):
        return {"msg": _('"{field}" must be a text value', field="resource_id")}, 400
    if folder_id is not None and (not isinstance(folder_id, str) or not folder_id.strip()):
        return {"msg": _('"{field}" must be a text value', field="folder_id")}, 400

    if snap_type is not None:
        if snap_type not in SNAP_TYPES:
            return {"msg": _("Unsupported snap type")}, 400
    elif not folder_id and not resource_id:
        return {"msg": _("Unsupported snap type")}, 400

    page = body.get("page") or 0
    if isinstance(page, bool) or not isinstance(page, int) or page < 0:
        page = 0

    filters: dict = {"user": user}
    if snap_type is not None:
        filters["type"] = snap_type
    if folder_id:
        filters["folders"] = folder_id
    elif body.get("unassigned"):
        filters["$or"] = [{"folders": {"$exists": False}}, {"folders": []}]

    mongo = _mongo()
    if resource_id:
        record_ids: list[str] = []
        try:
            oid = ObjectId(resource_id)
        except Exception:
            oid = None
        if oid is not None:
            res_doc = mongo.get_record("resources", {"_id": oid}, fields={"filesObj": 1})
            if res_doc:
                for f in res_doc.get("filesObj") or []:
                    fid = f.get("id") if isinstance(f, dict) else f
                    if fid:
                        record_ids.append(str(fid))
        if not record_ids:
            # Fallback: records linked via parent.id
            rec_rows = list(
                mongo.get_all_records("records", {"parent.id": resource_id}, fields={"_id": 1})
            )
            record_ids = [str(r["_id"]) for r in rec_rows if r.get("_id")]
        if not record_ids:
            return parse_result({"results": [], "total": 0}), 200
        filters["record_id"] = {"$in": record_ids}

    use_all = bool(body.get("all"))
    limit = 0 if use_all else PAGE_SIZE
    skip = 0 if use_all else page * PAGE_SIZE

    snaps = list(
        mongo.get_all_records(
            COLLECTION,
            filters,
            sort=[("createdAt", -1)],
            limit=limit,
            skip=skip,
        )
    )

    for snap in snaps:
        snap["_id"] = str(snap["_id"])
        if snap.get("record_id") is not None:
            snap["record_id"] = str(snap["record_id"])
        snap["folders"] = list(snap.get("folders") or [])

    return parse_result({"results": snaps, "total": mongo.count(COLLECTION, filters)}), 200


# ---------------------------------------------------------------------------
# Shared
# ---------------------------------------------------------------------------


def _audit(user: str | None, action: str, details: dict) -> None:
    from archihub.api.logs.services import register_log

    register_log(user, action, details)

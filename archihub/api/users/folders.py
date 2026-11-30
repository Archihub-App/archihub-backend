"""Personal user folders (collections/tags) for organising favourites and snaps.

A folder belongs strictly to the user who created it: not even an
administrator may read, rename, delete or assign someone else's folder. The
same folder can hold both favourites (resources, records, snaps) and snaps
themselves, behaving like a tag (an item may belong to zero, one, or many
folders).
"""

from __future__ import annotations

import datetime
import logging
from typing import Any

from bson.objectid import ObjectId

from archihub.core.i18n import gettext as _
from archihub.core.security.jwt import ROLE_FAILURE_STATUS

logger = logging.getLogger(__name__)

COLLECTION = "user_folders"
MAX_NAME_LENGTH = 80
MAX_DESCRIPTION_LENGTH = 240
MAX_COLOR_LENGTH = 32

MSG_NOT_FOUND = "Folder not found"
MSG_UNAUTHORIZED = "You don't have the required authorization"


def _mongo():
    from archihub.infra.mongo import get_mongo

    return get_mongo()


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _to_object_id(value: Any) -> ObjectId | None:
    try:
        return ObjectId(value)
    except Exception:
        return None


def _normalize_name(name: str) -> str:
    return " ".join(name.strip().split()).casefold()


def _clean_name(value: Any) -> tuple[str | None, str | None]:
    if not isinstance(value, str):
        return None, _("Folder name is required")
    cleaned = " ".join(value.strip().split())
    if not cleaned:
        return None, _("Folder name is required")
    if len(cleaned) > MAX_NAME_LENGTH:
        return None, _("Folder name is too long")
    return cleaned, None


def _clean_optional_str(value: Any, max_len: int, field_label: str) -> tuple[str | None, str | None]:
    if value is None:
        return None, None
    if not isinstance(value, str):
        return None, _('"{field}" must be a string', field=field_label)
    cleaned = value.strip()
    if len(cleaned) > max_len:
        return None, _('"{field}" is too long', field=field_label)
    return cleaned or None, None


def _serialize(doc: dict) -> dict:
    return {
        "id": str(doc["_id"]),
        "name": doc.get("name", ""),
        "color": doc.get("color"),
        "description": doc.get("description"),
        "createdAt": doc.get("createdAt"),
        "updatedAt": doc.get("updatedAt"),
    }


def _audit(user: str | None, action: str, details: dict) -> None:
    from archihub.api.logs.services import register_log

    register_log(user, action, details)


def load_own(folder_id: str, username: str) -> tuple[dict | None, tuple[dict, int] | None]:
    """``(folder, error)``. Only the owner may access a personal folder."""
    object_id = _to_object_id(folder_id)
    if object_id is None:
        return None, ({"msg": _(MSG_NOT_FOUND)}, 404)

    folder = _mongo().get_record(COLLECTION, {"_id": object_id})
    if not folder:
        return None, ({"msg": _(MSG_NOT_FOUND)}, 404)

    if folder.get("user") != username:
        logger.info("Denied %s access to folder %s", username, folder_id)
        return None, ({"msg": _(MSG_UNAUTHORIZED)}, ROLE_FAILURE_STATUS)

    return folder, None


def validate_folder_ids(
    username: str, folder_ids: Any
) -> tuple[list[str] | None, tuple[dict, int] | None]:
    """Validate and deduplicate a list of folder IDs owned by ``username``."""
    if folder_ids is None:
        return [], None
    if not isinstance(folder_ids, list):
        return None, ({"msg": _('"{field}" must be a list', field="folders")}, 400)

    deduped: list[str] = []
    seen: set[str] = set()
    object_ids: list[ObjectId] = []

    for raw in folder_ids:
        if not isinstance(raw, str) or not raw.strip():
            return None, ({"msg": _(MSG_NOT_FOUND)}, 404)
        fid = raw.strip()
        if fid in seen:
            continue
        oid = _to_object_id(fid)
        if oid is None:
            return None, ({"msg": _(MSG_NOT_FOUND)}, 404)
        seen.add(fid)
        deduped.append(fid)
        object_ids.append(oid)

    if not deduped:
        return [], None

    found = list(
        _mongo().get_all_records(
            COLLECTION,
            {"_id": {"$in": object_ids}, "user": username},
            fields={"_id": 1},
        )
    )
    if len(found) != len(deduped):
        return None, ({"msg": _(MSG_NOT_FOUND)}, 404)

    return deduped, None


def _count_items_by_folder(username: str) -> tuple[dict[str, int], dict[str, int]]:
    mongo = _mongo()
    fav_counts: dict[str, int] = {}
    user = mongo.get_record("users", {"username": username}, fields={"favorites": 1})
    for fav in (user or {}).get("favorites") or []:
        for fid in fav.get("folders") or []:
            fav_counts[fid] = fav_counts.get(fid, 0) + 1

    snap_counts: dict[str, int] = {}
    snaps = mongo.get_all_records(
        "snaps",
        {"user": username, "folders": {"$exists": True, "$ne": []}},
        fields={"folders": 1},
    )
    for snap in snaps:
        for fid in snap.get("folders") or []:
            snap_counts[fid] = snap_counts.get(fid, 0) + 1

    return fav_counts, snap_counts


def list_folders(username: str, include_counts: bool = True) -> tuple[dict, int]:
    """List all personal folders belonging to ``username``."""
    docs = list(
        _mongo().get_all_records(
            COLLECTION,
            {"user": username},
            sort=[("normalized_name", 1), ("createdAt", 1)],
        )
    )
    fav_counts, snap_counts = _count_items_by_folder(username) if include_counts else ({}, {})

    results = []
    for doc in docs:
        item = _serialize(doc)
        if include_counts:
            fid = item["id"]
            f_count = fav_counts.get(fid, 0)
            s_count = snap_counts.get(fid, 0)
            item["favorites_count"] = f_count
            item["snaps_count"] = s_count
            item["items_count"] = f_count + s_count
        results.append(item)

    return {"results": results, "total": len(results)}, 200


def create_folder(username: str, body: dict) -> tuple[dict, int]:
    """Create a new personal folder for ``username``."""
    name, err = _clean_name(body.get("name"))
    if err is not None:
        return {"msg": err}, 400

    color, err = _clean_optional_str(body.get("color"), MAX_COLOR_LENGTH, "color")
    if err is not None:
        return {"msg": err}, 400

    description, err = _clean_optional_str(
        body.get("description"), MAX_DESCRIPTION_LENGTH, "description"
    )
    if err is not None:
        return {"msg": err}, 400

    normalized = _normalize_name(name)
    mongo = _mongo()
    if mongo.get_record(COLLECTION, {"user": username, "normalized_name": normalized}, fields={"_id": 1}):
        return {"msg": _("A folder with this name already exists")}, 409

    now = _now()
    doc = {
        "user": username,
        "name": name,
        "normalized_name": normalized,
        "color": color,
        "description": description,
        "createdAt": now,
        "updatedAt": now,
    }
    inserted = mongo.insert_record(COLLECTION, doc)
    doc["_id"] = inserted.inserted_id
    serialized = _serialize(doc)
    _audit(username, "folder_create", {"folder": {"id": serialized["id"], "name": name}})
    return {
        "msg": _("Folder created successfully"),
        "id": serialized["id"],
        "folder": serialized,
    }, 201


def update_folder(username: str, folder_id: str, body: dict) -> tuple[dict, int]:
    """Rename or update metadata of a folder owned by ``username``."""
    folder, error = load_own(folder_id, username)
    if error is not None:
        return error

    updates: dict[str, Any] = {}
    mongo = _mongo()

    if "name" in body:
        name, err = _clean_name(body.get("name"))
        if err is not None:
            return {"msg": err}, 400
        normalized = _normalize_name(name)
        duplicate = mongo.get_record(
            COLLECTION,
            {
                "user": username,
                "normalized_name": normalized,
                "_id": {"$ne": folder["_id"]},
            },
            fields={"_id": 1},
        )
        if duplicate:
            return {"msg": _("A folder with this name already exists")}, 409
        updates["name"] = name
        updates["normalized_name"] = normalized

    if "color" in body:
        color, err = _clean_optional_str(body.get("color"), MAX_COLOR_LENGTH, "color")
        if err is not None:
            return {"msg": err}, 400
        updates["color"] = color

    if "description" in body:
        description, err = _clean_optional_str(
            body.get("description"), MAX_DESCRIPTION_LENGTH, "description"
        )
        if err is not None:
            return {"msg": err}, 400
        updates["description"] = description

    if not updates:
        return {"msg": _("No changes provided"), "folder": _serialize(folder)}, 200

    updates["updatedAt"] = _now()
    mongo.update_record(COLLECTION, {"_id": folder["_id"]}, updates)
    updated_doc = {**folder, **updates}
    serialized = _serialize(updated_doc)
    _audit(
        username,
        "folder_update",
        {"folder": {"id": serialized["id"], "name": serialized["name"]}},
    )
    return {"msg": _("Folder updated successfully"), "folder": serialized}, 200


def delete_folder(username: str, folder_id: str) -> tuple[dict, int]:
    """Delete a personal folder and remove its tag from all favourites and snaps."""
    folder, error = load_own(folder_id, username)
    if error is not None:
        return error

    mongo = _mongo()
    mongo.delete_record(COLLECTION, {"_id": folder["_id"]})
    mongo.update_record_operator(
        "users",
        {"username": username, "favorites.folders": folder_id},
        {"$pull": {"favorites.$[].folders": folder_id}},
    )
    mongo.update_records_operator(
        "snaps",
        {"user": username, "folders": folder_id},
        {"$pull": {"folders": folder_id}},
    )
    _audit(username, "folder_delete", {"folder": {"id": folder_id, "name": folder.get("name")}})
    return {"msg": _("Folder deleted successfully")}, 200


def list_folder_items(username: str, folder_id: str) -> tuple[dict, int]:
    """Return the folder metadata alongside all favourites and snaps tagged with it."""
    folder, error = load_own(folder_id, username)
    if error is not None:
        return error

    from archihub.api.snaps import services as snap_services
    from archihub.api.users import services as user_services

    favorites: list[dict] = []
    for fav_type in ("resources", "records", "snaps"):
        payload, status = user_services.get_favorites(
            username, {"type": fav_type, "page": 0, "folder_id": folder_id, "all": True}
        )
        if status == 200 and isinstance(payload, dict):
            for entry in payload.get("results") or []:
                favorites.append({**entry, "type": fav_type})

    snaps_payload, snaps_status = snap_services.list_for_user(
        username, {"folder_id": folder_id, "all": True}
    )
    snaps = snaps_payload.get("results", []) if snaps_status == 200 else []

    return {
        "folder": _serialize(folder),
        "favorites": favorites,
        "snaps": snaps,
    }, 200

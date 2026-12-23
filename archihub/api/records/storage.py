"""Attaching files to a resource.

Every upload in the system goes through here.

WHAT IT DOES. For each incoming file: store it, hash it, and either create a
record or - if a record with that hash already exists - attach the existing one
to this resource as an additional parent. Archives receive the same scan against
several catalogue entries routinely, and storing it once is the point.

THE DEDUPLICATION IS BY CONTENT, NOT BY NAME. Two files with the same bytes and
different names are one record. That is deliberate and preserved.

All storage goes through ``archihub.core.files``; see its module docstring for
the upload ceiling, the durability rule and why the client's filename never
reaches disk.
"""

from __future__ import annotations

import datetime
import logging
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path

from bson.objectid import ObjectId

from archihub.core import files as filestore
from archihub.core.i18n import gettext as _
from archihub.core.settings import get_settings

logger = logging.getLogger(__name__)

COLLECTION = "records"

#: What may be uploaded. Narrowing it would reject files existing deployments
#: accept.
ALLOWED_EXTENSIONS = frozenset({
    "txt", "pdf", "png", "jpg", "jpeg", "jfif", "gif", "webp", "oga", "ogg", "ogv", "tif", "tiff", "heic",
    "doc", "docx", "xls", "xlsx", "ppt", "pptx", "csv", "zip", "rar", "7z", "mp4",
    "mp3", "wav", "avi", "mkv", "flv", "mov", "wmv", "m4a", "mxf", "cr2", "arw", "mts",
    "nef", "json", "html", "wma", "aac", "flac", "cr3", "nrw", "srf", "dng",
})

STATUS_UPLOADED = "uploaded"
STATUS_PROCESSED = "processed"
STATUS_DELETED = "deleted"
STATUS_TEMPORARY = "temporary"


def _mongo():
    from archihub.infra.mongo import get_mongo

    return get_mongo()


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def file_tag(value) -> str:
    """The form field a file belongs to; anything but a text names none."""
    return value if isinstance(value, str) and value else "file"


def file_order(value) -> int | None:
    """A file's position; anything but an integer is no position."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


@dataclass
class IncomingFile:
    """One file to attach, from either of the two sources that exist.

    * an upload - ``stream`` is the client's bytes, ``filename`` their name;
    * a file a plugin already produced - ``path`` points at it on disk.

    One shape with two constructors, so the attach path never has to branch
    on where a file came from.
    """

    filename: str
    #: A readable binary file-like object; `UploadFile.file` in practice.
    stream: object = None
    path: str | None = None
    tag: str = "file"
    order: int | None = None

    def __post_init__(self) -> None:
        self.tag = file_tag(self.tag)
        self.order = file_order(self.order)

    @classmethod
    def from_upload(cls, upload, tag: str = "file", order: int | None = None) -> "IncomingFile":
        """From a Starlette ``UploadFile``."""
        return cls(filename=upload.filename or "", stream=upload.file, tag=tag, order=order)

    @classmethod
    def from_path(cls, path, filename: str | None = None, tag: str = "file", order: int | None = None):
        resolved = Path(path)
        return cls(filename=filename or resolved.name, path=str(resolved), tag=tag, order=order)


@dataclass(frozen=True)
class AttachedFile:
    """One entry of a resource's ``filesObj``."""

    id: str
    tag: str
    order: int | None = None

    def as_dict(self) -> dict:
        entry = {"id": self.id, "tag": self.tag}
        if self.order is not None:
            entry["order"] = self.order
        return entry


class UnsupportedFileType(Exception):
    def __init__(self, filename: str) -> None:
        self.filename = filename
        super().__init__(_("File type not allowed"))


# ---------------------------------------------------------------------------
# Lookup
# ---------------------------------------------------------------------------


def reusable_record(
    content_hash: str | None, user: str | None, *, revive: bool = False
) -> dict | None:
    """The permanent record already holding this content, if ``user`` may be given it.

    A staged upload is never one: it belongs to whoever is still filling in a
    form, and is purged when they leave it. With ``revive`` a retired record is
    accepted when no live one is.
    """
    if not content_hash:
        return None

    held = list(
        _mongo().get_all_records(COLLECTION, {"hash": content_hash, "temporary": {"$ne": True}})
    )
    for record in held:
        if record.get("status") != STATUS_DELETED and _may_reuse(record, user):
            return record
    if not revive:
        return None
    return next((r for r in held if r.get("status") == STATUS_DELETED), None)


# ---------------------------------------------------------------------------
# Attaching
# ---------------------------------------------------------------------------


def attach_files(
    resource_id: str,
    incoming: list[IncomingFile],
    user: str | None,
    *,
    resource: dict | None = None,
) -> list[dict]:
    """Store each file and return the entries to record on the resource.

    ``resource`` may be supplied by a caller that has already loaded it (the
    create path does, since the resource does not exist in the database yet).
    """
    parent = resource if resource is not None else _load_resource(resource_id)

    attached: list[AttachedFile] = []
    for item in incoming:
        attached.append(_attach_one(resource_id, parent, item, user))

    return [entry.as_dict() for entry in attached]


def _load_resource(resource_id: str) -> dict:
    object_id = None
    try:
        object_id = ObjectId(resource_id)
    except Exception:
        pass

    resource = (
        _mongo().get_record("resources", {"_id": object_id}, fields={"parents": 1, "post_type": 1})
        if object_id is not None
        else None
    )
    if not resource:
        raise ValueError(_("Resource does not exist"))
    return resource


def _attach_one(resource_id: str, resource: dict, item: IncomingFile, user: str | None) -> AttachedFile:
    safe_name = filestore.secure_name(item.filename)
    if not filestore.is_allowed(safe_name, ALLOWED_EXTENSIONS):
        raise UnsupportedFileType(safe_name)

    stored = _store(item, safe_name)

    existing = reusable_record(stored.sha256, user, revive=True)
    if existing:
        # Same bytes already held. Drop the copy just written and give the
        # existing record another parent.
        filestore.remove_quietly(stored.path)
        add_parent(existing, resource_id, resource, user)
        return AttachedFile(id=str(existing["_id"]), tag=item.tag, order=item.order)

    record_id = _insert(stored, resource_id, resource, user, safe_name)
    return AttachedFile(id=record_id, tag=item.tag, order=item.order)


def _store(item: IncomingFile, safe_name: str) -> filestore.StoredFile:
    directory = filestore.dated_directory(get_settings().original_files_path)

    if item.path is not None:
        return filestore.store_existing_file(item.path, directory, safe_name)

    if item.stream is None:
        raise ValueError(_("The file has no content"))

    return filestore.store_upload(item.stream, directory, safe_name)


def _relative_path(stored: filestore.StoredFile) -> str:
    """The path as stored on the record: relative to the originals root.

    Absolute paths in the database would break the moment the media root moves,
    which it does between a local install and a compose deployment.
    """
    root = Path(get_settings().original_files_path)
    try:
        return str(stored.path.relative_to(root))
    except ValueError:
        logger.warning("Stored file %s is outside the originals root %s", stored.path, root)
        return stored.path.name


def _insert(
    stored: filestore.StoredFile,
    resource_id: str,
    resource: dict,
    user: str | None,
    safe_name: str,
) -> str:
    record = {
        "name": safe_name,
        "hash": stored.sha256,
        "size": stored.size,
        "filepath": _relative_path(stored),
        # The real content type, not one guessed from the extension. The
        # extension allowlist above says what the uploader claimed; this says
        # what the bytes are.
        "mime": filestore.sniff_media_type(stored.path)
        or _media_type_from_name(safe_name),
        "parent": [{"id": resource_id, "post_type": resource.get("post_type")}],
        "parents": list(resource.get("parents") or []),
        "status": STATUS_UPLOADED,
        "favCount": 0,
        "createdBy": user or "system",
        "createdAt": _now(),
        "updatedBy": user or "system",
        "updatedAt": _now(),
    }

    inserted = _mongo().insert_record(COLLECTION, record)
    record_id = str(inserted.inserted_id)

    _adjust_user_files_count(user, 1)

    _audit(user, "record_create", {
        "record": {
            "name": record["name"],
            "hash": record["hash"],
            "size": record["size"],
            "filepath": record["filepath"],
        }
    })
    _call_hook("record_create", {**record, "_id": record_id})

    return record_id


def create_standalone_record(
    incoming: IncomingFile,
    user: str | None,
    *,
    extra_fields: dict | None = None,
) -> dict:
    """Store a file as an independent permanent record without a parent resource."""
    safe_name = filestore.secure_name(incoming.filename)
    if not filestore.is_allowed(safe_name, ALLOWED_EXTENSIONS):
        raise UnsupportedFileType(safe_name)

    stored = _store(item=incoming, safe_name=safe_name)
    mongo = _mongo()

    existing = reusable_record(stored.sha256, user)
    if existing:
        filestore.remove_quietly(stored.path)
        existing_id = str(existing["_id"])
        return {**existing, "_id": existing_id, "id": existing_id, "deduplicated": True}

    now = _now()
    record = {
        **(extra_fields or {}),
        "name": safe_name,
        "hash": stored.sha256,
        "size": stored.size,
        "filepath": _relative_path(stored),
        "mime": filestore.sniff_media_type(stored.path) or _media_type_from_name(safe_name),
        "parent": [],
        "parents": [],
        "status": STATUS_UPLOADED,
        "favCount": 0,
        "createdBy": user or "system",
        "createdAt": now,
        "updatedBy": user or "system",
        "updatedAt": now,
    }

    inserted = mongo.insert_record(COLLECTION, record)
    record_id = str(inserted.inserted_id)

    _adjust_user_files_count(user, 1)

    _audit(user, "record_create", {
        "record": {
            "name": record["name"],
            "hash": record["hash"],
            "size": record["size"],
            "filepath": record["filepath"],
        }
    })
    _call_hook("record_create", {**record, "_id": record_id})

    return {**record, "_id": record_id, "id": record_id, "deduplicated": False}


def attach_existing_record(
    record_id: str,
    resource_id: str,
    user: str | None,
    *,
    tag: str = "file",
    order: int | None = None,
) -> dict:
    """Attach an existing permanent record to a resource and fire file hooks."""
    mongo = _mongo()
    try:
        rec_oid = ObjectId(record_id)
    except Exception as exc:
        raise ValueError(_("Record does not exist")) from exc
    try:
        res_oid = ObjectId(resource_id)
    except Exception as exc:
        raise ValueError(_("Resource does not exist")) from exc

    record = mongo.get_record(COLLECTION, {"_id": rec_oid, "status": {"$ne": STATUS_DELETED}})
    if not record:
        raise ValueError(_("Record does not exist"))

    resource = mongo.get_record(
        "resources",
        {"_id": res_oid},
        fields={"parents": 1, "post_type": 1, "filesObj": 1, "metadata": 1},
    )
    if not resource:
        raise ValueError(_("Resource does not exist"))

    add_parent(record, resource_id, resource, user)

    existing_files = list(resource.get("filesObj") or [])
    entry = AttachedFile(id=str(record["_id"]), tag=tag or "file", order=order).as_dict()
    already_linked = any(
        isinstance(item, dict) and item.get("id") == entry["id"] and item.get("tag") == entry["tag"]
        for item in existing_files
    )
    if not already_linked:
        existing_files.append(entry)
        mongo.update_record(
            "resources",
            {"_id": res_oid},
            {"filesObj": existing_files, "updatedAt": _now(), "updatedBy": user or "system"},
        )
        _call_hook(
            "resource_files_create",
            {
                "_id": resource_id,
                "post_type": resource.get("post_type"),
                "metadata": resource.get("metadata") or {},
                "filesObj": existing_files,
            },
        )

    return {"id": entry["id"], "resource_id": resource_id, "tag": entry["tag"]}


def _media_type_from_name(filename: str) -> str:
    from archihub.core.responses import guess_media_type

    return guess_media_type(filename)


def add_parent(record: dict, resource_id: str, resource: dict, user: str | None) -> None:
    """Give an existing record another owner.

    Also revives it: a record whose only previous parent was deleted is marked
    ``deleted``, and re-uploading the same file is exactly how someone restores
    it. Its status returns to ``processed`` if derivatives survived, otherwise
    ``uploaded``.
    """
    update = {
        "parent": _merge_by_id(record.get("parent"), [
            {"id": resource_id, "post_type": resource.get("post_type")}
        ]),
        "parents": _merge_by_id(record.get("parents"), resource.get("parents")),
        "updatedBy": user or "system",
        "updatedAt": _now(),
    }

    if record.get("status") == STATUS_DELETED:
        derived = ((record.get("processing") or {}).get("files")) or []
        update["status"] = STATUS_PROCESSED if derived else STATUS_UPLOADED

    _mongo().update_record(COLLECTION, {"_id": record["_id"]}, update)
    if record.get("status") == STATUS_DELETED:
        _adjust_user_files_count(record.get("createdBy") or user, 1)

    _audit(user, "record_update", {"record": str(record["_id"])})
    _call_hook("record_update_parent", {**update, "_id": str(record["_id"])})


def _merge_by_id(*groups) -> list[dict]:
    """Union of parent lists, first occurrence of each id winning.

    ORDER IS STABLE: a ``set`` would make the stored parent order differ between
    runs, since string hashing is salted per process. Entries without an ``id``
    are skipped.
    """
    merged: list[dict] = []
    seen: set[str] = set()

    for group in groups:
        for entry in group or []:
            if not isinstance(entry, dict):
                continue
            entry_id = entry.get("id")
            if not entry_id or entry_id in seen:
                continue
            seen.add(entry_id)
            merged.append(entry)

    return merged


# ---------------------------------------------------------------------------
# Detaching
# ---------------------------------------------------------------------------


def detach_from_parent(record_id: str, parent_id: str, user: str | None) -> bool:
    """Unhook a record from one parent, retiring it if that was the last one.

    Deduplication means one record can hang off several resources, so removing
    a parent is not the same as deleting the file. It is retired only when
    nothing holds it any more.

    Lives here rather than in either caller because both the resource delete
    path and the view thumbnail replacement need exactly this.
    """
    object_id = None
    try:
        object_id = ObjectId(record_id)
    except Exception:
        return False

    record = _mongo().get_record(
        COLLECTION, {"_id": object_id}, fields={"parent": 1, "status": 1, "createdBy": 1}
    )
    if not record:
        return False

    remaining = [
        parent
        for parent in (record.get("parent") or [])
        if isinstance(parent, dict) and str(parent.get("id")) != str(parent_id)
    ]

    update = {"parent": remaining, "updatedAt": _now(), "updatedBy": user or "system"}
    retiring = not remaining and record.get("status") != STATUS_DELETED
    if not remaining:
        update["status"] = STATUS_DELETED

    _mongo().update_record(COLLECTION, {"_id": object_id}, update)
    if retiring:
        _adjust_user_files_count(record.get("createdBy"), -1)
    _call_hook("record_update_parent", {**update, "_id": record_id})
    return True


# ---------------------------------------------------------------------------
# Shared
# ---------------------------------------------------------------------------


def _adjust_user_files_count(username: str | None, delta: int) -> None:
    if not username or not delta:
        return
    from archihub.api.users.services import adjust_user_counters

    adjust_user_counters(username, files_delta=delta)


def _audit(user: str | None, action: str, details: dict) -> None:
    from archihub.api.logs.services import register_log

    register_log(user, action, details)


def _call_hook(name: str, payload: dict) -> None:
    from archihub.core.hooks import get_hook_handler

    try:
        get_hook_handler().call(name, payload)
    except Exception:
        # The file is stored and the record written; a failing side effect must
        # not undo that or fail the upload.
        logger.exception("%s hook failed", name)


# ---------------------------------------------------------------------------
# Temporary files staging and promotion
# ---------------------------------------------------------------------------


def _temporal_directory() -> Path:
    settings = get_settings()
    root = settings.temporal_files_path or str(Path(settings.original_files_path) / "temporal")
    return filestore.dated_directory(root)


def store_temporary_file(item: IncomingFile, user: str | None) -> dict:
    """Store an uploaded file as a temporary record, not yet attached to any resource.

    The file is written to the temporal directory and recorded with
    ``status="temporary"`` and ``temporary=True``.
    """
    safe_name = filestore.secure_name(item.filename)
    if not filestore.is_allowed(safe_name, ALLOWED_EXTENSIONS):
        raise UnsupportedFileType(safe_name)

    temp_dir = _temporal_directory()
    if item.path is not None:
        stored = filestore.store_existing_file(item.path, temp_dir, safe_name)
    else:
        if item.stream is None:
            raise ValueError(_("The file has no content"))
        stored = filestore.store_upload(item.stream, temp_dir, safe_name)

    mime = filestore.sniff_media_type(stored.path) or _media_type_from_name(safe_name)

    record = {
        "name": safe_name,
        "hash": stored.sha256,
        "size": stored.size,
        "filepath": str(stored.path),
        "mime": mime,
        "parent": [],
        "parents": [],
        "status": STATUS_TEMPORARY,
        "temporary": True,
        "tag": item.tag,
        "order": item.order,
        "favCount": 0,
        "createdBy": user or "system",
        "updatedBy": user or "system",
        "createdAt": _now(),
        "updatedAt": _now(),
    }

    inserted = _mongo().insert_record(COLLECTION, record)
    record_id = str(inserted.inserted_id)

    return {
        "id": record_id,
        "name": safe_name,
        "size": stored.size,
        "hash": stored.sha256,
        "mime": mime,
        "tag": item.tag,
        "order": item.order,
    }


def promote_temporary_records(
    resource_id: str,
    resource: dict,
    temporary_files: list[dict],
    user: str | None,
) -> list[dict]:
    """Promote staged temporary records into permanent attachments of a resource.

    For each temporary record:
    - If another permanent record already holds the identical content (same hash),
      re-use that permanent record, remove the staged file and temp record doc.
    - Otherwise, move the file from the temporal folder to the original_files_path
      dated directory, update filepath to be relative to originals root, set
      status='uploaded' and temporary=False, and wire parent and parents.
    """
    attached: list[AttachedFile] = []
    mongo = _mongo()
    orig_root = Path(get_settings().original_files_path)

    for item in temporary_files or []:
        if not isinstance(item, dict):
            continue
        temp_id = item.get("id")
        if not temp_id:
            continue

        tag = file_tag(item.get("filetag") or item.get("tag"))
        order = file_order(item.get("order"))

        object_id = None
        try:
            object_id = ObjectId(temp_id)
        except Exception:
            continue

        # Only the uploader's own staged files can be attached.
        record = mongo.get_record(
            COLLECTION, {"_id": object_id, "temporary": True, "createdBy": user or "system"}
        )
        if not record:
            continue

        temp_path = Path(record.get("filepath", ""))

        # Identical content filed somewhere this user cannot see is not reused:
        # the upload stays a record of its own.
        existing = reusable_record(record.get("hash"), user)

        if existing:
            # Deduplicated: permanent copy exists. Discard temp file and temp document.
            if temp_path.is_file():
                filestore.remove_quietly(temp_path)
            mongo.delete_record(COLLECTION, {"_id": object_id})
            add_parent(existing, resource_id, resource, user)
            attached.append(AttachedFile(id=str(existing["_id"]), tag=tag, order=order))
            continue

        # Move to originals directory
        dest_dir = filestore.dated_directory(orig_root)
        dest_path = dest_dir / (temp_path.name if temp_path.name else f"{uuid.uuid4()}")
        if temp_path.is_file() and temp_path.resolve() != dest_path.resolve():
            shutil.move(str(temp_path), str(dest_path))

        try:
            rel_path = str(dest_path.relative_to(orig_root))
        except ValueError:
            rel_path = dest_path.name

        update = {
            "filepath": rel_path,
            "parent": [{"id": resource_id, "post_type": resource.get("post_type")}],
            "parents": list(resource.get("parents") or []),
            "status": STATUS_UPLOADED,
            "temporary": False,
            "updatedBy": user or "system",
            "updatedAt": _now(),
        }

        mongo.update_record(COLLECTION, {"_id": object_id}, update)
        _adjust_user_files_count(record.get("createdBy") or user, 1)

        _audit(user, "record_create", {
            "record": {
                "name": record.get("name"),
                "hash": record.get("hash"),
                "size": record.get("size"),
                "filepath": rel_path,
            }
        })
        _call_hook("record_create", {**record, **update, "_id": str(object_id)})
        attached.append(AttachedFile(id=str(object_id), tag=tag, order=order))

    return [entry.as_dict() for entry in attached]


def _may_reuse(record: dict, user: str | None) -> bool:
    """Whether an uploader may be given an existing record with the same content.

    The system itself, which attaches files on nobody's behalf, may.
    """
    if user in (None, "system"):
        return True

    from archihub.api.records.services import load_visible

    _visible, error = load_visible(str(record["_id"]), user)
    return error is None


def delete_temporary_record(record_id: str, user: str, is_admin: bool = False) -> tuple[dict, int]:
    """Delete a temporary record and its staged file from disk."""
    object_id = None
    try:
        object_id = ObjectId(record_id)
    except Exception:
        return {"msg": _("Record does not exist")}, 404

    record = _mongo().get_record(COLLECTION, {"_id": object_id, "temporary": True})
    if not record:
        return {"msg": _("Record does not exist")}, 404

    if not is_admin and record.get("createdBy") != user and record.get("updatedBy") != user:
        return {"msg": _("You do not have permission to view this record")}, 403

    filepath = record.get("filepath")
    if filepath:
        filestore.remove_quietly(filepath)

    _mongo().delete_record(COLLECTION, {"_id": object_id})
    return {"msg": _("Temporary record deleted successfully")}, 200


def cleanup_temporary_records(max_age_seconds: int = 86400) -> int:
    """Purge temporary records older than max_age_seconds (default 24 hours / 1 day)."""
    cutoff = _now() - datetime.timedelta(seconds=max_age_seconds)
    query = {"temporary": True, "createdAt": {"$lt": cutoff}}
    records = list(_mongo().get_all_records(COLLECTION, query))
    count = 0
    for record in records:
        filepath = record.get("filepath")
        if filepath:
            filestore.remove_quietly(filepath)
        _mongo().delete_record(COLLECTION, {"_id": record["_id"]})
        count += 1
    if count > 0:
        logger.info("Cleaned up %d temporary records older than %s seconds", count, max_age_seconds)
    return count


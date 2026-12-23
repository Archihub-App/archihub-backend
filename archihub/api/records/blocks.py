"""Editing the OCR layout of a page.

The block editor lets a cataloguer correct what OCR produced: move a block's
bounding box, retype its text, add a block the recogniser missed, delete one it
invented. Reading blocks lives in ``viewers.py``; this is the write half.

``type_block`` says what is being corrected, and indexes a fixed map
(``EDITORS``):

* ``blocks``: one block of the page.
* ``words``: one word, addressed by its position among all the words of the
  page, which is how the viewer receives them. A word is stored inside the
  block it belongs to.
* ``document``: the text of the whole page. There is one per page, so adding
  and updating are the same, and there is nothing to delete.

An image is a single page: the ``page`` sent for one is its position in a
gallery, and is not used.

**Nobody edits what they cannot read.** The record's own visibility rule is
applied before any write, and it is the same rule the read path uses:
``may_edit`` composes ``records.access.may_view_record`` with the role gate
rather than restating either.

**Writes are addressed, not wholesale.** The updates ``$set`` the one page's
block list or text by dotted path, so a plugin finishing a *different* processing on
the same record at the same time keeps its result.
"""

from __future__ import annotations

import datetime
import logging
import math

from archihub.api.records import access
from archihub.core.i18n import gettext as _

logger = logging.getLogger(__name__)

COLLECTION = "records"

#: Keys a client may set on a block. Nothing else - ``words``, the word-level
#: geometry, included - reaches stored plugin output.
BLOCK_FIELDS = ("bbox", "text", "type", "label", "labels", "order", "confidence")

#: Keys a client may set on a word.
WORD_FIELDS = ("bbox", "text", "confidence")


class BlockError(Exception):
    """The request does not address a block that exists."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def _mongo():
    from archihub.infra.mongo import get_mongo

    return get_mongo()


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


# ---------------------------------------------------------------------------
# Authorisation
# ---------------------------------------------------------------------------


def may_edit(user: str, record: dict, is_admin: bool) -> bool:
    """Whether this caller may rewrite this record's block layout.

    Administrators may. The ``records.edit_blocks`` permission may, but only
    for a record they could open in the first place - nobody edits what they
    cannot read.
    """
    from archihub.api.users.services import has_permission

    if is_admin:
        return True
    if not access.may_view_record(user, record, is_admin):
        return False
    return has_permission(user, "records.edit_blocks")


# ---------------------------------------------------------------------------
# Addressing
# ---------------------------------------------------------------------------


def _load(record_id: str) -> dict:
    from bson.objectid import ObjectId

    try:
        object_id = ObjectId(record_id)
    except Exception:
        raise BlockError(_("Record does not exist"), 404) from None

    record = _mongo().get_record(
        COLLECTION, {"_id": object_id}, fields={"processing": 1, **access.RULE_FIELDS}
    )
    if not record:
        raise BlockError(_("Record does not exist"), 404)
    return record


def _page(record: dict, slug: str, page) -> tuple[str, dict]:
    """``(dotted path to the page, the page)``.

    ``page`` is 1-indexed on the wire, matching the viewer.
    """
    from archihub.api.records.viewers import stored_page

    processing = record.get("processing")
    entry = processing.get(slug) if isinstance(processing, dict) else None
    if not isinstance(entry, dict):
        raise BlockError(_("Record has not been processed with {slug}", slug=slug), 404)

    if (entry.get("result_storage") or {}).get("type") == "chunked":
        # Chunked results live in their own collection, one document per chunk
        # of pages. Editing one in place needs a different write than a dotted
        # $set on the record, and no caller does it today - refused explicitly
        # rather than silently writing to an inline `result` that is not the
        # one being read back.
        raise BlockError(_("This processing result cannot be edited"), 400)

    if not isinstance(entry.get("result"), (list, dict)):
        raise BlockError(_("Record does not have blocks"), 400)

    is_image = (processing.get("fileProcessing") or {}).get("type") == "image"
    path, stored = stored_page(entry, 0 if is_image else _index(page) - 1)
    if path is None:
        raise BlockError(_("Record does not have that many pages"), 404)
    return f"processing.{slug}.{path}", stored


def _page_blocks(record: dict, slug: str, page) -> tuple[str, list]:
    """``(dotted path to the page's block list, the current list)``."""
    path, stored = _page(record, slug, page)
    return f"{path}.blocks", _blocks_of(stored)


def _blocks_of(page: dict) -> list:
    blocks = page.get("blocks")
    return blocks if isinstance(blocks, list) else []


def _index(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        try:
            value = int(value)
        except (TypeError, ValueError, OverflowError):
            raise BlockError(_("Invalid page number"), 400) from None
    return value


def _permitted(data, fields: tuple[str, ...]) -> dict:
    """The subset of a client's payload that may be stored."""
    if not isinstance(data, dict):
        return {}
    kept = {key: value for key, value in data.items() if key in fields}
    if kept.get("text") is not None and not isinstance(kept["text"], str):
        raise BlockError(_('"{field}" must be a text value', field="text"), 400)
    return kept


def _box(body: dict) -> dict | list:
    """The bounding box sent, as ``{x, y, width, height}`` or four numbers."""
    box = body.get("bbox")
    if box is None:
        raise BlockError(_("bbox is missing"), 400)
    if isinstance(box, dict):
        values = [box.get(key) for key in ("x", "y", "width", "height")]
    else:
        values = box if isinstance(box, list) and len(box) == 4 else [None]
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in values):
        raise BlockError(_("Invalid bbox"), 400)
    return box


def _write(record_id: str, path: str, value: list | str, user: str | None) -> None:
    from bson.objectid import ObjectId

    _mongo().update_record(
        COLLECTION,
        {"_id": ObjectId(record_id)},
        {path: value, "updatedBy": user or "system", "updatedAt": _now()},
    )
    _audit(user, "record_update", {"record": record_id, "edit": "blocks", "field": path})
    _call_hook("record_update", {"_id": record_id, "updatedBy": user or "system"})


# ---------------------------------------------------------------------------
# What each kind of edit does to a page
# ---------------------------------------------------------------------------
#
# Each takes the stored page and the request, and answers ``(field, value)``:
# the one field of the page that changes, and what it becomes.


def _add_block(page: dict, body: dict) -> tuple[str, list]:
    blocks = _blocks_of(page)
    blocks.append({**_permitted(body.get("data"), BLOCK_FIELDS), "bbox": _box(body)})
    return "blocks", blocks


def _update_block(page: dict, body: dict) -> tuple[str, list]:
    blocks = _blocks_of(page)
    index = _block_index(body.get("index"), len(blocks))
    blocks[index] = {
        **blocks[index], **_permitted(body.get("data"), BLOCK_FIELDS), "bbox": _box(body)
    }
    return "blocks", blocks


def _delete_block(page: dict, body: dict) -> tuple[str, list]:
    blocks = _blocks_of(page)
    blocks.pop(_block_index(body.get("index"), len(blocks)))
    return "blocks", blocks


def _locate_word(blocks: list, value) -> tuple[list, int]:
    """``(the words of one block, the position in them)`` of a page's nth word."""
    from archihub.api.records.viewers import flat_words

    index = _block_index(value, len(flat_words(blocks)))
    for block in blocks:
        words = block.get("words") or []
        if index < len(words):
            return words, index
        index -= len(words)
    raise BlockError(_("Invalid block index"), 400)


def _add_word(page: dict, body: dict) -> tuple[str, list]:
    blocks = _blocks_of(page)
    if not blocks:
        # A word is stored in the block it belongs to.
        raise BlockError(_("Record does not have blocks"), 400)
    box = _box(body)
    word = {**_permitted(body.get("data"), WORD_FIELDS), "bbox": box}
    block = _block_around(blocks, box)
    block["words"] = [*(block.get("words") or []), word]
    return "blocks", blocks


def _update_word(page: dict, body: dict) -> tuple[str, list]:
    blocks = _blocks_of(page)
    words, index = _locate_word(blocks, body.get("index"))
    words[index] = {
        **words[index], **_permitted(body.get("data"), WORD_FIELDS), "bbox": _box(body)
    }
    return "blocks", blocks


def _delete_word(page: dict, body: dict) -> tuple[str, list]:
    blocks = _blocks_of(page)
    words, index = _locate_word(blocks, body.get("index"))
    words.pop(index)
    return "blocks", blocks


def _block_around(blocks: list, box: dict | list) -> dict:
    """The smallest block that holds the centre of ``box``, or the last block."""
    x, y, width, height = _corners(box)
    centre_x, centre_y = x + width / 2, y + height / 2
    holding = []
    for block in blocks:
        try:
            left, top, across, down = _corners(block.get("bbox"))
            if left <= centre_x <= left + across and top <= centre_y <= top + down:
                holding.append((across * down, len(holding), block))
        except (TypeError, ValueError, KeyError):
            # A block without a usable box holds nothing.
            continue
    return min(holding)[2] if holding else blocks[-1]


def _corners(box) -> tuple[float, float, float, float]:
    if isinstance(box, dict):
        return box["x"], box["y"], box["width"], box["height"]
    x, y, width, height = box
    return x, y, width, height


def _set_text(page: dict, body: dict) -> tuple[str, str]:
    text = _permitted(body.get("data"), ("text",)).get("text")
    if text is None:
        raise BlockError(_("{field} is missing", field="text"), 400)
    return "text", text


#: What ``type_block`` may name, and the edits each kind has.
EDITORS = {
    "blocks": {"add": _add_block, "update": _update_block, "delete": _delete_block},
    "words": {"add": _add_word, "update": _update_word, "delete": _delete_word},
    "document": {"add": _set_text, "update": _set_text},
}


def _editor(body: dict, operation: str):
    kind = body.get("type_block")
    editor = EDITORS.get(kind, {}).get(operation) if isinstance(kind, str) else None
    if editor is None:
        raise BlockError(_("Unsupported block type"), 400)
    return editor


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------


def _edit(user: str, body: dict, operation: str, done: str) -> tuple[dict, int]:
    try:
        record, slug = _prepare(user, body)
        edit = _editor(body, operation)
        path, page = _page(record, slug, body.get("page"))
        field, value = edit(page, body)
    except BlockError as exc:
        return {"msg": str(exc)}, exc.status_code

    _write(body["id_doc"], f"{path}.{field}", value, user)
    return {"msg": done}, 200


def add(user: str, body: dict) -> tuple[dict, int]:
    """Add what the recogniser missed."""
    return _edit(user, body, "add", _("Block updated"))


def update(user: str, body: dict) -> tuple[dict, int]:
    """Correct the geometry or the content of what is there."""
    return _edit(user, body, "update", _("Block updated"))


def delete(user: str, body: dict) -> tuple[dict, int]:
    """Remove what the recogniser invented."""
    return _edit(user, body, "delete", _("Block deleted"))


def _prepare(user: str, body: dict) -> tuple[dict, str]:
    """Load the record and confirm the caller may rewrite it.

    ``is_admin`` is derived here rather than taken from the route. The route
    holds a ``CurrentUser``, which carries the caller's name and token claims -
    not their roles, which live in Mongo and are read through ``has_role``.
    """
    from archihub.api.users.services import has_role

    record_id = body.get("id_doc")
    slug = body.get("slug")
    if not record_id or not isinstance(record_id, str):
        raise BlockError(_("id_doc is missing"), 400)
    if not slug or not isinstance(slug, str):
        raise BlockError(_("slug is missing"), 400)

    record = _load(record_id)
    if not may_edit(user, record, has_role(user, "admin")):
        from archihub.core.security.jwt import ROLE_FAILURE_STATUS

        logger.info("Denied %s block editing on record %s", user, record_id)
        raise BlockError(
            _("You don't have the required authorization"), ROLE_FAILURE_STATUS
        )

    return record, slug


def _block_index(value, count: int) -> int:
    """A block index, checked against the real block count.

    Negative indices are refused rather than wrapping to the end of the page,
    which is what ``list.pop`` would do.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        try:
            value = int(value)
        except (TypeError, ValueError, OverflowError):
            raise BlockError(_("Invalid block index"), 400) from None
    if value < 0 or value >= count:
        raise BlockError(_("Invalid block index"), 400)
    return value


def _call_hook(name: str, payload: dict) -> None:
    from archihub.core.hooks import get_hook_handler

    try:
        get_hook_handler().call(name, payload)
    except Exception:
        logger.exception("%s hook failed", name)


def _audit(user: str | None, action: str, details: dict) -> None:
    from archihub.api.logs.services import register_log

    register_log(user, action, details)

"""The article editor.

``articleBody`` is a list of blocks - the long-form narrative some content types
carry alongside their catalogue metadata. Blocks embed structured references
(favourites, snaps, locations, uploaded records) and can carry reviewer
comments. The frontend sanitises them with DOMPurify before rendering.

AUTHORISATION IS STRICTER THAN THE DEFAULT. See :func:`may_edit`: an instance
whose content types declare no ``editRoles`` falls back to the creator or a
``super_editor``, rather than to everyone. That is narrower than a bare role
check and is a real behaviour change for a deployment that declared none.
"""

from __future__ import annotations

import datetime
import logging
import numbers

from bson.objectid import ObjectId

from archihub.api.resources import access, hierarchy
from archihub.core.clock import isoformat_utc
from archihub.core.i18n import gettext as _
from archihub.core.security.jwt import ROLE_FAILURE_STATUS

logger = logging.getLogger(__name__)

COLLECTION = "resources"

MSG_UNAUTHORIZED = "You don't have the required authorization"
MSG_NOT_FOUND = "Resource does not exist"


def _mongo():
    from archihub.infra.mongo import get_mongo

    return get_mongo()


def _to_object_id(value):
    try:
        return ObjectId(value)
    except Exception:
        return None


def _now() -> datetime.datetime:
    """``utcnow()`` is deprecated and returns a naive datetime."""
    return datetime.datetime.now(datetime.timezone.utc)


def serialise(value):
    """Make a block tree JSON-safe.

    Blocks are free-form and may contain datetimes at any depth (a comment's
    ``createdAt``, a location's captured timestamp), which are not serialisable.
    """
    if isinstance(value, datetime.datetime):
        return isoformat_utc(value)
    if isinstance(value, list):
        return [serialise(item) for item in value]
    if isinstance(value, dict):
        return {key: serialise(item) for key, item in value.items()}
    return value


# ---------------------------------------------------------------------------
# Authorisation
# ---------------------------------------------------------------------------


def may_edit(user: str, resource: dict, is_admin: bool) -> bool:
    """Whether this caller may change a resource's article.

    THE RULE:

    * Administrators always may.
    * Nobody may edit what they cannot read.
    * If the content type declares ``editRoles``, holding one of them is
      required and sufficient.
    * If it declares none, the rule of the ordinary resource-update route
      applies: the resource's creator, or a ``super_editor``.

    To let people edit articles on resources they did not create, declare
    ``editRoles`` on the content type or grant ``super_editor``.
    """
    if is_admin:
        return True

    if not access.may_view_resource(user, resource, is_admin):
        return False

    edit_roles = hierarchy.type_roles(resource.get("post_type") or "")["editRoles"]
    if edit_roles:
        return access.holds_edit_role(user, resource.get("post_type"), is_admin)

    return access.owns_or_supervises(user, resource, is_admin)


#: The block kinds the article editor writes.
BLOCK_TYPES = frozenset({
    "paragraph", "heading2", "heading3", "quote", "image",
    "favorite", "snap", "location", "uploadedRecords",
})

#: Most blocks one article holds.
MAX_BLOCKS = 2000

#: Largest article, encoded; well under MongoDB's 16 MB document limit, which
#: also has to hold the resource's metadata.
MAX_ARTICLE_BYTES = 8 * 1024 * 1024


def _valid_blocks(blocks: list) -> bool:
    """Whether every block is an object of a known kind, within the size limits."""
    import json

    if len(blocks) > MAX_BLOCKS:
        return False
    for block in blocks:
        kind = block.get("type") if isinstance(block, dict) else None
        if not isinstance(kind, str) or kind not in BLOCK_TYPES:
            return False
    return len(json.dumps(blocks, default=str)) <= MAX_ARTICLE_BYTES


def _load(resource_id: str, fields: dict | None = None):
    object_id = _to_object_id(resource_id)
    if object_id is None:
        return None
    return _mongo().get_record(COLLECTION, {"_id": object_id}, fields=fields)


# ---------------------------------------------------------------------------
# Read
# ---------------------------------------------------------------------------


def get_article_body(resource_id: str, user: str) -> tuple[dict, int]:
    """The article of a resource the caller may read."""
    from archihub.api.users.services import has_role

    resource = _load(resource_id, {"articleBody": 1, "accessRights": 1, "parents": 1, "post_type": 1, "status": 1})
    if not resource:
        return {"msg": _(MSG_NOT_FOUND)}, 404

    from archihub.api.resources.services import can_view_type

    is_admin = has_role(user, "admin")
    if resource.get("status") == "deleted" and not is_admin:
        return {"msg": _(MSG_NOT_FOUND)}, 404
    if not access.may_view_resource(user, resource, is_admin) or not can_view_type(
        user, resource.get("post_type")
    ):
        logger.info("Denied %s the article of resource %s", user, resource_id)
        return {"msg": _(MSG_UNAUTHORIZED)}, ROLE_FAILURE_STATUS

    article_body = _hydrate_article_snaps(resource.get("articleBody"), user)
    return {"articleBody": serialise(article_body)}, 200


# ---------------------------------------------------------------------------
# Write
# ---------------------------------------------------------------------------


#: How many times a write is tried against the latest version of the article.
WRITE_ATTEMPTS = 5


def _until_written(attempt) -> tuple[dict, int]:
    """The answer of ``attempt``, called again while it returns ``None``.

    Each write replaces the whole article, so it only applies to the version it
    was prepared from: ``None`` says somebody else wrote in between.
    """
    for _attempt in range(WRITE_ATTEMPTS):
        answer = attempt()
        if answer is not None:
            return answer
    return {"msg": _("The article is being changed by someone else, please try again")}, 409


def update_article_body(resource_id: str, body: dict, user: str) -> tuple[dict, int]:
    """Replace a resource's article.

    ONLY ``articleBody`` IS WRITTEN. Status, access rights, content type and
    placement change only through the resource-update route and its checks.
    """
    return _until_written(lambda: _try_update(resource_id, body, user))


def _try_update(resource_id: str, body: dict, user: str) -> tuple[dict, int] | None:
    from archihub.api.users.services import has_role

    resource = _load(
        resource_id,
        {
            "post_type": 1, "accessRights": 1, "parents": 1, "createdBy": 1,
            "articleBody": 1, "updatedAt": 1,
        },
    )
    # Checked before anything is read off it.
    if not resource:
        return {"msg": _(MSG_NOT_FOUND)}, 404

    article_body = body.get("articleBody")
    if article_body is None:
        return {"msg": _("Article body is required")}, 400
    if not isinstance(article_body, list) or not _valid_blocks(article_body):
        return {"msg": _("Article body has an invalid format")}, 400

    if not may_edit(user, resource, has_role(user, "admin")):
        logger.info("Denied %s an article edit on resource %s", user, resource_id)
        return {"msg": _(MSG_UNAUTHORIZED)}, ROLE_FAILURE_STATUS

    article_body = _with_stored_comments(article_body, resource.get("articleBody"))
    if not _valid_blocks(article_body):
        # The stored comments count towards the size too.
        return {"msg": _("Article body has an invalid format")}, 400

    if not _write(resource, serialise(article_body), user):
        return None
    _audit(user, {"resource": resource_id, "articleBody": article_body})
    # An article save is a resource update like any other to its subscribers:
    # the search document carries the article's text, and the blog view lists
    # only resources whose indexed article is not empty.
    _call_hook("resource_update", {"_id": str(resource_id), "post_type": resource.get("post_type")})

    return {"msg": _("Article body updated")}, 200


def _with_stored_comments(blocks: list[dict], stored) -> list[dict]:
    """``blocks`` with the comments their stored versions hold.

    Whoever saves the text may not know of a comment added since they opened
    it, so a block that is still in the article, matched by id, keeps the
    stored ones whatever was sent for it.
    """
    comments = {
        block["id"]: block["comments"]
        for block in (stored if isinstance(stored, list) else [])
        if isinstance(block, dict) and block.get("id") and block.get("comments")
    }
    return [
        {**block, "comments": comments[block["id"]]}
        if isinstance(block.get("id"), str) and block["id"] in comments
        else block
        for block in blocks
    ]


def add_block_comment(resource_id: str, body: dict, user: str) -> tuple[dict, int]:
    """Attach a reviewer comment to one block of the article.

    The block is addressed either by ``blockId`` or by ``blockIndex``. An id is
    preferred: an index is only meaningful against the version of the article
    the client was looking at, and blocks move.
    """
    return _until_written(lambda: _try_comment(resource_id, body, user))


def _try_comment(resource_id: str, body: dict, user: str) -> tuple[dict, int] | None:
    from archihub.api.users.services import has_role

    resource = _load(
        resource_id,
        {
            "post_type": 1, "accessRights": 1, "parents": 1, "createdBy": 1,
            "articleBody": 1, "updatedAt": 1,
        },
    )
    if not resource:
        return {"msg": _(MSG_NOT_FOUND)}, 404

    if not may_edit(user, resource, has_role(user, "admin")):
        logger.info("Denied %s a block comment on resource %s", user, resource_id)
        return {"msg": _(MSG_UNAUTHORIZED)}, ROLE_FAILURE_STATUS

    article_body = resource.get("articleBody") or []
    if not isinstance(article_body, list):
        return {"msg": _("Article body has an invalid format")}, 400

    comment_text = body.get("comment")
    if not isinstance(comment_text, str) or not comment_text.strip():
        return {"msg": _("Comment is required")}, 400

    index, error = _resolve_block(article_body, body)
    if error is not None:
        return error

    block = article_body[index]
    comments = block.get("comments")
    if comments is None:
        comments = []
    elif not isinstance(comments, list):
        return {"msg": _("Block comments have an invalid format")}, 400

    created_at = _now()
    comment = {
        "comment": comment_text.strip(),
        "user": user,
        "createdAt": created_at.isoformat(),
    }
    comments.append(comment)
    block["comments"] = comments

    if not _write(resource, serialise(article_body), user, updated_at=created_at):
        return None
    _audit(
        user,
        {
            "resource": resource_id,
            "blockIndex": index,
            "blockId": block.get("id"),
            "comment": comment["comment"],
        },
    )

    return {
        "msg": _("Block comment added"),
        "blockIndex": index,
        "blockId": block.get("id"),
        "comment": comment,
    }, 200


def _resolve_block(article_body: list, body: dict) -> tuple[int, tuple[dict, int] | None]:
    """Locate the addressed block, or return the response that explains why not."""
    block_id = body.get("blockId")
    block_index = body.get("blockIndex")

    if block_index is None and not block_id:
        return -1, ({"msg": _("You must specify a block")}, 400)

    if block_id:
        index = next(
            (
                i
                for i, block in enumerate(article_body)
                if isinstance(block, dict) and block.get("id") == block_id
            ),
            None,
        )
        if index is None:
            return -1, ({"msg": _("Block does not exist")}, 404)
        return index, None

    # `True` is an int in Python, and indexing by it would silently address
    # block 1.
    if isinstance(block_index, bool) or not isinstance(block_index, numbers.Integral):
        return -1, ({"msg": _("Block index must be an integer")}, 400)

    index = int(block_index)
    if not 0 <= index < len(article_body):
        return -1, ({"msg": _("Block does not exist")}, 404)

    if not isinstance(article_body[index], dict):
        return -1, ({"msg": _("Block has an invalid format")}, 400)

    return index, None


def _write(resource: dict, article_body, user: str, updated_at=None) -> bool:
    """The only write in this module, and it touches three fields.

    ``resource`` is the version the article was prepared from. Returns whether
    it was still the stored one; nothing is written otherwise.
    """
    result = _mongo().update_record(
        COLLECTION,
        {"_id": resource["_id"], "updatedAt": resource.get("updatedAt")},
        {
            "articleBody": article_body,
            "updatedAt": updated_at or _now(),
            "updatedBy": user,
        },
    )
    return result.matched_count > 0


def _audit(user: str, details: dict) -> None:
    from archihub.api.logs.services import register_log

    register_log(user, "resource_article_update", details)


def _call_hook(name: str, payload: dict) -> None:
    """Fire a write hook. Never fatal: the article is already saved."""
    from archihub.core.hooks import get_hook_handler

    try:
        get_hook_handler().call(name, payload)
    except Exception:
        logger.exception("%s hook failed", name)


# ---------------------------------------------------------------------------
# Reading references out of block content
# ---------------------------------------------------------------------------
#
# The editor stores an article block as an HTML fragment and hangs structured
# references off custom data attributes - `data-records`, `data-snaps`,
# `data-favorite-id`. The published view has to resolve those into content, so
# they have to be read back out.
#
# They are parsed with a regular expression:
# the fragment is generated by the editor, the attribute values are JSON the
# same editor wrote, and the alternative is dragging an HTML parser into the
# read path of every published page. What is NOT kept is letting a malformed
# value propagate - each helper returns empty rather than raising, because one
# bad block must not take down the article around it.

# Either quote character: the editor writes `data-records='[{"id": ...}]'`, JSON
# inside single quotes, while a sanitiser round trip can re-quote it as `"`.
_DATA_ATTRIBUTE = r"""{attribute}=(["'])(\[.*?\])\1"""
_FAVORITE_ID = r'data-favorite-id="([^"]+)"'
_FAVORITE_SOURCE = r'data-favorite-source="([^"]+)"'


def extract_ids(content, attribute: str) -> list[str]:
    """The id list held in a ``data-…`` attribute of a block's HTML.

    Handles both the escaped and unescaped forms, because the value survives a
    round trip through the editor's sanitiser either way. Entries are objects
    carrying an ``id`` (``{"id": ..., "name": ...}``) or bare ids.
    """
    if not content or not isinstance(content, str):
        return []

    import html as html_module
    import json
    import re

    pattern = _DATA_ATTRIBUTE.format(attribute=re.escape(attribute))

    for candidate in (html_module.unescape(content), content):
        match = re.search(pattern, candidate, re.DOTALL)
        if not match:
            continue
        try:
            parsed = json.loads(html_module.unescape(match.group(2)))
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, list):
            ids = []
            for item in parsed:
                if isinstance(item, dict):
                    item = item.get("id") or item.get("_id")
                if isinstance(item, (str, int)) and not isinstance(item, bool) and str(item):
                    ids.append(str(item))
            return ids

    return []


def _hydrate_article_snaps(article_body, user: str):
    """Populate ``recordId`` and ``data`` on each entry inside ``data-snaps``.

    The authenticated article route returns the editor's HTML fragments intact so
    the editor can keep round-tripping them, while viewers that read
    ``data-snaps`` get the snap's ``recordId`` and ``data`` (``bbox``,
    ``page``) without an extra ``POST /users/snaps`` call.
    """
    if not isinstance(article_body, list):
        return article_body

    snap_ids: list[str] = []
    for block in article_body:
        if not isinstance(block, dict):
            continue
        content = block.get("content")
        if isinstance(content, str) and "data-snaps" in content:
            snap_ids.extend(extract_ids(content, "data-snaps"))

    if not snap_ids:
        return article_body

    object_ids = [
        oid for oid in (_to_object_id(i) for i in dict.fromkeys(snap_ids)) if oid is not None
    ]
    if not object_ids:
        return article_body

    snaps = _mongo().get_all_records(
        "snaps",
        {"_id": {"$in": object_ids}},
        fields={"record_id": 1, "data": 1},
    )

    from archihub.api.records.services import load_visible

    hydrated_by_id: dict[str, dict] = {}
    visibility_cache: dict[str, bool] = {}
    for snap in snaps:
        record_id = snap.get("record_id")
        if not record_id:
            continue
        record_id_str = str(record_id)
        if record_id_str not in visibility_cache:
            _record, error = load_visible(record_id_str, user)
            visibility_cache[record_id_str] = error is None
        if not visibility_cache[record_id_str]:
            continue
        hydrated_by_id[str(snap["_id"])] = {
            "recordId": record_id_str,
            "data": snap.get("data"),
        }

    if not hydrated_by_id:
        return article_body

    return [
        {**block, "content": _inject_snaps_into_html(block["content"], hydrated_by_id)}
        if isinstance(block, dict)
        and isinstance(block.get("content"), str)
        and "data-snaps" in block["content"]
        else block
        for block in article_body
    ]


def _inject_snaps_into_html(content: str, hydrated_by_id: dict[str, dict]) -> str:
    import html as html_module
    import json
    import re

    pattern = _DATA_ATTRIBUTE.format(attribute="data-snaps")

    def _replace(match: re.Match[str]) -> str:
        quote = match.group(1)
        raw_json = html_module.unescape(match.group(2))
        try:
            parsed = json.loads(raw_json)
        except (ValueError, TypeError):
            return match.group(0)
        if not isinstance(parsed, list):
            return match.group(0)

        updated = []
        changed = False
        for item in parsed:
            if isinstance(item, dict):
                snap_id = item.get("id") or item.get("_id")
                info = hydrated_by_id.get(str(snap_id)) if snap_id is not None else None
                if info is not None:
                    updated.append({**item, **info})
                    changed = True
                else:
                    updated.append(item)
            elif isinstance(item, (str, int)) and not isinstance(item, bool):
                info = hydrated_by_id.get(str(item))
                if info is not None:
                    updated.append({"id": str(item), **info})
                    changed = True
                else:
                    updated.append(item)
            else:
                updated.append(item)

        if not changed:
            return match.group(0)

        serialised = json.dumps(updated, separators=(",", ":"), ensure_ascii=False)
        if quote == "'":
            encoded = serialised.replace("&", "&amp;").replace("'", "&#39;")
        else:
            encoded = html_module.escape(serialised, quote=True)
        return f"data-snaps={quote}{encoded}{quote}"

    return re.sub(pattern, _replace, content, flags=re.DOTALL)


def extract_favorite(content) -> tuple[str | None, str | None]:
    """``(id, source)`` of a favourite block, or ``(None, None)``."""
    if not content or not isinstance(content, str):
        return None, None

    import html as html_module
    import re

    unescaped = html_module.unescape(content)
    identifier = re.search(_FAVORITE_ID, unescaped)
    source = re.search(_FAVORITE_SOURCE, unescaped)

    if not identifier:
        return None, None
    return identifier.group(1), source.group(1) if source else None


def strip_html(text) -> str:
    """The readable text of an HTML fragment, whitespace normalised.

    Used for the short excerpt a favourite card shows. Punctuation spacing is
    tidied because the fragments come from a rich-text editor and concatenating
    their text nodes otherwise produces "word ,word".
    """
    if not text or not isinstance(text, str):
        return ""

    import re
    from html.parser import HTMLParser

    class _Stripper(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.parts: list[str] = []

        def handle_data(self, data):
            self.parts.append(data)

    stripper = _Stripper()
    try:
        stripper.feed(text)
        stripper.close()
    except Exception:
        logger.debug("Could not strip HTML from a block", exc_info=True)
        return ""

    cleaned = re.sub(r"\s+", " ", "".join(stripper.parts))
    cleaned = re.sub(r"\s+([,.;:!?])", r"\1", cleaned)
    cleaned = re.sub(r"([,.;:!?])([^\s])", r"\1 \2", cleaned)
    return cleaned.strip()

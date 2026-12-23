"""Running a search, for a caller who may or may not exist.

One implementation with the caller's rights as a parameter, rather than an
authenticated copy and a public copy that drift apart. Two services calling one
builder with ``user`` and ``None`` look equivalent, and the difference that
matters — that a public caller must not choose a publication state — belongs to
neither of them.
"""

from __future__ import annotations

import base64
import logging

from archihub.api.records.access import RULE_FIELDS
from archihub.api.search import query as query_builder
from archihub.core.i18n import gettext as _
from archihub.core.security.jwt import ROLE_FAILURE_STATUS

logger = logging.getLogger(__name__)

RESOURCES_INDEX = "resources"
SHAPES_INDEX = "shapes"

#: What the indexer writes for a resource that declares no access right, and so
#: what an anonymous caller is entitled to.
PUBLIC_RIGHT = "public"


def _mongo():
    from archihub.infra.mongo import get_mongo

    return get_mongo()


def _client():
    from archihub.infra.search import get_search

    return get_search()


def indexing_enabled() -> bool:
    """Whether this instance has search switched on.

    Read at request time rather than at import: an operator turning indexing on
    should not need a restart to make the routes work.
    """
    from archihub.api.system.services import get_setting_value

    return bool(get_setting_value("index_management", "index_activation"))


# ---------------------------------------------------------------------------
# What the caller may see
# ---------------------------------------------------------------------------


def visible_types(post_types: list[str], user: str | None) -> tuple[list[str], str | None]:
    """``(types, error)``. Content types this caller may search.

    A type restricted by ``viewRoles`` is **refused**, not silently dropped:
    unlike a browse listing, a search asks a direct question and answering it
    with fewer types than were asked for looks like "no results" rather than
    "not for you".
    """
    from archihub.api.resources.hierarchy import type_roles
    from archihub.api.users.services import has_role

    for post_type in post_types:
        roles = type_roles(post_type).get("viewRoles") or []
        if not roles:
            continue
        if user is None:
            return [], _("You don't have the required authorization")
        if has_role(user, "admin") or any(has_role(user, role) for role in roles):
            continue
        return [], _("You don't have the required authorization")

    return post_types, None


def access_rights_for(user: str | None) -> list[str] | None:
    """The access-right values a caller's results may carry.

    ``None`` is every value: an administrator finds what they may open, which is
    the rule ``resources.access.may_view_resource`` states.
    """
    if user is None:
        return [PUBLIC_RIGHT]

    from archihub.api.resources.access import user_access_rights
    from archihub.api.users.services import has_role

    if has_role(user, "admin"):
        return None

    return [*user_access_rights(user), PUBLIC_RIGHT]


def _declared_fields(
    post_types: list[str], user: str | None, public: bool
) -> tuple[set[str], set[str], set[str]]:
    """``(readable fields, those that are text, withheld fields)``.

    Across the requested types, for this caller. Drives the `_source`
    allowlist, the fields a keyword, a filter or a sort may name, and which sort
    fields need `.keyword`.
    """
    from archihub.api.resources.access import field_visibility

    readable, withheld = field_visibility(post_types, user, public=public)
    declared = {field["destiny"] for field in readable}
    text = {field["destiny"] for field in readable if field.get("type") == "text"}
    return declared, text, withheld


#: Form field kinds with no value a result list can be ordered by: long prose has
#: no unanalysed form in the index, and the rest are not single values.
UNSORTABLE_KINDS = ("text-area", "location", "relation", "repeater")


def _sortable(
    body: dict, post_types: list[str], declared: set[str], user: str | None, public: bool
) -> dict:
    """The request, sorted by creation date where it names an unsortable field.

    The catalogue listing answers the same way.
    """
    from archihub.api.resources.access import field_visibility

    sort_by = body.get("sortBy")
    if not isinstance(sort_by, str) or sort_by not in declared:
        return body

    readable, _withheld = field_visibility(post_types, user, public=public)
    kinds = {field["destiny"]: field.get("type") for field in readable}
    if kinds.get(sort_by) in UNSORTABLE_KINDS:
        return {**body, "sortBy": "createdAt"}
    return body


# ---------------------------------------------------------------------------
# Searching
# ---------------------------------------------------------------------------


def search(body: dict, user: str | None, *, public: bool) -> tuple[dict, int]:
    """Run a search as this caller.

    ``public=True`` fixes the publication state at *published* and the rights at
    *public*, and nothing in the request can change either.
    """
    from archihub.infra.search import SearchUnavailable

    if not indexing_enabled():
        return {"msg": _("Search is not enabled on this instance")}, 503

    if not isinstance(body, dict):
        return {"msg": _("The request body must be an object")}, 400

    try:
        post_types = query_builder._strings(body.get("post_type"), "post_type")
        if not post_types:
            raise query_builder.InvalidSearch(_("You must specify a post type"))

        allowed, error = visible_types(post_types, user)
        if error is not None:
            # A refusal, not a failure: the caller is known and may not see
            # these types. 403 rather than a server error.
            return {"msg": error}, ROLE_FAILURE_STATUS

        declared, sortable_text, withheld = _declared_fields(allowed, user, public)
        statuses = query_builder.resolve_status(
            body.get("status"),
            public=public,
            may_see_deleted=_may_see_deleted(user),
        )

        held_rights = access_rights_for(user)
        built = query_builder.build(
            _sortable(body, allowed, declared, user, public),
            statuses=statuses,
            access_rights=held_rights,
            declared_fields=declared,
            sortable_text_fields=sortable_text,
            withheld_fields=withheld,
        )
    except query_builder.InvalidSearch as exc:
        return {"msg": str(exc)}, 400

    client = _client()
    try:
        _apply_location_filters(built, body, client, withheld)
        raw = client.search(RESOURCES_INDEX, built)
    except SearchUnavailable as exc:
        logger.warning("Search failed: %s", exc)
        # The cluster's own words are logged, not returned - they name indices
        # and field mappings.
        return {"msg": _("The search could not be completed")}, 502

    view = body.get("viewType") or "list"
    _drop_hidden(raw, allowed, statuses, user, every_right=held_rights is None)
    response = shape(raw, body, view=view, every_right=held_rights is None)
    try:
        attach_previews(response["resources"], view, user=user, public=public)
    except Exception:
        # A card without its images is still a result; the search stands.
        logger.warning("Could not attach image previews to search results", exc_info=True)
    _audit(user, body)
    return response, 200


def _drop_hidden(
    raw: dict, post_types: list[str], statuses: list[str], user: str | None, *, every_right: bool
) -> None:
    """Leave out the hits the caller may not open according to the catalogue.

    The index follows the catalogue through a queue, so for a moment - or for
    longer, while the queue is stopped - a document may describe a resource that
    has since been restricted, withdrawn or reclassified. The catalogue decides.
    ``total`` stays the index's own count.
    """
    from bson.objectid import ObjectId

    from archihub.api.resources.access import access_rights_clause

    found = raw.get("hits") or {}
    hits = found.get("hits") or []
    if not hits:
        return

    filters: dict = {
        "_id": {"$in": [ObjectId(h["_id"]) for h in hits if ObjectId.is_valid(str(h.get("_id")))]},
        "post_type": {"$in": post_types},
        "status": {"$in": statuses},
    }
    if not every_right:
        filters["$and"] = [access_rights_clause(user)]

    current = {
        str(row["_id"]) for row in _mongo().get_all_records("resources", filters, fields={"_id": 1})
    }
    found["hits"] = [hit for hit in hits if str(hit.get("_id")) in current]
    if len(found["hits"]) < len(hits):
        logger.info("Left out %d outdated search results", len(hits) - len(found["hits"]))


def _apply_location_filters(
    built: dict, body: dict, client, withheld_fields: set[str]
) -> None:
    """Resolve administrative boundaries in ``shapes`` and add ``geo_shape`` filters.

    Several places in one field widen the search: a result lies in any of them.
    Different fields narrow it: a result satisfies each one.

    A place with no stored boundary matches nothing: the caller asked for what
    lies inside it, and every other result would be outside the question.
    """
    targets = query_builder.extract_location_targets(body, withheld_fields)
    if not targets:
        return

    filters = built["query"]["bool"]["filter"]
    shapes_index = client.resolve_index(SHAPES_INDEX)

    places: dict[str, list[dict]] = {}
    for destiny, level, ident, parent in targets:
        field_places = places.setdefault(destiny, [])
        must: list[dict] = [
            {"term": {"properties.admin_level": level}},
            {"term": {"properties.ident": ident}},
        ]
        if parent is not None:
            must.append({"term": {"properties.parent": parent}})

        shape_result = client.search(
            SHAPES_INDEX,
            {"query": {"bool": {"must": must}}, "size": 1, "_source": False},
        )
        hits = (shape_result.get("hits") or {}).get("hits") or []
        shape_id = hits[0].get("_id") if hits else None
        if not shape_id:
            continue

        field_places.append(
            {
                "geo_shape": {
                    destiny: {
                        "indexed_shape": {
                            "index": shapes_index,
                            "id": shape_id,
                            "path": "geometry",
                        },
                        "relation": "intersects",
                    }
                }
            }
        )

    for clauses in places.values():
        if not clauses:
            filters.append({"match_none": {}})
        elif len(clauses) == 1:
            filters.append(clauses[0])
        else:
            filters.append({"bool": {"should": clauses, "minimum_should_match": 1}})


def _may_see_deleted(user: str | None) -> bool:
    if user is None:
        return False
    from archihub.api.resources.access import may_see_deleted
    from archihub.api.users.services import has_role

    return may_see_deleted(user, has_role(user, "admin"))


# ---------------------------------------------------------------------------
# Shaping the answer
# ---------------------------------------------------------------------------


def shape(raw: dict, body: dict, *, view: str, every_right: bool = False) -> dict:
    """Turn an Elasticsearch response into what the interface renders.

    ``every_right`` keeps a result whose access right the instance no longer
    defines, shown by its id. It is for a caller no access right applies to.
    """
    hits = raw.get("hits") or {}
    total = (hits.get("total") or {}).get("value", 0)

    rights = _right_terms()
    resources = []

    for hit in hits.get("hits") or []:
        source = hit.get("_source") or {}
        resource = {**source, "id": hit.get("_id")}

        held = resource.get("accessRights")
        if held == PUBLIC_RIGHT:
            resource.pop("accessRights", None)
        elif held:
            # A stored value may be a list: holding any one of them is enough.
            levels = held if isinstance(held, list) else [held]
            names = [rights.get(level) or (str(level) if every_right else None) for level in levels]
            term = ", ".join(name for name in names if name)
            if not term:
                # An access right the instance no longer defines. Dropping the
                # document is the conservative reading: we cannot say who it is
                # for, so we do not show it.
                logger.info("Dropping a result carrying an unknown access right")
                continue
            resource["accessRights"] = term

        highlight = (hit.get("highlight") or {}).get("text")
        if highlight:
            resource["text"] = highlight[0]

        resources.append(resource)

    if view == "blog" and not body.get("full_article"):
        for resource in resources:
            article = resource.get("article") or ""
            if len(article) > query_builder.ARTICLE_EXCERPT:
                resource["article"] = article[: query_builder.ARTICLE_EXCERPT] + "..."

    return {"total": total, "resources": resources}


# ---------------------------------------------------------------------------
# Image previews
# ---------------------------------------------------------------------------

#: How many images a gallery card stacks.
GALLERY_PREVIEWS = 3

#: Derivative suffix per preview size, as filesProcessing writes them.
PREVIEW_SUFFIXES = {"small": "_small.jpg", "medium": "_medium.jpg"}

#: Record fields the preview needs: the derivative's path, and what the record
#: access rules read.
_PREVIEW_FIELDS = {"processing.fileProcessing": 1, **RULE_FIELDS}


def attach_previews(resources: list[dict], view: str, *, user: str | None, public: bool) -> None:
    """Embed the images gallery and blog cards draw, as ``data:`` URIs.

    A card cannot fetch them itself: they are CSS backgrounds, which carry no
    Authorization header. So each image is read here, and only when the record
    access rules let this caller see it. In the gallery a record the caller may
    not see is removed from ``records``, not merely left without an image, so
    its id is not disclosed either.
    """
    if view not in ("gallery", "blog") or not resources:
        return

    visible = _record_visibility(user, public)

    if view == "gallery":
        candidates = []
        for resource in resources:
            images = [e for e in _record_entries(resource) if e.get("type") == "image"]
            resource["files"] = len(images)
            candidates.append(images)
        found = _collect_previews(candidates, GALLERY_PREVIEWS, "small", visible)
        for resource, previews in zip(resources, found):
            resource["records"] = previews
        return

    # The file tagged `thumbnail` when a form provides one, otherwise the first
    # image - the same fallback a favourited resource's card uses.
    candidates = []
    for resource in resources:
        entries = _record_entries(resource)
        tagged = [e for e in entries if e.get("tag") == "thumbnail"]
        images = [e for e in entries if e.get("type") == "image" and e.get("tag") != "thumbnail"]
        candidates.append(tagged + images)
    found = _collect_previews(candidates, 1, "medium", visible)
    for resource, previews in zip(resources, found):
        if previews:
            resource["thumbnail"] = previews[0]["file"]


def _record_entries(resource: dict) -> list[dict]:
    return [e for e in resource.get("records") or [] if isinstance(e, dict) and e.get("id")]


def _record_visibility(user: str | None, public: bool):
    """The function that narrows a list of records to those this caller may see."""
    from archihub.api.records import access

    if public or user is None:
        return access.public_records

    from archihub.api.users.services import has_role

    is_admin = has_role(user, "admin")
    return lambda records: access.visible_records(user, records, is_admin)


def _collect_previews(candidates: list[list[dict]], wanted: int, size: str, visible) -> list[list[dict]]:
    """Up to ``wanted`` visible entries with a readable image, per resource, in order.

    Records are read in one batch per round: each round asks only for as many
    of each resource's next candidates as it still lacks, so a resource whose
    first images are hidden is topped up from the ones after them, and a
    resource with hundreds of images costs no more than it needs.
    """
    queues = [list(entries) for entries in candidates]
    found: list[list[dict]] = [[] for _ in candidates]

    while True:
        batch: dict[int, list[dict]] = {}
        for index, queue in enumerate(queues):
            missing = wanted - len(found[index])
            if missing > 0 and queue:
                batch[index], queue[:] = queue[:missing], queue[missing:]
        if not batch:
            return found

        loaded = _load_records([str(e["id"]) for entries in batch.values() for e in entries])
        records = {str(record["_id"]): record for record in visible(loaded)}
        for index, entries in batch.items():
            for entry in entries:
                record = records.get(str(entry["id"]))
                if record is None:
                    continue
                data = _preview_data(record, size)
                if data is not None:
                    found[index].append({**entry, "file": data})


def _load_records(ids: list[str]) -> list[dict]:
    from bson.objectid import ObjectId

    object_ids = []
    for record_id in ids:
        try:
            object_ids.append(ObjectId(record_id))
        except Exception:
            continue
    if not object_ids:
        return []

    return list(
        _mongo().get_all_records(
            "records", {"_id": {"$in": object_ids}}, fields=_PREVIEW_FIELDS
        )
    )


def _preview_data(record: dict, size: str) -> str | None:
    """The image derivative at ``size`` as a data URI, or ``None``.

    The stored path is resolved under the web files root and the suffix comes
    from a fixed map, so nothing read from the record can name a file outside it.
    """
    from archihub.core import files as filestore
    from archihub.core.settings import get_settings

    processing = record.get("processing")
    entry = processing.get("fileProcessing") if isinstance(processing, dict) else None
    if not isinstance(entry, dict) or entry.get("type") != "image":
        return None
    stored = entry.get("path")
    if not isinstance(stored, str) or not stored:
        return None

    try:
        path = filestore.resolve_within(get_settings().web_files_path, stored + PREVIEW_SUFFIXES[size])
        data = path.read_bytes()
    except (filestore.UnsupportedFile, OSError):
        return None

    return "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")


def _right_terms() -> dict[str, str]:
    from archihub.core.roles import get_access_rights

    try:
        options = get_access_rights().get("options") or []
    except Exception:
        logger.warning("Could not resolve access-right terms", exc_info=True)
        return {}
    return {option.get("id"): option.get("term") for option in options if option.get("id")}


def _audit(user: str | None, body: dict) -> None:
    from archihub.api.logs.services import register_log

    # Only the shape of the search is recorded, not every filter verbatim: the
    # keyword is what a reader typed and the log is readable by administrators.
    register_log(
        user or "public",
        "search",
        {
            "post_type": body.get("post_type"),
            "viewType": body.get("viewType"),
            "has_keyword": bool(body.get("keyword")),
        },
    )

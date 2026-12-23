"""Turning a stored resource into what the detail screen renders.

The detail response is not the document. It carries a `fields` array — every
metadata field resolved to a label, a display value and a type the interface
knows how to draw — plus the navigation furniture around it: the resource's
icon, the child content types beneath it, and its ancestors named.

**Both detail routes need this, and they are the same screen.**
`ResourcesService.getOne` sends an authenticated request when there is a token
and an anonymous one otherwise, into `GET /resources/{id}` or
`GET /resources/public/{id}` respectively, and renders the result with the same
component. So the two produce the same shape and differ only in the caller's
rights — which is one argument here, not a second implementation.

**Field-level access rights are a real thing here.** A form can mark individual
fields as restricted; those are replaced with a refusal string rather than
omitted, so the interface shows that something exists and is not for you.
"""

from __future__ import annotations

import datetime
import logging

from archihub.api.resources.access import may_read_field, withheld_paths
from archihub.api.resources.validation import get_value_by_path, remove_value_by_path
from archihub.core.i18n import gettext as _

logger = logging.getLogger(__name__)

COLLECTION = "resources"

#: Field kinds that never appear in the rendered list: files have their own
#: panel; separators and groups are layout.
SKIPPED_TYPES = ("file", "separator", "group")

#: Shown in place of a field the caller may not read.
MSG_RESTRICTED = "You don't have the required authorization"


def _mongo():
    from archihub.infra.mongo import get_mongo

    return get_mongo()


def _object_id(value):
    from bson.objectid import ObjectId

    try:
        return ObjectId(value)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# The whole detail document
# ---------------------------------------------------------------------------


def describe(resource: dict, user: str | None, *, public: bool = False) -> dict:
    """Annotate a resource for display. Mutates and returns it."""
    resource["icon"] = _icon_of(resource.get("post_type"))
    resource["parents"] = describe_parents(resource.get("parents") or [])
    resource["children"] = child_types(str(resource.get("_id") or resource.get("id") or ""))

    files_obj = resource.get("filesObj")
    if files_obj is not None:
        if files_obj:
            resource["children"] = [
                {
                    "post_type": "files",
                    "name": _("Asociated files"),
                    "icon": "archivo",
                    "slug": "files",
                },
                *resource["children"],
            ]
            resource["files"] = len(files_obj)
        else:
            resource["files"] = None

    resource["fields"] = build_fields(resource, user, public=public)
    # The raw block carries what `fields` does: nothing the caller may not read.
    _drop_withheld(resource, user, public=public)
    resource["metadata"] = _dates_as_iso(resource.get("metadata"))
    return resource


def _drop_withheld(resource: dict, user: str | None, *, public: bool) -> None:
    from archihub.api.types.services import get_metadata

    try:
        form = get_metadata(resource.get("post_type") or "")
    except RuntimeError:
        # Without its form there is no telling which fields are restricted.
        resource["metadata"] = {"firstLevel": {"title": _title_of(resource)}}
        return

    for path in withheld_paths(form, user, public=public):
        remove_value_by_path(resource, path)


def _dates_as_iso(value):
    """Every ``datetime`` inside a metadata block as an ISO 8601 string.

    The detail response carries the raw ``metadata`` alongside the rendered
    ``fields``, and the cataloguing form is populated from the raw block, not
    from ``fields``. Both strings parse in a browser, but they do not parse to
    the same instant: ``2025-10-24T05:00:00`` has no offset and is read as LOCAL
    time, while an HTTP date is explicitly UTC. Opening a resource and saving it
    unchanged would therefore shift the stored value by the viewer's offset, and
    for a date recorded at midnight it moves the calendar day.

    Applied to the whole block rather than to the fields a form declares as
    dates, so a date inside a repeater row is covered too.
    """
    if isinstance(value, datetime.datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _dates_as_iso(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_dates_as_iso(v) for v in value]
    return value


def _icon_of(post_type: str | None):
    if not post_type:
        return None
    record = _mongo().get_record("post_types", {"slug": post_type}, fields={"icon": 1})
    return (record or {}).get("icon")


def describe_parents(parents: list) -> list:
    """Name and icon each ancestor, in two queries rather than two per ancestor.

    A dangling ancestor keeps its entry but without a name, so one stale
    reference cannot fail the whole detail response.
    """
    wanted = [p for p in parents if isinstance(p, dict) and p.get("id")]
    if not wanted:
        return []

    object_ids = [oid for oid in (_object_id(p["id"]) for p in wanted) if oid is not None]
    # `list(...)`: this is a cursor and it is read twice below. An unmaterialised
    # cursor is exhausted by the first pass, so the icon lookup receives an empty
    # set and every ancestor comes back with `"icon": None`. The same mistake was
    # live in `records.services.describe_parents`.
    rows = list(
        _mongo().get_all_records(
            COLLECTION,
            {"_id": {"$in": object_ids}},
            fields={"metadata.firstLevel.title": 1, "post_type": 1},
        )
    )
    by_id = {str(row["_id"]): row for row in rows}
    icons = _icons_for({row.get("post_type") for row in rows if row.get("post_type")})

    described = []
    for parent in wanted:
        row = by_id.get(str(parent["id"]))
        entry = dict(parent)
        if row:
            entry["name"] = _title_of(row)
            entry["icon"] = icons.get(row.get("post_type"))
        described.append(entry)

    return described


def _title_of(resource: dict):
    metadata = resource.get("metadata")
    if isinstance(metadata, dict):
        first = metadata.get("firstLevel")
        if isinstance(first, dict):
            return first.get("title")
    return None


def _icons_for(slugs: set) -> dict:
    if not slugs:
        return {}
    rows = _mongo().get_all_records(
        "post_types", {"slug": {"$in": sorted(slugs)}}, fields={"slug": 1, "icon": 1}
    )
    return {row["slug"]: row.get("icon") for row in rows if row.get("slug")}


def child_types(resource_id: str) -> list[dict]:
    """The content types that exist beneath this resource, for its navigation tabs."""
    if not resource_id:
        return []

    from archihub.api.system.services import get_setting_value

    # `tipos_vista_individual` is the operator-configured list of content types
    # that appear as navigation tabs on a detail screen.
    visible = get_setting_value("post_types_settings", "tipos_vista_individual")
    if not visible:
        return []

    mongo = _mongo()
    slugs = mongo.distinct(
        COLLECTION, "post_type", {"parents.id": resource_id, "post_type": {"$in": visible}}
    )
    if not slugs:
        return []

    rows = mongo.get_all_records(
        "post_types", {"slug": {"$in": sorted(slugs)}}, fields={"slug": 1, "name": 1, "icon": 1}
    )
    by_slug = {row["slug"]: row for row in rows if row.get("slug")}

    described = []
    for slug in slugs:
        row = by_slug.get(slug)
        if not row:
            # A type that was deleted while resources still reference it. The
            # original subscripted the lookup directly and raised.
            continue
        described.append(
            {
                "post_type": slug,
                "name": row.get("name"),
                "icon": row.get("icon"),
                "slug": row.get("slug"),
            }
        )
    return described


# ---------------------------------------------------------------------------
# The rendered field list
# ---------------------------------------------------------------------------


def build_fields(resource: dict, user: str | None, *, public: bool = False) -> list[dict]:
    """Every metadata field of the resource's form, resolved for display."""
    from archihub.api.types.services import get_metadata

    try:
        form = get_metadata(resource.get("post_type") or "")
    except RuntimeError:
        logger.warning("Resource %s has no resolvable form", resource.get("_id"))
        return []

    rendered: list[dict] = []
    for field in (form or {}).get("fields") or []:
        if field.get("type") in SKIPPED_TYPES or not field.get("destiny"):
            continue

        if not may_read_field(field, user, public=public):
            rendered.append(
                {"label": field.get("label"), "value": _(MSG_RESTRICTED), "type": "text"}
            )
            continue

        if field.get("type") in RENDERED_KINDS:
            entry = _render(field, resource, user, public=public)
            if entry is not None:
                rendered.append(entry)
        else:
            rendered = _render_plugin_field(resource, field, rendered)

    return rendered


def _render_plugin_field(resource: dict, field: dict, rendered: list[dict]) -> list[dict]:
    """Let a plugin render a field kind it contributed to the forms builder.

    The ``resource_field`` hook receives the resource, the field definition and
    the list built so far, appends its entry and returns the list. A kind no
    plugin handles is left out. A failing plugin costs its own field,
    never the detail screen.
    """
    from archihub.core.hooks import get_hook_handler

    try:
        result = get_hook_handler().call("resource_field", resource, field, rendered)
    except Exception:
        logger.exception("resource_field hook failed for %s", field.get("destiny"))
        return rendered

    return result if isinstance(result, list) else rendered


#: The kinds ``_render`` draws. Any other kind was contributed by a plugin
#: through ``get_fields_types`` and is drawn through ``resource_field``.
RENDERED_KINDS = frozenset(
    {
        "text",
        "text-area",
        "pattern",
        "number",
        "location",
        "simple-date",
        "select",
        "select-multiple2",
        "author",
        "relation",
        "repeater",
    }
)


def _render(
    field: dict, resource: dict, user: str | None, *, public: bool = False
) -> dict | None:
    """One field, or ``None`` when it has no value worth showing."""
    kind = field.get("type")
    label = field.get("label")
    value = get_value_by_path(resource, field["destiny"])

    # Empty means absent or blank. A count of 0 is a value the cataloguer
    # entered, so it is shown like any other number.
    if value is None or value in ("", [], {}):
        return None

    if kind in ("text", "text-area"):
        return {
            "label": label,
            "value": value,
            "type": kind,
            "isTitle": field.get("destiny") == "metadata.firstLevel.title",
        }

    if kind == "pattern":
        return {"label": label, "value": value, "type": "text"}

    if kind == "number":
        return {"label": label, "value": value, "type": "number"}

    if kind == "location":
        return {"label": label, "value": value, "type": "location"}

    if kind == "simple-date":
        if isinstance(value, datetime.datetime):
            value = value.isoformat()
        return {"label": label, "value": value, "type": "simple-date"}

    if kind == "select":
        term = _term_of(value)
        return {"label": label, "value": [term], "type": "select"} if term else None

    if kind == "select-multiple2":
        terms = [
            term
            for term in (_term_of(item.get("id")) for item in value if isinstance(item, dict))
            if term
        ]
        return {"label": label, "value": terms, "type": "select"} if terms else None

    if kind == "author":
        return {"label": label, "value": [_author_name(v) for v in value], "type": "author"}

    if kind == "relation":
        return {"label": label, "value": _relations(value, user, public=public), "type": "relation"}

    if kind == "repeater":
        return {"label": label, "value": _repeater(field, value), "type": "repeater"}

    return None


def _term_of(option_id):
    """The display term of a list option, or ``None``."""
    if not option_id:
        return None
    from archihub.api.lists.services import get_option_by_id

    option = get_option_by_id(option_id)
    return option.get("term") if isinstance(option, dict) else None


def _author_name(value) -> str:
    """``Surname|Given`` or ``Surname, Given`` rendered as a plain name."""
    if not isinstance(value, str):
        return str(value)
    for separator in ("|", ","):
        if separator in value:
            return " ".join(part.strip() for part in value.split(separator) if part.strip())
    return value


def _relations(value, user: str | None, *, public: bool = False) -> list[dict]:
    """Related resources, named, in one query rather than one per relation.

    Only those the caller may be told about, by the rule of the navigation
    tree: a relation does not name a resource its reader could not find.
    """
    from archihub.api.resources.access import navigation_clause, public_filter
    from archihub.api.users.services import has_role

    entries = [v for v in value if isinstance(v, dict) and v.get("id")]
    if not entries:
        return []

    object_ids = [oid for oid in (_object_id(e["id"]) for e in entries) if oid is not None]
    filters: dict = {"_id": {"$in": object_ids}}
    if public or user is None:
        filters.update(public_filter())
    elif clause := navigation_clause(user, has_role(user, "admin")):
        filters["$and"] = [clause]
    rows = _mongo().get_all_records(
        COLLECTION, filters, fields={"metadata.firstLevel.title": 1}
    )
    titles = {str(row["_id"]): _title_of(row) for row in rows}
    icons = _icons_for({e.get("post_type") for e in entries if e.get("post_type")})

    described = []
    for entry in entries:
        # A relation pointing at a deleted resource is dropped rather than raising.
        if str(entry["id"]) not in titles:
            continue
        described.append(
            {
                "id": entry["id"],
                "post_type": entry.get("post_type"),
                "name": titles[str(entry["id"])],
                "icon": icons.get(entry.get("post_type")),
            }
        )
    return described


#: Subfield kinds a repeater renders. Anything else is skipped.
REPEATER_SUBFIELDS = ("text", "text-area", "number", "checkbox", "simple-date")


def _repeater(field: dict, value) -> list[list[dict]]:
    """Each row of a repeater, as a list of rendered subfields.

    Subfield values are read with ``.get``: a row saved before a subfield was
    added to the form is still readable.
    """
    rows = []
    for row in value:
        if not isinstance(row, dict):
            continue

        rendered = []
        for subfield in field.get("subfields") or []:
            kind = subfield.get("type")
            if kind not in REPEATER_SUBFIELDS or not subfield.get("destiny"):
                continue

            item = row.get(subfield["destiny"])
            if item is None:
                continue
            if kind == "simple-date" and isinstance(item, datetime.datetime):
                item = item.strftime("%Y-%m-%d")

            rendered.append({"label": subfield.get("name"), "value": item, "type": kind})

        rows.append(rendered)
    return rows

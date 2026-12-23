"""inventoryMaker — export the catalogue as spreadsheets.

Four exports, all queued: resources (with their files), controlled vocabularies,
metadata standards, and content types. Plus one **unauthenticated** route that
exports a public view's resources synchronously.

THE PUBLIC ROUTE:

**It applies access rights.** The rule is the same one as everywhere else: a
public caller's rights are fixed at "none", and only resources requiring none
are exported.

**Its file is named by a digest of what went into it**, exactly as the
bulk-download archives are, so the name changes when the contents change and a
cached workbook is never stale.

**It cannot be asked for a content type the view does not show**, and the
request is refused outright when ``post_type`` is neither a list nor a string
rather than assumed to be one.
"""

from __future__ import annotations

import logging

from celery import shared_task
from fastapi import Body, Depends
from fastapi.responses import JSONResponse

from archihub.core.i18n import gettext as _
from archihub.core.responses import json_response
from archihub.core.security.jwt import CurrentUser
from archihub.plugins.framework.base import (
    ArchiPlugin,
    BrokerUnavailable,
    object_ids,
    queue,
    require_roles,
    task_result_file,
)
from archihub.plugins.inventoryMaker import export

logger = logging.getLogger(__name__)

SLUG = "inventoryMaker"

TASK_RESOURCES = "inventoryMaker.create_inventory"
TASK_LISTS = "inventoryMaker.create_inventory_lists"
TASK_FORMS = "inventoryMaker.create_inventory_forms"
TASK_TYPES = "inventoryMaker.create_inventory_types"

#: Most resources one inventory holds.
MAX_EXPORT_ROWS = 50000

QUEUED_MESSAGE = (
    "The task was added to the processing queue. You can check your profile when it "
    "has finished and download the inventory."
)


def _mongo():
    from archihub.infra.mongo import get_mongo

    return get_mongo()


class InventoryMaker(ArchiPlugin):
    def add_routes(self) -> None:
        plugin = self

        @self.router.post(
            "/public/downloadInventory",
            responses={
                200: {"description": "The inventory spreadsheet"},
                400: {"description": "Malformed request"},
                404: {"description": "Unknown view"},
            },
        )
        def public_inventory(body: dict = Body(...)):
            """Export a public view's resources. **Unauthenticated.**

            Synchronous, because the caller is a browser waiting on a download
            and there is no profile to collect it from later. The result is
            bounded by the view's own visible content types.
            """
            return _public_inventory(body)

        @self.router.post(
            "/bulk",
            status_code=201,
            responses={201: {"description": "Queued"}, 400: {"description": "Invalid selection"}},
        )
        def create_inventory(
            body: dict = Body(...),
            current_user: CurrentUser = Depends(require_roles("admin", "processing", "editor")),
        ) -> JSONResponse:
            """Queue a resource inventory over a selection."""
            error = plugin.validate_settings_fields(body, "bulk")
            if error:
                return json_response({"msg": error}, 400)

            refusal = _may_export(body, current_user.username)
            if refusal:
                return json_response(*refusal)

            return _queue_export(
                resources_task, TASK_RESOURCES, body, current_user.username
            )

        @self.router.post("/bulk-lists", status_code=201)
        def create_inventory_lists(
            body: dict = Body(...),
            current_user: CurrentUser = Depends(require_roles("admin", "editor")),
        ) -> JSONResponse:
            """Queue an export of one controlled vocabulary."""
            if not body.get("parent"):
                return json_response({"msg": _("You must specify a {field}", field="list")}, 400)
            return _queue_export(lists_task, TASK_LISTS, body, current_user.username)

        @self.router.post("/bulk-forms", status_code=201)
        def create_inventory_forms(
            body: dict = Body(...),
            current_user: CurrentUser = Depends(require_roles("admin", "editor")),
        ) -> JSONResponse:
            """Queue an export of one metadata standard."""
            if not body.get("parent"):
                return json_response(
                    {"msg": _("You must specify a {field}", field="form")}, 400
                )
            return _queue_export(forms_task, TASK_FORMS, body, current_user.username)

        @self.router.post("/bulk-types", status_code=201)
        def create_inventory_types(
            body: dict = Body(...),
            current_user: CurrentUser = Depends(require_roles("admin", "editor")),
        ) -> JSONResponse:
            """Queue an export of every content type."""
            return _queue_export(types_task, TASK_TYPES, body, current_user.username)

        @self.router.get(
            "/filedownload/{task_id}",
            responses={200: {"description": "The generated spreadsheet"}},
        )
        def file_download(
            task_id: str,
            current_user: CurrentUser = Depends(require_roles("admin", "processing", "editor")),
        ):
            """Download a completed inventory."""
            from archihub.api.users.services import has_role
            from archihub.core.responses import file_response

            result, status_code = task_result_file(
                task_id, current_user.username, is_admin=has_role(current_user.username, "admin")
            )
            if status_code != 200:
                return json_response(result, status_code)
            return file_response(result, download_name=result.name, as_attachment=True)


def _queue_export(task, task_name: str, body: dict, user: str) -> JSONResponse:
    try:
        queue(task, task_name, user, "file_download", body, user)
    except BrokerUnavailable:
        return json_response({"msg": _("The task queue is unavailable")}, 503)
    return json_response({"msg": _(QUEUED_MESSAGE)}, 201)


def _may_export(body: dict, user: str) -> tuple[dict, int] | None:
    """Whether this caller may inventory these content types and this branch.

    Both are real checks: the content types, and the effective access right of
    the requested ``parent``.
    """
    from archihub.api.resources.access import may_view_resource
    from archihub.api.resources.services import can_view_type
    from archihub.api.users.services import has_role
    from archihub.core.security.jwt import ROLE_FAILURE_STATUS

    post_types = body.get("post_type") or []
    parent = body.get("parent")
    parent_id = parent.get("id") if isinstance(parent, dict) else parent
    if not isinstance(post_types, list) or not all(isinstance(p, str) for p in post_types):
        return {"msg": _("No content type was specified")}, 400
    if parent_id is not None and not isinstance(parent_id, str):
        return {"msg": _("Resource does not exist")}, 404

    is_admin = has_role(user, "admin")

    # `can_view_type` rather than a fourth copy of "read viewRoles, admin
    # bypasses". It is the same rule the catalogue listing and the resource
    # detail route apply, so an export cannot drift into being more permissive
    # than the screen the operator exported from.
    for slug in post_types:
        if not can_view_type(user, slug):
            return {"msg": _("You do not have sufficient permissions")}, ROLE_FAILURE_STATUS

    status = body.get("status", "published")
    if status == "deleted":
        return {"msg": _("You do not have sufficient permissions")}, ROLE_FAILURE_STATUS

    if parent_id:
        try:
            parent_oid = object_ids([parent_id], "parent")[0]
        except Exception:
            return {"msg": _("Resource does not exist")}, 404
        resource = _mongo().get_record(
            "resources", {"_id": parent_oid}, fields={"accessRights": 1, "parents": 1}
        )
        if not resource:
            return {"msg": _("Resource does not exist")}, 404
        if not may_view_resource(user, resource, is_admin):
            return {"msg": _("You do not have sufficient permissions")}, ROLE_FAILURE_STATUS

    return None


# ---------------------------------------------------------------------------
# The public export
# ---------------------------------------------------------------------------


def _public_inventory(body: dict):
    """Generate (or reuse) a public view's inventory and serve it."""
    import hashlib
    import json

    from archihub.core import files as filestore
    from archihub.core.responses import file_response
    from archihub.core.settings import get_settings

    view_slug = body.get("view")
    if not isinstance(view_slug, str) or not view_slug:
        return json_response({"msg": _("You must specify a {field}", field="view")}, 400)

    requested = body.get("post_type")
    if requested is None:
        return json_response({"msg": _("No content type was specified")}, 400)

    view = _mongo().get_record("views", {"slug": view_slug})
    if not view:
        return json_response({"msg": _("Unknown view")}, 404)

    visible = view.get("visible") or []

    if requested == "*":
        post_types = list(visible)
    elif isinstance(requested, str):
        post_types = [requested]
    elif isinstance(requested, list) and all(isinstance(p, str) for p in requested):
        post_types = list(requested)
    else:
        # Only a string or a list of strings reaches the filter.
        return json_response({"msg": _("No content type was specified")}, 400)

    for post_type in post_types:
        if post_type not in visible:
            # Not a permission failure: this route is unauthenticated, so a
            # credential would change nothing. The request named a content type this
            # view does not publish - a bad request, like its two neighbours.
            return json_response({"msg": _("The content type is required")}, 400)

    if not post_types:
        return json_response({"msg": _("No content type was specified")}, 400)

    from archihub.api.resources import access
    from archihub.api.resources.services import can_view_type

    # THE PUBLIC RULE: the authenticated rule with the caller holding nothing -
    # no content type behind viewRoles, no effective access right.
    if not all(can_view_type(None, post_type) for post_type in post_types):
        return json_response({"msg": _("The content type is required")}, 400)

    base: dict = {"post_type": {"$in": post_types}}
    if view.get("root") and view.get("parent"):
        base["parents.id"] = str(view["parent"])
    filters, _error = access.build_listing_filters(
        base, username=None, is_admin=False, is_publisher=False, status="published"
    )

    rows, _files = _resource_rows(filters, None)
    if not rows:
        return json_response({"msg": _("No resources matched the filters")}, 404)

    directory = filestore.resolve_within(get_settings().web_files_path, "inventoryMaker")
    directory.mkdir(parents=True, exist_ok=True)

    # A digest of what went in, so a later catalogue change produces a different
    # name rather than being masked by the cached file.
    digest = hashlib.sha256()
    digest.update(view_slug.encode())
    for post_type in sorted(post_types):
        digest.update(post_type.encode())
    for row in rows:
        digest.update(json.dumps(row, default=str, sort_keys=True).encode())
    name = f"public_{digest.hexdigest()[:32]}"

    target = directory / f"{name}.xlsx"
    if not target.is_file():
        export.write_workbook(directory, {"Recursos": rows}, name=name)

    return file_response(target, download_name=f"{view_slug}.xlsx", as_attachment=True)


def _resource_rows(filters: dict, user: str | None) -> tuple[list[dict], list[dict]]:
    """Resource rows for a filter, plus the file rows for the same resources.

    ``user`` is who the export is for; ``None`` is a public export. A field the
    form restricts to rights the caller does not hold is not a column, and a
    file they may not open is not a row. A public export has no file rows.
    """
    from archihub.api.records.access import RULE_FIELDS, visible_records
    from archihub.api.resources.access import may_read_field
    from archihub.api.users.services import has_role

    resources = list(_mongo().get_all_records("resources", filters, limit=MAX_EXPORT_ROWS))
    if not resources:
        return [], []
    if len(resources) == MAX_EXPORT_ROWS:
        logger.warning("Inventory export stopped at %d resources", MAX_EXPORT_ROWS)

    post_types = sorted({r.get("post_type") for r in resources if r.get("post_type")})
    fields = [
        field for field in export.metadata_fields(post_types)
        if may_read_field(field, user, public=user is None)
    ]
    terms = export.option_term_lookup()

    rows = [export.header_row(fields)]
    resource_ids = []
    for resource in resources:
        rows.append(export.resource_row(resource, fields, terms))
        resource_ids.append(str(resource["_id"]))

    if user is None:
        return rows, []

    records = list(
        _mongo().get_all_records(
            "records",
            {"parent.id": {"$in": resource_ids}},
            fields={
                **RULE_FIELDS, "_id": 1, "name": 1, "displayName": 1, "mime": 1, "size": 1,
            },
        )
    )
    records = visible_records(user, records, has_role(user, "admin"))
    return rows, [export.record_row(record) for record in records]


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------


@shared_task(ignore_result=False, name=TASK_RESOURCES)
def resources_task(body: dict, user: str) -> str:
    """Export the resources a selection matches, with their files."""
    filters = _selection_filters(body, user)
    rows, records = _resource_rows(filters, user)
    if not rows:
        raise ValueError("No resources matched the filters")

    directory = export.user_export_directory(user)
    filename = export.write_workbook(directory, {"Recursos": rows, "Archivos": records})
    return f"/{user}/inventoryMaker/{filename}"


@shared_task(ignore_result=False, name=TASK_LISTS)
def lists_task(body: dict, user: str) -> str:
    """Export one controlled vocabulary and its terms."""
    list_ids = object_ids([body.get("parent")], "parent")
    lists = list(_mongo().get_all_records("lists", {"_id": {"$in": list_ids}}))

    rows = [{"id": "id", "name": "name", "description": "description", "options": "options"}]
    terms = export.option_term_lookup()

    for entry in lists:
        option_ids = [str(o) for o in entry.get("options") or []]
        resolved = terms(option_ids)
        rows.append(
            {
                "id": str(entry["_id"]),
                "name": entry.get("name"),
                "description": entry.get("description"),
                # In the list's own order, which is the one a re-import writes.
                "options": ", ".join(resolved[o] for o in option_ids if resolved.get(o)),
            }
        )

    directory = export.user_export_directory(user)
    filename = export.write_workbook(directory, {"Listado": rows})
    return f"/{user}/inventoryMaker/{filename}"


@shared_task(ignore_result=False, name=TASK_FORMS)
def forms_task(body: dict, user: str) -> str:
    """Export one metadata standard and its fields."""
    import json

    forms = list(_mongo().get_all_records("forms", {"slug": str(body.get("parent"))}))

    form_rows = [{"id": "id", "name": "name", "slug": "slug", "description": "description"}]
    field_rows: list[dict] = []

    for form in forms:
        form_rows.append(
            {
                "id": str(form["_id"]),
                "name": form.get("name"),
                "description": form.get("description"),
                "slug": form.get("slug"),
            }
        )
        for field in form.get("fields") or []:
            field_rows.append(
                {
                    "label": field.get("label"),
                    "type": field.get("type"),
                    "destiny": field.get("destiny"),
                    "required": field.get("required"),
                    "instructions": field.get("instructions", ""),
                    # The whole field, so a re-import loses nothing.
                    "definition": json.dumps(field, default=str, ensure_ascii=False),
                }
            )

    directory = export.user_export_directory(user)
    filename = export.write_workbook(directory, {"Estandar": form_rows, "Campos": field_rows})
    return f"/{user}/inventoryMaker/{filename}"


@shared_task(ignore_result=False, name=TASK_TYPES)
def types_task(body: dict, user: str) -> str:
    """Export every content type's definition."""
    columns = (
        "id",
        "name",
        "slug",
        "description",
        "metadata",
        "icon",
        "hierarchical",
        "parentType",
        "editRoles",
        "viewRoles",
    )

    rows = [{column: column for column in columns}]
    for post_type in _mongo().get_all_records("post_types"):
        row = {"id": str(post_type.get("_id"))}
        # `.get`, not `[...]`: a content type created before one of these
        # fields existed must not fail the export.
        row.update({column: post_type.get(column) for column in columns[1:]})
        rows.append(row)

    directory = export.user_export_directory(user)
    filename = export.write_workbook(directory, {"Tipo": rows})
    return f"/{user}/inventoryMaker/{filename}"


def _selection_filters(body: dict, user: str) -> dict:
    """The resource filter for an authenticated export.

    The catalogue listing's own rule (``access.build_listing_filters``): the
    effective access rights the caller holds, and whose drafts they may see.
    """
    from archihub.api.resources import access
    from archihub.api.resources.services import can_view_type
    from archihub.api.users.services import has_role

    post_types = body.get("post_type") or []
    base: dict = {"post_type": {"$in": post_types}}

    parent = body.get("parent")
    parent_id = parent.get("id") if isinstance(parent, dict) else parent

    if parent_id:
        base["parents.id"] = str(parent_id)
        object_id = object_ids([parent_id], "parent")[0]
        found = _mongo().get_record("resources", {"_id": object_id}, fields={"post_type": 1})
        # The branch's own resource goes in whatever its type, so its type is
        # one the caller has to be able to see as well.
        if found and can_view_type(user, found.get("post_type")):
            base = {"$or": [base, {"_id": object_id}]}

    status = "draft" if body.get("status", "published") == "draft" else "published"
    filters, error = access.build_listing_filters(
        base,
        username=user,
        is_admin=has_role(user, "admin"),
        is_publisher=has_role(user, "publisher"),
        status=status,
    )
    if error:
        raise PermissionError(error)
    return filters


plugin_info = {
    "name": "Exportar inventarios",
    "description": (
        "Plugin para exportar inventarios de los recursos y del contenido del gestor documental."
    ),
    "version": "0.2",
    "author": "Néstor Andrés Peña",
    "type": ["bulk"],
    "settings": {
        "settings_bulk": [
            {
                "type": "instructions",
                "title": "Instrucciones",
                "text": (
                    "Este plugin permite generar inventarios en archivo excel del contenido del "
                    "gestor documental. Para ello, puede especificar el tipo de contenido sobre "
                    "el cual quiere generar el inventario y los filtros que desea aplicar. El "
                    "archivo se encontrará en su perfil para su descarga una vez se haya "
                    "terminado de generar. Es importante notar que el proceso de generación de "
                    "inventarios puede tardar varios minutos, dependiendo de la cantidad de "
                    "recursos que se encuentren en el gestor documental."
                ),
            }
        ],
        "settings_lunch": [],
    },
}


def build() -> InventoryMaker:
    return InventoryMaker(SLUG, plugin_info, module_file=__file__)

"""The bulk importer's parent lookup.

A row may name the resource it is filed under. The lookup must apply the same
visibility rule as the rest of the archive: a parent the importing user may not
see is reported as unresolved, never used.
"""

from __future__ import annotations

import pytest

massive = pytest.importorskip("archihub.plugins.massiveUpdater")

PARENT_ID = "507f1f77bcf86cd799439011"


class _Mongo:
    def __init__(self, resource):
        self.resource = resource

    def get_record(self, collection, filters=None, fields=None):
        return self.resource


@pytest.fixture
def world(monkeypatch):
    """A reserved parent, and a user holding the rights listed in ``state``."""
    from bson.objectid import ObjectId

    import archihub.api.resources.access as access
    import archihub.api.users.services as users

    state = {"rights": [], "admin": False}
    resource = {"_id": ObjectId(PARENT_ID), "post_type": "fondo", "accessRights": "internal"}
    monkeypatch.setattr(massive, "_mongo", lambda: _Mongo(resource))
    monkeypatch.setattr(access, "user_access_rights", lambda username: state["rights"])
    monkeypatch.setattr(access, "effective_access_right", lambda r: r.get("accessRights"))
    monkeypatch.setattr(users, "has_role", lambda username, role: role == "admin" and state["admin"])
    return state


def test_a_parent_the_user_may_not_see_is_unresolved(world):
    assert massive._resolve_parent({"parent": PARENT_ID}, "alice") is massive._UNRESOLVED


def test_a_parent_the_user_holds_the_right_to_is_resolved(world):
    world["rights"] = ["internal"]
    assert massive._resolve_parent({"parent": PARENT_ID}, "alice") == {
        "id": PARENT_ID,
        "post_type": "fondo",
    }


def test_an_admin_resolves_any_parent(world):
    world["admin"] = True
    assert massive._resolve_parent({"parent": PARENT_ID}, "root")["id"] == PARENT_ID


def test_a_row_without_a_parent_names_none(world):
    assert massive._resolve_parent({"title": "x"}, "alice") is None


# ---------------------------------------------------------------------------
# Updating an existing resource
# ---------------------------------------------------------------------------


def test_a_row_keeps_every_field_it_does_not_name():
    existing = {
        "post_type": "fondo",
        "status": "published",
        "metadata": {"firstLevel": {"title": "R", "description": "keep me"}},
        "accessRights": "secret",
        "parent": [{"id": PARENT_ID, "post_type": "fondo"}],
        "ident": "F-1",
    }

    body = massive._merged_body(existing, {"metadata": {"firstLevel": {"title": "R2"}}})

    assert body["metadata"] == {"firstLevel": {"title": "R2", "description": "keep me"}}
    assert body["accessRights"] == "secret"
    assert body["parent"] == existing["parent"]
    assert body["ident"] == "F-1"


def test_a_resource_row_goes_through_the_edit_route(monkeypatch):
    """So the importing user needs the same rights a user edit needs."""
    import pandas as pd
    from bson.objectid import ObjectId

    import archihub.api.resources.write as write
    import archihub.api.types.services as types_services

    stored = {"_id": ObjectId(PARENT_ID), "post_type": "fondo", "status": "published",
              "metadata": {"firstLevel": {"title": "R"}}}
    monkeypatch.setattr(massive, "_mongo", lambda: _Mongo(stored))
    monkeypatch.setattr(types_services, "get_metadata", lambda slug: {"fields": [
        {"destiny": "metadata.firstLevel.title", "type": "text"},
    ]})
    calls = []

    def refuse(resource_id, body, user):
        calls.append((resource_id, user))
        return {"msg": "denied"}, 403

    monkeypatch.setattr(write, "update", refuse)

    frame = pd.DataFrame([{"id": PARENT_ID, "metadata.firstLevel.title": "R2"}])
    applied, errors = [], []
    massive._import_resources(frame, "processor", False, applied, errors)

    assert calls == [(PARENT_ID, "processor")]
    assert applied == [] and errors[0]["error"] == "denied"


@pytest.mark.parametrize("sheet", ["Tipo", "Estandar", "Listado"])
def test_a_definition_sheet_needs_its_permission(monkeypatch, sheet):
    import pandas as pd

    import archihub.api.users.services as users

    class Workbook:
        sheet_names = [sheet]

    monkeypatch.setattr(pd, "ExcelFile", lambda path: Workbook())
    monkeypatch.setattr(massive, "_rows", lambda *a, **k: pd.DataFrame([{}]))
    monkeypatch.setattr(users, "has_permission", lambda user, point: False)

    with pytest.raises(massive.ImportRefused):
        massive._import_workbook("x.xlsx", "processor", False, [], [])


def test_an_unknown_type_slug_is_created_not_updated(monkeypatch):
    import pandas as pd

    import archihub.api.types.services as types_services
    import archihub.api.users.services as users

    calls = []
    monkeypatch.setattr(types_services, "get_by_slug", lambda slug: ({"msg": "nope"}, 404))
    monkeypatch.setattr(
        types_services, "create", lambda body, user: calls.append("create") or ({}, 201)
    )
    monkeypatch.setattr(
        types_services, "update_by_slug", lambda *a: calls.append("update") or ({}, 200)
    )
    monkeypatch.setattr(users, "has_permission", lambda user, point: True)

    applied, errors = [], []
    frame = pd.DataFrame([{"slug": "new-type", "name": "New"}])
    massive._import_types(frame, "admin", applied, errors)

    assert calls == ["create"] and errors == []


def test_a_form_field_keeps_its_full_definition():
    import json

    import pandas as pd

    field = {"destiny": "metadata.x", "type": "select", "list": "abc", "conditionals": [{"a": 1}]}
    row = pd.Series({"label": "X", "type": "select", "destiny": "metadata.x",
                     "definition": json.dumps(field)})

    assert massive._form_field(row) == field


def test_the_report_explains_a_refusal_and_hides_an_unexpected_error(monkeypatch):
    """Both in the language of the instance."""
    monkeypatch.setattr("archihub.core.i18n.get_locale", lambda: "es_ES")

    with pytest.raises(massive.ImportRefused) as refused:
        massive._parse_date("ayer")

    assert massive._reason(refused.value) == "ayer no es una fecha"
    assert massive._reason(KeyError("/srv/secret")) == "No se pudo procesar la fila"


def test_the_report_has_spanish_headers_and_spreadsheet_row_numbers(monkeypatch):
    monkeypatch.setattr("archihub.core.i18n.get_locale", lambda: "es_ES")

    assert massive._report_row({"index": 1, "id": "x", "error": "e"}) == {
        "Fila": 3, "Identificador": "x", "Error": "e",
    }
    assert massive._report_row({"index": "-", "id": "x"})["Fila"] == "-"


# ---------------------------------------------------------------------------
# Reading back what the inventory export wrote
# ---------------------------------------------------------------------------


def _round_trip(tmp_path, sheet: str, rows: list[dict]):
    """``rows`` written by the exporter and read by the importer."""
    import pandas as pd

    from archihub.plugins.inventoryMaker import export

    name = export.write_workbook(tmp_path, {sheet: rows})
    with pd.ExcelFile(tmp_path / name) as workbook:
        return massive._rows(workbook, sheet)


@pytest.mark.parametrize("text", ["-3 °C", "=1+1", "'quoted'", "NA", "None", "null", "1950"])
def test_a_text_comes_back_as_it_was_exported(tmp_path, text):
    frame = _round_trip(tmp_path, "Recursos", [{"Título": "metadata.t"}, {"Título": text}])
    assert [massive._cell(row, "metadata.t") for _, row in frame.iterrows()] == [text]


def test_a_text_the_spreadsheet_cut_is_not_written_back(tmp_path):
    frame = _round_trip(tmp_path, "Recursos", [{"T": "metadata.t"}, {"T": "a" * 40000}])
    errors = []
    fields = [{"destiny": "metadata.t", "type": "text"}]
    for index, row in frame.iterrows():
        update = massive._resource_update(row, fields, "fondo", True, errors, index)
        assert "metadata" not in update
    assert len(errors) == 1


def test_a_column_named_twice_is_refused(tmp_path):
    with pytest.raises(massive.ImportRefused):
        _round_trip(tmp_path, "Recursos", [{"A": "metadata.t", "B": "metadata.t"}, {"A": "x"}])


def test_two_fields_with_one_label_keep_their_own_values(tmp_path, monkeypatch):
    from bson.objectid import ObjectId

    import archihub.api.types.services as types_services
    from archihub.plugins.inventoryMaker import export

    monkeypatch.setattr(types_services, "get_by_slug", lambda slug: {"metadata": {"fields": [
        {"label": "Fecha", "destiny": "metadata.a", "type": "text"},
        {"label": "Fecha", "destiny": "metadata.b", "type": "text"},
        {"label": "id", "destiny": "metadata.c", "type": "text"},
        {"destiny": "metadata.d", "type": "text"},
    ]}})
    fields = export.metadata_fields(["fondo"])
    resource = {"_id": ObjectId(PARENT_ID), "metadata": {"a": "1", "b": "2", "c": "3", "d": "4"}}
    frame = _round_trip(
        tmp_path, "Recursos",
        [export.header_row(fields), export.resource_row(resource, fields, lambda ids: {})],
    )
    row = frame.iloc[0]
    assert [str(massive._cell(row, f"metadata.{k}")) for k in "abcd"] == ["1", "2", "3", "4"]
    assert massive._cell(row, "id") == PARENT_ID


# ---------------------------------------------------------------------------
# Vocabularies, content types and forms
# ---------------------------------------------------------------------------


@pytest.fixture
def vocabulary(monkeypatch):
    """A stored list, and the update and create bodies it receives."""
    import archihub.api.lists.services as lists_services

    listing = {"name": "Lugares", "options": [
        {"id": "o1", "term": "Bogotá, D.C."}, {"id": "o2", "term": "Cali"},
        {"id": "o3", "term": "Cali"},
    ]}
    bodies = []
    monkeypatch.setattr(lists_services, "get_by_id", lambda list_id: (listing, 200))
    monkeypatch.setattr(
        lists_services, "update_by_id", lambda i, body, user: (bodies.append(body), ({}, 200))[1]
    )
    monkeypatch.setattr(
        lists_services, "create", lambda body, user: (bodies.append(body), ({}, 201))[1]
    )
    return bodies


def _import(importer, row: dict, *extra):
    import pandas as pd

    applied, errors = [], []
    importer(pd.DataFrame([row]), *extra, "u", applied, errors)
    return errors


def test_updating_a_list_keeps_the_options_resources_point_to(vocabulary):
    _import(massive._import_lists, {"id": PARENT_ID, "options": "Cali, Bogotá, D.C., Cali, Tunja"})
    assert vocabulary[0]["options"] == [
        {"term": "Cali", "id": "o2"}, {"term": "Bogotá, D.C.", "id": "o1"},
        {"term": "Cali", "id": "o3"}, {"term": "Tunja"},
    ]


def test_an_empty_options_cell_does_not_empty_the_list(vocabulary):
    _import(massive._import_lists, {"id": PARENT_ID, "name": "Lugares", "options": None})
    assert "options" not in vocabulary[0]


def test_a_new_list_takes_every_term(vocabulary):
    _import(massive._import_lists, {"name": "Colores", "options": "rojo, verde"})
    assert vocabulary[0]["options"] == [{"term": "rojo"}, {"term": "verde"}]


def test_a_term_with_a_comma_is_one_term(vocabulary):
    field = {"list": "x"}
    assert massive._resolve_options(field, "Bogotá, D.C.", [], 0) == ["o1"]
    assert massive._resolve_options(field, "Bogotá, D.C., Cali", [], 0) == ["o1", "o3"]


@pytest.fixture
def content_type(monkeypatch):
    import archihub.api.types.services as types_services

    bodies = []
    monkeypatch.setattr(types_services, "get_by_slug", lambda slug: {"slug": slug})
    monkeypatch.setattr(
        types_services, "update_by_slug",
        lambda slug, body, user: (bodies.append(body), ({}, 200))[1],
    )
    return bodies


def test_updating_a_type_writes_only_what_the_row_fills_in(content_type):
    _import(massive._import_types, {"slug": "fondo", "name": "Fondo", "viewRoles": None})
    assert content_type == [{"name": "Fondo"}]


@pytest.mark.parametrize("cell", ["['admin'", "admin", "{'a': 1}"])
def test_roles_that_cannot_be_read_do_not_open_the_type(content_type, cell):
    errors = _import(massive._import_types, {"slug": "fondo", "viewRoles": cell})
    assert content_type == [] and len(errors) == 1


@pytest.mark.parametrize("cell", ["['admin', \"o'brien\"]", '["admin", "o\'brien"]'])
def test_a_list_cell_is_read_as_json_or_as_exported(cell):
    assert massive._json_list(cell) == ["admin", "o'brien"]


def test_updating_a_form_keeps_its_name_and_skips_blank_field_rows(monkeypatch):
    import pandas as pd

    import archihub.api.forms.services as forms_services

    bodies = []
    monkeypatch.setattr(massive, "_mongo", lambda: _Mongo({"slug": "f"}))
    monkeypatch.setattr(
        forms_services, "update_by_slug",
        lambda slug, body, user: (bodies.append(body), ({}, 200))[1],
    )
    fields = pd.DataFrame([{"label": "T", "destiny": "metadata.t", "type": "text"}, {"label": None}])
    _import(massive._import_forms, {"slug": "f", "name": None}, fields)
    assert "name" not in bodies[0] and len(bodies[0]["fields"]) == 1


def test_a_refusal_of_the_service_is_explained_in_the_report():
    from archihub.core.errors import ValidationError

    assert massive._reason(ValidationError("the form needs a title")) == "the form needs a title"


def test_whoever_may_import_may_download_the_report():
    """The task itself only answers to its owner, or to an administrator."""
    import inspect

    source = inspect.getsource(massive.MassiveUpdater.add_routes)
    assert source.count('require_roles("admin", "processing", "editor")') == 2

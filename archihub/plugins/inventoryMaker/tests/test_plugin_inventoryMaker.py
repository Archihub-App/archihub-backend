"""Who an inventory export is for decides what goes in it."""

from __future__ import annotations

import pytest
from bson.objectid import ObjectId

from archihub.plugins import inventoryMaker
from archihub.plugins.inventoryMaker import export

PARENT_ID = "6a70b833497d4440325c94b1"


class FakeMongo:
    def __init__(self, resources=None, records=None):
        self.resources = resources or []
        self.records = records or []
        self.queries: list[tuple[str, dict, int]] = []

    def get_record(self, collection, filters, fields=None):
        for row in self.resources:
            if row["_id"] == filters.get("_id"):
                return dict(row)
        return None

    def get_all_records(self, collection, filters=None, sort=None, limit=0, skip=0, fields=None):
        self.queries.append((collection, filters, limit))
        return [dict(r) for r in (self.resources if collection == "resources" else self.records)]


def _stub_roles(monkeypatch, roles: set[str]):
    monkeypatch.setattr(
        "archihub.api.users.services.has_role", lambda user, role: role in roles
    )


def test_an_authenticated_export_applies_the_listing_access_rule(monkeypatch):
    _stub_roles(monkeypatch, set())
    monkeypatch.setattr(
        "archihub.api.resources.access.access_rights_clause", lambda user: {"rights": user}
    )
    monkeypatch.setattr(
        "archihub.api.resources.access.may_see_all_drafts", lambda *a: False
    )

    filters = inventoryMaker._selection_filters({"post_type": ["fondo"]}, "alice")
    assert filters["$and"] == [{"rights": "alice"}]

    drafts = inventoryMaker._selection_filters({"post_type": ["fondo"], "status": "draft"}, "alice")
    assert all(branch["createdBy"] == "alice" for branch in drafts["$or"])


def test_exporting_under_a_parent_checks_that_parent(monkeypatch):
    """The parent's effective right is read from the parent document."""
    _stub_roles(monkeypatch, set())
    monkeypatch.setattr(inventoryMaker, "_mongo", lambda: FakeMongo(
        resources=[{"_id": ObjectId(PARENT_ID), "accessRights": "reserved"}]
    ))
    monkeypatch.setattr(
        "archihub.api.resources.access.may_view_resource",
        lambda user, resource, is_admin: resource.get("accessRights") is None,
    )

    refusal = inventoryMaker._may_export({"post_type": [], "parent": {"id": PARENT_ID}}, "alice")

    assert refusal is not None and refusal[1] == 403


def test_a_restricted_field_is_not_a_column_of_a_public_export(monkeypatch):
    fake = FakeMongo(resources=[{
        "_id": ObjectId(PARENT_ID),
        "post_type": "fondo",
        "metadata": {"title": "Visible", "secret": "Withheld"},
    }])
    monkeypatch.setattr(inventoryMaker, "_mongo", lambda: fake)
    monkeypatch.setattr(export, "metadata_fields", lambda post_types: [
        {"destiny": "metadata.title", "label": "Title", "type": "text"},
        {"destiny": "metadata.secret", "label": "Secret", "type": "text", "accessRights": ["r"]},
    ])
    monkeypatch.setattr(export, "option_term_lookup", lambda: (lambda ids: {}))

    rows, _records = inventoryMaker._resource_rows({}, None)

    assert "Secret" not in rows[1]
    assert rows[1]["Title"] == "Visible"
    assert fake.queries[0][2] == inventoryMaker.MAX_EXPORT_ROWS


def test_a_spreadsheet_never_carries_a_live_formula(tmp_path):
    import pandas as pd

    name = export.write_workbook(
        tmp_path, {"Recursos": [{"title": '=HYPERLINK("https://example.org","x")', "n": 3}]}
    )

    cell = pd.read_excel(tmp_path / name, sheet_name="Recursos")["title"][0]
    assert cell.startswith("'=")
    assert export.neutralise_formula("plain") == "plain"
    assert export.neutralise_formula(-3) == -3



@pytest.mark.parametrize("body", [{"post_type": 5}, {"post_type": "abc"}, {"parent": 7}])
def test_a_malformed_selection_is_refused_not_a_500(monkeypatch, body):
    _stub_roles(monkeypatch, set())

    refusal = inventoryMaker._may_export(body, "alice")

    assert refusal is not None and refusal[1] in (400, 404)


def test_the_files_sheet_leaves_out_what_the_user_may_not_open(monkeypatch):
    _stub_roles(monkeypatch, set())
    resource = {"_id": ObjectId(PARENT_ID), "post_type": "fondo"}
    parent = [{"id": PARENT_ID}]
    records = [
        {"_id": "r1", "name": "open.pdf", "parent": parent},
        {"_id": "r2", "name": "reserved.pdf", "parent": parent, "accessRights": "reserved"},
    ]
    fake = FakeMongo(resources=[resource], records=records)
    monkeypatch.setattr(inventoryMaker, "_mongo", lambda: fake)
    monkeypatch.setattr("archihub.api.records.access._mongo", lambda: fake)
    monkeypatch.setattr("archihub.api.records.access.user_access_rights", lambda user: [])
    monkeypatch.setattr(export, "metadata_fields", lambda post_types: [])

    _rows, files = inventoryMaker._resource_rows({}, "alice")
    assert [row["name"] for row in files] == ["open.pdf"]

    _rows, files = inventoryMaker._resource_rows({}, None)
    assert files == []


@pytest.mark.parametrize("may_see_type", [True, False])
def test_the_branch_itself_goes_in_only_if_its_type_is_visible(monkeypatch, may_see_type):
    _stub_roles(monkeypatch, {"admin"})
    monkeypatch.setattr(inventoryMaker, "_mongo", lambda: FakeMongo(
        resources=[{"_id": ObjectId(PARENT_ID), "post_type": "reservado"}]
    ))
    monkeypatch.setattr(
        "archihub.api.resources.services.can_view_type", lambda user, slug: may_see_type
    )
    filters = inventoryMaker._selection_filters(
        {"post_type": ["serie"], "parent": PARENT_ID}, "alice"
    )
    branch = {"post_type": {"$in": ["serie"]}, "parents.id": PARENT_ID}
    if may_see_type:
        assert filters["$or"] == [branch, {"_id": ObjectId(PARENT_ID)}]
    else:
        assert "$or" not in filters and branch.items() <= filters.items()


def test_an_edited_catalogue_is_not_served_from_the_previous_workbook(monkeypatch, tmp_path):
    from types import SimpleNamespace

    rows = [{"id": "id", "T": "metadata.t"}, {"id": PARENT_ID, "T": "one"}]
    view = {"slug": "v", "visible": ["fondo"]}
    monkeypatch.setattr(
        inventoryMaker, "_mongo", lambda: SimpleNamespace(get_record=lambda *a, **k: view)
    )
    monkeypatch.setattr("archihub.api.resources.services.can_view_type", lambda *a: True)
    monkeypatch.setattr(
        "archihub.api.resources.access.build_listing_filters", lambda *a, **k: ({}, None)
    )
    monkeypatch.setattr(inventoryMaker, "_resource_rows", lambda *a: (rows, []))
    monkeypatch.setattr(
        "archihub.core.settings.get_settings", lambda: SimpleNamespace(web_files_path=tmp_path)
    )

    def served():
        return inventoryMaker._public_inventory({"view": "v", "post_type": "*"}).path

    first = served()
    assert served() == first
    rows[1]["T"] = "two"
    assert served() != first


def test_a_list_is_exported_in_its_own_order(monkeypatch, tmp_path):
    entry = {"_id": ObjectId(PARENT_ID), "name": "L", "options": ["b", "a"]}
    written = {}
    monkeypatch.setattr(inventoryMaker, "_mongo", lambda: FakeMongo(records=[entry]))
    monkeypatch.setattr(export, "option_term_lookup", lambda: lambda ids: {"a": "Alfa", "b": "Zeta"})
    monkeypatch.setattr(export, "user_export_directory", lambda user: tmp_path)
    monkeypatch.setattr(
        export, "write_workbook", lambda directory, sheets: written.update(sheets) or "x.xlsx"
    )
    inventoryMaker.lists_task({"parent": PARENT_ID}, "alice")
    assert written["Listado"][1]["options"] == "Zeta, Alfa"

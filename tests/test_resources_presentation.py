"""How a resource is annotated for display.

The detail response carries the raw ``metadata`` block alongside the rendered
``fields``. They are read by different screens - the viewer reads ``fields``,
the cataloguing form is populated from ``metadata`` - so a value that looks
equivalent in one is not necessarily equivalent in the other.
"""

from __future__ import annotations

import pytest

# ---------------------------------------------------------------------------
# Dates in the raw metadata block
# ---------------------------------------------------------------------------


def test_a_metadata_date_is_iso_not_an_http_date(monkeypatch):
    """The cataloguing form is populated from the raw `metadata` block, and a
    browser reads the two forms as different instants: an ISO string with no
    offset is LOCAL, an HTTP date is UTC. Re-saving an unedited resource would
    otherwise move the value by the viewer's offset.
    """
    import datetime

    from archihub.api.resources import presentation

    monkeypatch.setattr(presentation, "_icon_of", lambda post_type: None)
    monkeypatch.setattr(presentation, "describe_parents", lambda parents: [])
    monkeypatch.setattr(presentation, "child_types", lambda resource_id: [])
    monkeypatch.setattr(presentation, "build_fields", lambda *a, **k: [])
    monkeypatch.setattr("archihub.api.types.services.get_metadata", lambda slug: {"fields": []})

    resource = {
        "_id": "x",
        "post_type": "fondo",
        "metadata": {
            "firstLevel": {
                "title": "T",
                "fecha_registro": datetime.datetime(2025, 10, 24, 5, 0, 0),
            },
            "rows": [{"when": datetime.datetime(2024, 1, 2, 3, 4, 5)}],
        },
    }

    described = presentation.describe(resource, "alice")

    assert described["metadata"]["firstLevel"]["fecha_registro"] == "2025-10-24T05:00:00"
    assert described["metadata"]["rows"][0]["when"] == "2024-01-02T03:04:05"
    assert described["metadata"]["firstLevel"]["title"] == "T"


# ---------------------------------------------------------------------------
# Field kinds contributed by a plugin
# ---------------------------------------------------------------------------


def _plugin_kind_setup(monkeypatch, hook=None):
    from archihub.api.resources import presentation
    from archihub.api.types import services as types_services
    from archihub.core.hooks import get_hook_handler

    fields = [
        {"type": "text", "destiny": "metadata.firstLevel.title", "label": "Title"},
        {"type": "plugin_kind", "plugin": "p", "destiny": "metadata.firstLevel.extra", "label": "Extra"},
    ]
    monkeypatch.setattr(types_services, "get_metadata", lambda post_type: {"fields": fields})

    bus = get_hook_handler()
    monkeypatch.setattr(bus, "hooks", {})
    if hook is not None:
        bus.register("resource_field", hook)

    resource = {"_id": "r", "post_type": "t", "metadata": {"firstLevel": {"title": "T", "extra": [1]}}}
    return presentation.build_fields(resource, "alice")


def test_a_plugin_renders_the_field_kind_it_contributed(monkeypatch):
    def render(resource, field, rendered):
        if field["type"] == "plugin_kind":
            rendered.append({"label": field["label"], "value": [1], "type": "plugin_kind"})
        return rendered

    rendered = _plugin_kind_setup(monkeypatch, render)

    assert [entry["type"] for entry in rendered] == ["text", "plugin_kind"]


def test_a_kind_no_plugin_renders_is_left_out(monkeypatch):
    rendered = _plugin_kind_setup(monkeypatch)

    assert [entry["type"] for entry in rendered] == ["text"]


def test_a_failing_plugin_costs_only_its_own_field(monkeypatch):
    def broken(resource, field, rendered):
        raise RuntimeError("boom")

    rendered = _plugin_kind_setup(monkeypatch, broken)

    assert [entry["type"] for entry in rendered] == ["text"]


def test_a_built_in_kind_is_never_handed_to_a_plugin(monkeypatch):
    seen = []

    def spy(resource, field, rendered):
        seen.append(field["type"])
        return rendered

    _plugin_kind_setup(monkeypatch, spy)

    assert seen == ["plugin_kind"]


# ---------------------------------------------------------------------------
# Empty values
# ---------------------------------------------------------------------------


def test_a_number_of_zero_is_rendered():
    from archihub.api.resources import presentation

    field = {"type": "number", "label": "Folios", "destiny": "metadata.firstLevel.count"}
    resource = {"metadata": {"firstLevel": {"count": 0}}}

    assert presentation._render(field, resource, "alice") == {"label": "Folios", "value": 0, "type": "number"}


def test_an_absent_or_blank_value_is_not_rendered():
    from archihub.api.resources import presentation

    field = {"type": "text", "label": "Notas", "destiny": "metadata.firstLevel.notes"}
    for value in (None, "", [], {}):
        resource = {"metadata": {"firstLevel": {"notes": value}}}
        assert presentation._render(field, resource, "alice") is None
    assert presentation._render(field, {"metadata": {"firstLevel": {}}}, "alice") is None


# ---------------------------------------------------------------------------
# Restricted fields
# ---------------------------------------------------------------------------


def _describe_restricted(monkeypatch, *, held=(), roles=(), user="alice", public=False):
    from archihub.api.resources import presentation

    fields = [
        {"type": "text", "destiny": "metadata.firstLevel.title", "label": "Title",
         "accessRights": ["reserved"]},
        {"type": "text", "destiny": "metadata.firstLevel.informant", "label": "Informant",
         "accessRights": ["reserved"]},
        {"type": "text", "destiny": "metadata.firstLevel.place", "label": "Place"},
    ]
    monkeypatch.setattr(presentation, "_icon_of", lambda post_type: None)
    monkeypatch.setattr(presentation, "describe_parents", lambda parents: [])
    monkeypatch.setattr(presentation, "child_types", lambda resource_id: [])
    monkeypatch.setattr("archihub.api.types.services.get_metadata", lambda slug: {"fields": fields})
    monkeypatch.setattr("archihub.api.users.services.has_role", lambda u, role: role in roles)
    monkeypatch.setattr("archihub.api.records.access.user_access_rights", lambda u: list(held))

    resource = {
        "_id": "x", "post_type": "fondo",
        "metadata": {"firstLevel": {"title": "T", "informant": "Name", "place": "Here"}},
    }
    return presentation.describe(resource, user, public=public)


def test_the_raw_metadata_leaves_out_what_the_caller_may_not_read(monkeypatch):
    """The title stays: every listing names the resource by it."""
    described = _describe_restricted(monkeypatch)

    assert described["metadata"] == {"firstLevel": {"title": "T", "place": "Here"}}


def test_the_public_metadata_leaves_out_every_restricted_field(monkeypatch):
    described = _describe_restricted(monkeypatch, user=None, public=True, held=["reserved"])

    assert "informant" not in described["metadata"]["firstLevel"]


def test_the_raw_metadata_is_whole_for_whoever_may_read_it(monkeypatch):
    assert _describe_restricted(monkeypatch, held=["reserved"])["metadata"]["firstLevel"]["informant"]
    assert _describe_restricted(monkeypatch, roles=["admin"])["metadata"]["firstLevel"]["informant"]


# ---------------------------------------------------------------------------
# Relations
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "user,public,expected",
    [
        ("alice", False, {"$and": [{"rights of": "alice"}]}),
        ("root", False, {}),
        (None, True, {"status": "published", "post_type": {"$nin": ["reserved"]},
                      "$and": [{"rights of": None}]}),
    ],
)
def test_a_relation_names_only_what_its_reader_may_find(monkeypatch, user, public, expected):
    from bson.objectid import ObjectId

    from archihub.api.resources import access, presentation

    shown, hidden = "6a70b833497d4440325c94b1", "6a70b833497d4440325c94b2"
    asked = []

    class Mongo:
        def get_all_records(self, collection, filters=None, fields=None, **kwargs):
            if collection != "resources":
                return []
            asked.append(filters)
            return [{"_id": ObjectId(shown), "metadata": {"firstLevel": {"title": "T"}}}]

        def distinct(self, collection, field, filters=None):
            return ["reserved"]

    monkeypatch.setattr(presentation, "_mongo", lambda: Mongo())
    monkeypatch.setattr(access, "_mongo", lambda: Mongo())
    monkeypatch.setattr(access, "metadata_open_to_all", lambda: False)
    monkeypatch.setattr(access, "access_rights_clause", lambda user: {"rights of": user})
    monkeypatch.setattr("archihub.api.users.services.has_role", lambda u, r: u == "root")

    related = presentation._relations([{"id": shown}, {"id": hidden}], user, public=public)

    assert [entry["id"] for entry in related] == [shown]
    ((asked_for),) = asked
    ids = {"_id": {"$in": [ObjectId(shown), ObjectId(hidden)]}}
    assert asked_for == {**ids, **expected}


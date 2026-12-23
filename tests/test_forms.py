"""Metadata-form domain.

Forms define the fields a content type catalogues. Every form contributes to one
combined schema, so cross-form consistency is enforced before any write.
"""

from __future__ import annotations

import pytest

from archihub.api.forms import services
from archihub.core.errors import ValidationError


class FakeInsertResult:
    inserted_id = "000000000000000000000001"


class FakeMongo:
    def __init__(self):
        self.records: dict = {}
        self.collections: dict[str, list] = {}
        self.counts: dict[str, int] = {}
        self.inserted: list = []
        self.updated: list = []
        self.deleted: list = []
        self.updated_many: list = []

    def update_records(self, collection, filters, update):
        self.updated_many.append((collection, filters, update))

    def get_record(self, collection, filters, fields=None):
        source = self.records.get(collection)
        return source(filters) if callable(source) else source

    def get_all_records(self, collection, filters=None, sort=None, limit=0, skip=0, fields=None):
        rows = self.collections.get(collection, [])
        if filters and "slug" in filters and isinstance(filters["slug"], dict):
            excluded = filters["slug"].get("$ne")
            rows = [r for r in rows if r.get("slug") != excluded]
        return list(rows)

    def count(self, collection, filters=None):
        return self.counts.get(collection, 0)

    def insert_record(self, collection, record):
        self.inserted.append((collection, record))
        return FakeInsertResult()

    def update_record(self, collection, filters, update):
        self.updated.append((collection, filters, update))

    def delete_record(self, collection, filters):
        self.deleted.append((collection, filters))


@pytest.fixture
def mongo(monkeypatch):
    fake = FakeMongo()
    monkeypatch.setattr(services, "_mongo", lambda: fake)
    monkeypatch.setattr(services, "_register_log", lambda *a, **k: None)
    monkeypatch.setattr(services, "_clear_cache", lambda: None)
    monkeypatch.setattr(services, "_call_hook", lambda *a, **k: None)
    monkeypatch.setattr(services, "_call_hook_with_result", lambda name, payload: None)
    monkeypatch.setattr(services, "_get_access_rights", lambda: {"options": [{"id": "public"}]})
    monkeypatch.setattr(services, "_get_access_rights_id", lambda: "rights-list-id")
    return fake


def title_field(**overrides):
    field = {"label": "Title", "destiny": services.TITLE_DESTINY, "type": "text", "name": "title"}
    field.update(overrides)
    return field


# ---------------------------------------------------------------------------
# Slug generation - the cumulative-suffix fix
# ---------------------------------------------------------------------------


def test_unique_slug_does_not_accumulate_suffixes(mongo):
    """Regression guard for slugs like `test-1-2-3`.

    The suffix replaces the previous one, as for content types.
    """
    taken = {"test", "test-1", "test-2"}
    mongo.records["forms"] = lambda filters: {"slug": filters["slug"]} if filters["slug"] in taken else None

    assert services.make_unique_slug("test") == "test-3"


def test_free_slug_is_used_unchanged(mongo):
    mongo.records["forms"] = None
    assert services.make_unique_slug("brand-new") == "brand-new"


# ---------------------------------------------------------------------------
# validate_form
# ---------------------------------------------------------------------------


def test_form_must_have_a_title_field(mongo):
    with pytest.raises(ValidationError):
        services.validate_form({"fields": [{"label": "X", "type": "text", "destiny": "metadata.x"}]})


def test_title_field_must_be_text(mongo):
    with pytest.raises(ValidationError):
        services.validate_form({"fields": [title_field(type="number")]})


def test_field_needs_a_non_empty_label(mongo):
    with pytest.raises(ValidationError):
        services.validate_form({"fields": [{"type": "text", "destiny": "metadata.x"}]})
    with pytest.raises(ValidationError):
        services.validate_form({"fields": [{"label": "", "type": "text", "destiny": "metadata.x"}]})


def test_destiny_must_start_with_metadata(mongo):
    with pytest.raises(ValidationError):
        services.validate_form(
            {"fields": [title_field(), {"label": "X", "type": "text", "destiny": "somewhere"}]}
        )


@pytest.mark.parametrize("field_type", ["separator", "group", "file"])
def test_separator_and_file_are_exempt_from_the_destiny_rule(mongo, field_type):
    extra = {"label": "X", "type": field_type, "destiny": "anything"}
    if field_type == "file":
        extra["filetag"] = "tag"
    services.validate_form({"fields": [title_field(), extra]})


def test_ident_destiny_is_rejected(mongo):
    with pytest.raises(ValidationError):
        services.validate_form({"fields": [title_field(), {"label": "X", "type": "text", "destiny": "ident"}]})


def test_file_field_requires_a_filetag(mongo):
    with pytest.raises(ValidationError):
        services.validate_form({"fields": [title_field(), {"label": "F", "type": "file"}]})


@pytest.mark.parametrize(
    "repeater",
    [
        {"label": "R", "type": "repeater"},                                  # no subfields
        {"label": "R", "type": "repeater", "subfields": "not-a-list"},
        {"label": "R", "type": "repeater", "subfields": []},
        {"label": "R", "type": "repeater", "subfields": [{"name": "a", "type": "text"}]},  # no destiny
    ],
)
def test_repeater_subfield_rules(mongo, repeater):
    with pytest.raises(ValidationError):
        services.validate_form({"fields": [title_field(), repeater]})


def test_condition_keys_are_stripped_when_there_is_no_condition(mongo):
    """Without setCondition the condition parameters are meaningless.

    validate_form mutates the payload here, and the write that follows depends
    on the normalised shape.
    """
    field = {
        "label": "X", "type": "text", "destiny": "metadata.x",
        "conditionField": "other", "conditionType": "eq", "conditionValueText": "v",
    }
    services.validate_form({"fields": [title_field(), field]})

    assert field["setCondition"] is False
    assert "conditionField" not in field
    assert "conditionType" not in field
    assert "conditionValueText" not in field


def test_condition_keys_survive_when_a_condition_is_set(mongo):
    field = {
        "label": "X", "type": "text", "destiny": "metadata.x",
        "setCondition": True, "conditionField": "other",
    }
    services.validate_form({"fields": [title_field(), field]})
    assert field["conditionField"] == "other"


def test_unknown_access_right_is_rejected(mongo):
    field = {"label": "X", "type": "text", "destiny": "metadata.x", "accessRights": ["nope"]}
    with pytest.raises(ValidationError):
        services.validate_form({"fields": [title_field(), field]})


# ---------------------------------------------------------------------------
# update_main_schema - cross-form consistency
# ---------------------------------------------------------------------------


def test_conflicting_types_on_the_same_destiny_are_rejected(mongo):
    """Two forms may share a destiny, but not with incompatible types.

    The destination is one field on the resource.
    """
    mongo.collections["forms"] = [
        {"slug": "other", "fields": [{"destiny": "metadata.x", "type": "text"}]}
    ]
    new_form = {"slug": "new", "fields": [{"destiny": "metadata.x", "type": "number"}]}

    with pytest.raises(ValidationError):
        services.update_main_schema(new_form=new_form)


def test_interchangeable_select_types_do_not_conflict(mongo):
    mongo.collections["forms"] = [
        {"slug": "other", "fields": [{"destiny": "metadata.x", "type": "select"}]}
    ]
    new_form = {"slug": "new", "fields": [{"destiny": "metadata.x", "type": "select-multiple2"}]}

    services.update_main_schema(new_form=new_form)  # must not raise


def test_a_form_does_not_conflict_with_its_own_previous_definition(mongo):
    """When updating, the stored version of the same form is excluded."""
    mongo.collections["forms"] = [
        {"slug": "mine", "fields": [{"destiny": "metadata.x", "type": "text"}]}
    ]
    updated = {"slug": "mine", "fields": [{"destiny": "metadata.x", "type": "number"}]}

    services.update_main_schema(updated_form=updated)  # must not raise


def test_the_resources_schema_nests_every_forms_fields_by_destiny(mongo):
    """What the index mapping is built from, read straight from the forms."""
    mongo.collections["forms"] = [
        {"slug": "a", "fields": [title_field(), {"destiny": "metadata.firstLevel.date", "type": "simple-date"}]},
        {"slug": "b", "fields": [
            {"destiny": "metadata.secondLevel.place", "type": "location"},
            {"destiny": "metadata.firstLevel.kind", "type": "select-multiple2"},
            {"name": "sep", "type": "separator"},
            {"destiny": "files", "type": "file"},
        ]},
    ]

    assert services.resources_schema() == {
        "metadata": {
            "firstLevel": {
                "title": {"type": "text"},
                "date": {"type": "simple-date"},
                "kind": {"type": "select"},
            },
            "secondLevel": {"place": {"type": "location"}},
        }
    }


def test_the_resources_schema_refuses_forms_that_conflict(mongo):
    mongo.collections["forms"] = [
        {"slug": "a", "fields": [{"destiny": "metadata.x", "type": "text"}]},
        {"slug": "b", "fields": [{"destiny": "metadata.x", "type": "number"}]},
    ]

    with pytest.raises(ValidationError):
        services.resources_schema()


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------


def test_get_by_slug_prepends_the_synthetic_access_rights_field(mongo):
    """Not stored - every form gets it at read time."""
    mongo.records["forms"] = {"_id": "x", "name": "F", "slug": "f", "fields": [title_field()]}

    payload, status = services.get_by_slug("f")

    assert status == 200
    assert payload["fields"][0]["name"] == "accessRights"
    assert payload["fields"][0]["list"] == "rights-list-id"


def test_missing_form_is_404_and_translated(mongo):
    """The translated message."""
    mongo.records["forms"] = None
    payload, status = services.get_by_slug("nope")

    assert status == 404
    assert payload["msg"] != "Formulario no existe"


def test_update_checks_existence_before_validating(mongo):
    """A nonexistent form is a 404 before any validation runs."""
    mongo.records["forms"] = None

    # Deliberately invalid body: no title field. The 404 must still win.
    payload, status = services.update_by_slug("nope", {"fields": []}, "admin")
    assert status == 404


def test_delete_refuses_while_a_content_type_uses_the_form(mongo):
    mongo.records["forms"] = {"name": "F", "slug": "f"}
    mongo.counts["post_types"] = 1

    payload, status = services.delete_by_slug("f", "admin")

    assert status == 400
    assert mongo.deleted == []


def test_delete_succeeds_with_a_message_when_unused(mongo):
    """Every delete in this API answers 200 with a message, so this one does
    too - a caller must not have to know which routes carry a body."""
    mongo.records["forms"] = {"name": "F", "slug": "f"}
    mongo.counts["post_types"] = 0

    payload, status = services.delete_by_slug("f", "admin")

    assert status == 200
    assert payload["msg"]
    assert mongo.deleted == [("forms", {"slug": "f"})]


def test_slug_search_is_bounded(mongo):
    """An existence query that always answers "yes" must not spin forever.

    Any condition that makes that query always report "taken" would otherwise
    hang the request thread indefinitely.
    """
    mongo.records["forms"] = {"slug": "always-taken"}  # every lookup matches

    with pytest.raises(RuntimeError):
        services.make_unique_slug("anything")


def test_duplicate_renames_and_reslugs(mongo):
    # Filter-aware: only the source form's slug exists, so the derived slug is free.
    original = {"_id": "x", "name": "Original", "slug": "original", "fields": [title_field()]}
    mongo.records["forms"] = lambda filters: original if filters.get("slug") == "original" else None
    mongo.collections["forms"] = []

    payload, status = services.duplicate_by_slug("original", "admin")

    assert status == 201
    _collection, record = mongo.inserted[-1]
    assert record["name"] == "Original (copia)"
    assert record["slug"] != "original"


def test_duplicate_missing_form_is_404(mongo):
    mongo.records["forms"] = None
    _payload, status = services.duplicate_by_slug("nope", "admin")
    assert status == 404


def test_create_does_not_write_an_id(mongo):
    mongo.records["forms"] = None
    mongo.collections["forms"] = []

    services.create({"name": "F", "description": "d", "fields": [title_field()]}, "admin")

    _collection, record = mongo.inserted[-1]
    assert "_id" not in record and "id" not in record


# ---------------------------------------------------------------------------
# Field types
# ---------------------------------------------------------------------------


def test_field_type_ids_are_a_stable_contract():
    """Ids are stored on every form field and matched by the frontend.

    `userslit` is a long-standing typo for "user list"; correcting the spelling
    would orphan every field already using it.
    """
    from archihub.api.forms.field_types import FIELD_TYPES

    ids = [f["id"] for f in FIELD_TYPES]
    assert "userslit" in ids
    assert ids == [
        "text", "text-area", "number", "simple-date", "select", "select-multiple2",
        "checkbox", "file", "repeater", "separator", "group", "author", "location", "userslit",
    ]


def test_field_types_are_copied_not_shared(mongo):
    """Labels are translated in place, so the catalogue must not be handed out."""
    from archihub.api.forms.field_types import FIELD_TYPES

    first, _status = services.get_all_fields_types()
    first[0]["label"] = "MUTATED"

    assert FIELD_TYPES[0]["label"] != "MUTATED"
    second, _status = services.get_all_fields_types()
    assert second[0]["label"] != "MUTATED"


# ---------------------------------------------------------------------------
# A rejected form is an answer, not a server fault
#
# Everything validate_form and update_main_schema refuse is something a
# cataloguer typed. Reporting it as 500 says "the server is broken" about a typo
# the user can fix, and buries genuine faults among the typos.
# ---------------------------------------------------------------------------


def _conflicting_form():
    return {
        "name": "Test",
        "slug": "test",
        "fields": [
            {"label": "A", "destiny": "metadata.firstLevel.dup", "type": "text"},
            {"label": "B", "destiny": "metadata.firstLevel.dup", "type": "simple-date"},
        ],
    }


def test_a_duplicated_destiny_is_a_client_error(mongo):
    mongo.collections["forms"] = []

    with pytest.raises(ValidationError) as raised:
        services.update_main_schema(new_form=_conflicting_form())

    assert raised.value.status_code == 400


def test_the_refusal_names_the_offending_field(mongo):
    """The message is what the form builder shows; without the destiny in it the
    cataloguer cannot tell which of forty fields to fix."""
    mongo.collections["forms"] = []

    with pytest.raises(ValidationError) as raised:
        services.update_main_schema(new_form=_conflicting_form())

    assert "metadata.firstLevel.dup" in raised.value.message


def test_create_does_not_convert_a_refusal_into_a_500(mongo):
    """The blanket `except Exception` must not swallow it on the way out."""
    mongo.collections["forms"] = []

    with pytest.raises(ValidationError):
        services.create(_conflicting_form(), "admin")

    assert mongo.inserted == []


def test_update_does_not_convert_a_refusal_into_a_500(mongo):
    mongo.collections["forms"] = []
    mongo.records["forms"] = {"slug": "test"}

    with pytest.raises(ValidationError):
        services.update_by_slug("test", _conflicting_form(), "admin")

    assert mongo.updated == []


def test_a_refusal_is_not_logged_as_an_unexpected_error(mongo, caplog):
    """`logger.exception` at ERROR with a traceback is for faults nobody
    anticipated. A traceback per typo is what makes a log unreadable."""
    import logging

    mongo.collections["forms"] = []

    with caplog.at_level(logging.ERROR, logger="archihub.api.forms.services"):
        with pytest.raises(ValidationError):
            services.create(_conflicting_form(), "admin")

    assert caplog.records == []


def test_an_unexpected_failure_is_still_a_500_with_its_traceback(mongo, monkeypatch):
    """The distinction only helps if genuine faults keep their loud treatment."""
    mongo.collections["forms"] = []

    def explode(*_args, **_kwargs):
        raise RuntimeError("mongo is on fire")

    monkeypatch.setattr(services, "validate_form", explode)

    payload, status = services.create({"name": "Test", "fields": []}, "admin")

    assert status == 500


def test_a_field_may_only_name_an_installed_plugin(monkeypatch):
    """The browser fetches and runs code from that plugin's route."""
    from archihub.api.forms import services as form_services
    from archihub.core.errors import ValidationError
    from archihub.plugins.framework import discovery

    monkeypatch.setattr(discovery, "list_installed_plugins", lambda: ["canvasPlugin"])
    title = {"label": "T", "destiny": "metadata.firstLevel.title", "type": "text"}
    canvas = {"label": "C", "destiny": "metadata.c", "type": "canvas_form_field"}

    with pytest.raises(ValidationError):
        form_services.validate_form({"fields": [title, {**canvas, "plugin": "records/public/x"}]})

    form_services.validate_form({"fields": [title, {**canvas, "plugin": "canvasPlugin"}]})


# ---------------------------------------------------------------------------
# List usage sync
# ---------------------------------------------------------------------------


def test_create_syncs_form_usage_onto_referenced_lists(mongo):
    from bson.objectid import ObjectId

    list_id = ObjectId("6a70b8c3497d4440325c94c1")
    mongo.collections["forms"] = []
    mongo.collections["lists"] = [{"_id": list_id, "name": "Countries", "forms": []}]
    mongo.records["forms"] = None

    _payload, status = services.create(
        {
            "name": "Archive Form",
            "slug": "archive-form",
            "fields": [
                title_field(),
                {"label": "Country", "destiny": "metadata.country", "type": "select", "list": str(list_id)},
            ],
        },
        "admin",
    )

    assert status == 201
    assert (
        "lists",
        {"_id": list_id},
        {"forms": [{"slug": "archive-form", "name": "Archive Form"}]},
    ) in mongo.updated


def test_update_syncs_added_removed_and_renamed_form_usage(mongo):
    from bson.objectid import ObjectId

    old_list_id = ObjectId("6a70b8c3497d4440325c94c1")
    new_list_id = ObjectId("6a70b8c3497d4440325c94c2")
    mongo.collections["forms"] = []
    mongo.collections["lists"] = [
        {"_id": old_list_id, "name": "Old List", "forms": [{"slug": "my-form", "name": "Old Form"}]},
        {"_id": new_list_id, "name": "New List", "forms": []},
    ]
    mongo.records["forms"] = {
        "slug": "my-form",
        "name": "Old Form",
        "fields": [
            title_field(),
            {"label": "Old", "destiny": "metadata.old", "type": "select", "list": str(old_list_id)},
        ],
    }

    _payload, status = services.update_by_slug(
        "my-form",
        {
            "name": "Renamed Form",
            "fields": [
                title_field(),
                {"label": "New", "destiny": "metadata.new", "type": "select", "list": str(new_list_id)},
            ],
        },
        "admin",
    )

    assert status == 200
    assert ("lists", {"_id": old_list_id}, {"forms": []}) in mongo.updated
    assert (
        "lists",
        {"_id": new_list_id},
        {"forms": [{"slug": "my-form", "name": "Renamed Form"}]},
    ) in mongo.updated


def test_delete_removes_form_usage_from_lists(mongo):
    from bson.objectid import ObjectId

    list_id = ObjectId("6a70b8c3497d4440325c94c1")
    mongo.records["forms"] = {"name": "Archive Form", "slug": "archive-form"}
    mongo.counts["post_types"] = 0
    mongo.collections["lists"] = [
        {"_id": list_id, "name": "Countries", "forms": [{"slug": "archive-form", "name": "Archive Form"}]},
    ]

    _payload, status = services.delete_by_slug("archive-form", "admin")

    assert status == 200
    assert ("lists", {"_id": list_id}, {"forms": []}) in mongo.updated


def test_renaming_a_form_keeps_the_content_types_that_use_it(mongo):
    stored = {"slug": "old", "name": "Old", "fields": [title_field()]}
    mongo.records["forms"] = lambda filters: stored if filters["slug"] == "old" else None
    mongo.collections["forms"] = [stored]

    _payload, status = services.update_by_slug(
        "old", {"slug": "new", "name": "New", "fields": [title_field()]}, "admin"
    )

    assert status == 200
    assert mongo.updated_many == [("post_types", {"metadata": "old"}, {"metadata": "new"})]


def test_a_form_is_not_compared_with_itself_while_it_is_renamed(mongo):
    stored = {"slug": "old", "fields": [title_field(), title_field(destiny="metadata.x")]}
    mongo.records["forms"] = lambda filters: stored if filters["slug"] == "old" else None
    mongo.collections["forms"] = [stored]
    fields = [title_field(), title_field(destiny="metadata.x", type="number")]

    _payload, status = services.update_by_slug("old", {"slug": "new", "fields": fields}, "admin")

    assert status == 200


def test_a_form_cannot_take_the_slug_of_another(mongo):
    mongo.records["forms"] = lambda filters: {"slug": filters["slug"], "fields": []}

    _payload, status = services.update_by_slug(
        "old", {"slug": "taken", "fields": [title_field()]}, "admin"
    )

    assert status == 400
    assert mongo.updated == []


@pytest.mark.parametrize(
    "field",
    [
        {"destiny": 5}, {"destiny": None}, {"accessRights": 3}, {"accessRights": [{"id": "x"}]},
        {"destiny": "metadata.r", "type": "repeater", "subfields": [3]},
    ],
)
def test_a_field_of_the_wrong_shape_is_rejected_with_a_reason(mongo, field):
    with pytest.raises(ValidationError):
        services.validate_form({"fields": [title_field(), {"label": "X", "type": "text", **field}]})

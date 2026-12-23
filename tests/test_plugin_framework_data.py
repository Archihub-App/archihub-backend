"""What a plugin's write to a resource or a record changes, and what it leaves alone."""

from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest
from bson.objectid import ObjectId

from archihub.plugins.framework import data

OLD_PARENT = "507f1f77bcf86cd799439021"
NEW_PARENT = "507f1f77bcf86cd799439022"
FORM = {"fields": [
    {"destiny": "metadata.firstLevel.title", "type": "text", "label": "T", "required": True},
    {"destiny": "metadata.firstLevel.date", "type": "simple-date", "label": "D"},
]}


class Store:
    """The few operations these writes use, over rows held by collection."""

    def __init__(self):
        self.rows = {"resources": {}, "records": {}}
        self.writes: list[dict] = []

    def add(self, collection="resources", **row) -> str:
        _id = ObjectId(row.pop("_id", None))
        self.rows[collection][_id] = {"_id": _id, **row}
        return str(_id)

    def get_record(self, collection, filters, fields=None):
        return copy.deepcopy(self.rows[collection].get(filters["_id"]))

    def get_all_records(self, collection, filters=None, **_):
        wanted = (filters or {}).get("parent.id")
        return [
            row for row in self.rows[collection].values()
            if wanted in {p["id"] for p in row.get("parent") or []}
        ]

    def update_record(self, collection, filters, update):
        self.writes.append(update)
        self.rows[collection][filters["_id"]].update(update)

    def update_record_operator(self, collection, filters, update):
        found = filters["_id"] in self.rows[collection]
        if found:
            self.writes.append(update)
        return SimpleNamespace(matched_count=int(found))


@pytest.fixture
def store(monkeypatch):
    fake = Store()
    fake.hooks = []
    monkeypatch.setattr("archihub.infra.mongo.get_mongo", lambda: fake)
    monkeypatch.setattr("archihub.api.types.services.get_metadata", lambda slug: FORM)
    monkeypatch.setattr(
        "archihub.api.resources.hierarchy._check_parent_is_acceptable", lambda *a: None
    )
    monkeypatch.setattr(
        "archihub.api.resources.validation.validate_access_rights", lambda body: (body, None)
    )
    monkeypatch.setattr(data, "_call_hook", lambda name, body: fake.hooks.append((name, body)))
    fake.add(_id=OLD_PARENT, post_type="fondo")
    fake.add(_id=NEW_PARENT, post_type="fondo")
    return fake


@pytest.fixture
def resource(store):
    return store.add(
        post_type="serie", status="published", accessRights="reserved",
        metadata={"firstLevel": {"title": "R"}},
        parent=[{"id": OLD_PARENT, "post_type": "fondo"}],
        parents=[{"id": OLD_PARENT, "post_type": "fondo"}],
    )


def test_what_an_update_does_not_carry_keeps_its_value(store, resource):
    metadata = {"firstLevel": {"title": "New"}}
    payload, status = data.update_resource(resource, {"post_type": "serie", "metadata": metadata})

    assert status == 200, payload
    assert set(store.writes[0]) == {"post_type", "metadata", "updatedAt", "updatedBy"}
    row = store.rows["resources"][ObjectId(resource)]
    assert (row["accessRights"], row["status"]) == ("reserved", "published")
    assert [name for name, _ in store.hooks] == ["resource_update"]


def test_the_form_is_applied_as_to_the_stored_resource(store, resource):
    """Published, so its title is required whatever the update says of its status."""
    update = {"post_type": "serie", "metadata": {"firstLevel": {"title": ""}}}
    assert data.update_resource(resource, update)[1] == 400
    bad_date = {"firstLevel": {"title": "T", "date": "ayer"}}
    assert data.update_resource(resource, {"post_type": "serie", "metadata": bad_date})[1] == 400
    assert store.writes == []


def test_clearing_the_access_right_is_explicit_and_reaches_what_is_below(store, resource):
    assert data.update_resource(resource, {"post_type": "serie", "accessRights": None})[1] == 200
    assert store.writes[0]["accessRights"] is None
    assert ("resources_update_by_filter", {
        "parents.id": resource, "status": {"$ne": "deleted"},
    }) in store.hooks


def test_moving_a_resource_moves_what_is_filed_below(store, resource):
    child = store.add(post_type="doc", parent=[{"id": resource, "post_type": "serie"}],
                      parents=[{"id": resource}, {"id": OLD_PARENT}])
    parent = [{"id": NEW_PARENT, "post_type": "fondo"}]
    payload, status = data.update_resource(resource, {"post_type": "serie", "parent": parent})

    assert status == 200, payload
    rows = store.rows["resources"]
    assert [p["id"] for p in rows[ObjectId(resource)]["parents"]] == [NEW_PARENT]
    assert [p["id"] for p in rows[ObjectId(child)]["parents"]] == [resource, NEW_PARENT]
    assert "resources_update_by_filter" in [name for name, _ in store.hooks]


def test_a_resource_is_not_filed_under_itself(store, resource):
    parent = [{"id": resource, "post_type": "serie"}]
    assert data.update_resource(resource, {"post_type": "serie", "parent": parent})[1] == 400
    assert store.writes == []


@pytest.mark.parametrize("resource_id,status", [("nope", 400), ("507f1f77bcf86cd799439099", 404)])
def test_a_resource_that_is_not_there_is_not_reported_as_updated(store, resource_id, status):
    assert data.update_resource(resource_id, {"post_type": "serie"})[1] == status
    assert store.hooks == []


def test_the_callers_update_is_not_modified(store, resource):
    update = {"post_type": "serie", "metadata": {"firstLevel": {"title": "T", "date": "2020-01-02"}}}
    data.update_resource(resource, update)
    assert update["metadata"]["firstLevel"]["date"] == "2020-01-02"


# ---------------------------------------------------------------------------
# Processing results
# ---------------------------------------------------------------------------


def test_a_result_writes_only_its_own_processing(store):
    record = store.add("records", name="a.pdf")
    assert data.store_processing_result(record, "ocr", {"text": "x"}) is True
    fields = store.writes[0]["$set"]
    assert set(fields) == {"processing.ocr", "updatedBy", "updatedAt"}
    assert store.hooks == [("record_update", {"_id": record, "processing": {"ocr": {"text": "x"}}})]


@pytest.mark.parametrize("record_id", ["nope", "507f1f77bcf86cd799439099"])
def test_a_result_for_a_record_that_is_gone_is_reported(store, record_id):
    assert data.store_processing_result(record_id, "ocr", {}) is False
    assert store.hooks == []


@pytest.mark.parametrize("key", ["", "$set", "a.b", "a b"])
def test_a_processing_key_is_one_plain_field(store, key):
    with pytest.raises(ValueError):
        data.store_processing_result("507f1f77bcf86cd799439011", key, {})


def test_the_processing_of_a_record_is_always_a_mapping(store):
    record = store.add("records", processing={"ocr": {"a": 1}})
    assert data.get_processing(record) == {"ocr": {"a": 1}}
    assert data.get_processing(store.add("records", name="x")) == {}
    assert data.get_processing("nope") == {}

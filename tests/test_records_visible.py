"""Checking many records at once gives the answer each one gets on its own."""

from __future__ import annotations

import pytest
from bson.objectid import ObjectId

from archihub.api.records import access
from archihub.api.resources import access as resource_access

OPEN, RESERVED, INSIDE = (ObjectId() for _ in range(3))


class FakeMongo:
    def __init__(self):
        self.reads = 0
        self.resources = {
            OPEN: {"_id": OPEN},
            RESERVED: {"_id": RESERVED, "accessRights": "reserved"},
            INSIDE: {"_id": INSIDE, "parents": [{"id": str(RESERVED)}]},
        }

    def get_record(self, collection, filters, fields=None):
        self.reads += 1
        if collection == "users":
            return {"accessRights": ["reserved"] if filters["username"] == "cleared" else []}
        return self.resources.get(filters["_id"])

    def get_all_records(self, collection, filters=None, fields=None, **_):
        self.reads += 1
        return [self.resources[one] for one in filters["_id"]["$in"] if one in self.resources]


@pytest.fixture
def mongo(monkeypatch):
    fake = FakeMongo()
    monkeypatch.setattr(access, "_mongo", lambda: fake)
    monkeypatch.setattr(resource_access, "_mongo", lambda: fake)
    return fake


def filed(resource_id, **extra):
    return {"_id": ObjectId(), "parent": [{"id": str(resource_id)}], **extra}


RECORDS = [
    filed(OPEN),
    filed(RESERVED),
    filed(INSIDE),
    filed(ObjectId()),
    filed("not an id"),
    filed(OPEN, accessRights="reserved"),
    filed(OPEN, temporary=True, createdBy="reader"),
    filed(OPEN, temporary=True, createdBy="somebody"),
    {"_id": ObjectId()},
]


@pytest.mark.parametrize("username", ["reader", "cleared"])
@pytest.mark.parametrize("is_admin", [True, False])
def test_the_bulk_answer_is_the_single_one(mongo, username, is_admin):
    expected = [r for r in RECORDS if access.may_view_record(username, r, is_admin)]

    assert access.visible_records(username, RECORDS, is_admin) == expected


def test_the_reads_do_not_grow_with_the_records(mongo):
    access.visible_records("reader", [filed(OPEN) for _ in range(500)], False)

    assert mongo.reads <= 2

"""User listing, profile and favourites.

The favourites routes take a ``type`` that selects which MongoDB collection is
read. These tests pin that it is a fixed enumeration, checked in two independent
places, so a caller cannot choose what the server discloses.
"""

from __future__ import annotations

import pytest
from bson.objectid import ObjectId

from archihub.api.users import services


class FakeMongo:
    def __init__(self):
        self.records: dict = {}
        self.collections: dict[str, list] = {}
        self.queried: list = []
        self.operators: list = []

    def get_record(self, collection, filters, fields=None):
        self.queried.append((collection, filters))
        source = self.records.get(collection)
        return source(filters) if callable(source) else source

    def get_all_records(self, collection, filters=None, sort=None, limit=0, skip=0, fields=None):
        self.queried.append((collection, filters))
        return [dict(row) for row in self.collections.get(collection, [])]

    def count(self, collection, filters=None):
        return len(self.collections.get(collection, []))

    def update_record_operator(self, collection, filters, operator, **kwargs):
        self.operators.append((collection, filters, operator))


@pytest.fixture
def mongo(monkeypatch):
    fake = FakeMongo()
    monkeypatch.setattr(services, "_mongo", lambda: fake)

    # `get_all` resolves role and access-right ids to display terms through
    # `core.roles`, which reads the `system` collection with its own `_mongo`.
    # Without these the test reaches a real database - it passed for a while
    # only because one happened to be running, which is exactly what
    # conftest.py says must never be true. Individual tests override them.
    monkeypatch.setattr("archihub.core.roles._mongo", lambda: fake)
    monkeypatch.setattr("archihub.core.roles.get_roles", lambda: {"options": []})
    monkeypatch.setattr("archihub.core.roles.get_access_rights", lambda: {"options": []})
    # Every target is visible unless a test says otherwise.
    monkeypatch.setattr(services, "_may_see_favorite", lambda collection, target, user: True)
    return fake


VALID_ID = "6a70b8c3497d4440325c94c3"


# ---------------------------------------------------------------------------
# The collection allowlist
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_type", ["users", "system", "logs", "tasks", "", None, "resources ", "Resources"])
def test_only_allowlisted_collections_can_be_read(mongo, bad_type):
    """`type` names a collection, so it must be a fixed set - not free text.

    Checked in the service as well as the request schema, because these
    functions are importable and a future caller may not come through a route.
    """
    payload, status = services.get_favorites("alice", {"type": bad_type, "page": 0})
    assert status == 400
    assert mongo.queried == [], "a rejected type must not reach a query"


@pytest.mark.parametrize("good_type", ["resources", "records", "snaps"])
def test_allowlisted_collections_are_accepted(mongo, good_type):
    mongo.records["users"] = {"favorites": []}
    _payload, status = services.get_favorites("alice", {"type": good_type, "page": 0})
    assert status == 200


def test_setting_a_favorite_rejects_an_unlisted_collection(mongo):
    payload, status = services.set_favorite("alice", {"type": "users", "id": VALID_ID})
    assert status == 400
    assert mongo.queried == []
    assert mongo.operators == []


def test_service_and_schema_allowlists_agree():
    """Two checks, one source of truth - they must not drift apart."""
    from typing import get_args

    from archihub.api.users.schemas import FavoriteType

    assert set(get_args(FavoriteType)) == services.FAVORITE_COLLECTIONS


# ---------------------------------------------------------------------------
# Favourites behaviour
# ---------------------------------------------------------------------------


def test_only_published_resources_can_be_favorited(mongo):
    mongo.records["resources"] = {"_id": ObjectId(VALID_ID), "status": "draft"}
    _payload, status = services.set_favorite("alice", {"type": "resources", "id": VALID_ID})
    assert status == 400


def test_collections_without_a_status_field_are_not_rejected(mongo):
    """Only `resources` carries a status.

    A record or snap has no such field.
    """
    mongo.records["records"] = {"_id": ObjectId(VALID_ID)}
    _payload, status = services.set_favorite("alice", {"type": "records", "id": VALID_ID})
    assert status == 200


def test_malformed_id_is_not_found_rather_than_an_error(mongo):
    _payload, status = services.set_favorite("alice", {"type": "records", "id": "not-an-id"})
    assert status == 404


def test_absent_target_is_404(mongo):
    mongo.records["records"] = None
    _payload, status = services.set_favorite("alice", {"type": "records", "id": VALID_ID})
    assert status == 404


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "filters",
    [
        {"password": {"$ne": None}},          # operator injection
        {"$where": "1==1"},
        {"roles": "admin"},                    # not an allowed field
        {"username": {"$regex": ".*"}},        # allowed field, disallowed shape
        "not-a-dict",
    ],
)
def test_filters_are_reduced_to_an_allowlist(filters):
    """Only string equality on allowlisted fields survives."""
    cleaned = services.sanitize_user_filters(filters)
    assert set(cleaned) <= services.ALLOWED_USER_FILTER_FIELDS
    assert all(isinstance(v, str) for v in cleaned.values())


def test_allowed_string_filters_survive():
    assert services.sanitize_user_filters({"username": "alice", "name": "Alice"}) == {
        "username": "alice",
        "name": "Alice",
    }


def test_listing_never_returns_credentials(mongo):
    """Credentials and API keys must not appear in a listing."""
    mongo.collections["users"] = [
        {"_id": ObjectId(VALID_ID), "username": "alice", "roles": [], "accessRights": []}
    ]
    users, status = services.get_all({"page": 0, "filters": {}}, "admin")

    assert status == 200
    for field in ("password", "token", "adminToken", "nodeToken", "vizToken"):
        assert field not in users[0]


def test_unknown_role_ids_are_dropped_not_shown_raw(mongo, monkeypatch):
    """A stale id is not a display term and would render as noise."""
    monkeypatch.setattr(
        "archihub.core.roles.get_roles", lambda: {"options": [{"id": "admin", "term": "Administrador"}]}
    )
    monkeypatch.setattr("archihub.core.roles.get_access_rights", lambda: {"options": []})
    mongo.collections["users"] = [
        {"_id": ObjectId(VALID_ID), "username": "a", "roles": ["admin", "deleted-role"], "accessRights": []}
    ]

    users, _status = services.get_all({}, "admin")
    assert users[0]["roles"] == ["Administrador"]


# ---------------------------------------------------------------------------
# Profile
# ---------------------------------------------------------------------------


def test_profile_omits_the_password_hash(mongo):
    mongo.records["users"] = {"_id": ObjectId(VALID_ID), "username": "alice", "password": "hash"}
    profile, status = services.get_profile("alice")

    assert status == 200
    assert "password" not in profile


def test_absent_profile_is_400_not_500(mongo):
    """An absent account is a 400, not a 500."""
    mongo.records["users"] = None
    _payload, status = services.get_profile("ghost")
    assert status == 400


# ---------------------------------------------------------------------------
# The response shape
# ---------------------------------------------------------------------------


def test_the_list_is_returned_under_results(mongo):
    """`FavoriteMain.tsx` does `setFavorites(response.results)` and then reads
    `favorites.length` unguarded, so any other key is an uncaught TypeError on
    the profile screen - reported as a 200 by every status assertion.

    `SidebarFavorites.tsx` reads the same key behind an `Array.isArray` guard,
    where the same mistake shows up as an article editor whose favourites
    sidebar is permanently empty.
    """
    mongo.records["users"] = {"favorites": [{"type": "resources", "id": VALID_ID, "view": "grid"}]}
    mongo.collections["resources"] = [
        {"_id": ObjectId(VALID_ID), "metadata": {"firstLevel": {"title": "A title"}}}
    ]

    payload, status = services.get_favorites("alice", {"type": "resources", "page": 0})

    assert status == 200
    assert set(payload) == {"total", "results"}
    assert payload["total"] == 1
    assert payload["results"][0]["id"] == VALID_ID
    assert payload["results"][0]["view"] == "grid"


def test_an_empty_list_is_still_a_list(mongo):
    """Not `None` and not a missing key: the screen indexes it either way."""
    mongo.records["users"] = {"favorites": []}

    payload, _status = services.get_favorites("alice", {"type": "records", "page": 0})

    assert payload["results"] == []
    assert payload["total"] == 0


def test_a_target_the_caller_may_not_open_cannot_be_favorited(mongo, monkeypatch):
    monkeypatch.setattr(services, "_may_see_favorite", lambda collection, target, user: False)
    mongo.records["resources"] = {"_id": ObjectId(VALID_ID), "status": "published"}

    _payload, status = services.set_favorite("alice", {"type": "resources", "id": VALID_ID})

    assert status == 404
    assert mongo.operators == []


def test_a_favorite_the_caller_may_no_longer_open_is_not_resolved(mongo, monkeypatch):
    monkeypatch.setattr(
        services, "_may_see_favorite",
        lambda collection, target, user: target.get("accessRights") is None,
    )
    mongo.records["users"] = {"favorites": [
        {"type": "resources", "id": VALID_ID}, {"type": "resources", "id": "6a70b8c3497d4440325c94c4"},
    ]}
    mongo.collections["resources"] = [
        {"_id": ObjectId(VALID_ID), "metadata": {"firstLevel": {"title": "open"}}},
        {"_id": ObjectId("6a70b8c3497d4440325c94c4"), "accessRights": "reserved",
         "metadata": {"firstLevel": {"title": "secret"}}},
    ]

    payload, _status = services.get_favorites("alice", {"type": "resources", "page": 0})

    assert [r["metadata"]["firstLevel"]["title"] for r in payload["results"]] == ["open"]
    assert "accessRights" not in str(payload["results"])


def test_a_snap_favorite_belongs_to_its_owner():
    assert services._may_see_favorite("snaps", {"user": "alice"}, "alice") is True
    assert services._may_see_favorite("snaps", {"user": "bob"}, "alice") is False


def test_setting_a_resource_favorite_saves_post_type(mongo):
    mongo.records["resources"] = {
        "_id": ObjectId(VALID_ID),
        "status": "published",
        "post_type": "documento",
    }
    mongo.records["users"] = {"favorites": []}

    _payload, status = services.set_favorite(
        "alice", {"type": "resources", "id": VALID_ID, "view": "grid"}
    )

    assert status == 200
    assert len(mongo.operators) == 1
    _coll, _filters, operator = mongo.operators[0]
    assert operator["$addToSet"]["favorites"]["post_type"] == "documento"


def test_updating_existing_favorite_backfills_post_type(mongo):
    mongo.records["resources"] = {
        "_id": ObjectId(VALID_ID),
        "status": "published",
        "post_type": "fondo",
    }
    mongo.records["users"] = {
        "favorites": [{"type": "resources", "id": VALID_ID, "view": "grid"}]
    }

    _payload, status = services.set_favorite(
        "alice", {"type": "resources", "id": VALID_ID}
    )

    assert status == 200
    assert len(mongo.operators) == 1
    _coll, _filters, operator = mongo.operators[0]
    assert operator == {"$set": {"favorites.$.post_type": "fondo"}}


def test_get_favorites_returns_post_type(mongo):
    mongo.records["users"] = {
        "favorites": [
            {"type": "resources", "id": VALID_ID, "view": "grid", "post_type": "documento"}
        ]
    }
    mongo.collections["resources"] = [
        {
            "_id": ObjectId(VALID_ID),
            "post_type": "documento",
            "metadata": {"firstLevel": {"title": "A title"}},
        }
    ]

    payload, status = services.get_favorites("alice", {"type": "resources", "page": 0})

    assert status == 200
    assert payload["results"][0]["post_type"] == "documento"


def test_the_total_and_the_pages_count_only_what_the_caller_may_open(mongo, monkeypatch):
    monkeypatch.setattr(
        services, "_may_see_favorite",
        lambda collection, target, user: target.get("accessRights") is None,
    )
    ids = [ObjectId() for _ in range(services.PAGE_SIZE + 5)]
    mongo.records["users"] = {"favorites": [{"type": "resources", "id": str(i)} for i in ids]}
    mongo.collections["resources"] = [
        {"_id": i, "accessRights": "reserved" if n < 3 else None} for n, i in enumerate(ids)
    ]

    first, _status = services.get_favorites("alice", {"type": "resources", "page": 0})
    second, _status = services.get_favorites("alice", {"type": "resources", "page": 1})
    everything, _status = services.get_favorites("alice", {"type": "resources", "all": True})

    assert first["total"] == second["total"] == everything["total"] == len(ids) - 3
    assert len(first["results"]) == services.PAGE_SIZE
    assert [r["id"] for r in first["results"] + second["results"]] == [
        r["id"] for r in everything["results"]
    ]

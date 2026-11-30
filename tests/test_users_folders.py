"""Personal folders (collections/tags) for organising favourites and snaps."""

from __future__ import annotations

import datetime

import pytest
from bson.objectid import ObjectId

from archihub.api.snaps import services as snap_services
from archihub.api.users import folders as folder_services
from archihub.api.users import services as user_services
from archihub.core.security.jwt import ROLE_FAILURE_STATUS

FOLDER_1 = "6a70b8c3497d4440325c9401"
FOLDER_2 = "6a70b8c3497d4440325c9402"
FOLDER_3 = "6a70b8c3497d4440325c9403"
RECORD_ID = "6a70b8c3497d4440325c94b1"
RESOURCE_ID = "6a70b8c3497d4440325c94c1"
SNAP_ID = "6a70b8c3497d4440325c94a1"


class FakeInsert:
    def __init__(self, inserted_id):
        self.inserted_id = inserted_id


class InMemoryMongo:
    """Minimal in-memory Mongo stub supporting user_folders, users, snaps, resources."""

    def __init__(self):
        self.collections: dict[str, list[dict]] = {
            "user_folders": [],
            "users": [],
            "snaps": [],
            "resources": [],
        }
        self._id_seq = iter([ObjectId(FOLDER_1), ObjectId(FOLDER_2), ObjectId(FOLDER_3)])

    def _matches(self, doc: dict, filters: dict) -> bool:
        for key, expected in (filters or {}).items():
            if key == "$or":
                if not any(self._matches(doc, clause) for clause in expected):
                    return False
                continue
            val = doc.get(key)
            if isinstance(expected, dict):
                if "$in" in expected:
                    if val not in expected["$in"]:
                        return False
                if "$ne" in expected:
                    if val == expected["$ne"]:
                        return False
                if "$exists" in expected:
                    exists = key in doc
                    if exists != expected["$exists"]:
                        return False
            elif key == "favorites.folders":
                if not any(expected in (f.get("folders") or []) for f in (doc.get("favorites") or [])):
                    return False
            elif key == "favorites" and isinstance(expected, dict) and "$elemMatch" in expected:
                match_spec = expected["$elemMatch"]
                if not any(
                    all(f.get(mk) == mv for mk, mv in match_spec.items())
                    for f in (doc.get("favorites") or [])
                ):
                    return False
            else:
                if isinstance(val, list) and not isinstance(expected, list):
                    if expected not in val:
                        return False
                elif val != expected:
                    return False
        return True

    def get_record(self, collection: str, filters: dict | None = None, fields=None):
        for doc in self.collections.get(collection, []):
            if self._matches(doc, filters or {}):
                return dict(doc)
        return None

    def get_all_records(
        self, collection: str, filters: dict | None = None, sort=None, limit=0, skip=0, fields=None
    ):
        rows = [dict(d) for d in self.collections.get(collection, []) if self._matches(d, filters or {})]
        if skip:
            rows = rows[skip:]
        if limit:
            rows = rows[:limit]
        return rows

    def count(self, collection: str, filters: dict | None = None) -> int:
        return sum(1 for d in self.collections.get(collection, []) if self._matches(d, filters or {}))

    def insert_record(self, collection: str, record: dict):
        doc = dict(record)
        if "_id" not in doc:
            doc["_id"] = next(self._id_seq, ObjectId())
        self.collections.setdefault(collection, []).append(doc)
        return FakeInsert(doc["_id"])

    def update_record(self, collection: str, filters: dict, update_model: dict):
        for doc in self.collections.get(collection, []):
            if self._matches(doc, filters):
                doc.update(update_model)
                break

    def update_record_operator(self, collection: str, filters: dict, operator: dict, **kwargs):
        for doc in self.collections.get(collection, []):
            if not self._matches(doc, filters):
                continue
            if "$addToSet" in operator:
                for field, value in operator["$addToSet"].items():
                    lst = doc.setdefault(field, [])
                    if value not in lst:
                        lst.append(value)
            if "$set" in operator:
                for path, value in operator["$set"].items():
                    if path == "favorites.$.folders":
                        elem = (filters.get("favorites") or {}).get("$elemMatch") or {}
                        for fav in doc.get("favorites") or []:
                            if all(fav.get(k) == v for k, v in elem.items()):
                                fav["folders"] = list(value)
            if "$pull" in operator:
                for path, value in operator["$pull"].items():
                    if path == "favorites.$[].folders":
                        for fav in doc.get("favorites") or []:
                            if "folders" in fav and value in fav["folders"]:
                                fav["folders"] = [x for x in fav["folders"] if x != value]
            break

    def update_records_operator(self, collection: str, filters: dict, operator: dict, **kwargs):
        for doc in self.collections.get(collection, []):
            if not self._matches(doc, filters):
                continue
            if "$pull" in operator:
                for field, value in operator["$pull"].items():
                    if isinstance(doc.get(field), list):
                        doc[field] = [x for x in doc[field] if x != value]

    def delete_record(self, collection: str, filters: dict):
        rows = self.collections.get(collection, [])
        for idx, doc in enumerate(rows):
            if self._matches(doc, filters):
                rows.pop(idx)
                break

    def delete_records(self, collection: str, filters: dict):
        self.collections[collection] = [
            d for d in self.collections.get(collection, []) if not self._matches(d, filters)
        ]


@pytest.fixture
def fake_mongo(monkeypatch):
    db = InMemoryMongo()
    db.collections["users"].append({"username": "alice", "favorites": []})
    db.collections["users"].append({"username": "bob", "favorites": []})
    db.collections["resources"].append(
        {"_id": ObjectId(RESOURCE_ID), "status": "published", "metadata": {"firstLevel": {"title": "Doc 1"}}}
    )
    monkeypatch.setattr(folder_services, "_mongo", lambda: db)
    monkeypatch.setattr(folder_services, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(user_services, "_mongo", lambda: db)
    monkeypatch.setattr(user_services, "_may_see_favorite", lambda *a, **k: True)
    monkeypatch.setattr(snap_services, "_mongo", lambda: db)
    monkeypatch.setattr(snap_services, "_audit", lambda *a, **k: None)
    return db


# ---------------------------------------------------------------------------
# Folder CRUD & privacy
# ---------------------------------------------------------------------------


def test_create_list_rename_and_duplicate_checks(fake_mongo):
    payload, status = folder_services.create_folder("alice", {"name": "  Tesis  ", "color": "#ff0"})
    assert status == 201
    assert payload["folder"]["name"] == "Tesis"
    assert payload["folder"]["color"] == "#ff0"

    # Case/whitespace duplicate for same user is rejected
    _, dup_status = folder_services.create_folder("alice", {"name": "tesis"})
    assert dup_status == 409

    # Same name for another user is allowed
    bob_payload, bob_status = folder_services.create_folder("bob", {"name": "Tesis"})
    assert bob_status == 201

    # Listing only shows caller's folders
    alice_list, _ = folder_services.list_folders("alice")
    assert alice_list["total"] == 1
    assert alice_list["results"][0]["id"] == payload["id"]

    # Bob cannot rename Alice's folder
    _, denied_status = folder_services.update_folder("bob", payload["id"], {"name": "Hacked"})
    assert denied_status == ROLE_FAILURE_STATUS

    # Alice can rename her folder
    upd, upd_status = folder_services.update_folder("alice", payload["id"], {"name": "Tesis 2026"})
    assert upd_status == 200
    assert upd["folder"]["name"] == "Tesis 2026"
    assert bob_payload["id"] != payload["id"]


def test_invalid_folder_names_rejected(fake_mongo):
    for bad in ("", "   ", None, "x" * 81):
        _, status = folder_services.create_folder("alice", {"name": bad})
        assert status == 400


# ---------------------------------------------------------------------------
# Tagging favourites and snaps + cascade delete
# ---------------------------------------------------------------------------


def test_favorites_and_snaps_folder_tagging_and_filtering(fake_mongo):
    f1, _ = folder_services.create_folder("alice", {"name": "Archivo"})
    f2, _ = folder_services.create_folder("alice", {"name": "Urgente"})
    bob_f, _ = folder_services.create_folder("bob", {"name": "Privada"})
    f1_id, f2_id, bob_f_id = f1["id"], f2["id"], bob_f["id"]

    # Cannot tag a favourite with Bob's folder
    _, bad_fav = user_services.set_favorite(
        "alice", {"type": "resources", "id": RESOURCE_ID, "folders": [bob_f_id]}
    )
    assert bad_fav == 404

    # Tag favourite with two folders (with duplicates -> deduplicated)
    _, ok_fav = user_services.set_favorite(
        "alice", {"type": "resources", "id": RESOURCE_ID, "folders": [f1_id, f2_id, f1_id]}
    )
    assert ok_fav == 200

    # Filter favourites by folder_id
    res_f1, _ = user_services.get_favorites(
        "alice", {"type": "resources", "page": 0, "folder_id": f1_id}
    )
    assert res_f1["total"] == 1
    assert res_f1["results"][0]["folders"] == [f1_id, f2_id]

    res_unassigned, _ = user_services.get_favorites(
        "alice", {"type": "resources", "page": 0, "unassigned": True}
    )
    assert res_unassigned["total"] == 0

    # Update favourite folders to []
    upd_fav, upd_status = user_services.set_favorite_folders(
        "alice", {"type": "resources", "id": RESOURCE_ID, "folders": []}
    )
    assert upd_status == 200
    assert upd_fav["folders"] == []

    # Re-assign f1 to favourite and create a snap with f1 + f2
    user_services.set_favorite_folders(
        "alice", {"type": "resources", "id": RESOURCE_ID, "folders": [f1_id]}
    )
    fake_mongo.collections["snaps"].append(
        {
            "_id": ObjectId(SNAP_ID),
            "user": "alice",
            "record_id": RECORD_ID,
            "record_name": "Folio 1",
            "type": "document",
            "data": {"page": 1},
            "folders": [f1_id, f2_id],
            "createdAt": datetime.datetime.now(datetime.timezone.utc),
        }
    )

    # Filter snaps by folder_id without requiring type
    snaps_f2, s_status = snap_services.list_for_user("alice", {"folder_id": f2_id})
    assert s_status == 200
    assert snaps_f2["total"] == 1
    assert snaps_f2["results"][0]["folders"] == [f1_id, f2_id]

    # Folder counts reflect 1 favourite + 1 snap in f1
    folders_list, _ = folder_services.list_folders("alice")
    by_id = {f["id"]: f for f in folders_list["results"]}
    assert by_id[f1_id]["favorites_count"] == 1
    assert by_id[f1_id]["snaps_count"] == 1
    assert by_id[f1_id]["items_count"] == 2

    # Unified items endpoint
    items, items_status = folder_services.list_folder_items("alice", f1_id)
    assert items_status == 200
    assert len(items["favorites"]) == 1
    assert len(items["snaps"]) == 1

    # Deleting f1 removes it from both favourites and snaps
    _, del_status = folder_services.delete_folder("alice", f1_id)
    assert del_status == 200

    res_after, _ = user_services.get_favorites("alice", {"type": "resources", "page": 0})
    assert res_after["results"][0]["folders"] == []
    snaps_after, _ = snap_services.list_for_user("alice", {"type": "document"})
    assert snaps_after["results"][0]["folders"] == [f2_id]

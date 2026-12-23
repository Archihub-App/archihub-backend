"""Saved views.

Two of the six routes are unauthenticated, and that is what shapes the tests.
The thumbnail section pins that a public response only ever carries the
thumbnail of a record attached to that view.
"""

from __future__ import annotations

import base64

import pytest
from bson.objectid import ObjectId

from archihub.api.views import services

VIEW_ID = "6a70b833497d4440325c94b1"
OWN_RECORD = "6a70b833497d4440325c94c1"
FOREIGN_RECORD = "6a70b833497d4440325c94c2"


class FakeInsert:
    def __init__(self, inserted_id):
        self.inserted_id = inserted_id


class FakeMongo:
    def __init__(self):
        self.views: dict[str, dict] = {}
        self.by_slug: dict[str, dict] = {}
        self.records: dict[str, dict] = {}
        self.inserted: list[dict] = []
        self.updates: list[tuple[dict, dict]] = []
        self.deleted: list[dict] = []
        self.counts: dict = {}
        self.reserved_types: list[str] = []

    def get_record(self, collection, filters=None, fields=None):
        filters = filters or {}
        if collection == "views":
            if "slug" in filters:
                return self.by_slug.get(filters["slug"])
            return self.views.get(str(filters.get("_id")))
        return self.records.get(str(filters.get("_id")))

    def get_all_records(self, collection, filters=None, sort=None, limit=0, skip=0, fields=None):
        return list(self.views.values())

    def count(self, collection, filters=None):
        kind = (filters or {}).get("processing.fileProcessing.type")
        if kind is None:
            return self.counts.get("total", 0)
        return self.counts.get(kind, 0)

    def distinct(self, collection, field, filters=None):
        assert (collection, field) == ("post_types", "slug")
        return list(self.reserved_types)

    def insert_record(self, collection, record):
        self.inserted.append(record)
        return FakeInsert(ObjectId(VIEW_ID))

    def update_record(self, collection, filters, update):
        self.updates.append((filters, update))

    def delete_record(self, collection, filters):
        self.deleted.append(filters)


@pytest.fixture
def mongo(monkeypatch):
    fake = FakeMongo()
    # Whatever else is read on the way comes from here too, never from a server.
    monkeypatch.setattr("archihub.infra.mongo.get_mongo", lambda *a, **k: fake)
    monkeypatch.setattr(services, "_mongo", lambda: fake)
    monkeypatch.setattr(services, "_audit", lambda *a, **k: None)
    monkeypatch.setattr("archihub.api.resources.access._mongo", lambda: fake)
    monkeypatch.setattr("archihub.api.resources.access.restricted_ancestors", lambda: [])
    return fake


@pytest.fixture
def derives(monkeypatch):
    """A working `filesProcessing`: the thumbnail derives successfully.

    Stubbed at `_derive_thumbnail` because the real one goes through the plugin
    interop registry and then re-reads Mongo; the tests that use this are about
    what `create`/`update` do with the *outcome*, not how it is produced. The
    outcome itself is covered separately below.
    """
    monkeypatch.setattr(services, "_derive_thumbnail", lambda attached, user: None)


@pytest.fixture
def media_root(tmp_path, monkeypatch):
    web = tmp_path / "web" / "2024"
    web.mkdir(parents=True)
    (web / "thumb_medium.jpg").write_bytes(b"jpeg-bytes")
    (tmp_path / "outside_medium.jpg").write_bytes(b"not yours")

    class Settings:
        web_files_path = str(tmp_path / "web")

    monkeypatch.setattr(services, "get_settings", lambda: Settings())
    monkeypatch.setattr("archihub.core.files.get_settings", lambda: Settings())
    return tmp_path


def view(**overrides):
    document = {
        "_id": ObjectId(VIEW_ID),
        "name": "Photographs",
        "slug": "photographs",
        "description": "Every photograph",
        "parent": "",
        "root": "fondo",
        "visible": ["foto"],
        "defaultView": "list",
        "filesObj": [{"id": OWN_RECORD, "tag": "thumbnail"}],
    }
    document.update(overrides)
    return document


def image_record(record_id, parent_id=VIEW_ID, access_rights=None, path="2024/thumb"):
    return {
        "_id": ObjectId(record_id),
        "accessRights": access_rights,
        "parent": [{"id": parent_id, "post_type": "view"}] if parent_id else [],
        "processing": {"fileProcessing": {"type": "image", "path": path}},
    }


# ---------------------------------------------------------------------------
# Thumbnails
# ---------------------------------------------------------------------------


def test_a_views_own_thumbnail_is_served_inline(mongo, media_root):
    mongo.records[OWN_RECORD] = image_record(OWN_RECORD)

    thumbnail = services._thumbnail(view())

    assert thumbnail.startswith("data:image/jpeg;base64,")
    assert base64.b64decode(thumbnail.split(",", 1)[1]) == b"jpeg-bytes"


def test_a_record_not_attached_to_the_view_is_never_served(mongo, media_root):
    """`GET /views` is unauthenticated, so the thumbnail it serves must be a
    record attached to that view.
    """
    mongo.records[FOREIGN_RECORD] = image_record(FOREIGN_RECORD, parent_id="another-thing")

    assert services._thumbnail(view(filesObj=[{"id": FOREIGN_RECORD}])) is None


def test_a_restricted_record_is_never_a_thumbnail(mongo, media_root):
    """A thumbnail is published anonymously, whatever the view says."""
    mongo.records[OWN_RECORD] = image_record(OWN_RECORD, access_rights="reserved")

    assert services._thumbnail(view()) is None


def test_an_unprocessed_thumbnail_renders_as_no_image(mongo, media_root):
    record = image_record(OWN_RECORD)
    record["processing"] = {}
    mongo.records[OWN_RECORD] = record

    assert services._thumbnail(view()) is None


def test_a_stored_path_that_climbs_out_is_refused(mongo, media_root):
    mongo.records[OWN_RECORD] = image_record(OWN_RECORD, path="../../outside")

    assert services._thumbnail(view()) is None


def test_a_view_with_no_files_has_no_thumbnail(mongo, media_root):
    assert services._thumbnail(view(filesObj=[])) is None


def test_the_thumbnail_tag_is_preferred_over_the_first_file(mongo, media_root):
    mongo.records[FOREIGN_RECORD] = image_record(FOREIGN_RECORD, path="2024/other")
    mongo.records[OWN_RECORD] = image_record(OWN_RECORD)

    thumbnail = services._thumbnail(
        view(filesObj=[{"id": FOREIGN_RECORD}, {"id": OWN_RECORD, "tag": "thumbnail"}])
    )

    assert thumbnail is not None


def test_the_listing_never_exposes_file_entries(mongo, media_root):
    mongo.views[VIEW_ID] = view()
    mongo.records[OWN_RECORD] = image_record(OWN_RECORD)

    payload, status = services.get_all()

    assert status == 200
    assert set(payload[0]) == {
        "id",
        "name",
        "description",
        "slug",
        "thumbnail",
        "recordsCount",
    }


def test_the_listing_includes_published_public_records_count(mongo, media_root):
    mongo.views[VIEW_ID] = view(visible=["foto", "documento"], parent="fondo-1")
    captured = []

    def counting(collection, filters=None):
        captured.append((collection, filters))
        return 42

    mongo.count = counting

    payload, status = services.get_all()

    assert status == 200
    assert payload[0]["recordsCount"] == 42
    assert len(captured) == 1
    collection, filters = captured[0]
    assert collection == "resources"
    assert filters["status"] == "published"
    assert filters["parents.id"] == "fondo-1"
    assert filters["post_type"] == {"$in": ["documento", "foto"]}
    assert filters["$and"], "the access rule is missing from the count"


def test_the_records_count_leaves_out_what_an_ancestor_reserves(mongo, media_root, monkeypatch):
    """The listing is public: its number may not include inherited restrictions."""
    from archihub.api.resources import access

    reserved = {"id": "fondo-reservado", "accessRights": "reservado", "parents": []}
    monkeypatch.setattr(access, "restricted_ancestors", lambda: [reserved])
    mongo.views[VIEW_ID] = view(visible=["foto"])
    captured = []
    mongo.count = lambda collection, filters=None: captured.append(filters) or 1

    services.get_all()

    assert captured[0]["$and"] == [access.access_rights_clause(None)]
    assert "fondo-reservado" in str(captured[0])


@pytest.mark.parametrize(
    ("visible", "expected"),
    [(["foto", "acta"], {"$in": ["foto"]}), (["acta"], {"$in": []}), ([], {"$nin": ["acta"]})],
)
def test_the_records_count_leaves_out_types_reserved_by_role(mongo, media_root, visible, expected):
    mongo.reserved_types = ["acta"]
    mongo.views[VIEW_ID] = view(visible=visible, parent="fondo-1")
    captured = []
    mongo.count = lambda collection, filters=None: captured.append(filters) or 1

    services.get_all()

    assert captured[0]["post_type"] == expected


def test_the_listing_uses_cached_records_count(mongo, media_root, monkeypatch):
    import archihub.infra.cache as cache_module

    mongo.views[VIEW_ID] = view(visible=["foto", "documento"], parent="fondo-1")
    store = {}
    mongo_calls = []

    class Client:
        enabled = True

        def lookup(self, prefix, collections, fingerprint):
            key = (prefix, collections, fingerprint)
            return key, store.get(key)

        def set(self, key, value, ttl):
            store[key] = value

    monkeypatch.setattr(cache_module, "get_cache", lambda: Client())

    def counting(collection, filters=None):
        mongo_calls.append(collection)
        return 17

    mongo.count = counting

    first, status1 = services.get_all()
    second, status2 = services.get_all()

    assert status1 == 200 and status2 == 200
    assert first[0]["recordsCount"] == 17
    assert second[0]["recordsCount"] == 17
    assert len(mongo_calls) == 1
    assert services._count_resources.cache_collections == ("resources", "post_types")


def test_the_listing_returns_zero_records_count_when_unscoped(mongo, media_root):
    mongo.views[VIEW_ID] = view(visible=[], parent="")
    called = []

    def counting(collection, filters=None):
        called.append(collection)
        return 99

    mongo.count = counting

    payload, status = services.get_all()

    assert status == 200
    assert payload[0]["recordsCount"] == 0
    assert called == []


# ---------------------------------------------------------------------------
# What a client may set
# ---------------------------------------------------------------------------


def test_a_client_cannot_set_files_obj_on_create(mongo):
    payload, status = services.create(
        {"name": "V", "slug": "v", "root": "fondo", "filesObj": [{"id": FOREIGN_RECORD}]},
        "alice",
    )

    assert status == 201
    assert mongo.inserted[0]["filesObj"] == []


def test_a_client_cannot_set_files_obj_on_update(mongo):
    mongo.views[VIEW_ID] = view()

    payload, status = services.update(
        VIEW_ID, {"name": "Renamed", "filesObj": [{"id": FOREIGN_RECORD}]}, "alice"
    )

    assert status == 200
    _filters, update = mongo.updates[0]
    assert "filesObj" not in update
    assert update["name"] == "Renamed"


def test_creating_without_a_required_field_is_refused(mongo):
    payload, status = services.create({"name": "V", "slug": "v"}, "alice")

    assert status == 400
    assert mongo.inserted == []


def test_a_duplicate_slug_is_refused(mongo):
    """The slug is how the public route addresses a view."""
    mongo.by_slug["taken"] = view(slug="taken")

    payload, status = services.create(
        {"name": "V", "slug": "taken", "root": "fondo"}, "alice"
    )

    assert status == 409
    assert mongo.inserted == []


def test_renaming_a_slug_onto_an_existing_one_is_refused(mongo):
    mongo.views[VIEW_ID] = view()
    mongo.by_slug["taken"] = {"_id": ObjectId(FOREIGN_RECORD)}

    payload, status = services.update(VIEW_ID, {"slug": "taken"}, "alice")

    assert status == 409
    assert mongo.updates == []


def test_keeping_your_own_slug_is_not_a_clash(mongo):
    mongo.views[VIEW_ID] = view()
    mongo.by_slug["photographs"] = view()

    payload, status = services.update(VIEW_ID, {"slug": "photographs"}, "alice")

    assert status == 200


def test_an_update_with_nothing_in_it_is_refused(mongo):
    mongo.views[VIEW_ID] = view()

    payload, status = services.update(VIEW_ID, {"unknownField": 1}, "alice")

    assert status == 400
    assert mongo.updates == []


def test_visible_must_be_a_list(mongo):
    mongo.views[VIEW_ID] = view()

    payload, status = services.update(VIEW_ID, {"visible": "foto"}, "alice")

    assert status == 400


# ---------------------------------------------------------------------------
# Thumbnails on write
# ---------------------------------------------------------------------------


class FakeUpload:
    def __init__(self, filename):
        self.filename = filename


@pytest.mark.parametrize("filename", ["evil.exe", "notes.pdf", "archive.zip", "script.svg"])
def test_a_thumbnail_that_is_not_an_image_is_refused(mongo, filename):
    payload, status = services.create(
        {"name": "V", "slug": "v", "root": "fondo"}, "alice", [FakeUpload(filename)]
    )

    assert status == 400
    assert mongo.inserted == []


def test_more_than_one_thumbnail_is_refused(mongo):
    payload, status = services.create(
        {"name": "V", "slug": "v", "root": "fondo"},
        "alice",
        [FakeUpload("a.jpg"), FakeUpload("b.jpg")],
    )

    assert status == 400


def test_an_image_thumbnail_is_attached_and_recorded(mongo, derives, monkeypatch):
    attached = []

    def fake_attach(view_id, incoming, user, resource=None):
        attached.append((view_id, resource))
        return [{"id": OWN_RECORD, "tag": "thumbnail"}]

    monkeypatch.setattr("archihub.api.records.storage.attach_files", fake_attach)

    payload, status = services.create(
        {"name": "V", "slug": "v", "root": "fondo"}, "alice", [FakeUpload("cover.jpg")]
    )

    assert status == 201
    # Inserted first, so the file has a real parent id to attach to.
    assert attached[0][0] == VIEW_ID
    _filters, update = mongo.updates[0]
    assert update["filesObj"] == [{"id": OWN_RECORD, "tag": "thumbnail"}]


def test_a_failed_attachment_rolls_the_view_back(mongo, monkeypatch):
    """A save the user was told had failed must not leave a view behind."""
    def explode(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr("archihub.api.records.storage.attach_files", explode)

    with pytest.raises(RuntimeError):
        services.create(
            {"name": "V", "slug": "v", "root": "fondo"}, "alice", [FakeUpload("cover.jpg")]
        )

    assert mongo.deleted


def test_replacing_a_thumbnail_detaches_the_old_one(mongo, derives, monkeypatch):
    detached = []
    monkeypatch.setattr(
        "archihub.api.records.storage.detach_from_parent",
        lambda record_id, parent_id, user: detached.append((record_id, parent_id)),
    )
    monkeypatch.setattr(
        "archihub.api.records.storage.attach_files",
        lambda *a, **k: [{"id": FOREIGN_RECORD, "tag": "thumbnail"}],
    )
    mongo.views[VIEW_ID] = view()

    payload, status = services.update(VIEW_ID, {}, "alice", [FakeUpload("new.png")])

    assert status == 200
    assert detached == [(OWN_RECORD, VIEW_ID)]


@pytest.mark.parametrize("failure", ["storing", "deriving"])
def test_a_failed_replacement_leaves_the_current_thumbnail(mongo, monkeypatch, failure):
    detached = []
    monkeypatch.setattr(
        "archihub.api.records.storage.detach_from_parent",
        lambda record_id, parent_id, user: detached.append(record_id),
    )

    def attach(*args, **kwargs):
        if failure == "storing":
            raise RuntimeError("disk full")
        return [{"id": FOREIGN_RECORD, "tag": "thumbnail"}]

    monkeypatch.setattr("archihub.api.records.storage.attach_files", attach)
    monkeypatch.setattr(services, "_derive_thumbnail", lambda attached, user: "no")
    mongo.views[VIEW_ID] = view()

    if failure == "storing":
        with pytest.raises(RuntimeError):
            services.update(VIEW_ID, {}, "alice", [FakeUpload("new.png")])
    else:
        assert services.update(VIEW_ID, {}, "alice", [FakeUpload("new.png")])[1] == 500

    assert OWN_RECORD not in detached
    assert mongo.updates == []


@pytest.mark.parametrize("problem", [None, "no"])
def test_uploading_the_same_image_again_keeps_it(mongo, monkeypatch, problem):
    """Equal bytes are one record, so the new thumbnail is the current one."""
    detached = []
    monkeypatch.setattr(
        "archihub.api.records.storage.detach_from_parent",
        lambda record_id, parent_id, user: detached.append(record_id),
    )
    monkeypatch.setattr(
        "archihub.api.records.storage.attach_files",
        lambda *a, **k: [{"id": OWN_RECORD, "tag": "thumbnail"}],
    )
    monkeypatch.setattr(services, "_derive_thumbnail", lambda attached, user: problem)
    mongo.views[VIEW_ID] = view()

    services.update(VIEW_ID, {}, "alice", [FakeUpload("same.png")])

    assert detached == []


@pytest.mark.parametrize(
    "change",
    [{"name": ""}, {"slug": None}, {"slug": {"$ne": 1}}, {"parent": {"id": 1}}, {"root": ""},
     {"visible": [{"slug": "foto"}]}],
)
def test_an_edit_cannot_leave_a_view_unusable(mongo, change):
    mongo.views[VIEW_ID] = view()

    assert services.update(VIEW_ID, change, "alice")[1] == 400
    assert mongo.updates == []


# ---------------------------------------------------------------------------
# Deleting
# ---------------------------------------------------------------------------


def test_deleting_a_view_retires_its_thumbnail(mongo, monkeypatch):
    detached = []
    monkeypatch.setattr(
        "archihub.api.records.storage.detach_from_parent",
        lambda record_id, parent_id, user: detached.append(record_id),
    )
    mongo.views[VIEW_ID] = view()

    payload, status = services.delete(VIEW_ID, "alice")

    assert status == 200
    assert detached == [OWN_RECORD]
    assert mongo.deleted


def test_deleting_a_view_that_does_not_exist_is_a_404(mongo):
    """A stale id is reported, not answered with a success."""
    payload, status = services.delete(VIEW_ID, "alice")

    assert status == 404
    assert mongo.deleted == []


def test_a_malformed_view_id_is_a_404(mongo):
    assert services.delete("not-an-id", "alice")[1] == 404
    assert services.get("not-an-id")[1] == 404
    assert services.update("not-an-id", {"name": "x"}, "alice")[1] == 404


# ---------------------------------------------------------------------------
# View info (public)
# ---------------------------------------------------------------------------


@pytest.fixture
def types(monkeypatch):
    catalogue = {
        "foto": {
            "slug": "foto",
            "name": "Photograph",
            "description": "A photograph",
            "icon": "camera",
            "form": "foto-form",
            "metadata": {"slug": "foto-form", "name": "Photograph form", "fields": [{"destiny": "t"}]},
        }
    }
    monkeypatch.setattr(
        "archihub.api.types.services.get_by_slug", lambda slug: catalogue.get(slug)
    )
    monkeypatch.setattr("archihub.api.types.services.get_parents", lambda pt: [])
    monkeypatch.setattr("archihub.api.types.services.get_icon", lambda slug: "folder")
    return catalogue


def test_an_unknown_slug_is_a_404_not_a_500(mongo, types):
    """An unknown slug is a 404."""
    payload, status = services.get_view_info("nonexistent")

    assert status == 404


def test_view_info_describes_its_content_types(mongo, types):
    mongo.by_slug["photographs"] = view()

    payload, status = services.get_view_info("photographs")

    assert status == 200
    assert payload["types"][0]["name"] == "Photograph"
    assert payload["forms"]["forms"] == [{"slug": "foto-form", "name": "Photograph form"}]
    assert "visible" not in payload


def test_a_view_naming_a_deleted_content_type_still_renders(mongo, types):
    """A dangling reference does not take the screen down."""
    mongo.by_slug["photographs"] = view(visible=["foto", "removed"])

    payload, status = services.get_view_info("photographs")

    assert status == 200
    assert [t["slug"] for t in payload["types"]] == ["foto"]


@pytest.mark.parametrize("parent", ["", "6a70b833497d4440325c94d1"])
def test_file_counts_exclude_restricted_material(mongo, types, monkeypatch, parent):
    """PUBLIC route, so it counts public material only: a file under a resource
    an anonymous visitor may not open is left out like a restricted file is."""
    mongo.by_slug["photographs"] = view(parent=parent)
    mongo.reserved_types = ["reserved"]
    captured = []
    asked = []

    def counting(collection, filters=None):
        captured.append(filters)
        return 3

    def closed(collection, filters=None, fields=None, **kwargs):
        asked.append((collection, filters))
        return [{"_id": ObjectId(FOREIGN_RECORD)}]

    monkeypatch.setattr(
        "archihub.api.resources.access.access_rights_clause", lambda user: {"rights of": user}
    )
    mongo.count = counting
    mongo.get_all_records = closed

    payload, status = services.get_view_info("photographs")

    assert status == 200
    assert len(captured) == len(services.COUNTED_FILE_TYPES) + 1
    for filters in captured:
        assert filters["accessRights"] == {"$in": [None, "", []]}
        assert filters["status"] == {"$ne": "deleted"}
        assert filters["temporary"] == {"$ne": True}
        assert filters["parent.id"] == {"$nin": [FOREIGN_RECORD]}
        assert ("$or" in filters) == bool(parent)
    ((collection, filters),) = asked
    assert collection == "resources"
    assert filters["$nor"] == [
        {
            "status": "published",
            "post_type": {"$nin": ["reserved"]},
            "$and": [{"rights of": None}],
        }
    ]


def test_a_view_whose_root_type_was_deleted_has_no_icon(mongo, types, monkeypatch):
    mongo.by_slug["photographs"] = view()
    monkeypatch.setattr(
        "archihub.api.types.services.get_icon", lambda slug: ({"msg": "Post type not found"}, 404)
    )

    payload, status = services.get_view_info("photographs")

    assert status == 200
    assert payload["icon"] is None


def test_counts_are_ranked_with_the_commonest_first(mongo, types):
    mongo.by_slug["photographs"] = view()
    mongo.counts = {"image": 9, "document": 4, "audio": 1, "total": 14}

    payload, _status = services.get_view_info("photographs")

    assert [entry["_id"] for entry in payload["files"]["data"][:2]] == ["image", "document"]


# ---------------------------------------------------------------------------
# Deriving the thumbnail
#
# Attaching the file is NOT enough to make it visible. `_thumbnail` serves
# `<web_files>/<path>_medium.jpg`, which exists only after processing - and it
# treats a missing derivative as "not ready yet" and returns None. So a view
# whose image was merely stored renders with no image, permanently, and nothing
# anywhere reports a problem. That is what this section exists to prevent.
#
# The two automatic paths in `filesProcessing` cannot cover it: both select
# RESOURCES by content type, and a view is not a resource.
# ---------------------------------------------------------------------------


@pytest.fixture
def attaches(monkeypatch):
    def fake_attach(view_id, incoming, user, resource=None):
        return [{"id": OWN_RECORD, "tag": "thumbnail"}]

    monkeypatch.setattr("archihub.api.records.storage.attach_files", fake_attach)
    detached = []
    monkeypatch.setattr(
        "archihub.api.records.storage.detach_from_parent",
        lambda record_id, parent_id, user: detached.append(record_id) or True,
    )
    return detached


def _processing(kind):
    """A records lookup answering with a given fileProcessing type."""
    return {"processing": {"fileProcessing": {"type": kind, "path": "2024/thumb"}}}


def test_the_upload_is_processed_before_the_view_is_reported_created(
    mongo, attaches, monkeypatch
):
    called = []
    monkeypatch.setattr(
        "archihub.plugins.framework.interop.derive_web_versions",
        lambda record: called.append(record) or True,
    )
    mongo.records[OWN_RECORD] = _processing("image") | {"mime": "image/jpeg", "filepath": "p"}

    _payload, status = services.create(
        {"name": "V", "slug": "v", "root": "fondo"}, "alice", [FakeUpload("cover.jpg")]
    )

    assert status == 201
    assert called, "the thumbnail was stored but never made renderable"


def test_a_view_whose_image_cannot_be_processed_is_not_created(mongo, attaches, monkeypatch):
    """Better no view than one with a permanently blank card the operator was
    told had saved."""
    monkeypatch.setattr(
        "archihub.plugins.framework.interop.derive_web_versions",
        lambda record: True,
    )
    # Processing ran but produced something that is not an image.
    mongo.records[OWN_RECORD] = _processing("document") | {"mime": "image/jpeg", "filepath": "p"}

    payload, status = services.create(
        {"name": "V", "slug": "v", "root": "fondo"}, "alice", [FakeUpload("cover.jpg")]
    )

    assert status == 500
    assert payload["msg"] == services._("File processing failed for image")
    assert mongo.deleted, "the half-made view was left behind"


def test_an_inactive_files_processing_plugin_is_reported_not_crashed(
    mongo, attaches, monkeypatch
):
    """The capability follows plugin activation, so this is a real deployment
    state - not an internal error."""
    from archihub.plugins.framework import interop

    def unavailable(record):
        raise interop.CapabilityUnavailable("no provider")

    monkeypatch.setattr(interop, "derive_web_versions", unavailable)
    mongo.records[OWN_RECORD] = {"mime": "image/jpeg", "filepath": "p"}

    payload, status = services.create(
        {"name": "V", "slug": "v", "root": "fondo"}, "alice", [FakeUpload("cover.jpg")]
    )

    assert status == 500
    assert payload["msg"] == services._("File processing failed for image")


def test_a_processing_crash_does_not_escape_as_a_500_traceback(mongo, attaches, monkeypatch):
    monkeypatch.setattr(
        "archihub.plugins.framework.interop.derive_web_versions",
        lambda record: (_ for _ in ()).throw(RuntimeError("imagemagick died")),
    )
    mongo.records[OWN_RECORD] = {"mime": "image/jpeg", "filepath": "p"}

    payload, status = services.create(
        {"name": "V", "slug": "v", "root": "fondo"}, "alice", [FakeUpload("cover.jpg")]
    )

    assert status == 500
    assert payload["msg"] == services._("File processing failed for image")


def test_a_view_with_no_upload_needs_no_processing(mongo, monkeypatch):
    """Only the image path touches the plugin; a plain view must not require
    filesProcessing to be active at all."""
    def explode(record):
        raise AssertionError("processing must not be attempted without an upload")

    monkeypatch.setattr("archihub.plugins.framework.interop.derive_web_versions", explode)

    _payload, status = services.create(
        {"name": "V", "slug": "v", "root": "fondo"}, "alice", None
    )

    assert status == 201


def test_replacing_a_thumbnail_processes_the_new_one(mongo, attaches, monkeypatch):
    called = []
    monkeypatch.setattr(
        "archihub.plugins.framework.interop.derive_web_versions",
        lambda record: called.append(record) or True,
    )
    mongo.views[VIEW_ID] = view()
    mongo.records[OWN_RECORD] = _processing("image") | {"mime": "image/jpeg", "filepath": "p"}

    _payload, status = services.update(
        VIEW_ID, {"name": "V"}, "alice", [FakeUpload("cover.jpg")]
    )

    assert status == 200
    assert called, "the replacement image was stored but never made renderable"

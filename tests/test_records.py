"""Reading records.

The access rule is the interesting part: a file is visible through the resources
it belongs to, so a record with no restriction of its own can still be reserved
because of where it is filed.
"""

from __future__ import annotations

import pytest
from bson.objectid import ObjectId

from archihub.api.records import access, media, services

RECORD_ID = "6a70b833497d4440325c94b1"
RESOURCE_ID = "6a70b833497d4440325c94c1"
ANCESTOR_ID = "6a70b833497d4440325c94d1"


class FakeMongo:
    def __init__(self):
        self.records: dict[str, dict] = {}
        self.resources: dict[str, dict] = {}
        self.types: list[dict] = []
        self.user: dict | None = None
        self.updates: list[tuple[dict, dict]] = []

    def get_record(self, collection, filters=None, fields=None):
        key = str((filters or {}).get("_id"))
        if collection == "resources":
            return self.resources.get(key)
        if collection == "users":
            return self.user
        return self.records.get(key)

    def get_all_records(self, collection, filters=None, sort=None, limit=0, skip=0, fields=None):
        if collection == "post_types":
            return list(self.types)
        if collection == "resources":
            wanted = {str(o) for o in (filters or {}).get("_id", {}).get("$in", [])}
            return [r for k, r in self.resources.items() if k in wanted]
        rows = list(self.records.values())
        ids = (filters or {}).get("_id", {})
        if isinstance(ids, dict) and "$in" in ids:
            wanted = {str(o) for o in ids["$in"]}
            rows = [r for r in rows if str(r["_id"]) in wanted]
        if "processing.fileProcessing.type" in (filters or {}):
            wanted_type = filters["processing.fileProcessing.type"]
            rows = [
                r for r in rows
                if ((r.get("processing") or {}).get("fileProcessing") or {}).get("type") == wanted_type
            ]
        if skip:
            rows = rows[skip:]
        if limit:
            rows = rows[:limit]
        return rows

    def count(self, collection, filters=None):
        return len(self.records)

    def update_record(self, collection, filters, update_model):
        self.updates.append((filters, update_model))


@pytest.fixture
def mongo(monkeypatch):
    fake = FakeMongo()
    monkeypatch.setattr(services, "_mongo", lambda: fake)
    monkeypatch.setattr(access, "_mongo", lambda: fake)
    monkeypatch.setattr("archihub.api.resources.access._mongo", lambda: fake)
    monkeypatch.setattr("archihub.api.resources.services._mongo", lambda: fake)
    monkeypatch.setattr("archihub.api.records.viewers._mongo", lambda: fake)
    monkeypatch.setattr(services, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(services, "_call_hook", lambda *a, **k: None)
    return fake


@pytest.fixture(autouse=True)
def as_nobody(monkeypatch):
    monkeypatch.setattr("archihub.api.users.services.has_role", lambda u, r: False)


@pytest.fixture
def as_admin(monkeypatch):
    monkeypatch.setattr("archihub.api.users.services.has_role", lambda u, r: r == "admin")


def record(**overrides):
    return {
        "_id": ObjectId(RECORD_ID),
        "name": "scan.jpg",
        "filepath": "2024/03/01/abc.jpg",
        "accessRights": None,
        "parent": [],
        "parents": [],
        **overrides,
    }


# ---------------------------------------------------------------------------
# Access
# ---------------------------------------------------------------------------


def test_an_unrestricted_record_is_visible(mongo):
    mongo.records[RECORD_ID] = record()
    mongo.user = {"accessRights": []}

    _payload, status = services.get_by_id(RECORD_ID, "alice")
    assert status == 200


def test_a_restricted_record_is_refused(mongo):
    mongo.records[RECORD_ID] = record(accessRights="reserved")
    mongo.user = {"accessRights": ["public"]}

    _payload, status = services.get_by_id(RECORD_ID, "alice")
    assert status == services.ROLE_FAILURE_STATUS


def test_holding_the_right_grants_access(mongo):
    mongo.records[RECORD_ID] = record(accessRights="reserved")
    mongo.user = {"accessRights": ["reserved"]}

    _payload, status = services.get_by_id(RECORD_ID, "alice")
    assert status == 200


def test_an_administrator_may_read_a_restricted_record(mongo, as_admin):
    """Administrators may read any record - a *role* check, not an access right.
    """
    mongo.records[RECORD_ID] = record(accessRights="reserved")
    mongo.user = {"accessRights": []}

    _payload, status = services.get_by_id(RECORD_ID, "admin")
    assert status == 200


def test_a_record_inherits_its_parents_restriction(mongo):
    """A file reachable from a reserved series is reserved, however it was
    reached."""
    mongo.records[RECORD_ID] = record(parent=[{"id": RESOURCE_ID}])
    mongo.resources[RESOURCE_ID] = {
        "_id": ObjectId(RESOURCE_ID), "accessRights": "reserved", "parents": [],
    }
    mongo.user = {"accessRights": ["public"]}

    _payload, status = services.get_by_id(RECORD_ID, "alice")
    assert status == services.ROLE_FAILURE_STATUS


def test_a_restriction_inherited_by_the_parent_from_its_own_ancestor_applies(mongo):
    mongo.records[RECORD_ID] = record(parent=[{"id": RESOURCE_ID}])
    mongo.resources[RESOURCE_ID] = {
        "_id": ObjectId(RESOURCE_ID),
        "accessRights": None,
        "parents": [{"id": ANCESTOR_ID}],
    }
    mongo.resources[ANCESTOR_ID] = {"_id": ObjectId(ANCESTOR_ID), "accessRights": "reserved"}
    mongo.user = {"accessRights": ["public"]}

    _payload, status = services.get_by_id(RECORD_ID, "alice")
    assert status == services.ROLE_FAILURE_STATUS


def test_a_dangling_parent_reference_does_not_deny_access(mongo):
    """It cannot grant access and it must not deny it; the record's other
    parents decide."""
    mongo.records[RECORD_ID] = record(parent=[{"id": "6a70b833497d4440325c94ff"}])
    mongo.user = {"accessRights": []}

    _payload, status = services.get_by_id(RECORD_ID, "alice")
    assert status == 200


@pytest.fixture
def role_lookup_forbidden(monkeypatch):
    def refuse(username, role):
        raise AssertionError(f"has_role consulted for {username!r}")

    monkeypatch.setattr("archihub.api.users.services.has_role", refuse)


def test_no_user_may_read_an_unrestricted_record(mongo, role_lookup_forbidden):
    mongo.records[RECORD_ID] = record(parent=[{"id": RESOURCE_ID}])
    mongo.resources[RESOURCE_ID] = {"_id": ObjectId(RESOURCE_ID), "accessRights": None, "parents": []}

    payload, status = services.get_by_id(RECORD_ID, None)
    assert status == 200
    assert payload["name"] == "scan.jpg"


def test_no_user_is_refused_a_restricted_record(mongo, role_lookup_forbidden):
    mongo.records[RECORD_ID] = record(accessRights="reserved")

    _payload, status = services.get_by_id(RECORD_ID, None)
    assert status == services.ROLE_FAILURE_STATUS


def test_no_user_is_refused_a_record_filed_under_a_restricted_resource(mongo, role_lookup_forbidden):
    mongo.records[RECORD_ID] = record(parent=[{"id": RESOURCE_ID}])
    mongo.resources[RESOURCE_ID] = {
        "_id": ObjectId(RESOURCE_ID), "accessRights": "reserved", "parents": [],
    }

    _payload, status = services.get_by_id(RECORD_ID, None)
    assert status == services.ROLE_FAILURE_STATUS


def test_no_user_is_refused_a_temporary_record_without_an_owner(mongo, role_lookup_forbidden):
    mongo.records[RECORD_ID] = record(temporary=True)

    _payload, status = services.get_by_id(RECORD_ID, None)
    assert status == services.ROLE_FAILURE_STATUS


def test_a_missing_record_is_404(mongo):
    _payload, status = services.get_by_id(RECORD_ID, "alice")
    assert status == 404


def test_a_malformed_id_is_404_not_500(mongo):
    _payload, status = services.get_by_id("not-an-object-id", "alice")
    assert status == 404


def test_a_permission_failure_is_not_reported_as_a_server_error(mongo):
    """The other half of the same rule.

    Eight functions opened with `if status != 200: return {...}, 500`, so a 404
    and a 401 both reached the client as 500. The message survived; the status
    did not.
    """
    mongo.records[RECORD_ID] = record(accessRights="reserved")
    mongo.user = {"accessRights": []}

    _record, error = services.load_visible(RECORD_ID, "alice")
    assert error[1] == services.ROLE_FAILURE_STATUS


# ---------------------------------------------------------------------------
# What the detail view returns
# ---------------------------------------------------------------------------


def test_the_storage_path_never_reaches_a_browser(mongo):
    mongo.records[RECORD_ID] = record()
    mongo.user = {"accessRights": []}

    payload, _status = services.get_by_id(RECORD_ID, "alice")
    assert "filepath" not in payload


def test_an_internal_caller_may_ask_for_the_storage_path(mongo):
    mongo.records[RECORD_ID] = record()
    mongo.user = {"accessRights": []}

    payload, _status = services.get_by_id(RECORD_ID, "alice", full_fields=True)
    assert payload["filepath"] == "2024/03/01/abc.jpg"


def test_parents_are_annotated_with_their_title_and_icon(mongo):
    mongo.records[RECORD_ID] = record(parent=[{"id": RESOURCE_ID}])
    mongo.resources[RESOURCE_ID] = {
        "_id": ObjectId(RESOURCE_ID),
        "accessRights": None,
        "parents": [],
        "post_type": "carpeta",
        "metadata": {"firstLevel": {"title": "Expediente 12"}},
    }
    mongo.types = [{"slug": "carpeta", "icon": "folder"}]
    mongo.user = {"accessRights": []}

    payload, _status = services.get_by_id(RECORD_ID, "alice")

    assert payload["parent"][0]["name"] == "Expediente 12"
    assert payload["parent"][0]["icon"] == "folder"


def test_a_parent_with_no_title_does_not_take_the_record_down(mongo):
    """A parent without a title does not fail the read."""
    mongo.records[RECORD_ID] = record(parent=[{"id": RESOURCE_ID}])
    mongo.resources[RESOURCE_ID] = {
        "_id": ObjectId(RESOURCE_ID), "accessRights": None, "parents": [], "metadata": {},
    }
    mongo.user = {"accessRights": []}

    payload, status = services.get_by_id(RECORD_ID, "alice")
    assert status == 200
    assert payload["parent"][0]["name"]


def test_a_stale_parent_is_dropped_from_the_breadcrumb(mongo):
    mongo.records[RECORD_ID] = record(parent=[{"id": "6a70b833497d4440325c94ff"}])
    mongo.user = {"accessRights": []}

    payload, _status = services.get_by_id(RECORD_ID, "alice")
    assert payload["parent"] == []


def test_the_ancestry_list_is_not_returned(mongo):
    mongo.records[RECORD_ID] = record(parents=[{"id": "x"}])
    mongo.user = {"accessRights": []}

    payload, _status = services.get_by_id(RECORD_ID, "alice")
    assert "parents" not in payload


# ---------------------------------------------------------------------------
# Processing summary
# ---------------------------------------------------------------------------


def test_raw_plugin_output_is_not_shipped_to_the_client(mongo):
    """The stored block holds complete OCR page trees and transcription
    segments, which the detail view neither shows nor should send."""
    mongo.records[RECORD_ID] = record(
        processing={
            "fileProcessing": {"type": "image", "path": "a/b", "pages": ["...huge..."]},
        }
    )
    mongo.user = {"accessRights": []}

    payload, _status = services.get_by_id(RECORD_ID, "alice")

    assert payload["processing"]["fileProcessing"] == {"type": "image"}


def test_the_dzi_descriptor_survives_because_the_viewer_needs_it(mongo):
    mongo.records[RECORD_ID] = record(
        processing={"fileProcessing": {"type": "image", "dzi": "a.dzi", "cloud": True}}
    )
    mongo.user = {"accessRights": []}

    payload, _status = services.get_by_id(RECORD_ID, "alice")
    assert payload["processing"]["fileProcessing"]["dzi"] == "a.dzi"
    assert payload["processing"]["fileProcessing"]["cloud"] is True


#: One record's block as ExifTool actually writes it. Every key is
#: ``<group>:<name>``; an earlier version of this test invented bare names, so
#: the test and the implementation agreed with each other and not with the
#: database, and the filter matched nothing on any real record.
STORED_EXIF = {
    "SourceFile": "/srv/archihub/original/2025/10/95c300cf.jpg",
    "File:Directory": "/srv/archihub/original/2025/10",
    "File:FileName": "95c300cf.jpg",
    "File:ImageWidth": 2304,
    "File:MIMEType": "image/jpeg",
    "EXIF:Make": "motorola",
    "EXIF:Model": "moto g stylus (2022)",
    "EXIF:ImageHeight": 1728,
    "EXIF:GPSLatitude": "4 deg 36' 0.00\" N",
    "EXIF:SerialNumber": "123456",
    "EXIF:OwnerName": "Someone",
    "Composite:Megapixels": 3.981312,
    "XMP:CreatorTool": "Adobe Photoshop",
}


def test_exif_is_reduced_to_a_presentable_subset():
    """The full block routinely carries GPS coordinates, camera serial numbers
    and owner names - none of which an archive means to publish with a scan."""
    kept = services.important_exif(STORED_EXIF)

    for key in (
        "EXIF:GPSLatitude",
        "EXIF:SerialNumber",
        "EXIF:OwnerName",
        "XMP:CreatorTool",
    ):
        assert key not in kept


def test_the_filter_matches_the_keys_a_record_really_carries():
    """The allowlist is matched against the name, not the whole prefixed key.

    Comparing whole keys returned an EMPTY dict for every record in the
    database - a 200 with the record intact and an empty metadata panel, which
    reads as "this scan has no metadata" rather than as a fault.
    """
    kept = services.important_exif(STORED_EXIF)

    assert kept, "the presentable subset came back empty"
    assert kept["EXIF:Make"] == "motorola"
    assert kept["EXIF:Model"] == "moto g stylus (2022)"
    assert kept["Composite:Megapixels"] == 3.981312


def test_no_server_path_survives_the_filter():
    """`File:Directory`/`File:FileName`/`SourceFile` state where the file lives.

    That is the one thing the records API goes out of its way never to return,
    and it arrives through a second door here.
    """
    kept = services.important_exif(STORED_EXIF)

    assert "File:Directory" not in kept
    assert "File:FileName" not in kept
    assert "SourceFile" not in kept
    assert not any(
        isinstance(value, str) and value.startswith("/") for value in kept.values()
    )


def test_a_stored_key_keeps_its_group_prefix():
    """The prefix is only stripped to MATCH; the reply keeps what was stored."""
    kept = services.important_exif({"EXIF:Make": "Canon"})

    assert kept == {"EXIF:Make": "Canon"}


def test_media_records_keep_their_unprefixed_basics():
    """Duration and bitrate carry no prefix, and both players display them."""
    kept = services.important_exif({"duration_ms": 4021, "bit_rate": 128000})

    assert kept == {"duration_ms": 4021, "bit_rate": 128000}


def test_exif_of_the_wrong_shape_is_dropped():
    assert services.important_exif("not a dict") == {}


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "filters",
    [
        {"$where": "1==1"},
        {"a": {"$function": {}}},
        {"$or": [{"b": {"$expr": 1}}]},
        {"a": [{"$accumulator": 1}]},
    ],
)
def test_server_side_javascript_is_refused_at_any_depth(mongo, filters):
    _payload, status = services.get_by_filters({"filters": filters, "page": 0}, "admin")
    assert status == 400


def test_an_ordinary_operator_is_still_usable(mongo):
    mongo.records[RECORD_ID] = record()
    payload, status = services.get_by_filters(
        {"filters": {"size": {"$gt": 10}}, "page": 0}, "admin"
    )
    assert status == 200
    assert isinstance(payload, list)


def test_a_listing_never_returns_the_storage_path(mongo):
    mongo.records[RECORD_ID] = record()
    payload, _status = services.get_by_filters({"filters": {}, "page": 0}, "admin")
    assert "filepath" not in payload[0]


def test_no_matches_is_an_empty_list_not_a_404(mongo):
    """Paging past the last page works."""
    payload, status = services.get_by_filters({"filters": {}, "page": 0}, "admin")
    assert (status, payload) == (200, [])


def test_filters_are_required(mongo):
    _payload, status = services.get_by_filters({"page": 0}, "admin")
    assert status == 400


# ---------------------------------------------------------------------------
# Gallery
# ---------------------------------------------------------------------------


@pytest.fixture
def gallery(mongo):
    mongo.resources[RESOURCE_ID] = {
        "_id": ObjectId(RESOURCE_ID),
        "accessRights": None,
        "parents": [],
        "filesObj": [
            {"id": "6a70b833497d4440325c9401", "order": 2},
            {"id": "6a70b833497d4440325c9402", "order": 0},
            {"id": "6a70b833497d4440325c9403", "order": 1},
        ],
    }
    for suffix in ("01", "02", "03"):
        rid = f"6a70b833497d4440325c94{suffix}"
        mongo.records[rid] = record(
            _id=ObjectId(rid), processing={"fileProcessing": {"type": "image", "path": "p"}}
        )
    mongo.user = {"accessRights": []}
    return mongo


def test_the_gallery_respects_the_curators_order(gallery):
    """Galleries come back in the curator's order, not Mongo's natural order."""
    payload, status = services.get_by_gallery_index({"id": RESOURCE_ID, "index": 0}, "alice")

    assert status == 200
    assert payload["_id"]["$oid"] == "6a70b833497d4440325c9402"


def test_a_gallery_position_counts_only_the_images_the_caller_may_see(gallery):
    """Otherwise the position names another image than the one on the screen."""
    gallery.records["6a70b833497d4440325c9402"]["accessRights"] = "reserved"

    payload, _status = services.get_by_gallery_index({"id": RESOURCE_ID, "index": 0}, "alice")

    assert payload["_id"]["$oid"] == "6a70b833497d4440325c9403"


def test_the_gallery_of_a_resource_the_caller_may_not_see_is_404(gallery):
    gallery.resources[RESOURCE_ID]["accessRights"] = "reserved"

    assert services.get_by_gallery_index({"id": RESOURCE_ID, "index": 0}, "alice")[1] == 404


def test_an_index_past_the_end_is_404(gallery):
    _payload, status = services.get_by_gallery_index({"id": RESOURCE_ID, "index": 99}, "alice")
    assert status == 404


@pytest.mark.parametrize("index", [-1, "2", True, None])
def test_an_unusable_index_is_400(gallery, index):
    _payload, status = services.get_by_gallery_index({"id": RESOURCE_ID, "index": index}, "alice")
    assert status == 400


def test_a_missing_resource_is_404(gallery):
    _payload, status = services.get_by_gallery_index(
        {"id": "6a70b833497d4440325c94ff", "index": 0}, "alice"
    )
    assert status == 404


# ---------------------------------------------------------------------------
# Update
# ---------------------------------------------------------------------------


def test_only_the_display_fields_may_be_set(mongo):
    """A display rename cannot re-file the record or overwrite a plugin's
    results."""
    mongo.records[RECORD_ID] = record()

    services.update_record_by_id(
        RECORD_ID,
        "alice",
        {
            "displayName": "Portada",
            "status": "deleted",
            "parent": [{"id": "elsewhere"}],
            "processing": {},
        },
    )

    _filters, written = mongo.updates[0]
    assert set(written) == {"displayName", "updatedBy", "updatedAt"}


def test_public_access_is_stored_as_none(mongo):
    mongo.records[RECORD_ID] = record()
    services.update_record_by_id(RECORD_ID, "alice", {"accessRights": "public"})

    _filters, written = mongo.updates[0]
    assert written["accessRights"] is None


def test_an_update_with_nothing_usable_is_400(mongo):
    mongo.records[RECORD_ID] = record()
    _payload, status = services.update_record_by_id(RECORD_ID, "alice", {"status": "deleted"})

    assert status == 400
    assert mongo.updates == []


def test_updating_a_missing_record_is_404(mongo):
    _payload, status = services.update_record_by_id(RECORD_ID, "alice", {"displayName": "x"})
    assert status == 404


# ---------------------------------------------------------------------------
# Favourites
# ---------------------------------------------------------------------------


def test_a_record_never_favourited_reports_zero(mongo):
    mongo.records[RECORD_ID] = record()
    assert services.get_fav_count(RECORD_ID, "alice") == ({"favCount": 0}, 200)


def test_the_favourites_of_a_record_follow_its_visibility(mongo):
    mongo.records[RECORD_ID] = record(accessRights="reserved", favCount=3)
    mongo.user = {"accessRights": []}
    assert services.get_fav_count(RECORD_ID, "alice")[1] == services.ROLE_FAILURE_STATUS

    mongo.user = {"accessRights": ["reserved"]}
    assert services.get_fav_count(RECORD_ID, "alice") == ({"favCount": 3}, 200)


def test_favcount_of_a_missing_record_is_404(mongo):
    _payload, status = services.get_fav_count(RECORD_ID, "alice")
    assert status == 404


# ---------------------------------------------------------------------------
# Derivatives
# ---------------------------------------------------------------------------


def test_an_unprocessed_record_says_so(mongo):
    """An unprocessed record gets the prepared message, not a 500."""
    with pytest.raises(media.NotStreamable):
        media.derivative_of({})


def test_a_record_of_an_unstreamable_kind_says_so():
    with pytest.raises(media.NotStreamable):
        media.derivative_of({"processing": {"fileProcessing": {"type": "document", "path": "a"}}})


def test_a_processed_record_with_no_path_says_so():
    with pytest.raises(media.NotStreamable):
        media.derivative_of({"processing": {"fileProcessing": {"type": "image"}}})


@pytest.mark.parametrize(
    "kind,size,suffix",
    [
        ("video", "large", ".mp4"),
        ("audio", "large", ".mp3"),
        ("image", "large", "_large.jpg"),
        ("image", "medium", "_medium.jpg"),
        ("image", "small", "_small.jpg"),
    ],
)
def test_each_kind_resolves_to_its_derivative(monkeypatch, tmp_path, kind, size, suffix):
    settings = media.get_settings()
    monkeypatch.setattr(settings, "web_files_path", str(tmp_path), raising=False)
    monkeypatch.setattr(media, "get_settings", lambda: settings)

    path, resolved_kind = media.derivative_of(
        {"processing": {"fileProcessing": {"type": kind, "path": "2024/a"}}}, size
    )

    assert resolved_kind == kind
    assert path.name == "a" + suffix


def test_an_unknown_size_falls_back_to_large(monkeypatch, tmp_path):
    settings = media.get_settings()
    monkeypatch.setattr(settings, "web_files_path", str(tmp_path), raising=False)
    monkeypatch.setattr(media, "get_settings", lambda: settings)

    path, _kind = media.derivative_of(
        {"processing": {"fileProcessing": {"type": "image", "path": "a"}}}, "enormous"
    )
    assert path.name.endswith("_large.jpg")


def test_a_stored_path_cannot_escape_the_media_root(monkeypatch, tmp_path):
    """Derivative paths come out of the database."""
    from archihub.core import files as filestore

    settings = media.get_settings()
    monkeypatch.setattr(settings, "web_files_path", str(tmp_path), raising=False)
    monkeypatch.setattr(media, "get_settings", lambda: settings)

    with pytest.raises(filestore.UnsupportedFile):
        media.derivative_of(
            {"processing": {"fileProcessing": {"type": "image", "path": "../../etc/passwd"}}}
        )


def test_no_fragment_bounds_means_no_range_requested():
    assert media.parse_fragment_bounds(None, None) is None


def test_valid_fragment_bounds_are_parsed():
    assert media.parse_fragment_bounds("100", "250.5") == (100.0, 250.5)


@pytest.mark.parametrize("start,end", [("a", "b"), (None, 100), (-1, 10), (100, 100), (100, 50)])
def test_an_unusable_fragment_range_is_rejected(start, end):
    with pytest.raises(ValueError):
        media.parse_fragment_bounds(start, end)


# ---------------------------------------------------------------------------
# The server's own paths, on the route that returns the RAW processing block
# ---------------------------------------------------------------------------


def test_the_admin_filter_route_does_not_disclose_where_the_file_lives():
    """Removing `filepath` while leaving the EXIF path keys is cosmetic.

    ExifTool records the absolute path it read from, so `SourceFile`,
    `File:Directory` and `File:FileName` are the same fact through a second
    door. The detail route drops them by omission - its allowlist never
    included them - but this route returns the raw block, so it has to remove
    them explicitly.
    """
    from archihub.api.records.services import strip_server_paths

    cleaned = strip_server_paths(
        {
            "fileProcessing": {
                "type": "image",
                "path": "2025/10/29/uuid",
                "metadata": {
                    "SourceFile": "/srv/original/2025/10/29/uuid.jpg",
                    "File:Directory": "/srv/original/2025/10/29",
                    "File:FileName": "uuid.jpg",
                    "EXIF:Make": "motorola",
                    "File:ImageWidth": 2304,
                },
            }
        }
    )

    metadata = cleaned["fileProcessing"]["metadata"]
    assert "SourceFile" not in metadata
    assert "File:Directory" not in metadata
    assert "File:FileName" not in metadata
    assert metadata["EXIF:Make"] == "motorola", "only the paths go"
    assert metadata["File:ImageWidth"] == 2304, "a File: key that is not a path stays"


def test_stripping_server_paths_does_not_mutate_the_stored_document():
    """The document comes from a Mongo cursor and may be read again."""
    from archihub.api.records.services import strip_server_paths

    original = {"fileProcessing": {"metadata": {"SourceFile": "/srv/x.jpg"}}}
    strip_server_paths(original)

    assert original["fileProcessing"]["metadata"] == {"SourceFile": "/srv/x.jpg"}


# ---------------------------------------------------------------------------
# What the rule needs is read
# ---------------------------------------------------------------------------


def _projected(monkeypatch, mongo):
    """Make the fake honour projections, as the database does."""
    original = mongo.get_record

    def projecting(collection, filters=None, fields=None):
        row = original(collection, filters, fields)
        if collection != "records" or row is None or not fields:
            return row
        return {key: value for key, value in row.items() if key == "_id" or key in fields}

    monkeypatch.setattr(mongo, "get_record", projecting)


def test_a_staged_upload_is_visible_only_to_whoever_made_it(mongo, monkeypatch):
    _projected(monkeypatch, mongo)
    mongo.user = {"accessRights": []}
    mongo.records[RECORD_ID] = record(temporary=True, status="temporary", createdBy="bob")

    assert services.load_visible(RECORD_ID, "alice")[1][1] == services.ROLE_FAILURE_STATUS
    payload, status = services.get_by_id(RECORD_ID, "bob")
    assert status == 200
    assert not {"temporary", "createdBy", "updatedBy", "filepath"} & set(payload)


def test_a_retired_record_needs_the_recycle_bin_permission(mongo, monkeypatch):
    """Nothing it was filed under is left to say who may see it."""
    _projected(monkeypatch, mongo)
    mongo.user = {"accessRights": []}
    mongo.records[RECORD_ID] = record(status="deleted")
    held = set()
    monkeypatch.setattr(
        "archihub.api.users.services.has_permission", lambda user, point: point in held
    )

    assert services.load_visible(RECORD_ID, "alice")[1][1] == services.ROLE_FAILURE_STATUS
    held.add("resources.see_deleted")
    assert services.load_visible(RECORD_ID, "alice")[1] is None


def test_a_filter_the_database_refuses_is_a_400(mongo, monkeypatch):
    from pymongo.errors import OperationFailure

    def refuse(*args, **kwargs):
        raise OperationFailure("unknown operator: $nope")

    monkeypatch.setattr(mongo, "get_all_records", refuse)

    payload, status = services.get_by_filters({"filters": {"a": {"$nope": 1}}}, "root")

    assert status == 400
    assert "$nope" not in payload["msg"]


@pytest.mark.parametrize("body", [{"displayName": {"a": 1}}, {"accessRights": {"$ne": 1}},
                                  {"accessRights": "unknown"}])
def test_a_malformed_update_is_a_400(mongo, monkeypatch, body):
    monkeypatch.setattr("archihub.core.roles.get_access_rights", lambda: {"options": []})
    mongo.records[RECORD_ID] = record()

    assert services.update_record_by_id(RECORD_ID, "alice", body)[1] == 400
    assert mongo.updates == []


def test_the_file_processing_result_carries_only_presentable_metadata():
    allowed = services.IMPORTANT_EXIF[0] if isinstance(services.IMPORTANT_EXIF, (list, tuple)) else (
        sorted(services.IMPORTANT_EXIF)[0]
    )
    metadata = {f"EXIF:{allowed}": "kept", "EXIF:GPSLatitude": 4.6, "EXIF:SerialNumber": "123"}
    record = {
        "processing": {
            "fileProcessing": {"result": {"metadata": metadata}},
            "other": {"result": {"metadata": {"any": 1}}},
        }
    }

    payload, status = services.get_processing_result(record, "fileProcessing")

    assert status == 200
    assert payload == {"metadata": {f"EXIF:{allowed}": "kept"}}
    assert services.get_processing_result(record, "other")[0] == {"metadata": {"any": 1}}

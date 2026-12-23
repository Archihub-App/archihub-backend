"""The public resource mirror, and the shared file/presentation machinery.

The bulk download is where the weight is: no request value reaches the archive
path, and files the caller cannot see are excluded from the archive.
"""

from __future__ import annotations

import zipfile

import pytest
from bson.objectid import ObjectId

from archihub.api.resources import access, files, presentation, public

RESOURCE_ID = "6a70b833497d4440325c94b1"
OPEN_FILE = "6a70b833497d4440325c94c1"
RESERVED_FILE = "6a70b833497d4440325c94c2"


class FakeMongo:
    def __init__(self):
        self.resources: dict[str, dict] = {}
        self.records: dict[str, dict] = {}
        self.types: dict[str, dict] = {}
        self.settings: dict[str, dict] = {}
        self.distinct_values: list = []

    def get_record(self, collection, filters=None, fields=None):
        key = str((filters or {}).get("_id"))
        if collection == "post_types":
            slug = (filters or {}).get("slug")
            return self.types.get(slug) if slug else None
        if collection == "system":
            return self.settings.get((filters or {}).get("name"))
        if collection == "records":
            return self.records.get(key)
        return self.resources.get(key)

    def get_all_records(self, collection, filters=None, sort=None, limit=0, skip=0, fields=None):
        if collection == "post_types":
            wanted = set((filters or {}).get("slug", {}).get("$in", []))
            return [t for s, t in self.types.items() if s in wanted]
        source = self.records if collection == "records" else self.resources
        wanted = {str(o) for o in (filters or {}).get("_id", {}).get("$in", [])}
        rows = [r for k, r in source.items() if k in wanted]
        if collection == "records" and "$or" in (filters or {}):
            rows = [
                r for r in rows
                if ((r.get("processing") or {}).get("fileProcessing") or {}).get("type") != "image"
            ]
        kind = (filters or {}).get("processing.fileProcessing.type")
        if kind:
            rows = [
                r for r in rows
                if ((r.get("processing") or {}).get("fileProcessing") or {}).get("type") == kind
            ]
        return rows

    def distinct(self, collection, field, filters=None):
        return list(self.distinct_values)


@pytest.fixture
def mongo(monkeypatch):
    fake = FakeMongo()
    # Whatever else is read on the way comes from here too, never from a server.
    monkeypatch.setattr("archihub.infra.mongo.get_mongo", lambda *a, **k: fake)
    for module in (files, presentation, public, access):
        monkeypatch.setattr(module, "_mongo", lambda: fake)
    monkeypatch.setattr("archihub.api.resources.services._mongo", lambda: fake)
    monkeypatch.setattr("archihub.api.resources.hierarchy._mongo", lambda: fake)
    monkeypatch.setattr("archihub.api.records.access._mongo", lambda: fake)
    return fake


@pytest.fixture(autouse=True)
def as_nobody(monkeypatch):
    monkeypatch.setattr("archihub.api.users.services.has_role", lambda u, r: False)
    monkeypatch.setattr("archihub.api.resources.access.user_access_rights", lambda u: [])
    monkeypatch.setattr(
        "archihub.api.resources.hierarchy.type_roles",
        lambda slug: {"viewRoles": [], "editRoles": []},
    )


@pytest.fixture
def media_root(tmp_path, monkeypatch):
    web = tmp_path / "web"
    originals = tmp_path / "original"
    web.mkdir()
    originals.mkdir()
    (tmp_path / "outside.txt").write_text("not yours")

    class Settings:
        web_files_path = str(web)
        original_files_path = str(originals)
        temporal_files_path = str(tmp_path / "tmp")

    monkeypatch.setattr("archihub.core.files.get_settings", lambda: Settings())
    monkeypatch.setattr("archihub.api.records.media.get_settings", lambda: Settings())
    monkeypatch.setattr("archihub.api.records.media.downloads_enabled", lambda: True)
    return tmp_path


def resource(**overrides):
    document = {
        "_id": ObjectId(RESOURCE_ID),
        "status": "published",
        "accessRights": None,
        "parents": [],
        "post_type": "carpeta",
        "metadata": {"firstLevel": {"title": "A folder"}},
        "filesObj": [{"id": OPEN_FILE, "tag": "doc", "order": 0}],
    }
    document.update(overrides)
    return document


def record(record_id, name, access_rights=None, kind="document"):
    return {
        "_id": ObjectId(record_id),
        "name": name,
        "displayName": name,
        "hash": "abc",
        "accessRights": access_rights,
        "filepath": f"2024/{name}",
        "processing": {"fileProcessing": {"type": kind, "path": f"2024/{name}"}},
        "parent": [{"id": RESOURCE_ID, "post_type": "carpeta"}],
    }


# ---------------------------------------------------------------------------
# Ordering
# ---------------------------------------------------------------------------


def test_files_without_an_explicit_order_take_the_lowest_free_position():
    entries = files.ordered_file_entries(
        {"filesObj": [{"id": "a"}, {"id": "b", "order": 0}, {"id": "c"}]}
    )

    assert [e["id"] for e in entries] == ["b", "a", "c"]
    assert [e["order"] for e in entries] == [0, 1, 2]


def test_a_resource_with_no_files_has_no_entries():
    assert files.ordered_file_entries({}) == []


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------


def test_the_listing_returns_files_in_display_order(mongo):
    mongo.records[OPEN_FILE] = record(OPEN_FILE, "one.pdf")
    mongo.records[RESERVED_FILE] = record(RESERVED_FILE, "two.pdf")
    subject = resource(
        filesObj=[{"id": RESERVED_FILE, "order": 0}, {"id": OPEN_FILE, "order": 1}]
    )

    payload, status = files.list_files(subject, "alice", 0, False)

    assert status == 200
    assert [row["displayName"] for row in payload["data"]] == ["two.pdf", "one.pdf"]
    assert payload["total"] == 2


def test_a_restricted_file_is_listed_without_its_id(mongo):
    """The interface shows that something is there without it being fetchable."""
    mongo.records[RESERVED_FILE] = record(RESERVED_FILE, "secret.pdf", access_rights="reserved")
    subject = resource(filesObj=[{"id": RESERVED_FILE, "order": 0}])

    payload, _status = files.list_files(subject, "alice", 0, False)

    assert payload["data"][0]["id"] is None
    assert payload["data"][0]["hash"] == ""
    assert "secret.pdf" not in payload["data"][0]["displayName"]


def test_a_public_listing_never_reveals_a_restricted_file(mongo):
    mongo.records[RESERVED_FILE] = record(RESERVED_FILE, "secret.pdf", access_rights="reserved")
    subject = resource(filesObj=[{"id": RESERVED_FILE, "order": 0}])

    payload, _status = files.list_files(subject, None, 0, False, public=True)

    assert payload["data"][0]["id"] is None


def test_a_held_right_reveals_the_file(mongo, monkeypatch):
    monkeypatch.setattr(
        "archihub.api.resources.access.user_access_rights", lambda u: ["reserved"]
    )
    mongo.records[RESERVED_FILE] = record(RESERVED_FILE, "secret.pdf", access_rights="reserved")
    subject = resource(filesObj=[{"id": RESERVED_FILE, "order": 0}])

    payload, _status = files.list_files(subject, "alice", 0, False)

    assert payload["data"][0]["displayName"] == "secret.pdf"


def test_the_listing_never_carries_a_filepath(mongo):
    """Not even briefly - it is not fetched at all."""
    mongo.records[OPEN_FILE] = record(OPEN_FILE, "one.pdf")

    payload, _status = files.list_files(resource(), "alice", 0, False)

    assert "filepath" not in payload["data"][0]


def test_counting_images_of_a_resource_with_none_is_a_404(mongo):
    mongo.records[OPEN_FILE] = record(OPEN_FILE, "one.pdf")

    payload, status = files.count_images(resource(), "alice")

    assert status == 404


def test_counting_images_reports_how_many(mongo):
    mongo.records[OPEN_FILE] = record(OPEN_FILE, "one.jpg", kind="image")

    payload, status = files.count_images(resource(), "alice")

    assert (payload, status) == ({"pages": 1}, 200)


# ---------------------------------------------------------------------------
# Bulk download
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kind", ["../../../../../../tmp/pwned", "../../evil", "/etc/passwd", "", "zip"]
)
def test_a_download_kind_outside_the_allowlist_is_refused(mongo, media_root, kind):
    """The requested kind indexes a fixed map; it never becomes part of a path.
    """
    with pytest.raises(files.DownloadRefused) as exc:
        files.bulk_download(resource(), kind, "alice")

    assert exc.value.status_code == 400


def _member(tmp_path, name, contents="x"):
    path = tmp_path / name
    path.write_text(contents)
    return path, name


def test_the_archive_name_holds_no_client_string(tmp_path):
    name = files.archive_name(RESOURCE_ID, [_member(tmp_path, "a.pdf")], "original")

    assert name.startswith(files.ZIP_PREFIX)
    assert name.endswith(".zip")
    assert "/" not in name and ".." not in name


def test_the_archive_name_changes_when_the_contents_change(tmp_path):
    """An archive is only reused for exactly the files it holds."""
    one, two = _member(tmp_path, "a.pdf"), _member(tmp_path, "b.pdf")
    first = files.archive_name(RESOURCE_ID, [one], "original")

    assert files.archive_name(RESOURCE_ID, [one], "original") == first
    assert files.archive_name(RESOURCE_ID, [one, two], "original") != first
    assert files.archive_name(RESOURCE_ID, [(one[0], "renamed.pdf")], "original") != first

    _member(tmp_path, "a.pdf", "processed again")
    assert files.archive_name(RESOURCE_ID, [one], "original") != first


def test_the_archive_name_distinguishes_the_two_kinds(tmp_path):
    members = [_member(tmp_path, "a.pdf")]

    assert files.archive_name(RESOURCE_ID, members, "original") != files.archive_name(
        RESOURCE_ID, members, "small"
    )


def test_files_sharing_a_name_are_all_in_the_archive(mongo, media_root):
    ids = [OPEN_FILE, RESERVED_FILE, "6a70b833497d4440325c94c3"]
    for index, one in enumerate(ids):
        _place(media_root, f"{index}.pdf")
        mongo.records[one] = {**record(one, f"{index}.pdf"), "name": "Scan.pdf" if index else "scan.pdf"}
    subject = resource(filesObj=[{"id": one, "order": i} for i, one in enumerate(ids)])

    response = files.bulk_download(subject, "original", "alice")

    with zipfile.ZipFile(response.path) as archive:
        assert archive.namelist() == ["scan.pdf", "Scan (2).pdf", "Scan (3).pdf"]
        assert len({archive.read(name) for name in archive.namelist()}) == 3


def test_a_single_unprocessed_file_is_refused_not_an_error(mongo, media_root):
    mongo.records[OPEN_FILE] = {**record(OPEN_FILE, "one.pdf"), "processing": {}}

    with pytest.raises(files.DownloadRefused) as refused:
        files.bulk_download(resource(), "original", "alice")

    assert refused.value.status_code == 404


def test_the_gallery_counts_only_the_images_the_caller_may_see(mongo):
    """The count pages through the same list the gallery serves."""
    mongo.records[OPEN_FILE] = record(OPEN_FILE, "one.jpg", kind="image")
    mongo.records[RESERVED_FILE] = record(
        RESERVED_FILE, "two.jpg", access_rights="reserved", kind="image"
    )
    subject = resource(filesObj=[{"id": OPEN_FILE}, {"id": RESERVED_FILE}])
    mongo.resources[RESOURCE_ID] = subject

    for user, public_caller in (("alice", False), (None, True)):
        payload, _status = files.count_images(subject, user, public=public_caller)
        assert payload == {"pages": 1}
        listed, _status = files.list_files(subject, user, 0, True, public=public_caller)
        assert [row["displayName"] for row in listed["data"]] == ["1 images"]
        assert listed["total"] == 1

    mongo.records[OPEN_FILE]["accessRights"] = "reserved"
    assert files.count_images(subject, "alice")[1] == 404
    assert files.list_files(subject, "alice", 0, True)[0] == {"data": [], "total": 0}


@pytest.mark.parametrize("page", ["x", -1, [1], {"$gt": 1}])
def test_an_unusable_page_of_files_is_a_400(mongo, page):
    assert files.list_files(resource(), "alice", page)[1] == 400


def _place(media_root, name):
    path = media_root / "original" / "2024"
    path.mkdir(parents=True, exist_ok=True)
    (path / name).write_text(f"contents of {name}")


def test_an_archive_excludes_files_the_caller_may_not_see(mongo, media_root):
    """A restricted record is left out of a public bulk download, not included
    under a placeholder name.
    """
    second_open = "6a70b833497d4440325c94c3"
    for name in ("open.pdf", "also-open.pdf", "secret.pdf"):
        _place(media_root, name)
    mongo.records[OPEN_FILE] = record(OPEN_FILE, "open.pdf")
    mongo.records[second_open] = record(second_open, "also-open.pdf")
    mongo.records[RESERVED_FILE] = record(RESERVED_FILE, "secret.pdf", access_rights="reserved")
    subject = resource(
        filesObj=[
            {"id": OPEN_FILE, "order": 0},
            {"id": RESERVED_FILE, "order": 1},
            {"id": second_open, "order": 2},
        ]
    )

    mongo.resources[RESOURCE_ID] = subject

    response = files.bulk_download(subject, "original", None, public=True)

    with zipfile.ZipFile(response.path) as archive:
        assert sorted(archive.namelist()) == ["also-open.pdf", "open.pdf"]


def test_a_file_also_filed_under_a_reserved_resource_is_not_public(mongo, media_root):
    reserved_parent = "6a70b833497d4440325c94d9"
    _place(media_root, "shared.pdf")
    shared = record(OPEN_FILE, "shared.pdf")
    shared["parent"].append({"id": reserved_parent, "post_type": "carpeta"})
    mongo.records[OPEN_FILE] = shared
    mongo.resources[reserved_parent] = resource(
        _id=ObjectId(reserved_parent), accessRights="reserved"
    )
    subject = resource()
    mongo.resources[RESOURCE_ID] = subject

    assert files._visible([shared], None, public=True) == []


def test_an_archive_entry_name_cannot_escape_the_extraction_directory(mongo, media_root):
    """A stored name with `..` in it would otherwise write outside on extraction."""
    _place(media_root, "one.pdf")
    _place(media_root, "two.pdf")
    hostile = record(OPEN_FILE, "one.pdf")
    hostile["name"] = "../../../../etc/cron.d/payload"
    mongo.records[OPEN_FILE] = hostile
    mongo.records[RESERVED_FILE] = record(RESERVED_FILE, "two.pdf")
    subject = resource(
        filesObj=[{"id": OPEN_FILE, "order": 0}, {"id": RESERVED_FILE, "order": 1}]
    )

    response = files.bulk_download(subject, "original", "alice")

    with zipfile.ZipFile(response.path) as archive:
        for name in archive.namelist():
            assert ".." not in name
            assert not name.startswith("/")


def test_a_single_file_is_served_directly_rather_than_zipped(mongo, media_root):
    _place(media_root, "one.pdf")
    mongo.records[OPEN_FILE] = record(OPEN_FILE, "one.pdf")

    response = files.bulk_download(resource(), "original", "alice")

    assert response.path.suffix == ".pdf"


def test_a_resource_whose_files_are_all_restricted_is_a_404(mongo, media_root):
    mongo.records[RESERVED_FILE] = record(RESERVED_FILE, "secret.pdf", access_rights="reserved")
    subject = resource(filesObj=[{"id": RESERVED_FILE, "order": 0}])

    with pytest.raises(files.DownloadRefused) as exc:
        files.bulk_download(subject, "original", None, public=True)

    assert exc.value.status_code == 404


def test_downloads_disabled_refuses_the_public_route_too(mongo, media_root, monkeypatch):
    """The public route applies the capability check too."""
    monkeypatch.setattr("archihub.api.records.media.downloads_enabled", lambda: False)
    mongo.records[OPEN_FILE] = record(OPEN_FILE, "one.pdf")

    with pytest.raises(files.DownloadRefused) as exc:
        files.bulk_download(resource(), "original", None, public=True)

    assert exc.value.status_code == 400


def test_stale_archives_are_swept(tmp_path):
    import os
    import time

    stale = tmp_path / f"{files.ZIP_PREFIX}old.zip"
    fresh = tmp_path / f"{files.ZIP_PREFIX}new.zip"
    other = tmp_path / "someone-elses.zip"
    for path in (stale, fresh, other):
        path.write_bytes(b"x")
    old = time.time() - files.STALE_ZIP_SECONDS - 60
    os.utime(stale, (old, old))
    os.utime(other, (old, old))

    assert files.sweep_stale_archives(tmp_path) == 1
    assert not stale.exists()
    assert fresh.exists()
    assert other.exists()


# ---------------------------------------------------------------------------
# The public rule
# ---------------------------------------------------------------------------


def test_a_published_unrestricted_resource_is_public(mongo):
    assert access.is_public(resource()) is True


def test_a_draft_is_not_public(mongo):
    assert access.is_public(resource(status="draft")) is False


def test_a_restricted_type_is_omitted_from_a_listing_not_refused(mongo, monkeypatch):
    """One restricted type in a saved view must not blank the public browse page.
    """
    monkeypatch.setattr(
        "archihub.api.resources.hierarchy.type_roles",
        lambda slug: {"viewRoles": ["editor"] if slug == "reserved" else []},
    )

    assert public.public_types(["carpeta", "reserved"]) == ["carpeta"]


def test_a_listing_of_only_restricted_types_is_empty_not_an_error(mongo, monkeypatch):
    monkeypatch.setattr(
        "archihub.api.resources.hierarchy.type_roles", lambda slug: {"viewRoles": ["editor"]}
    )

    payload, status = public.get_all({"post_type": ["reserved"]})

    assert (payload, status) == ({"total": 0, "resources": []}, 200)


@pytest.mark.parametrize("view", [None, "", "nonsense", "TREE"])
def test_an_unrecognised_tree_view_is_a_400_not_an_empty_500(mongo, view):
    """Any other value is a 400."""
    payload, status = public.get_tree({"view": view} if view is not None else {})

    assert status == 400


def test_a_non_public_resource_is_a_404(mongo):
    mongo.resources[RESOURCE_ID] = resource(status="draft")

    payload, status = public.get_by_id(RESOURCE_ID)

    assert status == 404
    assert payload == {"msg": "Resource does not exist"}


def test_a_missing_resource_returns_the_identical_response(mongo):
    missing = public.get_by_id("000000000000000000000000")
    mongo.resources[RESOURCE_ID] = resource(status="draft")

    assert public.get_by_id(RESOURCE_ID) == missing


# ---------------------------------------------------------------------------
# Presentation
# ---------------------------------------------------------------------------


def form(*fields):
    return {"fields": list(fields)}


def test_a_text_field_is_rendered_with_its_label(mongo, monkeypatch):
    monkeypatch.setattr(
        "archihub.api.types.services.get_metadata",
        lambda slug: form({"destiny": "metadata.firstLevel.title", "type": "text", "label": "Title"}),
    )

    rendered = presentation.build_fields(resource(), "alice")

    assert rendered == [
        {"label": "Title", "value": "A folder", "type": "text", "isTitle": True}
    ]


def test_a_field_with_no_value_is_left_out(mongo, monkeypatch):
    monkeypatch.setattr(
        "archihub.api.types.services.get_metadata",
        lambda slug: form({"destiny": "metadata.firstLevel.scope", "type": "text", "label": "Scope"}),
    )

    assert presentation.build_fields(resource(), "alice") == []


def test_files_and_separators_are_never_rendered(mongo, monkeypatch):
    monkeypatch.setattr(
        "archihub.api.types.services.get_metadata",
        lambda slug: form(
            {"destiny": "metadata.firstLevel.files", "type": "file", "label": "Files"},
            {"destiny": "metadata.firstLevel.sep", "type": "separator", "label": "—"},
            {"destiny": "metadata.firstLevel.grp", "type": "group", "label": "Group"},
        ),
    )

    assert presentation.build_fields(resource(), "alice") == []


def test_a_restricted_field_is_replaced_not_omitted(mongo, monkeypatch):
    """The interface shows that something exists and is not for you."""
    monkeypatch.setattr(
        "archihub.api.types.services.get_metadata",
        lambda slug: form(
            {
                "destiny": "metadata.firstLevel.title",
                "type": "text",
                "label": "Title",
                "accessRights": ["reserved"],
            }
        ),
    )

    rendered = presentation.build_fields(resource(), "alice")

    assert rendered[0]["value"] == "You don't have the required authorization"


def test_a_restricted_field_is_always_hidden_from_an_anonymous_caller(mongo, monkeypatch):
    monkeypatch.setattr(
        "archihub.api.types.services.get_metadata",
        lambda slug: form(
            {
                "destiny": "metadata.firstLevel.title",
                "type": "text",
                "label": "Title",
                "accessRights": ["reserved"],
            }
        ),
    )

    rendered = presentation.build_fields(resource(), None, public=True)

    assert rendered[0]["value"] == "You don't have the required authorization"


def test_an_author_field_is_rendered_as_a_plain_name(mongo, monkeypatch):
    monkeypatch.setattr(
        "archihub.api.types.services.get_metadata",
        lambda slug: form({"destiny": "metadata.firstLevel.author", "type": "author", "label": "Author"}),
    )
    subject = resource()
    subject["metadata"]["firstLevel"]["author"] = ["García|Gabriel", "Borges, Jorge"]

    rendered = presentation.build_fields(subject, "alice")

    assert rendered[0]["value"] == ["García Gabriel", "Borges Jorge"]


def test_a_repeater_row_missing_a_subfield_does_not_raise(mongo, monkeypatch):
    """A row saved before the subfield was added to the form is still readable."""
    monkeypatch.setattr(
        "archihub.api.types.services.get_metadata",
        lambda slug: form(
            {
                "destiny": "metadata.firstLevel.notes",
                "type": "repeater",
                "label": "Notes",
                "subfields": [
                    {"destiny": "who", "type": "text", "name": "Who"},
                    {"destiny": "added_later", "type": "text", "name": "Later"},
                ],
            }
        ),
    )
    subject = resource()
    subject["metadata"]["firstLevel"]["notes"] = [{"who": "a cataloguer"}]

    rendered = presentation.build_fields(subject, "alice")

    assert rendered[0]["value"] == [[{"label": "Who", "value": "a cataloguer", "type": "text"}]]


def test_a_relation_to_a_deleted_resource_is_dropped_not_raised(mongo, monkeypatch):
    monkeypatch.setattr(
        "archihub.api.types.services.get_metadata",
        lambda slug: form({"destiny": "metadata.firstLevel.related", "type": "relation", "label": "Related"}),
    )
    subject = resource()
    subject["metadata"]["firstLevel"]["related"] = [
        {"id": "000000000000000000000000", "post_type": "carpeta"}
    ]

    rendered = presentation.build_fields(subject, "alice")

    assert rendered[0]["value"] == []


def test_a_dangling_ancestor_keeps_its_entry_without_a_name(mongo):
    """A dangling reference does not fail the read."""
    described = presentation.describe_parents([{"id": "000000000000000000000000"}])

    assert described == [{"id": "000000000000000000000000"}]


def test_the_files_tab_is_prepended_when_a_resource_has_files(mongo, monkeypatch):
    monkeypatch.setattr("archihub.api.types.services.get_metadata", lambda slug: form())
    mongo.settings["post_types_settings"] = {
        "data": [{"id": "tipos_vista_individual", "value": ["carpeta"]}]
    }

    described = presentation.describe(resource(), "alice")

    assert described["children"][0]["slug"] == "files"
    assert described["files"] == 1


def test_a_resource_with_no_files_reports_none(mongo, monkeypatch):
    monkeypatch.setattr("archihub.api.types.services.get_metadata", lambda slug: form())

    described = presentation.describe(resource(filesObj=[]), "alice")

    assert described["files"] is None

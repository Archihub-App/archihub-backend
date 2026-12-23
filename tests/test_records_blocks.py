"""Editing the OCR block layout of a page.

The first section pins that a global role is not enough: an editor cannot
rewrite the OCR of a record filed under a series they cannot open. Keep those
tests.
"""

from __future__ import annotations

import pytest
from bson.objectid import ObjectId

from archihub.api.records import access, blocks
from archihub.core.security.jwt import ROLE_FAILURE_STATUS

RECORD_ID = "6a70b833497d4440325c94b1"
RESERVED_SERIES = "6a70b833497d4440325c94c1"


class FakeMongo:
    def __init__(self):
        self.records: dict[str, dict] = {}
        self.resources: dict[str, dict] = {}
        self.updates: list[tuple[dict, dict]] = []

    def get_record(self, collection, filters=None, fields=None):
        key = str((filters or {}).get("_id"))
        if collection == "resources":
            return self.resources.get(key)
        return self.records.get(key)

    def get_all_records(self, collection, filters=None, sort=None, limit=0, skip=0, fields=None):
        if collection != "resources":
            return []
        wanted = {str(o) for o in (filters or {}).get("_id", {}).get("$in", [])}
        return [r for k, r in self.resources.items() if k in wanted]

    def update_record(self, collection, filters, update):
        self.updates.append((filters, update))


@pytest.fixture
def mongo(monkeypatch):
    fake = FakeMongo()
    monkeypatch.setattr(blocks, "_mongo", lambda: fake)
    monkeypatch.setattr(access, "_mongo", lambda: fake)
    monkeypatch.setattr("archihub.api.resources.access._mongo", lambda: fake)
    monkeypatch.setattr(blocks, "_call_hook", lambda *a, **k: None)
    return fake


@pytest.fixture(autouse=True)
def as_nobody(monkeypatch):
    monkeypatch.setattr("archihub.api.users.services.has_role", lambda u, r: False)
    monkeypatch.setattr("archihub.api.resources.access.user_access_rights", lambda u: [])


def roles(monkeypatch, *held):
    monkeypatch.setattr("archihub.api.users.services.has_role", lambda u, r: r in held)


def rights(monkeypatch, *held):
    monkeypatch.setattr("archihub.api.resources.access.user_access_rights", lambda u: list(held))


def ocr_record(pages=None, access_rights=None, parent=None):
    return {
        "_id": ObjectId(RECORD_ID),
        "accessRights": access_rights,
        "parent": parent or [],
        "processing": {
            "fileProcessing": {"type": "document", "path": "2024/03/doc"},
            "ocr": {
                "type": "ocr",
                "result": pages if pages is not None else [{"blocks": [{"text": "a"}]}],
            },
        },
    }


def body(**overrides):
    payload = {"id_doc": RECORD_ID, "slug": "ocr", "type_block": "blocks", "page": 1}
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# Authorisation
# ---------------------------------------------------------------------------


def test_an_editor_may_not_edit_blocks_of_a_record_they_cannot_open(mongo, monkeypatch):
    """The record is filed under a reserved series whose access right this
    editor does not hold, so they cannot see it in the interface - nor rewrite
    its OCR through the API.
    """
    roles(monkeypatch, "editor")
    mongo.resources[RESERVED_SERIES] = {"accessRights": "restricted", "parents": []}
    mongo.records[RECORD_ID] = ocr_record(parent=[{"id": RESERVED_SERIES}])

    payload, status = blocks.update(
        "ed", body(index=0, bbox=[0, 0, 1, 1], data={"text": "x"})
    )

    assert status == ROLE_FAILURE_STATUS
    assert mongo.updates == []


def test_an_editor_holding_the_right_may_edit(mongo, monkeypatch):
    roles(monkeypatch, "editor")
    rights(monkeypatch, "restricted")
    mongo.resources[RESERVED_SERIES] = {"accessRights": "restricted", "parents": []}
    mongo.records[RECORD_ID] = ocr_record(parent=[{"id": RESERVED_SERIES}])

    payload, status = blocks.update(
        "ed", body(index=0, bbox=[0, 0, 1, 1], data={"text": "x"})
    )

    assert status == 200


def test_an_administrator_may_edit_regardless(mongo, monkeypatch):
    roles(monkeypatch, "admin")
    mongo.resources[RESERVED_SERIES] = {"accessRights": "restricted", "parents": []}
    mongo.records[RECORD_ID] = ocr_record(parent=[{"id": RESERVED_SERIES}])

    payload, status = blocks.update(
        "root", body(index=0, bbox=[0, 0, 1, 1], data={})
    )

    assert status == 200


def test_a_caller_who_can_read_but_holds_no_editing_role_is_refused(mongo, monkeypatch):
    """Visibility is necessary but not sufficient."""
    mongo.records[RECORD_ID] = ocr_record()

    payload, status = blocks.delete("reader", body(index=0))

    assert status == ROLE_FAILURE_STATUS
    assert mongo.updates == []


def test_a_reserved_series_is_inherited_from_an_ancestor(mongo, monkeypatch):
    """Restricting a fonds restricts the OCR of everything filed beneath it."""
    roles(monkeypatch, "editor")
    fonds = "6a70b833497d4440325c94d1"
    mongo.resources[fonds] = {
        "_id": ObjectId(fonds),
        "accessRights": "restricted",
        "parents": [],
    }
    mongo.resources[RESERVED_SERIES] = {
        "_id": ObjectId(RESERVED_SERIES),
        "accessRights": None,
        "parents": [{"id": fonds}],
    }
    mongo.records[RECORD_ID] = ocr_record(parent=[{"id": RESERVED_SERIES}])

    payload, status = blocks.update("ed", body(index=0, bbox=[0, 0, 1, 1]))

    assert status == ROLE_FAILURE_STATUS


# ---------------------------------------------------------------------------
# What may be written
# ---------------------------------------------------------------------------


def test_adding_a_block_appends_it_with_its_box(mongo, monkeypatch):
    roles(monkeypatch, "editor")
    mongo.records[RECORD_ID] = ocr_record([{"blocks": [{"text": "a"}]}])

    payload, status = blocks.add(
        "ed", body(bbox=[1, 2, 3, 4], data={"text": "new"})
    )

    assert status == 200
    _filters, update = mongo.updates[0]
    assert update["processing.ocr.result.0.blocks"] == [
        {"text": "a"},
        {"text": "new", "bbox": [1, 2, 3, 4]},
    ]


def test_a_client_may_not_write_arbitrary_keys_into_a_block(mongo, monkeypatch):
    """Only the declared block keys are stored."""
    roles(monkeypatch, "editor")
    mongo.records[RECORD_ID] = ocr_record([{"blocks": []}])

    blocks.add(
        "ed",
        body(bbox=[0, 0, 1, 1], data={"text": "ok", "words": [{"x": 1}], "__proto__": "no"})
    )

    _filters, update = mongo.updates[0]
    assert update["processing.ocr.result.0.blocks"] == [{"text": "ok", "bbox": [0, 0, 1, 1]}]


def test_a_write_addresses_one_page_not_the_whole_processing_block(mongo, monkeypatch):
    """A plugin finishing another processing must not be clobbered by an edit."""
    roles(monkeypatch, "editor")
    mongo.records[RECORD_ID] = ocr_record()

    blocks.update("ed", body(index=0, bbox=[0, 0, 1, 1]))

    _filters, update = mongo.updates[0]
    assert set(update) == {"processing.ocr.result.0.blocks", "updatedBy", "updatedAt"}


def test_updating_merges_rather_than_replacing(mongo, monkeypatch):
    roles(monkeypatch, "editor")
    mongo.records[RECORD_ID] = ocr_record([{"blocks": [{"text": "a", "order": 3}]}])

    blocks.update("ed", body(index=0, bbox=[9, 9, 9, 9], data={"text": "b"}))

    _filters, update = mongo.updates[0]
    assert update["processing.ocr.result.0.blocks"] == [
        {"text": "b", "order": 3, "bbox": [9, 9, 9, 9]}
    ]


def test_deleting_removes_the_addressed_block(mongo, monkeypatch):
    roles(monkeypatch, "editor")
    mongo.records[RECORD_ID] = ocr_record([{"blocks": [{"text": "a"}, {"text": "b"}]}])

    payload, status = blocks.delete("ed", body(index=0))

    assert status == 200
    _filters, update = mongo.updates[0]
    assert update["processing.ocr.result.0.blocks"] == [{"text": "b"}]


# ---------------------------------------------------------------------------
# Addressing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("index", [-1, 5, "one", None])
def test_a_block_index_outside_the_page_is_refused(mongo, monkeypatch, index):
    """`list.pop(-1)` would delete the last block on the page instead."""
    roles(monkeypatch, "editor")
    mongo.records[RECORD_ID] = ocr_record([{"blocks": [{"text": "a"}]}])

    payload, status = blocks.delete("ed", body(index=index))

    assert status == 400
    assert mongo.updates == []


def test_a_page_past_the_end_is_a_404(mongo, monkeypatch):
    roles(monkeypatch, "editor")
    mongo.records[RECORD_ID] = ocr_record([{"blocks": []}])

    payload, status = blocks.add("ed", body(page=9, bbox=[0, 0, 1, 1]))

    assert status == 404


def test_pages_are_addressed_one_indexed(mongo, monkeypatch):
    roles(monkeypatch, "editor")
    mongo.records[RECORD_ID] = ocr_record([{"blocks": []}, {"blocks": []}])

    blocks.add("ed", body(page=2, bbox=[0, 0, 1, 1]))

    _filters, update = mongo.updates[0]
    assert "processing.ocr.result.1.blocks" in update


def test_an_unsupported_block_type_is_refused(mongo, monkeypatch):
    """An unknown block collection is refused, not reported as a success."""
    roles(monkeypatch, "editor")
    mongo.records[RECORD_ID] = ocr_record()

    payload, status = blocks.add(
        "ed", body(type_block="regions", bbox=[0, 0, 1, 1])
    )

    assert status == 400
    assert mongo.updates == []


def test_an_unknown_slug_is_a_404(mongo, monkeypatch):
    roles(monkeypatch, "editor")
    mongo.records[RECORD_ID] = ocr_record()

    payload, status = blocks.add("ed", body(slug="nosuch", bbox=[0, 0, 1, 1]))

    assert status == 404


def test_a_record_that_does_not_exist_is_a_404(mongo, monkeypatch):
    roles(monkeypatch, "editor")

    payload, status = blocks.add("ed", body(bbox=[0, 0, 1, 1]))

    assert status == 404


def test_a_chunked_result_is_refused_rather_than_written_to_the_wrong_place(mongo, monkeypatch):
    """Chunked results live in another collection; a dotted $set would miss them."""
    roles(monkeypatch, "editor")
    record = ocr_record()
    record["processing"]["ocr"] = {
        "type": "ocr",
        "result_storage": {"type": "chunked", "collection": "ocr_chunks"},
    }
    mongo.records[RECORD_ID] = record

    payload, status = blocks.add("ed", body(bbox=[0, 0, 1, 1]))

    assert status == 400
    assert mongo.updates == []


def test_adding_without_a_box_is_refused(mongo, monkeypatch):
    roles(monkeypatch, "editor")
    mongo.records[RECORD_ID] = ocr_record()

    payload, status = blocks.add("ed", body())

    assert status == 400


@pytest.mark.parametrize("missing", ["id_doc", "slug"])
def test_a_request_that_names_nothing_is_refused(mongo, monkeypatch, missing):
    roles(monkeypatch, "editor")
    payload = body(bbox=[0, 0, 1, 1])
    payload.pop(missing)

    _result, status = blocks.add("ed", payload)

    assert status == 400


# ---------------------------------------------------------------------------
# Words, page text and images
# ---------------------------------------------------------------------------


def word_page():
    return {
        "page": 1,
        "text": "whole page",
        "blocks": [
            {"text": "a b", "bbox": {"x": 0, "y": 0, "width": 1, "height": 1},
             "words": [{"text": "a", "bbox": [0, 0, 1, 1]}, {"text": "b", "bbox": [0, 0, 1, 1]}]},
            {"text": "none", "bbox": {"x": 0.5, "y": 0.5, "width": 0.2, "height": 0.2}},
            {"text": "c", "words": [{"text": "c", "bbox": [0, 0, 1, 1]}]},
        ],
    }


BOX = {"x": 0.55, "y": 0.55, "width": 0.05, "height": 0.05}


def written(mongo):
    ((_filters, update),) = mongo.updates
    ((path, value),) = [(k, v) for k, v in update.items() if k not in ("updatedBy", "updatedAt")]
    return path, value


@pytest.mark.parametrize("operation", [blocks.add, blocks.update])
def test_the_text_of_a_page_is_replaced_and_its_blocks_are_not(mongo, monkeypatch, operation):
    """The viewer sends no box when the page has no blocks."""
    roles(monkeypatch, "editor")
    mongo.records[RECORD_ID] = ocr_record([word_page()])

    _payload, status = operation(
        "ed", body(type_block="document", index=0, data={"text": "corrected"})
    )

    assert status == 200
    assert written(mongo) == ("processing.ocr.result.0.text", "corrected")


@pytest.mark.parametrize("data", [None, {}, {"text": None}, {"text": 5}, {"text": {"a": 1}}])
def test_the_text_of_a_page_must_be_text(mongo, monkeypatch, data):
    roles(monkeypatch, "editor")
    mongo.records[RECORD_ID] = ocr_record([word_page()])

    assert blocks.update("ed", body(type_block="document", data=data))[1] == 400
    assert mongo.updates == []


def test_the_text_of_a_page_cannot_be_deleted(mongo, monkeypatch):
    roles(monkeypatch, "editor")
    mongo.records[RECORD_ID] = ocr_record([word_page()])

    assert blocks.delete("ed", body(type_block="document", index=0))[1] == 400


def test_a_word_is_addressed_as_the_viewer_lists_it(mongo, monkeypatch):
    from archihub.api.records import viewers

    roles(monkeypatch, "editor")
    page = word_page()
    assert viewers.flat_words(page["blocks"])[2]["text"] == "c"
    mongo.records[RECORD_ID] = ocr_record([page])

    _payload, status = blocks.update(
        "ed", body(type_block="words", index=2, bbox=BOX, data={"text": "C", "words": [1]})
    )

    assert status == 200
    path, stored = written(mongo)
    assert path == "processing.ocr.result.0.blocks"
    assert stored[2]["words"] == [{"text": "C", "bbox": BOX}]
    assert stored[:2] == word_page()["blocks"][:2]


def test_deleting_a_word_leaves_its_block(mongo, monkeypatch):
    roles(monkeypatch, "editor")
    mongo.records[RECORD_ID] = ocr_record([word_page()])

    assert blocks.delete("ed", body(type_block="words", index=1))[1] == 200

    _path, stored = written(mongo)
    assert [w["text"] for w in stored[0]["words"]] == ["a"]
    assert len(stored) == 3


def test_a_word_is_added_to_the_block_it_is_drawn_in(mongo, monkeypatch):
    roles(monkeypatch, "editor")
    mongo.records[RECORD_ID] = ocr_record([word_page()])

    assert blocks.add("ed", body(type_block="words", bbox=BOX, data={"text": "new"}))[1] == 200

    _path, stored = written(mongo)
    assert stored[1]["words"] == [{"text": "new", "bbox": BOX}]


@pytest.mark.parametrize("index", [-1, 3, None])
def test_a_word_outside_the_page_is_refused(mongo, monkeypatch, index):
    roles(monkeypatch, "editor")
    mongo.records[RECORD_ID] = ocr_record([word_page()])

    assert blocks.delete("ed", body(type_block="words", index=index))[1] == 400
    assert mongo.updates == []


@pytest.mark.parametrize("kind", ["document", "words"])
def test_every_kind_needs_the_same_right(mongo, monkeypatch, kind):
    roles(monkeypatch, "editor")
    mongo.records[RECORD_ID] = ocr_record([word_page()], access_rights="reserved")

    _payload, status = blocks.update(
        "ed", body(type_block=kind, index=0, bbox=BOX, data={"text": "x"})
    )

    assert status == ROLE_FAILURE_STATUS
    assert mongo.updates == []


@pytest.mark.parametrize(
    "box", ["x", [1, 2], [1, 2, 3, "4"], {"x": 1}, {**BOX, "x": float("nan")}, True]
)
def test_an_unusable_box_is_refused(mongo, monkeypatch, box):
    roles(monkeypatch, "editor")
    mongo.records[RECORD_ID] = ocr_record()

    assert blocks.update("ed", body(index=0, bbox=box))[1] == 400
    assert mongo.updates == []


@pytest.mark.parametrize("kind", [["blocks"], {"a": 1}, None])
def test_a_malformed_block_type_is_refused(mongo, monkeypatch, kind):
    roles(monkeypatch, "editor")
    mongo.records[RECORD_ID] = ocr_record()

    assert blocks.add("ed", body(type_block=kind, bbox=BOX))[1] == 400


@pytest.mark.parametrize("position", [0, 1, 7])
@pytest.mark.parametrize(
    "as_stored,prefix",
    [(lambda page: page, "result"), (lambda page: [page], "result.0")],
)
def test_an_image_is_one_page_wherever_it_is_in_a_gallery(
    mongo, monkeypatch, position, as_stored, prefix
):
    """The result of an image is the page itself, or a list holding it; what the
    viewer reads is what an edit changes."""
    from archihub.api.records import viewers

    roles(monkeypatch, "editor")
    record = ocr_record()
    record["processing"]["fileProcessing"]["type"] = "image"
    record["processing"]["ocr"]["result"] = as_stored(word_page())
    mongo.records[RECORD_ID] = record

    assert viewers.blocks_for_page(record, position, "ocr", "blocks") == word_page()["blocks"]
    assert [
        w["text"] for w in viewers.blocks_for_page(record, position, "ocr", "words")["words"]
    ] == ["a", "b", "c"]

    _payload, status = blocks.update(
        "ed", body(page=position, index=1, bbox=BOX, data={"text": "seen"})
    )

    assert status == 200
    path, stored = written(mongo)
    assert path == f"processing.ocr.{prefix}.blocks"
    assert stored[1]["text"] == "seen"


@pytest.mark.parametrize(
    "numbers,wanted,position",
    [
        ([1, 2, 3], 2, 1), ([0, 1, 2], 2, 1), ([None, None], 2, 1),
        ([3], 3, 0), ([1, 3], 3, 1), ([1, 3], 2, None), ([3], 1, None), ([1], 5, None),
        ([1], 0, None), ([1, 2], -3, None),
    ],
)
def test_a_page_is_found_by_the_number_it_names(numbers, wanted, position):
    """A run over one page stores only that page."""
    from archihub.api.records import viewers

    pages = [{"blocks": []} if n is None else {"page": n, "blocks": []} for n in numbers]

    assert viewers.page_position(pages, wanted - 1) == position


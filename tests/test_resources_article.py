"""The article editor.

``articleBody`` is the long-form narrative some content types carry alongside
their catalogue metadata. The write path writes only the article, and only for
a caller the rule in ``article.may_edit`` allows.
"""

from __future__ import annotations

import datetime
from types import SimpleNamespace

import pytest
from bson.objectid import ObjectId

from archihub.api.resources import article

VALID_ID = "6a70b833497d4440325c94b1"
PARENT_ID = "6a70b833497d4440325c94b2"


class FakeMongo:
    def __init__(self):
        self.resource: dict | None = None
        self.ancestors: list[dict] = []
        self.type: dict | None = None
        self.user: dict | None = None
        self.writes: list[tuple[dict, dict]] = []
        self.hooks: list[tuple[str, dict]] = []
        self.before_write: list = []

    def get_record(self, collection, filters=None, fields=None):
        if collection == "post_types":
            return self.type
        if collection == "users":
            return self.user
        return self.resource

    def get_all_records(self, collection, filters=None, sort=None, limit=0, skip=0, fields=None):
        return list(self.ancestors)

    def update_record(self, collection, filters, update_model):
        if self.before_write:
            self.before_write.pop(0)()
        if filters["updatedAt"] != self.resource.get("updatedAt"):
            return SimpleNamespace(matched_count=0)
        self.writes.append((filters, update_model))
        return SimpleNamespace(matched_count=1)


@pytest.fixture
def mongo(monkeypatch):
    fake = FakeMongo()
    # Whatever else is read on the way comes from here too, never from a server.
    monkeypatch.setattr("archihub.infra.mongo.get_mongo", lambda *a, **k: fake)
    monkeypatch.setattr(article, "_mongo", lambda: fake)
    monkeypatch.setattr(article.access, "_mongo", lambda: fake)
    monkeypatch.setattr(article.hierarchy, "_mongo", lambda: fake)
    monkeypatch.setattr(article, "_audit", lambda user, details: None)
    monkeypatch.setattr(article, "_call_hook", lambda name, payload: fake.hooks.append((name, payload)))
    return fake


@pytest.fixture(autouse=True)
def as_nobody(monkeypatch):
    """No roles at all unless a test says otherwise."""
    monkeypatch.setattr("archihub.api.users.services.has_role", lambda u, r: False)


def with_roles(monkeypatch, *roles):
    held = set(roles)
    monkeypatch.setattr("archihub.api.users.services.has_role", lambda u, r: r in held)


def resource(**overrides):
    return {
        "_id": ObjectId(VALID_ID),
        "post_type": "foto",
        "createdBy": "owner",
        "accessRights": None,
        "parents": [],
        **overrides,
    }


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def test_the_article_is_returned_to_someone_who_may_read_the_resource(mongo):
    mongo.resource = resource(articleBody=[{"id": "b1", "text": "hola"}])
    mongo.user = {"accessRights": []}

    payload, status = article.get_article_body(VALID_ID, "alice")

    assert status == 200
    assert payload["articleBody"] == [{"id": "b1", "text": "hola"}]


def test_a_resource_without_an_article_returns_null(mongo):
    mongo.resource = resource()
    mongo.user = {"accessRights": []}

    payload, status = article.get_article_body(VALID_ID, "alice")
    assert (payload["articleBody"], status) == (None, 200)


def test_a_missing_resource_is_404(mongo):
    mongo.resource = None
    _payload, status = article.get_article_body(VALID_ID, "alice")
    assert status == 404


def test_a_malformed_id_is_404_not_500(mongo):
    mongo.resource = None
    _payload, status = article.get_article_body("not-an-object-id", "alice")
    assert status == 404


def test_an_inherited_access_right_is_honoured_when_reading(mongo):
    mongo.resource = resource(parents=[{"id": PARENT_ID}], articleBody=[])
    mongo.ancestors = [{"_id": ObjectId(PARENT_ID), "accessRights": "reserved"}]
    mongo.user = {"accessRights": ["public"]}

    _payload, status = article.get_article_body(VALID_ID, "alice")
    assert status == article.ROLE_FAILURE_STATUS


def test_datetimes_inside_blocks_are_serialised(mongo):
    """Blocks are free-form and carry timestamps at arbitrary depth."""
    mongo.resource = resource(
        articleBody=[{"comments": [{"createdAt": datetime.datetime(2024, 3, 1)}]}]
    )
    mongo.user = {"accessRights": []}

    payload, _status = article.get_article_body(VALID_ID, "alice")
    assert payload["articleBody"][0]["comments"][0]["createdAt"].startswith("2024-03-01")


# ---------------------------------------------------------------------------
# Authorisation on write
# ---------------------------------------------------------------------------


def test_a_stranger_cannot_rewrite_an_article(mongo):
    """With no editRoles declared - the common case, including the default
    seeded type - only the creator or a super_editor may write the article.
    """
    mongo.resource = resource()
    mongo.user = {"accessRights": []}
    mongo.type = {"editRoles": [], "viewRoles": []}

    _payload, status = article.update_article_body(VALID_ID, {"articleBody": []}, "stranger")

    assert status == article.ROLE_FAILURE_STATUS
    assert mongo.writes == []


def test_the_creator_may_edit_their_own_resource(mongo):
    mongo.resource = resource(createdBy="alice")
    mongo.user = {"accessRights": []}
    mongo.type = {"editRoles": [], "viewRoles": []}

    _payload, status = article.update_article_body(VALID_ID, {"articleBody": []}, "alice")
    assert status == 200


def test_a_super_editor_may_edit_anyones_resource(mongo, monkeypatch):
    with_roles(monkeypatch, "super_editor")
    mongo.resource = resource()
    mongo.user = {"accessRights": []}
    mongo.type = {"editRoles": [], "viewRoles": []}

    _payload, status = article.update_article_body(VALID_ID, {"articleBody": []}, "editor")
    assert status == 200


def test_an_admin_may_always_edit(mongo, monkeypatch):
    with_roles(monkeypatch, "admin")
    mongo.resource = resource()
    mongo.type = {"editRoles": ["curator"], "viewRoles": []}

    _payload, status = article.update_article_body(VALID_ID, {"articleBody": []}, "admin")
    assert status == 200


def test_a_declared_edit_role_is_sufficient(mongo, monkeypatch):
    """A declared editRole is required and sufficient."""
    with_roles(monkeypatch, "curator")
    mongo.resource = resource()
    mongo.user = {"accessRights": []}
    mongo.type = {"editRoles": ["curator"], "viewRoles": []}

    _payload, status = article.update_article_body(VALID_ID, {"articleBody": []}, "cur")
    assert status == 200


def test_lacking_the_declared_edit_role_is_refused(mongo):
    mongo.resource = resource(createdBy="alice")
    mongo.user = {"accessRights": []}
    mongo.type = {"editRoles": ["curator"], "viewRoles": []}

    _payload, status = article.update_article_body(VALID_ID, {"articleBody": []}, "alice")
    assert status == article.ROLE_FAILURE_STATUS


def test_nobody_may_edit_what_they_cannot_read(mongo, monkeypatch):
    """Nobody writes a narrative they cannot read."""
    with_roles(monkeypatch, "curator")
    mongo.resource = resource(accessRights="reserved")
    mongo.user = {"accessRights": ["public"]}
    mongo.type = {"editRoles": ["curator"], "viewRoles": []}

    _payload, status = article.update_article_body(VALID_ID, {"articleBody": []}, "cur")
    assert status == article.ROLE_FAILURE_STATUS


# ---------------------------------------------------------------------------
# What actually gets written
# ---------------------------------------------------------------------------


def test_only_the_article_and_its_audit_fields_are_written(mongo):
    """An article save changes nothing else: status, access rights, content
    type and placement change only through the resource-update route.
    """
    mongo.resource = resource(createdBy="alice")
    mongo.user = {"accessRights": []}
    mongo.type = {"editRoles": [], "viewRoles": []}

    article.update_article_body(
        VALID_ID,
        {
            "articleBody": [{"id": "b1", "type": "paragraph"}],
            "status": "published",
            "accessRights": None,
            "post_type": "otro",
            "parent": [{"id": "elsewhere"}],
            "metadata": {"firstLevel": {"title": "hijacked"}},
            "favCount": 9999,
        },
        "alice",
    )

    _filters, written = mongo.writes[0]
    assert set(written) == {"articleBody", "updatedAt", "updatedBy"}
    assert written["updatedBy"] == "alice"


def test_saving_an_article_fires_the_resource_update_hook(mongo):
    """The search document carries the article's text; without the hook it is
    never rebuilt, and the blog view - which lists only indexed articles - does
    not find the resource."""
    mongo.resource = resource(createdBy="alice")
    mongo.user = {"accessRights": []}
    mongo.type = {"editRoles": [], "viewRoles": []}

    _payload, status = article.update_article_body(VALID_ID, {"articleBody": [{"id": "b1", "type": "paragraph"}]}, "alice")

    assert status == 200
    assert mongo.hooks == [("resource_update", {"_id": VALID_ID, "post_type": "foto"})]


@pytest.mark.parametrize("body", [{}, {"articleBody": "text"}])
def test_a_rejected_article_save_fires_no_hook(mongo, body):
    mongo.resource = resource(createdBy="alice")

    article.update_article_body(VALID_ID, body, "alice")

    assert mongo.hooks == []


def test_a_refused_article_save_fires_no_hook(mongo):
    mongo.resource = resource(createdBy="owner")
    mongo.user = {"accessRights": []}
    mongo.type = {"editRoles": [], "viewRoles": []}

    article.update_article_body(VALID_ID, {"articleBody": [{"id": "b1", "type": "paragraph"}]}, "stranger")

    assert mongo.hooks == []


def test_a_missing_article_body_is_rejected(mongo):
    mongo.resource = resource(createdBy="alice")
    _payload, status = article.update_article_body(VALID_ID, {}, "alice")
    assert status == 400


def test_an_article_body_that_is_not_a_list_is_rejected(mongo):
    mongo.resource = resource(createdBy="alice")
    _payload, status = article.update_article_body(VALID_ID, {"articleBody": "text"}, "alice")
    assert status == 400


def test_a_missing_resource_is_404_not_500(mongo):
    """A stale id is a 404."""
    mongo.resource = None
    _payload, status = article.update_article_body(VALID_ID, {"articleBody": []}, "alice")
    assert status == 404


# ---------------------------------------------------------------------------
# Block comments
# ---------------------------------------------------------------------------


@pytest.fixture
def commentable(mongo):
    mongo.resource = resource(
        createdBy="alice", articleBody=[{"id": "b1"}, {"id": "b2"}]
    )
    mongo.user = {"accessRights": []}
    mongo.type = {"editRoles": [], "viewRoles": []}
    return mongo


def test_a_comment_is_attached_to_the_block_named_by_id(commentable):
    payload, status = article.add_block_comment(
        VALID_ID, {"comment": "revisar", "blockId": "b2"}, "alice"
    )

    assert status == 200
    assert payload["blockIndex"] == 1
    _filters, written = commentable.writes[0]
    assert written["articleBody"][1]["comments"][0]["comment"] == "revisar"
    assert written["articleBody"][0].get("comments") is None


def test_a_comment_may_address_a_block_by_index(commentable):
    payload, status = article.add_block_comment(
        VALID_ID, {"comment": "ok", "blockIndex": 0}, "alice"
    )
    assert (status, payload["blockIndex"]) == (200, 0)


def test_a_boolean_index_is_refused(commentable):
    """``True`` is an int in Python, and would silently address block 1."""
    _payload, status = article.add_block_comment(
        VALID_ID, {"comment": "ok", "blockIndex": True}, "alice"
    )
    assert status == 400


def test_an_out_of_range_index_is_404(commentable):
    _payload, status = article.add_block_comment(
        VALID_ID, {"comment": "ok", "blockIndex": 99}, "alice"
    )
    assert status == 404


def test_an_unknown_block_id_is_404(commentable):
    _payload, status = article.add_block_comment(
        VALID_ID, {"comment": "ok", "blockId": "nope"}, "alice"
    )
    assert status == 404


def test_naming_no_block_at_all_is_400(commentable):
    _payload, status = article.add_block_comment(VALID_ID, {"comment": "ok"}, "alice")
    assert status == 400


@pytest.mark.parametrize("comment", ["", "   ", None, 5])
def test_an_empty_comment_is_refused(commentable, comment):
    _payload, status = article.add_block_comment(
        VALID_ID, {"comment": comment, "blockId": "b1"}, "alice"
    )
    assert status == 400


def test_a_comment_is_trimmed(commentable):
    payload, _status = article.add_block_comment(
        VALID_ID, {"comment": "  revisar  ", "blockId": "b1"}, "alice"
    )
    assert payload["comment"]["comment"] == "revisar"


def test_commenting_requires_the_same_authorisation_as_editing(mongo):
    mongo.resource = resource(articleBody=[{"id": "b1"}])
    mongo.user = {"accessRights": []}
    mongo.type = {"editRoles": [], "viewRoles": []}

    _payload, status = article.add_block_comment(
        VALID_ID, {"comment": "hola", "blockId": "b1"}, "stranger"
    )

    assert status == article.ROLE_FAILURE_STATUS
    assert mongo.writes == []


def test_existing_comments_are_preserved(commentable):
    commentable.resource["articleBody"][0]["comments"] = [{"comment": "primero"}]

    article.add_block_comment(VALID_ID, {"comment": "segundo", "blockId": "b1"}, "alice")

    _filters, written = commentable.writes[0]
    assert [c["comment"] for c in written["articleBody"][0]["comments"]] == [
        "primero",
        "segundo",
    ]


def test_malformed_existing_comments_are_reported_not_overwritten(commentable):
    commentable.resource["articleBody"][0]["comments"] = "not a list"

    _payload, status = article.add_block_comment(
        VALID_ID, {"comment": "hola", "blockId": "b1"}, "alice"
    )

    assert status == 400
    assert commentable.writes == []


def test_a_comment_records_who_left_it_and_when(commentable):
    payload, _status = article.add_block_comment(
        VALID_ID, {"comment": "hola", "blockId": "b1"}, "alice"
    )

    assert payload["comment"]["user"] == "alice"
    assert payload["comment"]["createdAt"]


@pytest.mark.parametrize(
    "blocks",
    [[{"type": "script"}], ["not a block"], [{"id": "b1"}], [{"type": "paragraph"}] * 2001],
)
def test_an_article_holds_only_known_blocks_within_limits(mongo, blocks):
    mongo.resource = resource(createdBy="alice")
    mongo.user = {"accessRights": []}
    mongo.type = {"editRoles": [], "viewRoles": []}

    _payload, status = article.update_article_body(VALID_ID, {"articleBody": blocks}, "alice")

    assert status == 400


def test_a_binned_resource_has_no_readable_article(mongo):
    mongo.resource = resource(status="deleted", articleBody=[])
    mongo.user = {"accessRights": []}
    mongo.type = {"editRoles": [], "viewRoles": []}

    _payload, status = article.get_article_body(VALID_ID, "alice")

    assert status == 404


def test_article_data_snaps_are_hydrated_with_record_id_and_data(mongo, monkeypatch):
    import html as html_module
    import json
    import re

    snap_id = "6aa818cc868c10c25a0628b0"
    hidden_snap_id = "6aa818cc868c10c25a0628b1"
    record_id = "6aa80a2ddfaf9e57d8f75914"
    hidden_record_id = "6aa80a2ddfaf9e57d8f75915"
    snap_data = {"bbox": {"x": 0.1, "y": 0.2, "width": 0.3, "height": 0.2}, "page": 5}

    snaps_in_db = [
        {"_id": ObjectId(snap_id), "record_id": record_id, "data": snap_data},
        {"_id": ObjectId(hidden_snap_id), "record_id": hidden_record_id, "data": {"bbox": {"x": 0, "y": 0, "width": 1, "height": 1}, "page": 1}},
    ]

    def get_all_records(collection, filters=None, sort=None, limit=0, skip=0, fields=None):
        if collection == "snaps":
            wanted = {str(o) for o in (filters or {}).get("_id", {}).get("$in", [])}
            return [s for s in snaps_in_db if str(s["_id"]) in wanted]
        return list(mongo.ancestors)

    monkeypatch.setattr(mongo, "get_all_records", get_all_records)
    monkeypatch.setattr("archihub.api.resources.services._mongo", lambda: mongo)
    monkeypatch.setattr(
        "archihub.api.records.services.load_visible",
        lambda rid, user: ({"_id": rid}, None) if rid == record_id else (None, ({"msg": "denied"}, 403)),
    )

    single_quoted = f"""<div data-snaps='[{{"id":"{snap_id}","title":"doc.pdf","view":"document"}},{{"id":"{hidden_snap_id}","title":"secret.pdf","view":"document"}}]'>2 snaps</div>"""
    double_quoted_payload = html_module.escape(json.dumps([{"id": snap_id, "title": "doc.pdf", "view": "document"}]), quote=True)
    double_quoted = f'<div data-snaps="{double_quoted_payload}">1 snap</div>'

    mongo.resource = resource(
        articleBody=[
            {"id": "b1", "type": "snap", "content": single_quoted},
            {"id": "b2", "type": "snap", "content": double_quoted},
        ]
    )
    mongo.user = {"accessRights": []}

    payload, status = article.get_article_body(VALID_ID, "alice")

    assert status == 200
    b1_html = payload["articleBody"][0]["content"]
    b1_match = re.search(r"data-snaps='(\[.*?\])'", b1_html)
    assert b1_match is not None
    b1_items = json.loads(html_module.unescape(b1_match.group(1)))
    assert b1_items == [
        {
            "id": snap_id,
            "title": "doc.pdf",
            "view": "document",
            "recordId": record_id,
            "data": snap_data,
        },
        {
            "id": hidden_snap_id,
            "title": "secret.pdf",
            "view": "document",
        },
    ]

    b2_html = payload["articleBody"][1]["content"]
    b2_match = re.search(r'data-snaps="(\[.*?\])"', b2_html)
    assert b2_match is not None
    b2_items = json.loads(html_module.unescape(b2_match.group(1)))
    assert b2_items == [
        {
            "id": snap_id,
            "title": "doc.pdf",
            "view": "document",
            "recordId": record_id,
            "data": snap_data,
        }
    ]


@pytest.mark.parametrize("title", ["A &amp; B", "O'Higgins", 'dice "hola"', "&#39;", "<b>"])
@pytest.mark.parametrize("quote", ["'", '"'])
def test_hydrating_a_snap_keeps_every_character_of_its_title(title, quote):
    import html as html_module
    import json

    raw = json.dumps([{"id": "s1", "title": title}], ensure_ascii=False)
    content = f"<div data-snaps={quote}{html_module.escape(raw, quote=True)}{quote}>x</div>"

    hydrated = article._inject_snaps_into_html(content, {"s1": {"recordId": "r1", "data": None}})

    encoded = hydrated.split(f"data-snaps={quote}", 1)[1].split(quote, 1)[0]
    assert json.loads(html_module.unescape(encoded)) == [
        {"id": "s1", "title": title, "recordId": "r1", "data": None}
    ]


def test_saving_the_text_keeps_the_comments_of_its_blocks(mongo):
    """One added since the article was opened, too. A block that was removed takes its own along."""
    comments = [{"comment": "check the date", "user": "bob"}]
    mongo.resource = resource(createdBy="alice", articleBody=[
        {"id": "b1", "type": "paragraph", "content": "a", "comments": comments},
        {"id": "b2", "type": "paragraph", "content": "b", "comments": comments},
    ])
    mongo.user = {"accessRights": []}
    mongo.type = {"editRoles": [], "viewRoles": []}

    _payload, status = article.update_article_body(VALID_ID, {"articleBody": [
        {"id": "b1", "type": "paragraph", "content": "a, edited", "comments": []},
        {"id": "b3", "type": "paragraph", "content": "new"},
    ]}, "alice")

    assert status == 200
    [first, second] = mongo.writes[-1][1]["articleBody"]
    assert first["content"] == "a, edited" and first["comments"] == comments
    assert "comments" not in second


def test_a_comment_written_while_the_text_is_saved_is_kept(mongo):
    block = {"id": "b1", "type": "paragraph", "content": "a"}
    comments = [{"comment": "just in time", "user": "bob"}]
    mongo.resource = resource(createdBy="alice", updatedAt=1, articleBody=[block])
    mongo.user = {"accessRights": []}
    mongo.type = {"editRoles": [], "viewRoles": []}

    def somebody_comments():
        mongo.resource = resource(
            createdBy="alice", updatedAt=2, articleBody=[{**block, "comments": comments}]
        )

    mongo.before_write = [somebody_comments]
    sent = {"articleBody": [{**block, "content": "b"}]}
    _payload, status = article.update_article_body(VALID_ID, sent, "alice")

    assert status == 200
    assert len(mongo.writes) == 1
    assert mongo.writes[0][1]["articleBody"] == [{**block, "content": "b", "comments": comments}]


def test_an_article_that_never_stops_changing_answers_409(mongo):
    mongo.resource = resource(createdBy="alice", updatedAt=0)
    mongo.user = {"accessRights": []}
    mongo.type = {"editRoles": [], "viewRoles": []}

    def changes():
        mongo.resource = {**mongo.resource, "updatedAt": mongo.resource["updatedAt"] + 1}

    mongo.before_write = [changes] * article.WRITE_ATTEMPTS
    _payload, status = article.update_article_body(VALID_ID, {"articleBody": []}, "alice")

    assert status == 409
    assert mongo.writes == []


def test_the_stored_comments_count_towards_the_size(mongo, monkeypatch):
    monkeypatch.setattr(article, "MAX_ARTICLE_BYTES", 300)
    block = {"id": "b1", "type": "paragraph", "content": "a"}
    mongo.resource = resource(
        createdBy="alice", articleBody=[{**block, "comments": [{"comment": "x" * 400}]}]
    )
    mongo.user = {"accessRights": []}
    mongo.type = {"editRoles": [], "viewRoles": []}

    _payload, status = article.update_article_body(VALID_ID, {"articleBody": [block]}, "alice")

    assert status == 400
    assert mongo.writes == []

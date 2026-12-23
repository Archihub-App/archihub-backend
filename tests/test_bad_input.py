"""Ordinary malformed input is a 400, never a 500."""

from __future__ import annotations

import pytest

from archihub.core.pagination import page_number


@pytest.mark.parametrize("value,expected", [
    (None, 0), ("", 0), (0, 0), (3, 3), ("7", 7),
    ("x", None), (-1, None), (True, None), (1.5, None), ([1], None), (10**9, None),
])
def test_a_page_number_is_a_small_non_negative_integer(value, expected):
    assert page_number(value) == expected


@pytest.mark.parametrize("body", [
    {"post_type": ["x"], "page": "x"},
    {"post_type": 5},
    {"post_type": ["x"], "parents": "abc"},
])
def test_the_listing_refuses_malformed_input(body, monkeypatch):
    from archihub.api.resources import services

    monkeypatch.setattr(services, "can_view_type", lambda u, pt: True)
    monkeypatch.setattr(
        services.access, "field_visibility", lambda post_types, user, public: ([], set())
    )
    monkeypatch.setattr("archihub.api.users.services.has_role", lambda u, r: True)
    monkeypatch.setattr(services, "_mongo", lambda: pytest.fail("must refuse before a query"))

    _payload, status = services.get_all(body, "alice")

    assert status == 400


@pytest.mark.parametrize("columns", [5, {"a": 1}, "metadata.x", [None, 5, [1]]])
def test_columns_that_are_not_a_list_of_names_are_ignored(columns):
    from archihub.api.resources import services

    assert services._column_names(columns) == []


@pytest.mark.parametrize("value", [None, 5, "x", {"slug": "x"}, [{"slug": {"$ne": 1}}, 5, [1], ""]])
def test_a_tree_asks_only_for_types_named_as_text(value):
    from archihub.api.resources import hierarchy

    assert hierarchy.requested_slugs(value) == []
    assert hierarchy.requested_slugs(["a", {"slug": "b"}]) == ["a", "b"]


@pytest.mark.parametrize("body,status", [
    ({"root": {"$ne": 1}, "view": "tree"}, 400),
    ({"root": "all", "view": "list", "page": "x"}, 400),
    ({"root": "all", "view": "list", "page": -1}, 400),
    ({"root": "all", "view": "list", "postType": {"$ne": 1}}, 404),
])
def test_the_tree_refuses_malformed_input(body, status, monkeypatch):
    from archihub.api.resources import hierarchy, router
    from archihub.core.security.jwt import CurrentUser

    monkeypatch.setattr(hierarchy, "_mongo", lambda: pytest.fail("must refuse before a query"))

    assert router.get_tree(body, CurrentUser(username="alice", claims={})).status_code == status


@pytest.mark.parametrize("body,status", [
    ({"root": {"$ne": 1}, "view": "tree"}, 400),
    ({"view": "list", "postType": {"$ne": 1}, "activeTypes": ["x"]}, 404),
])
def test_the_public_tree_refuses_malformed_input(body, status, monkeypatch):
    from archihub.api.resources import hierarchy, public

    monkeypatch.setattr(hierarchy, "_mongo", lambda: pytest.fail("must refuse before a query"))

    assert public.get_tree(body)[1] == status


@pytest.mark.parametrize("ids", [{"0": {}}, "abc", 5, [5]])
def test_malformed_file_tags_leave_the_uploads_untagged(ids):
    import io
    import types

    from archihub.api.external import router as external
    from archihub.api.resources import router

    upload = types.SimpleNamespace(filename="a.pdf", file=io.BytesIO(b"x"))

    for module in (router, external):
        (entry,) = module._incoming([upload], {"filesIds": ids})
        assert entry.tag == "file"


@pytest.mark.parametrize("kind", [["paragraph"], {"a": 1}, None])
def test_an_article_block_of_no_known_kind_is_refused(kind):
    from archihub.api.resources import article

    assert article._valid_blocks([{"type": "paragraph"}]) is True
    assert article._valid_blocks([{"type": kind}]) is False


def test_the_log_listing_refuses_a_malformed_page(monkeypatch):
    from archihub.api.logs import services

    monkeypatch.setattr(services, "_mongo", lambda: pytest.fail("must refuse before a query"))
    _payload, status = services.get_logs_for_resource({"page": "x"}, "r1")

    assert status == 400

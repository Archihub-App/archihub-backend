"""The helpers every plugin route and task shares."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from bson.objectid import ObjectId

from archihub.plugins.framework import base

ONE = "507f1f77bcf86cd799439011"
TWO = "507f1f77bcf86cd799439012"


@pytest.mark.parametrize("parent", [ONE, {"id": ONE}, {"id": ONE, "post_type": "fondo"}])
def test_a_branch_is_selected_by_id_or_by_the_pickers_object(parent):
    assert base.resource_filters({"post_type": ["serie"], "parent": parent}) == {"$or": [
        {"parents.id": ONE, "post_type": {"$in": ["serie"]}}, {"_id": ObjectId(ONE)},
    ]}


def test_named_resources_win_over_the_branch():
    body = {"post_type": "serie", "resources": [TWO], "parent": {"id": ONE}}
    assert base.resource_filters(body) == {
        "_id": {"$in": [ObjectId(TWO)]}, "post_type": {"$in": ["serie"]},
    }


def test_a_content_type_alone_selects_all_of_it():
    body = {"post_type": "serie", "resources": [], "parent": None}
    assert base.resource_filters(body) == {"post_type": {"$in": ["serie"]}}


@pytest.mark.parametrize(
    "body",
    [
        {}, {"post_type": []}, {"post_type": {"$ne": ""}}, {"post_type": [{"$ne": ""}]},
        {"post_type": "a", "parent": "x"}, {"post_type": "a", "parent": {"id": {"$ne": 1}}},
        {"post_type": "a", "resources": ["x"]}, {"post_type": "a", "resources": 5},
        {"post_type": "a", "resources": ONE},
    ],
)
def test_a_selection_that_cannot_be_read_is_refused(body):
    with pytest.raises(ValueError):
        base.resource_filters(body)


def test_ids_are_converted_or_refused():
    assert base.object_ids([ONE, ObjectId(TWO)], "x") == [ObjectId(ONE), ObjectId(TWO)]
    assert base.object_ids(None, "x") == []
    for bad in (["nope"], 5, ONE, {"$in": []} | {"a": 1}):
        with pytest.raises(ValueError):
            base.object_ids(bad, "x")


# ---------------------------------------------------------------------------
# Queueing
# ---------------------------------------------------------------------------


@pytest.fixture
def ledger(monkeypatch):
    calls = {"tasks": [], "log": []}
    monkeypatch.setattr(
        "archihub.api.tasks.services.add_task", lambda *a, **k: calls["tasks"].append(a)
    )
    monkeypatch.setattr(
        "archihub.api.logs.services.register_log", lambda *a: calls["log"].append(a)
    )
    return calls


def test_a_queued_job_is_recorded_against_its_user_and_audited(ledger):
    task = SimpleNamespace(delay=lambda *args: SimpleNamespace(id="t1", args=args))
    assert base.queue(task, "liquidText.x", "ana", "msg", {"a": 1}).args == ({"a": 1},)
    assert ledger["tasks"] == [("t1", "liquidText.x", "ana", "msg")]
    assert ledger["log"] == [
        ("ana", "plugin_task", {"plugin": "liquidText", "task": "liquidText.x", "taskId": "t1"})
    ]


def test_a_job_the_broker_refuses_is_not_recorded(ledger):
    def refuse(*args):
        raise ConnectionError("redis://user:secret@host")

    with pytest.raises(base.BrokerUnavailable):
        base.queue(SimpleNamespace(delay=refuse), "p.x", "ana", "msg")
    assert ledger == {"tasks": [], "log": []}


# ---------------------------------------------------------------------------
# Downloading a result
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "change,user,is_admin,expected",
    [
        ({}, "ana", False, 200),
        ({}, "luis", False, 403),
        ({}, "luis", True, 200),
        ({"status": "pending"}, "ana", False, 400),
        ({"status": "failed"}, "ana", False, 400),
        ({"resultType": "msg"}, "ana", False, 400),
        ({"result": None}, "ana", False, 400),
        ({"result": {"a": 1}}, "ana", False, 400),
        ({"result": "/../secret.txt"}, "ana", False, 400),
        ({"result": "/ana/gone.pdf"}, "ana", False, 404),
    ],
)
def test_a_result_is_served_to_its_owner(tmp_path, monkeypatch, change, user, is_admin, expected):
    root = tmp_path / "users"
    (root / "ana").mkdir(parents=True)
    (root / "ana" / "a.pdf").write_bytes(b"x")
    (tmp_path / "secret.txt").write_bytes(b"x")
    task = {"user": "ana", "status": "completed", "resultType": "file_download",
            "result": "/ana/a.pdf", **change}
    monkeypatch.setattr(
        "archihub.infra.mongo.get_mongo", lambda: SimpleNamespace(get_record=lambda *a, **k: task)
    )
    monkeypatch.setattr(
        "archihub.core.settings.get_settings", lambda: SimpleNamespace(user_files_path=root)
    )
    assert base.task_result_file("t1", user, is_admin=is_admin)[1] == expected


@pytest.mark.parametrize("slug", ["filesProcessing", "liquidText"])
@pytest.mark.parametrize("parent,expected", [({"id": ONE}, 201), ("nope", 400)])
def test_a_bulk_run_is_refused_before_it_is_queued(ledger, monkeypatch, slug, parent, expected):
    import importlib

    from archihub.plugins.framework.mounting import build_plugin

    module = importlib.import_module(f"archihub.plugins.{slug}")
    queued = []
    monkeypatch.setattr(module, "queue", lambda *a, **k: queued.append(a))
    endpoint = next(
        route.endpoint for route in build_plugin(slug).build().routes
        if route.path.endswith("/bulk")
    )
    body = {"post_type": ["serie"], "parent": parent}
    assert endpoint(body, SimpleNamespace(username="ana")).status_code == expected
    assert len(queued) == (expected == 201)

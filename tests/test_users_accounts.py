"""Accounts at their edges: names, the last administrator, sessions and quotas."""

from __future__ import annotations

import io
from datetime import timedelta
from types import SimpleNamespace

import pytest
from bson.objectid import ObjectId
from pymongo.errors import DuplicateKeyError

from archihub.api.users import services
from archihub.core.clock import utcnow
from archihub.core.errors import AuthenticationError
from archihub.core.security import api_auth, tokens
from archihub.core.security.passwords import hash_password

#: Kept before the shared fixture pins every account at version 0.
REAL_SESSION_VERSION = services.session_version


def _matches(document: dict, filters: dict) -> bool:
    for key, wanted in filters.items():
        value = document.get(key)
        if isinstance(wanted, dict) and "$ne" in wanted:
            if value == wanted["$ne"]:
                return False
        elif isinstance(value, list):
            if wanted not in value:
                return False
        elif value != wanted:
            return False
    return True


class Accounts:
    """The ``users`` collection, in memory."""

    def __init__(self, *documents):
        self.users = [{"_id": ObjectId(), **document} for document in documents]
        self.other: list = []

    def _find(self, filters):
        return [u for u in self.users if _matches(u, filters)]

    def get_record(self, collection, filters, fields=None):
        found = self._find(filters) if collection == "users" else []
        return dict(found[0]) if found else None

    def count(self, collection, filters=None):
        return len(self._find(filters or {}))

    def insert_record(self, collection, record):
        self.users.append({"_id": ObjectId(), **record})

    def update_record(self, collection, filters, update):
        if collection != "users":
            self.other.append((collection, filters, update))
            return SimpleNamespace(modified_count=1)
        for user in self._find(filters):
            user.update(update)
            return SimpleNamespace(modified_count=1)
        return SimpleNamespace(modified_count=0)

    def update_records(self, collection, filters, update):
        self.other.append((collection, filters, update))

    def update_record_operator(self, collection, filters, operator, **kwargs):
        for user in self._find(filters):
            for key, step in operator.get("$inc", {}).items():
                user[key] = user.get(key, 0) + step

    def delete_record(self, collection, filters):
        for user in self._find(filters):
            self.users.remove(user)

    def delete_records(self, collection, filters):
        pass


@pytest.fixture
def accounts(monkeypatch):
    monkeypatch.setattr(
        "archihub.core.roles.get_roles",
        lambda: {"options": [{"id": r} for r in ("admin", "editor", "user")]},
    )
    monkeypatch.setattr(
        "archihub.core.roles.get_access_rights", lambda: {"options": [{"id": "reservado"}]}
    )

    def install(*documents):
        store = Accounts(*documents)
        monkeypatch.setattr(services, "_mongo", lambda: store)
        monkeypatch.setattr("archihub.core.security.api_keys._mongo", lambda: store)
        monkeypatch.setattr(services, "session_version", REAL_SESSION_VERSION)
        return store

    return install


# ---------------------------------------------------------------------------
# Creating
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("username", ["", "   ", None, {"$ne": ""}])
def test_an_account_needs_a_username(accounts, username):
    store = accounts()
    _payload, status = services.register_user({"username": username, "password": "p"})
    assert status == 400
    assert store.users == []


def test_a_username_is_stored_the_way_login_reads_it(accounts):
    store = accounts()
    services.register_user({"username": " ana@x.test ", "password": "p"})
    assert store.users[0]["username"] == "ana@x.test"


def test_two_simultaneous_registrations_create_one_account(accounts, monkeypatch):
    store = accounts()

    def refuse(collection, record):
        raise DuplicateKeyError("username")

    monkeypatch.setattr(store, "insert_record", refuse)
    payload, status = services.register_user({"username": "ana", "password": "p"})
    assert (payload, status) == ({"msg": "User already exists"}, 400)


def test_a_role_that_is_not_an_id_is_refused(accounts):
    accounts()
    _payload, status = services.register_user({"username": "ana", "roles": [{"id": ["admin"]}]})
    assert status == 400


# ---------------------------------------------------------------------------
# Updating
# ---------------------------------------------------------------------------


def _account(username, roles=("user",), **extra):
    return {"username": username, "roles": list(roles), "accessRights": [], **extra}


def test_the_last_administrator_keeps_the_role(accounts):
    store = accounts(_account("root", ["admin"]), _account("ana"))
    body = {"_id": str(store.users[0]["_id"]), "roles": [{"id": "user"}]}

    _payload, status = services.update_user(body, "root")
    assert status == 400
    assert store.users[0]["roles"] == ["admin"]


def test_an_administrator_who_cannot_sign_in_does_not_count(accounts):
    store = accounts(_account("root", ["admin"]), _account("eva", ["admin"], verified=False))
    body = {"_id": str(store.users[0]["_id"]), "roles": [{"id": "user"}]}
    assert services.update_user(body, "root")[1] == 400


def test_one_administrator_of_two_can_step_down(accounts):
    store = accounts(_account("root", ["admin"]), _account("eva", ["admin"]))
    body = {"_id": str(store.users[0]["_id"]), "roles": [{"id": "user"}]}
    assert services.update_user(body, "eva")[1] == 200
    assert store.users[0]["roles"] == ["user"]


def test_a_field_the_update_does_not_carry_is_kept(accounts):
    store = accounts(_account("ana", ["editor"], accessRights=["reservado"]))
    body = {"_id": str(store.users[0]["_id"]), "name": "Ana"}

    assert services.update_user(body, "root")[1] == 200
    assert store.users[0]["roles"] == ["editor"]
    assert store.users[0]["accessRights"] == ["reservado"]
    assert store.users[0]["name"] == "Ana"


def test_an_empty_list_clears_the_access_rights(accounts):
    store = accounts(_account("ana", ["editor"], accessRights=["reservado"]))
    body = {"_id": str(store.users[0]["_id"]), "accessRights": []}
    services.update_user(body, "root")
    assert store.users[0]["accessRights"] == []


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------


def _is_signed_in(token):
    from archihub.core.security.jwt import get_current_user

    try:
        get_current_user(SimpleNamespace(headers={"Authorization": f"Bearer {token}"}))
    except AuthenticationError:
        return False
    return True


def test_deleting_an_account_ends_its_sessions(accounts):
    accounts(_account("ana"))
    token = tokens.create_access_token("ana")
    assert _is_signed_in(token)

    services.delete_user({"username": "ana"}, "root")
    assert not _is_signed_in(token)

    services.register_user({"username": "ana", "password": "p"})
    assert not _is_signed_in(token), "the new account is a different one"


def test_no_session_opens_for_an_account_that_does_not_exist(accounts):
    accounts()
    assert not _is_signed_in(tokens.create_access_token("nadie"))


def test_a_token_carries_the_current_session_version(accounts):
    accounts(_account("ana", tokenVersion=7))
    assert tokens.decode_access_token(tokens.create_access_token("ana"))["ver"] == 7


def test_deleting_an_account_removes_its_photograph(accounts, monkeypatch):
    from archihub.api.users import avatars

    removed = []
    monkeypatch.setattr(avatars, "remove", removed.append)
    accounts(_account("ana", avatar="a.jpg"))
    services.delete_user({"username": "ana"}, "root")
    assert removed == ["a.jpg"]


def test_a_recovered_password_retires_the_api_keys(accounts, monkeypatch):
    from cryptography.fernet import Fernet

    from archihub.core.settings import get_settings

    monkeypatch.setattr(services, "password_recovery_enabled", lambda: True)
    stored = hash_password("old")
    store = accounts(_account("ana", password=stored))
    token = tokens.create_password_reset_token("ana", services._password_fingerprint(stored))
    link = Fernet(get_settings().fernet_key).encrypt(token.encode()).decode()

    assert services.reset_password({"token": link, "password": "nueva"})[1] == 200
    revoked = [(c, f["user"]) for c, f, u in store.other if "revoked_at" in u]
    assert revoked == [("api_keys", "ana")]


# ---------------------------------------------------------------------------
# Quota and keys
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("last", "expected"), [(timedelta(0), 9), (timedelta(days=8), 0)])
def test_the_quota_shown_is_this_weeks(accounts, last, expected):
    accounts(_account("ana", requests=9, lastRequest=utcnow() - last))
    assert services.get_requests("ana")[0]["requests"] == expected


@pytest.fixture
def client(accounts):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from archihub.api.users.router import router
    from archihub.core.errors import register_exception_handlers

    store = accounts(_account("ana", password=hash_password("clave")))
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(router)
    client = TestClient(app, raise_server_exceptions=False)
    client.headers["Authorization"] = f"Bearer {tokens.create_access_token('ana')}"
    client.store = store
    return client


@pytest.mark.parametrize("duration", [-1, 10**7, 10**12])
def test_an_impossible_key_lifetime_is_refused_and_keeps_the_current_key(client, duration):
    response = client.post("/users/api-keys", json={"password": "clave", "duration": duration})
    assert response.status_code == 400
    assert client.store.other == [], "the key in use must not be retired"


@pytest.mark.parametrize("header", ["", "   ", None])
def test_a_blank_credential_is_a_missing_one(header):
    with pytest.raises(AuthenticationError):
        api_auth._presented(header)


# ---------------------------------------------------------------------------
# Photographs
# ---------------------------------------------------------------------------


def _png(size=(40, 40)):
    from PIL import Image

    out = io.BytesIO()
    Image.effect_noise(size, 60).convert("RGB").save(out, "PNG")
    return out.getvalue()


@pytest.mark.parametrize("damage", [lambda b: b[: len(b) // 2], lambda b: b[:40] + b"\0" * 60])
def test_a_damaged_photograph_is_a_bad_request(client, monkeypatch, tmp_path, damage):
    from archihub.api.users import avatars

    monkeypatch.setattr(avatars, "_root", lambda: tmp_path / "avatars")
    response = client.post(
        "/users/me/avatar", files={"file": ("yo.png", damage(_png()), "image/png")}
    )
    assert response.status_code == 400


def test_a_photograph_with_enormous_dimensions_is_a_bad_request(client, monkeypatch, tmp_path):
    from PIL import Image

    from archihub.api.users import avatars

    monkeypatch.setattr(avatars, "_root", lambda: tmp_path / "avatars")
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    response = client.post("/users/me/avatar", files={"file": ("yo.png", _png(), "image/png")})
    assert response.status_code == 400


def test_a_photograph_name_no_file_can_have_is_not_found(client):
    assert client.get("/users/avatar/a%00.png").status_code == 404

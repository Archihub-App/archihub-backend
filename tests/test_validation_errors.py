"""A body the request model refuses is a 422 that says which field, and only that."""

from __future__ import annotations

import pytest
from fastapi import Body, FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from archihub.core.errors import register_exception_handlers


class Credentials(BaseModel):
    username: str
    password: str
    days: int = 1


@pytest.fixture
def client():
    app = FastAPI()
    register_exception_handlers(app)

    @app.post("/")
    def route(body: Credentials = Body(...)):
        return {}

    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize(
    "content",
    [b'{"username": NaN}', b'{"username": "a", "password": "b", "days": Infinity}', b"\xff\xfe", b"{", b"[]", b""],
)
def test_a_malformed_body_is_a_422(client, content):
    response = client.post("/", content=content, headers={"Content-Type": "application/json"})
    assert response.status_code == 422
    assert response.json()["msg"]


def test_the_field_is_named_and_its_value_is_not_repeated(client):
    response = client.post("/", json={"username": "ana", "password": ["s3cret"]})
    assert response.json()["detail"] == [
        {"type": "string_type", "loc": ["body", "password"], "msg": "Input should be a valid string"}
    ]
    assert "s3cret" not in response.text

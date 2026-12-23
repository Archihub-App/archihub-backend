"""Password hashing: any password a person can type hashes and checks."""

from __future__ import annotations

import pytest

from archihub.core.security import passwords

LONG = "contraseña muy larga " * 10


@pytest.mark.parametrize("password", ["corta", LONG, "ñ" * 40, "a\x00b", "\ud800"])
def test_a_password_checks_against_its_own_hash(password):
    stored = passwords.hash_password(password)
    assert passwords.verify_password(password, stored) is True
    assert passwords.verify_password(password[::-1] + "x" if len(password) < 3 else "otra", stored) is False


@pytest.mark.parametrize("stored", [None, "", b"", "not-a-hash", "$2b$12$short"])
def test_an_account_without_a_usable_hash_costs_one_comparison(monkeypatch, stored):
    completed = []
    real = passwords.bcrypt.checkpw

    def counting(password, hashed):
        result = real(password, hashed)
        completed.append(1)
        return result

    monkeypatch.setattr(passwords.bcrypt, "checkpw", counting)
    assert passwords.verify_password(LONG, stored) is False
    assert completed == [1]


def test_no_password_is_a_wrong_password():
    assert passwords.verify_password(None, passwords.hash_password("x")) is False

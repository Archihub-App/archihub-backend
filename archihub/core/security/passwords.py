"""Hashing and checking account passwords.

bcrypt reads 72 bytes and refuses a longer value, so both directions pass the
same first 72 bytes of the UTF-8 encoding: a long password can be set, and one
that was accepted at any time keeps working.
"""

from __future__ import annotations

import logging

import bcrypt

logger = logging.getLogger(__name__)

#: What bcrypt reads of a password, in bytes.
MAX_PASSWORD_BYTES = 72


def _encoded(password: str) -> bytes:
    return str(password).encode("utf-8", "surrogatepass")[:MAX_PASSWORD_BYTES]


def hash_password(password: str) -> str:
    """The value stored for ``password``."""
    return bcrypt.hashpw(_encoded(password), bcrypt.gensalt()).decode("ascii")


#: A real hash of a value nobody can supply, compared against when an account
#: has no usable one so the work performed is the same either way.
_DUMMY_HASH = hash_password("archihub-nonexistent-account-placeholder").encode("ascii")


def verify_password(password: str | None, stored_hash: str | bytes | None) -> bool:
    """Whether ``password`` matches. Always a real bool, and always one bcrypt pass.

    An account with no hash and one whose hash is malformed both read as "wrong
    password", at the same cost as any other.
    """
    if isinstance(stored_hash, str):
        stored_hash = stored_hash.encode("utf-8")

    presented = _encoded(password or "")
    if not stored_hash:
        bcrypt.checkpw(presented, _DUMMY_HASH)
        return False

    try:
        return bool(bcrypt.checkpw(presented, stored_hash))
    except (ValueError, TypeError):
        logger.error("Stored password hash is unusable for an account")
        bcrypt.checkpw(presented, _DUMMY_HASH)
        return False

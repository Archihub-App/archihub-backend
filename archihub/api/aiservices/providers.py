"""Configured providers — endpoints an archive can call.

A provider is **data**: a dialect, a base URL, a credential, some headers. There
is no Python class per vendor, so connecting an archive to a provider nobody has
heard of is a POST, not a release. A list of vendor names in source makes
everything absent from it unreachable, and the list is never complete.

**Credentials are encrypted at rest and never leave.** The key is excluded by
the single serialiser that builds every response, rather than by each query
remembering to project it away — one place to be right instead of many places to
forget. It is reported as a fingerprint, so an operator can tell two keys apart
without seeing either. Header values are never returned either: responses
list only which headers are set.

**Only an administrator may give a provider an internal address** (private,
loopback or link-local), as a local model server needs. Other roles may use
public addresses only.
"""

from __future__ import annotations

import datetime
import hashlib
import ipaddress
import logging
import socket
from urllib.parse import urlsplit, urlunsplit

from bson.objectid import ObjectId

from archihub.api.aiservices import catalogue
from archihub.api.aiservices.dialects import DIALECTS, DIALECT_NAMES
from archihub.core.clock import isoformat_utc
from archihub.core.i18n import gettext as _

logger = logging.getLogger(__name__)

COLLECTION = "llm_models"

#: What a client may set. `key` is handled separately because it is encrypted on
#: the way in and never sent back out.
CLIENT_FIELDS = ("name", "dialect", "base_url", "headers", "default_model", "enabled")

REQUIRED_FIELDS = ("name", "dialect")

#: Header names a provider record may not set, because they are ours to control
#: or would leak the credential somewhere it should not go.
RESERVED_HEADERS = frozenset({"authorization", "x-api-key", "cookie", "host", "content-length"})

#: Shown in place of every header value. Sent back unchanged, it keeps the
#: stored value, so a client can round-trip a provider without knowing them.
MASKED_HEADER_VALUE = "********"


def _mongo():
    from archihub.infra.mongo import get_mongo

    return get_mongo()


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _object_id(value):
    try:
        return ObjectId(value)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------


def _fernet():
    from cryptography.fernet import Fernet

    from archihub.core.settings import get_settings

    return Fernet(get_settings().fernet_key)


def encrypt_key(value: str | None) -> str | None:
    if not value:
        return None
    return _fernet().encrypt(value.encode()).decode()


def decrypt_key(stored: str | None) -> str | None:
    """The usable credential, or ``None``.

    A key that will not decrypt is a configuration fault, not a crash: it is
    logged and the provider simply has no credential, so discovery reports an
    auth failure the operator can act on instead of a stack trace.
    """
    if not stored:
        return None
    try:
        return _fernet().decrypt(stored.encode()).decode()
    except Exception:
        logger.error("A stored provider credential could not be decrypted; check FERNET_KEY")
        return None


def fingerprint(stored: str | None) -> str | None:
    """A short, stable, non-reversible tag for a credential.

    Lets an operator confirm *which* key is configured without the value ever
    being returned. Derived from the ciphertext, so it changes when the key does
    and reveals nothing about the secret.
    """
    if not stored:
        return None
    return hashlib.sha256(stored.encode()).hexdigest()[:12]


# ---------------------------------------------------------------------------
# Serialisation
# ---------------------------------------------------------------------------


def present(provider: dict) -> dict:
    """A provider as the API returns it. **Never includes the credential.**"""
    return {
        "id": str(provider.get("_id") or provider.get("id") or ""),
        "name": provider.get("name"),
        "dialect": provider.get("dialect"),
        "base_url": _without_credentials(provider.get("base_url")),
        "headers": {name: MASKED_HEADER_VALUE for name in provider.get("headers") or {}},
        "default_model": provider.get("default_model"),
        "enabled": provider.get("enabled", True),
        "has_key": bool(provider.get("key")),
        "key_fingerprint": fingerprint(provider.get("key")),
        "createdAt": _iso(provider.get("createdAt")),
        "updatedAt": _iso(provider.get("updatedAt")),
    }


def _iso(value):
    return isoformat_utc(value) if isinstance(value, datetime.datetime) else value


def dialects() -> list[dict]:
    """The wire protocols this build speaks, for a provider-creation form."""
    return [
        {
            "id": name,
            "label": adapter.label,
            "requires_base_url": adapter.requires_base_url,
            "default_base_url": getattr(adapter, "default_base_url", None),
        }
        for name, adapter in sorted(DIALECTS.items())
    ]


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _without_credentials(url):
    """``url`` with any ``user:password@`` removed."""
    if not isinstance(url, str):
        return url
    parts = urlsplit(url)
    if parts.username is None and parts.password is None:
        return url
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port else host
    return urlunsplit(parts._replace(netloc=netloc))


def _is_internal_host(host: str) -> bool:
    """Whether ``host`` is, or resolves to, an address not on the public internet.

    A name that does not resolve counts as internal: what it will point to
    when the provider is called cannot be checked now.
    """
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        return True
    for info in infos:
        address = ipaddress.ip_address(info[4][0].split("%", 1)[0])
        if not address.is_global:
            return True
    return False


def _destination(provider: dict) -> tuple[str, str | None, int | None]:
    """Scheme, host and port a provider's credentials are sent to."""
    adapter = DIALECTS.get(provider.get("dialect"))
    url = provider.get("base_url") or getattr(adapter, "default_base_url", None) or ""
    try:
        parts = urlsplit(url)
        port = parts.port or {"http": 80, "https": 443}.get(parts.scheme)
        return parts.scheme, parts.hostname, port
    except ValueError:
        return "", None, None


def reaches_refused_address(provider: dict) -> bool:
    """Whether calling this provider now would reach an internal address it was
    not allowed to.

    Only a provider whose base URL an administrator saved may be internal. A
    provider saved before that was recorded is judged by whoever saved it last.
    """
    allowed = provider.get("internalAllowed")
    if allowed is None:
        from archihub.api.users.services import has_role

        saver = provider.get("updatedBy") or provider.get("createdBy")
        allowed = bool(saver) and has_role(saver, "admin")
    if allowed:
        return False
    base_url = provider.get("base_url")
    if not base_url:
        return False
    try:
        host = urlsplit(base_url).hostname
    except ValueError:
        return True
    return not host or _is_internal_host(host)


def _validate_base_url(base_url, *, allow_internal: bool) -> str | None:
    if not isinstance(base_url, str) or not base_url.startswith(("http://", "https://")):
        return _("The base URL must be an http or https address")
    try:
        parts = urlsplit(base_url)
        host = parts.hostname
        parts.port  # noqa: B018 - raises on an invalid port
    except ValueError:
        return _("The base URL must be an http or https address")
    if not host:
        return _("The base URL must be an http or https address")
    if parts.username is not None or parts.password is not None:
        return _("Put the credential in the key field, not in the base URL")
    if not allow_internal and _is_internal_host(host):
        return _("Only an administrator can connect a provider on an internal address")
    return None


def _validate(payload: dict, *, creating: bool, allow_internal: bool = False) -> str | None:
    if creating:
        for field in REQUIRED_FIELDS:
            if not payload.get(field):
                return _("{field} is missing", field=field)

    for field in ("name", "dialect", "default_model"):
        if payload.get(field) is not None and not isinstance(payload[field], str):
            return _("{field} is not valid", field=field)

    dialect = payload.get("dialect")
    if dialect is not None:
        if dialect not in DIALECT_NAMES:
            return _('Unknown dialect "{dialect}"', dialect=str(dialect)[:40])
        adapter = DIALECTS[dialect]
        if adapter.requires_base_url and creating and not payload.get("base_url"):
            return _("This dialect requires a base URL")

    if payload.get("base_url") is not None:
        message = _validate_base_url(payload["base_url"], allow_internal=allow_internal)
        if message:
            return message

    headers = payload.get("headers")
    if headers is not None:
        if not isinstance(headers, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in headers.items()
        ):
            return _("Headers must be a map of text values")
        for name in headers:
            if name.lower() in RESERVED_HEADERS:
                return _('The "{header}" header cannot be set here', header=name)

    if "enabled" in payload and not isinstance(payload["enabled"], bool):
        return _("enabled must be true or false")

    return None


def _invalid_key(body: dict) -> str | None:
    if body.get("key") is not None and not isinstance(body["key"], str):
        return _("{field} is not valid", field="key")
    return None


def _client_fields(body: dict) -> dict:
    return {key: body[key] for key in CLIENT_FIELDS if key in body}


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------


def list_providers() -> tuple[list, int]:
    rows = _mongo().get_all_records(COLLECTION, {}, sort=[("name", 1)])
    return [present(row) for row in rows], 200


def get_provider(provider_id: str) -> tuple[dict, int]:
    provider = load(provider_id)
    if provider is None:
        return {"msg": _("Provider not found")}, 404
    return present(provider), 200


def load(provider_id: str) -> dict | None:
    """The raw record, credential included. For internal callers only."""
    object_id = _object_id(provider_id)
    if object_id is None:
        return None
    return _mongo().get_record(COLLECTION, {"_id": object_id})


def create(body: dict, user: str, *, is_admin: bool = False) -> tuple[dict, int]:
    payload = _client_fields(body)
    message = _invalid_key(body) or _validate(payload, creating=True, allow_internal=is_admin)
    if not message and MASKED_HEADER_VALUE in (payload.get("headers") or {}).values():
        message = _("Every header needs a value")
    if message:
        return {"msg": message}, 400

    if _mongo().get_record(COLLECTION, {"name": payload["name"]}, fields={"_id": 1}):
        return {"msg": _("A provider with that name already exists")}, 409

    payload["key"] = encrypt_key(body.get("key"))
    payload["internalAllowed"] = is_admin
    payload.setdefault("enabled", True)
    payload["createdBy"] = user
    payload["createdAt"] = _now()
    payload["updatedAt"] = payload["createdAt"]

    inserted = _mongo().insert_record(COLLECTION, payload)
    provider_id = str(inserted.inserted_id)
    _audit(user, "llm_provider_create", {"provider": provider_id, "name": payload["name"]})

    return {"msg": _("Provider created successfully"), "id": provider_id}, 201


def update(provider_id: str, body: dict, user: str, *, is_admin: bool = False) -> tuple[dict, int]:
    provider = load(provider_id)
    if provider is None:
        return {"msg": _("Provider not found")}, 404

    payload = _client_fields(body)

    # The address as it was shown is the address as stored: saving a form that
    # did not change it must not re-check or rewrite it.
    stored_url = provider.get("base_url")
    unchanged = (stored_url, _without_credentials(stored_url))
    if "base_url" in payload and (
        payload["base_url"] in unchanged or not (payload["base_url"] or stored_url)
    ):
        del payload["base_url"]

    sent_headers = payload.get("headers")

    if isinstance(payload.get("headers"), dict):
        stored_headers = provider.get("headers") or {}
        headers = {}
        for name, value in payload["headers"].items():
            if value == MASKED_HEADER_VALUE:
                if name not in stored_headers:
                    return {"msg": _("Every header needs a value")}, 400
                value = stored_headers[name]
            headers[name] = value
        payload["headers"] = headers

    message = _invalid_key(body) or _validate(payload, creating=False, allow_internal=is_admin)
    if message:
        return {"msg": message}, 400

    # Stored credentials belong to the server they were entered for. Whoever
    # points the provider at another one states them again.
    if _destination({**provider, **payload}) != _destination(provider):
        if provider.get("key") and "key" not in body:
            return {"msg": _("Enter the key again: the provider address changed")}, 400
        reuses_headers = (
            provider.get("headers")
            if sent_headers is None
            else MASKED_HEADER_VALUE in sent_headers.values()
        )
        if reuses_headers:
            return {"msg": _("Enter the headers again: the provider address changed")}, 400

    if payload.get("name") and payload["name"] != provider.get("name"):
        clash = _mongo().get_record(COLLECTION, {"name": payload["name"]}, fields={"_id": 1})
        if clash:
            return {"msg": _("A provider with that name already exists")}, 409

    # An absent `key` leaves the stored one alone; an explicit empty string
    # clears it, so saving the settings form without retyping the key keeps it.
    if "key" in body:
        payload["key"] = encrypt_key(body["key"]) if body["key"] else None

    if not payload:
        return {"msg": _("Nothing to update")}, 400

    if "base_url" in payload:
        # The permission goes with the address: whoever saves a new one decides it.
        payload["internalAllowed"] = is_admin

    payload["updatedBy"] = user
    payload["updatedAt"] = _now()
    _mongo().update_record(COLLECTION, {"_id": provider["_id"]}, payload)

    # Anything that changes where or how we call invalidates what we believe is
    # there.
    catalogue.clear_cache(provider_id)
    _audit(user, "llm_provider_update", {"provider": provider_id, "fields": sorted(payload)})

    return {"msg": _("Provider updated successfully")}, 200


def delete(provider_id: str, user: str) -> tuple[dict, int]:
    provider = load(provider_id)
    if provider is None:
        return {"msg": _("Provider not found")}, 404

    _mongo().delete_record(COLLECTION, {"_id": provider["_id"]})
    _mongo().delete_records(catalogue.OVERRIDES_COLLECTION, {"provider": provider_id})
    catalogue.clear_cache(provider_id)
    _audit(user, "llm_provider_delete", {"provider": provider_id})

    return {"msg": _("Provider deleted successfully")}, 200


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


def check(provider_id: str) -> tuple[dict, int]:
    """Can we reach this provider, and what does it offer?

    A real call rather than a stored flag, because the useful question at the
    moment an operator is looking at a settings screen is whether the credential
    works *now*.
    """
    provider = load(provider_id)
    if provider is None:
        return {"msg": _("Provider not found")}, 404

    result = catalogue.for_provider(provider, refresh=True)
    return {
        "ok": result.error is None,
        "models": len(result.models),
        "error": result.error,
        "reason": result.reason,
    }, 200


def _audit(user: str | None, action: str, details: dict) -> None:
    from archihub.api.logs.services import register_log

    register_log(user, action, details)

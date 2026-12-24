"""Instance settings and onboarding.

SCOPE: settings read/write, the seeder, plugin activation, cache clearing and
first-time onboarding. The maintenance routes that rebuild Elasticsearch indexes
or load geometry drive handlers owned by the `search` and `geosystem` domains.

The ``system`` collection holds one document per settings group, addressed by
``name``. Each has a ``data`` array of ``{id, value, ...}`` entries.
"""

from __future__ import annotations

import json
import logging

from bson import json_util
from pymongo.errors import DuplicateKeyError

from archihub.core.i18n import gettext as _

logger = logging.getLogger(__name__)

COLLECTION = "system"

# Settings groups that are never returned by the generic listing: the plugin
# registry is managed through its own routes and is not user-editable settings.
#: Settings groups no client may write through the settings screen.
#:
#: `active_plugins` decides what is mounted, and is changed through the plugin
#: routes, which check that a plugin can actually be built first.
#: `runtime_control` holds the restart counter every process polls - writing it
#: from a settings form would restart the whole deployment as a side effect of
#: saving an unrelated preference.
#: `role_mappings` widens permission points, and is changed through its own
#: routes, which check every point and role it names.
_HIDDEN_SETTINGS = {"active_plugins", "runtime_control", "role_mappings", "onboarding_claim"}

#: The ``_id`` of the document whose insertion claims onboarding. ``_id`` is
#: unique, so exactly one concurrent request can insert it.
ONBOARDING_CLAIM_ID = "onboarding_claim"


def _mongo():
    from archihub.infra.mongo import get_mongo

    return get_mongo()


def parse_result(result):
    return json.loads(json_util.dumps(result))


# ---------------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------------


def set_system_setting() -> None:
    """Create missing settings documents and add newly-introduced entries.

    Idempotent and additive: an existing document keeps its stored values, and
    only entries it has never seen are appended. That is what allows a new
    release to introduce a setting without resetting the ones an operator has
    already configured.
    """
    from archihub.api.system.default_settings import settings as defaults

    mongo = _mongo()

    for setting in defaults:
        existing = mongo.get_record(COLLECTION, {"name": setting["name"]})

        if not existing:
            try:
                mongo.insert_record(COLLECTION, dict(setting))
                logger.info("Seeded settings group %s", setting["name"])
            except DuplicateKeyError:
                # Every web process seeds at startup: another one was first.
                pass
            continue

        defaults_data = setting.get("data") or []
        if not all(isinstance(entry, dict) for entry in defaults_data):
            # A group of plain values (the active plugin slugs) is the
            # operator's choice as a whole, not a set of settings entries:
            # merging defaults into it would reactivate what they turned off.
            continue

        stored = [entry for entry in existing.get("data") or [] if isinstance(entry, dict)]
        known = {entry.get("id") for entry in stored}
        added = [entry for entry in defaults_data if entry.get("id") not in known]

        if added:
            mongo.update_record(
                COLLECTION,
                {"name": setting["name"]},
                {"data": (existing.get("data") or []) + added},
            )
            logger.info(
                "Added %d new entr%s to settings group %s",
                len(added),
                "y" if len(added) == 1 else "ies",
                setting["name"],
            )

    migrate_authorisation_vocabularies()


def migrate_authorisation_vocabularies() -> dict:
    """Migrate access rights and roles from the `lists` collection into `system`.

    When updating ArchiHUB where access levels and roles were stored
    as lists in the `lists` collection referenced by `access_rights_list` and
    `user_roles_list`, this moves their options into the `access_rights`
    document in the `system` collection, removes external list references from `data`,
    and cleans up the old list entries from the `lists` collection.

    A list is taken when the document refers to it, or by its name while the
    document has never held that vocabulary. Afterwards a list called "Roles" is
    an ordinary vocabulary of the catalogue, whether or not the instance has
    roles of its own.
    """
    mongo = _mongo()
    system_record = mongo.get_record(COLLECTION, {"name": "access_rights"})
    if system_record and system_record.get("name") != "access_rights":
        return {"migrated_rights": 0, "migrated_roles": 0}
    if not system_record:
        from archihub.api.system import default_settings

        defaults = getattr(default_settings, "access_rights_settings", None)
        system_record = dict(defaults) if isinstance(defaults, dict) else {
            "name": "access_rights",
            "label": "Roles y acceso a la información",
            "options": [],
            "roles": [],
            "data": [],
        }
        mongo.insert_record(COLLECTION, system_record)
        by_name = {"options", "roles"}
    else:
        by_name = {field for field in ("options", "roles") if field not in system_record}

    migrated_rights = 0
    migrated_roles = 0
    data = system_record.get("data") or []
    updated_fields: dict = {}
    lists_to_remove: list = []

    # 1. Migrate Access Rights
    existing_options = system_record.get("options")
    if not existing_options:
        rights_entry = next((item for item in data if isinstance(item, dict) and item.get("id") == "access_rights_list"), None)
        rights_list_id = (rights_entry or {}).get("value")

        list_record = None
        if rights_list_id:
            from bson.objectid import ObjectId

            try:
                list_record = mongo.get_record("lists", {"_id": ObjectId(str(rights_list_id))})
            except Exception:
                list_record = mongo.get_record("lists", {"_id": str(rights_list_id)})

        if not list_record and "options" in by_name:
            list_record = mongo.get_record("lists", {"name": "Niveles de acceso"})

        if list_record:
            from archihub.api.lists.services import _load_options

            raw_opts = list_record.get("options") or []
            if raw_opts and all(isinstance(o, dict) and (o.get("term") or o.get("name")) for o in raw_opts):
                resolved_options = [
                    {"id": str(o.get("id") or o.get("_id") or ""), "term": str(o.get("term") or o.get("name") or "")}
                    for o in raw_opts
                ]
            else:
                resolved_options = _load_options(raw_opts)

            if resolved_options:
                updated_fields["options"] = resolved_options
                migrated_rights = len(resolved_options)
            else:
                updated_fields.setdefault("options", [])
            # A list whose terms could not be read is kept.
            if "_id" in list_record and (resolved_options or not raw_opts):
                lists_to_remove.append(list_record["_id"])
        else:
            updated_fields.setdefault("options", [])

    # 2. Migrate Custom Roles
    existing_roles = system_record.get("roles")
    if not existing_roles:
        roles_entry = next((item for item in data if isinstance(item, dict) and item.get("id") == "user_roles_list"), None)
        roles_list_id = (roles_entry or {}).get("value")

        roles_list_record = None
        if roles_list_id:
            from bson.objectid import ObjectId

            try:
                roles_list_record = mongo.get_record("lists", {"_id": ObjectId(str(roles_list_id))})
            except Exception:
                roles_list_record = mongo.get_record("lists", {"_id": str(roles_list_id)})

        if not roles_list_record and "roles" in by_name:
            roles_list_record = mongo.get_record("lists", {"name": "Roles"})

        if roles_list_record:
            from archihub.api.lists.services import _load_options

            raw_roles = roles_list_record.get("options") or []
            if raw_roles and all(isinstance(o, dict) and (o.get("term") or o.get("name")) for o in raw_roles):
                resolved_roles = [
                    {"id": str(o.get("id") or o.get("_id") or ""), "term": str(o.get("term") or o.get("name") or "")}
                    for o in raw_roles
                ]
            else:
                resolved_roles = _load_options(raw_roles)

            if resolved_roles:
                updated_fields["roles"] = resolved_roles
                migrated_roles = len(resolved_roles)
            else:
                updated_fields.setdefault("roles", [])
            if "_id" in roles_list_record and (resolved_roles or not raw_roles):
                lists_to_remove.append(roles_list_record["_id"])
        else:
            updated_fields.setdefault("roles", [])

    # 3. Clean list references from `data`
    cleaned_data = [item for item in data if not isinstance(item, dict) or item.get("id") not in ("access_rights_list", "user_roles_list")]
    if len(cleaned_data) != len(data):
        updated_fields["data"] = cleaned_data

    if updated_fields:
        mongo.update_record(COLLECTION, {"name": "access_rights"}, updated_fields)
        clear_system_cache()

    for list_id in lists_to_remove:
        try:
            mongo.delete_record("lists", {"_id": list_id})
        except Exception:
            logger.debug("Could not delete legacy list %s", list_id, exc_info=True)

    if migrated_rights or migrated_roles:
        logger.info(
            "Migrated authorisation vocabularies to system: %d access rights, %d roles",
            migrated_rights,
            migrated_roles,
        )

    return {
        "migrated_rights": migrated_rights,
        "migrated_roles": migrated_roles,
    }


# ---------------------------------------------------------------------------
# Reading and writing settings
# ---------------------------------------------------------------------------


def get_all_settings() -> tuple[dict, int]:
    try:
        from archihub.api.system.i18n import translate_system_settings
        from archihub.core.i18n import get_locale

        records = _mongo().get_all_records(
            COLLECTION, {"name": {"$nin": list(_HIDDEN_SETTINGS)}}
        )
        settings = parse_result(list(records))

        # Ensure user_management contains the language option even on older un-migrated databases
        user_mgmt = next(
            (s for s in settings if isinstance(s, dict) and s.get("name") == "user_management"),
            None,
        )
        if user_mgmt and isinstance(user_mgmt.get("data"), list):
            data_list = user_mgmt["data"]
            has_lang = any(
                isinstance(item, dict) and item.get("id") in ("user_languages", "system_language")
                for item in data_list
            )
            if not has_lang:
                data_list.append({
                    "type": "select",
                    "label": "Idioma del sistema",
                    "id": "user_languages",
                    "instructions": "Seleccionar el idioma de la aplicación (español o inglés).",
                    "options": [
                        {"label": "Español", "value": "es"},
                        {"label": "Inglés", "value": "en"},
                    ],
                    "value": get_locale(),
                })

        translated = translate_system_settings(settings, get_locale())
        return {"settings": translated}, 200
    except Exception:
        logger.exception("Could not read settings")
        return {"msg": _("Error while processing the request")}, 500


def get_setting(name: str) -> dict | None:
    return _mongo().get_record(COLLECTION, {"name": name})


def get_setting_value(name: str, entry_id: str, fallback_index: int | None = None):
    """Read one entry's value from a settings group.

    Looks the entry up by id, falling back to a position only when given one.
    Indexing these arrays directly - ``data[2]['value']`` for the locale, say -
    reads a different setting the moment a document is reordered or extended,
    and reads it successfully, so nothing reports the mistake.
    """
    record = get_setting(name)
    data = (record or {}).get("data") or []

    entry = next((item for item in data if item.get("id") == entry_id), None)
    if entry is None and fallback_index is not None and len(data) > fallback_index:
        entry = data[fallback_index]

    return (entry or {}).get("value")


def update_option(name: str, data: dict) -> None:
    """Update named entries within one settings group."""
    record = get_setting(name)
    if not record:
        logger.warning("Cannot update unknown settings group %s", name)
        return

    entries = record.get("data") or []
    for entry in entries:
        if entry.get("id") in data:
            entry["value"] = data[entry["id"]]

    _mongo().update_record(COLLECTION, {"name": name}, {"data": entries})


def _settings_layout() -> tuple[set[str], dict[str, str]]:
    """The writable group names, and which group declares each entry id.

    Read from the stored documents rather than written down: the settings a
    deployment has are whatever is in its database, and a plugin or a migration
    may add to them.
    """
    groups: set[str] = set()
    owner: dict[str, str] = {}

    for record in _mongo().get_all_records(
        COLLECTION, {"name": {"$nin": list(_HIDDEN_SETTINGS)}}
    ):
        name = record.get("name")
        # Re-checked here, not left to the query. The exclusion decides what a
        # client can write, so it must hold whatever the driver does with the
        # filter - and a protected group reaching this loop would make every
        # entry id inside it addressable by name.
        if not name or name in _HIDDEN_SETTINGS:
            continue
        groups.add(name)
        for entry in record.get("data") or []:
            if isinstance(entry, dict) and entry.get("id"):
                owner.setdefault(entry["id"], name)

    return groups, owner


def update_settings(body: dict, current_user: str) -> tuple[dict, int]:
    """Apply a settings update from the admin UI.

    THE SETTINGS SCREEN SENDS ONE FLAT OBJECT of ``{entry_id: value}`` - it
    builds its form from entries drawn out of several groups and submits them
    together, without the group names. Accepting only the grouped shape means
    every value is a scalar, nothing matches, and the route answers 200 having
    written nothing: the screen reports success and redisplays the old values.

    Each id is resolved to the group that declares it. The grouped shape is
    still accepted, since a caller that knows the group can say so; the two are
    told apart safely because no entry id is also a group name, and no setting's
    value is itself a mapping.

    Only entries that already exist are written, in either shape. A client
    cannot introduce new keys, which would otherwise let arbitrary data
    accumulate in a document the application reads by position elsewhere.
    """
    try:
        groups, owner = _settings_layout()
        pending: dict[str, dict] = {}
        unknown: list[str] = []

        effective_body = dict(body or {})
        if "system_language" in effective_body and "system_language" not in owner and "user_languages" in owner:
            effective_body["user_languages"] = effective_body.pop("system_language")

        for key, value in effective_body.items():
            if key in _HIDDEN_SETTINGS:
                logger.warning("Refusing to update protected settings group %s", key)
                continue

            if key in groups and isinstance(value, dict):
                pending.setdefault(key, {}).update(value)
                continue

            group = owner.get(key)
            if group is None:
                unknown.append(key)
                continue
            pending.setdefault(group, {})[key] = value

        if unknown:
            # Named rather than silently dropped: a setting that does not apply
            # is the failure this function existed to hide.
            logger.warning("Ignoring settings this instance does not declare: %s", ", ".join(sorted(unknown)))

        for name, values in pending.items():
            update_option(name, values)

        clear_system_cache()
        _register_log(current_user, "system_update", {"settings": list((body or {}).keys())})
        return {"msg": _("Settings updated successfully")}, 200
    except Exception:
        logger.exception("Could not update settings")
        return {"msg": _("Error while processing the request")}, 500


def get_access_rights_id():
    """Id of the list that defines access rights."""
    from archihub.core.roles import get_access_rights_id as _get

    return _get()


def get_access_rights() -> tuple[dict, int]:
    """The access-rights vocabulary, stored in the system collection."""
    try:
        import copy
        from archihub.api.system.i18n import translate_text
        from archihub.core.i18n import get_locale
        from archihub.core.roles import access_rights_document

        doc = copy.deepcopy(access_rights_document())
        loc = get_locale()
        if "label" in doc:
            doc["label"] = translate_text(doc["label"], loc)
        if "description" in doc:
            doc["description"] = translate_text(doc["description"], loc)
        return doc, 200
    except Exception:
        logger.exception("Could not get access rights")
        return {"msg": _("Error while processing the request")}, 500


def save_access_rights(body: dict | list, current_user: str) -> tuple[dict, int]:
    """Save access rights directly to the `system` collection.

    Accepts:
    - `{"options": [{"id": "...", "term": "..."}, ...]}`
    - `[{"id": "...", "term": "..."}, ...]`
    - optionally `{"name": "...", "label": "...", "description": "...", "options": [...]}`

    Generates unique `id`s for new options missing an id.
    """
    try:
        from bson.objectid import ObjectId

        if isinstance(body, list):
            options_raw = body
            description = None
            label = None
        elif isinstance(body, dict):
            options_raw = body.get("options")
            description = body.get("description")
            label = body.get("label")
        else:
            return {"msg": _("Invalid payload")}, 400

        if options_raw is None:
            return {"msg": _('"{field}" is required', field="options")}, 400

        if not isinstance(options_raw, list):
            return {"msg": _('"{field}" must be a list', field="options")}, 400

        clean_options: list[dict[str, str]] = []
        seen_ids: set[str] = set()

        for idx, item in enumerate(options_raw):
            if isinstance(item, str):
                term = item.strip()
                item_id = str(ObjectId())
            elif isinstance(item, dict):
                term = str(item.get("term") or item.get("name") or "").strip()
                item_id = str(item.get("id") or ObjectId())
            else:
                return {"msg": _("Invalid option item at index {idx}", idx=idx)}, 400

            if not term:
                return {"msg": _("Every access level must have a non-empty name or term")}, 400

            if item_id in seen_ids:
                return {"msg": _("An option may appear only once in a list")}, 400

            seen_ids.add(item_id)
            clean_options.append({"id": item_id, "term": term})

        mongo = _mongo()
        record = mongo.get_record(COLLECTION, {"name": "access_rights"})
        if not record:
            from archihub.api.system import default_settings

            defaults = getattr(default_settings, "access_rights_settings", None)
            new_doc = dict(defaults) if isinstance(defaults, dict) else {
                "name": "access_rights",
                "label": "Roles y acceso a la información",
                "data": [],
            }
            new_doc["options"] = clean_options
            if description is not None:
                new_doc["description"] = description
            if label is not None:
                new_doc["label"] = label
            mongo.insert_record(COLLECTION, new_doc)
        else:
            update_fields: dict = {"options": clean_options}
            if description is not None:
                update_fields["description"] = description
            if label is not None:
                update_fields["label"] = label
            mongo.update_record(COLLECTION, {"name": "access_rights"}, update_fields)

        clear_system_cache()
        _register_log(current_user, "access_rights_update", {"options_count": len(clean_options)})
        return {
            "msg": _("Access rights updated successfully"),
            "options": clean_options,
        }, 200
    except Exception:
        logger.exception("Could not save access rights")
        return {"msg": _("Error while processing the request")}, 500


def save_roles(body: dict | list, current_user: str) -> tuple[dict, int]:
    """Save custom roles directly to the `system` collection."""
    try:
        from bson.objectid import ObjectId

        if isinstance(body, list):
            options_raw = body
        elif isinstance(body, dict):
            options_raw = body.get("options")
        else:
            return {"msg": _("Invalid payload")}, 400

        if options_raw is None:
            return {"msg": _('"{field}" is required', field="options")}, 400

        if not isinstance(options_raw, list):
            return {"msg": _('"{field}" must be a list', field="options")}, 400

        clean_roles: list[dict[str, str]] = []
        seen_ids: set[str] = set()

        for idx, item in enumerate(options_raw):
            if isinstance(item, str):
                term = item.strip()
                item_id = term.lower()
            elif isinstance(item, dict):
                term = str(item.get("term") or item.get("name") or "").strip()
                item_id = str(item.get("id") or term.lower() or ObjectId())
            else:
                return {"msg": _("Invalid role item at index {idx}", idx=idx)}, 400

            if not term:
                return {"msg": _("Every role must have a non-empty name or term")}, 400

            if item_id in seen_ids:
                return {"msg": _("An option may appear only once in a list")}, 400

            seen_ids.add(item_id)
            clean_roles.append({"id": item_id, "term": term})

        mongo = _mongo()
        record = mongo.get_record(COLLECTION, {"name": "access_rights"})
        if record:
            mongo.update_record(COLLECTION, {"name": "access_rights"}, {"roles": clean_roles})
        else:
            mongo.insert_record(COLLECTION, {"name": "access_rights", "roles": clean_roles})

        clear_system_cache()
        _register_log(current_user, "roles_update", {"roles_count": len(clean_roles)})
        from archihub.core.roles import get_roles
        return {
            "msg": _("Roles updated successfully"),
            "options": get_roles()["options"],
        }, 200
    except Exception:
        logger.exception("Could not save roles")
        return {"msg": _("Error while processing the request")}, 500


# ---------------------------------------------------------------------------
# Onboarding
# ---------------------------------------------------------------------------


def is_first_time() -> bool:
    """Whether the instance still needs its initial administrator.

    Counts documents rather than asking whether the ``users`` collection exists.
    Collection existence is a weak proxy for "nobody has been set up" - it
    answers the wrong question for a collection created empty - and this is the
    only thing standing in front of an unauthenticated endpoint that creates an
    administrator. Counting documents
    asks the question that actually matters.
    """
    mongo = _mongo()
    try:
        return mongo.count("users", {}) == 0
    except Exception:
        logger.exception("Could not determine onboarding state")
        # Fail closed: if it cannot be established that the instance is
        # unconfigured, do not offer to configure it.
        return False


def _system_capabilities() -> list[str]:
    """Capabilities derived from settings rather than declared by a plugin.

    **These are not decoration; they are what the interface is gated on**, and
    they are only half the list - the other half is declared by plugins. Collect
    one half and the frontend hides every feature behind the other: all four
    download buttons and both "Pregúntale a la IA" entry points simply are not
    rendered, with no error, no request and nothing logged.

    The names are matched with `.includes()` in `upgrade_front`, so they are
    literal and each is derived independently:

    ``llm``             at least one provider is configured
    ``indexing``        Elasticsearch indexing is on
    ``vector_db``       Qdrant indexing is on
    ``files_download``  downloading originals is allowed

    Failures are swallowed per capability rather than for the block as a whole:
    this route is what the login screen bootstraps from, so a Qdrant setting that
    cannot be read must not cost the user their download buttons as well.
    """
    derived: list[str] = []

    def add(name: str, probe) -> None:
        try:
            if probe():
                derived.append(name)
        except Exception:
            logger.warning("Could not determine the %s capability", name, exc_info=True)

    def has_provider() -> bool:
        from archihub.api.aiservices.providers import COLLECTION as PROVIDERS

        # A count, not a listing. Fetching provider records to ask whether any
        # exist reads their stored credentials for no reason.
        return _mongo().count(PROVIDERS, {}) > 0

    add("llm", has_provider)
    add("indexing", lambda: get_setting_value("index_management", "index_activation"))
    add("vector_db", lambda: get_setting_value("index_management", "vector_activation"))
    add("files_download", lambda: get_setting_value("files_management", "files_download"))

    return derived


def get_system_settings() -> tuple[dict, int]:
    """Public bootstrap payload, read by the frontend before anyone logs in.

    Unauthenticated, so it carries only what a login screen needs: whether
    onboarding is pending, the interface language, the version, and which
    optional features are on.

    Capabilities come from plugin metadata via the discovery module. Nothing is
    instantiated: this route is unauthenticated, and constructing every active
    plugin to read a list of names would run plugin code for anonymous callers.

    Plugin capabilities are only half of the list; see `_system_capabilities`
    for the four the instance's own settings decide, and why leaving them out
    silently removed working features from the interface.
    """
    if is_first_time():
        return {"first_time": True}, 200

    from archihub import __version__

    capabilities: list[str] = []
    try:
        from archihub.plugins.framework.discovery import get_active_plugin_slugs, get_plugin_info

        for slug in get_active_plugin_slugs():
            capabilities.extend(get_plugin_info(slug).get("capabilities") or [])
    except Exception:
        logger.warning("Could not collect plugin capabilities", exc_info=True)

    capabilities.extend(_system_capabilities())

    # `language`, `capabilities`, `version` - and nothing else.
    #
    # THIS ENDPOINT IS UNAUTHENTICATED: the login screen reads it before anyone
    # has signed in. Every field is therefore public, and one is worth adding
    # only if something reads it. `first_time`, `indexing` and `vector` are
    # deliberately absent - nothing consumes them (`providers.tsx` coerces
    # `!!data.first_time`, so absent behaves exactly as false), and the last two
    # restate what `capabilities` already carries.
    return {
        "version": __version__,
        "language": (
            get_setting_value("user_management", "user_languages", 2)
            or get_setting_value("user_management", "system_language")
            or "en"
        ),
        "capabilities": sorted(set(capabilities)),
    }, 200


#: Seconds after which an unfinished onboarding claim no longer holds.
ONBOARDING_CLAIM_TTL = 600


def _claim_onboarding() -> bool:
    """Whether this request is the one that configures the instance.

    A claim left by a request that died before creating the administrator
    expires after ``ONBOARDING_CLAIM_TTL``; taking it over is itself atomic,
    conditioned on the stale claim's timestamp.
    """
    from datetime import timedelta

    from archihub.core.clock import utcnow

    mongo = _mongo()
    now = utcnow()
    try:
        claim = {"_id": ONBOARDING_CLAIM_ID, "name": ONBOARDING_CLAIM_ID, "data": {"at": now}}
        mongo.insert_record(COLLECTION, claim)
        return True
    except DuplicateKeyError:
        pass

    stale_before = now - timedelta(seconds=ONBOARDING_CLAIM_TTL)
    result = mongo.update_record(
        COLLECTION,
        {"_id": ONBOARDING_CLAIM_ID, "data.at": {"$lt": stale_before}},
        {"data": {"at": now}},
    )
    return bool(getattr(result, "modified_count", 0))


def release_onboarding_claim() -> None:
    """Forget the onboarding claim, so an instance with no users can be set up."""
    _mongo().delete_record(COLLECTION, {"_id": ONBOARDING_CLAIM_ID})


def set_first_time(body: dict) -> tuple[dict, int]:
    """Create the initial administrator and seed a starter catalogue.

    UNAUTHENTICATED BY NECESSITY - there is nobody to authenticate as yet. The
    onboarding check is therefore the only thing preventing anyone from creating
    an administrator, so it is re-evaluated here rather than trusted from a
    previous call, and it counts users rather than inspecting collections.
    """
    if not is_first_time():
        return {"msg": _("The system is already configured")}, 400

    # Everything is checked before the claim is taken: past it, a refusal leaves
    # an instance half configured.
    required = ("username", "password", "confirmPassword", "typeTemplate")
    if any(not isinstance(body.get(field), str) or not body[field].strip() for field in required):
        return {"msg": _("All fields are required")}, 400

    if body["typeTemplate"] not in TYPE_TEMPLATES:
        return {"msg": _("Unknown type template")}, 400

    if body["password"] != body["confirmPassword"]:
        # Compared, not assumed: a mistyped confirmation would otherwise create
        # the administrator account with a password nobody knows.
        return {"msg": _("Passwords do not match")}, 400

    if not _claim_onboarding():
        return {"msg": _("The system is already configured")}, 400

    from archihub.api.users.services import register_user

    username = body["username"].strip()
    try:
        set_system_setting()
        result, status = register_user(
            {
                "username": username,
                "name": username,
                "password": body["password"],
                "roles": [
                    {"id": role}
                    for role in ("admin", "editor", "user", "super_editor", "publisher")
                ],
                "accessRights": [],
                "verified": True,
            }
        )
    except Exception:
        release_onboarding_claim()
        raise
    if status != 201:
        # Nobody was created, so onboarding may be tried again.
        release_onboarding_claim()
        return {"msg": result.get("msg", _("Could not create the administrator"))}, status

    error = seed_starter_catalogue(body["typeTemplate"], username)
    if error:
        # The administrator exists by now, so onboarding is over and cannot be
        # retried through this route. Say what is missing rather than a generic
        # failure: the remedy is to create the missing pieces by hand.
        logger.error("Instance configured but the starter catalogue is incomplete: %s", error)
        return {"msg": error}, 500

    _register_log(username, "system_setup", {"template": body["typeTemplate"]})
    logger.info("Instance configured; administrator created and starter catalogue seeded")
    return {"msg": _("System configured successfully")}, 201


#: What each onboarding template provisions: the content types, the metadata
#: forms, and the content type the cataloguing screen opens on.
TYPE_TEMPLATES = {
    "basic": {"types": "simple_post_type", "forms": ("simple_form",), "default_type": "carpeta"},
    "detailed": {
        "types": "detailed_post_type",
        "forms": ("isadg_form", "dublin_form"),
        "default_type": "unidad-documental",
    },
}

#: The two controlled vocabularies the authorisation layer resolves through.
ROLES_LIST_NAME = "Roles"
ACCESS_RIGHTS_LIST_NAME = "Niveles de acceso"


def seed_starter_catalogue(template: str, user: str) -> str | None:
    """Provision the content types, forms and vocabularies a new instance needs.

    Returns an error message, or ``None``.

    WHY THIS IS NOT OPTIONAL. An instance with settings and an administrator but
    none of this cannot be used at all: there is no content type to catalogue
    into, no form to describe anything with, and - most easily missed - no roles
    or access levels, because BOTH ARE RESOLVED THROUGH LIST IDS STORED IN THE
    ``access_rights`` SETTING. Creating the lists is not enough; the setting has
    to be pointed at them, or every role lookup resolves an id that is not
    there and the vocabularies come back empty.

    Idempotent: each piece is created only when it is absent, so a partially
    seeded instance can be completed rather than duplicated.
    """
    from archihub.api.forms.services import create as create_form
    from archihub.api.lists.services import create as create_list
    from archihub.api.system import default_settings
    from archihub.api.types.services import create as create_type

    plan = TYPE_TEMPLATES.get(template)
    if plan is None:
        return _("Unknown type template")

    mongo = _mongo()

    # Forms first: a content type names its form by slug, so seeding the type
    # first leaves it pointing at something that does not exist yet.
    for form_name in plan["forms"]:
        form = getattr(default_settings, form_name)
        if mongo.get_record("forms", {"slug": form["slug"]}):
            continue
        payload, status = create_form(dict(form), user)
        if status != 201:
            return payload.get("msg", _("Could not create the metadata form"))

    declared = getattr(default_settings, plan["types"])
    for post_type in declared if isinstance(declared, list) else [declared]:
        if mongo.get_record("post_types", {"slug": post_type["slug"]}):
            continue
        payload, status = create_type(dict(post_type), user)
        if status != 201:
            return payload.get("msg", _("Could not create the content type"))

    for vocabulary in (getattr(default_settings, "roles_rights_settings", []) or []):
        if mongo.get_record("lists", {"name": vocabulary["name"]}):
            continue
        payload, status = create_list(dict(vocabulary), user)
        if status != 201:
            return payload.get("msg", _("Could not create the list"))

    _set_default_cataloguing_type(plan["default_type"])
    return _ensure_access_rights_document()


def _set_default_cataloguing_type(slug: str) -> None:
    """Point `tipo_defecto` at the template's main content type.

    The cataloguing screen routes to `/cataloging/<value>`, so leaving it empty
    sends it to `/cataloging/undefined`. Only filled when unset, so an operator
    who has already chosen keeps their choice.
    """
    mongo = _mongo()
    record = mongo.get_record(COLLECTION, {"name": "post_types_settings"})
    if not record:
        return

    data = record.get("data") or []
    for entry in data:
        if entry.get("id") == "tipo_defecto" and not entry.get("value"):
            entry["value"] = slug
            mongo.update_record(COLLECTION, {"name": "post_types_settings"}, {"data": data})
            return


def _ensure_access_rights_document() -> str | None:
    """Ensure the `access_rights` settings document exists in the system collection."""
    mongo = _mongo()
    record = mongo.get_record(COLLECTION, {"name": "access_rights"})
    if not record:
        from archihub.api.system import default_settings

        defaults = getattr(default_settings, "access_rights_settings", None)
        new_doc = dict(defaults) if isinstance(defaults, dict) else {
            "name": "access_rights",
            "label": "Roles y acceso a la información",
            "data": [],
        }
        new_doc.setdefault("options", [])
        mongo.insert_record(COLLECTION, new_doc)
    elif "options" not in record:
        mongo.update_record(COLLECTION, {"name": "access_rights"}, {"options": []})
    return None


def _link_authorisation_vocabularies() -> str | None:
    """Backwards-compatible helper to ensure access rights exist in system."""
    return _ensure_access_rights_document()


# ---------------------------------------------------------------------------
# Plugins
# ---------------------------------------------------------------------------


def _screen_list(declared) -> list[str]:
    """The screens a plugin declares, as a list of strings.

    `plugin_info` is authored per plugin - including by third parties - so its
    shape is not guaranteed. Only a list or tuple of strings is accepted; a bare
    string is *not* iterated, because `list("bulk")` is `["b", "u", "l", "k"]`
    and the frontend would render four buttons pointing at routes that do not
    exist. Anything else becomes an empty list and the plugin renders without
    buttons.
    """
    if isinstance(declared, str):
        return [declared]
    if isinstance(declared, (list, tuple)):
        return [item for item in declared if isinstance(item, str)]
    return []


def get_plugins() -> tuple[dict, int]:
    """Installed plugins and whether each is active.

    The set is read from the plugins directory, never from a list written down
    in the source. Installing a plugin is documented as copying it into that
    directory and rebuilding, and this listing is the only screen it can be
    activated from - so a name this route does not know is a plugin an operator
    cannot switch on.

    Read statically, without importing: rendering an administration screen must
    not execute code from every directory that happens to be present, including
    directories nobody has activated.
    """
    try:
        from archihub.plugins.framework.discovery import (
            get_active_plugin_slugs,
            list_installed_plugins,
            read_manifest,
        )

        active = set(get_active_plugin_slugs())

        # Union rather than the directory alone: a plugin that was deleted from
        # disk while still switched on has to stay visible, or it becomes
        # impossible to switch off from here.
        plugins = []
        for slug in sorted(set(list_installed_plugins()) | active):
            manifest = read_manifest(slug)
            info = manifest.info
            plugins.append(
                {
                    "slug": slug,
                    "name": _(info.get("name") or slug),
                    "description": _(info.get("description") or ""),
                    "version": info.get("version"),
                    "author": info.get("author"),
                    "active": slug in active,
                    # The screens this plugin offers - "settings", "bulk",
                    # "lunch", "control". `/processing` renders one button per
                    # entry and routes to `/processing/{type}/{slug}`, so a
                    # plugin whose `type` is missing crashes that page on
                    # `undefined.map`. This payload is a deliberately chosen
                    # subset of `plugin_info`, so a field the interface needs has
                    # to be chosen explicitly.
                    #
                    # Defaulted to `[]` rather than omitted: an installed plugin
                    # that declares no screens is a real case (`liquidText`), and
                    # the difference between "no screens" and "field absent" is
                    # exactly what broke the page.
                    "type": _screen_list(info.get("type")),
                    # Whether this backend can build the plugin, and if not,
                    # why. Reported rather than used to hide the row: someone
                    # who has just installed a plugin needs to be told what is
                    # wrong with it, which is more useful than its absence.
                    "supported": manifest.mountable,
                    "installed": manifest.installed,
                    "problem": manifest.problem,
                }
            )
        # Wrapped, not bare: `SystemService.getListPlugins`'s two callers both
        # read `response.plugins`.
        return {"plugins": plugins}, 200
    except Exception:
        logger.exception("Could not list plugins")
        return {"msg": _("Error while processing the request")}, 500


def set_plugin_active(slug: str, active: bool, current_user: str) -> tuple[dict, int]:
    """Activate or deactivate a plugin.

    Activating one that this backend cannot mount is refused rather than
    written: the setting would take effect at the next restart and the instance
    would then fail to start.
    """
    from archihub.plugins.framework.discovery import _validate_slug, read_manifest

    try:
        _validate_slug(slug)
    except Exception:
        return {"msg": _("Invalid plugin")}, 400

    # Only ACTIVATION is gated. Switching a plugin off has to keep working
    # whatever state it is in - a plugin this backend cannot build is exactly
    # the one an operator needs to deactivate, and refusing that leaves editing
    # the settings document by hand as the only way out.
    if active:
        manifest = read_manifest(slug)
        if not manifest.installed:
            return {"msg": _("This plugin is not installed on this instance")}, 404
        if not manifest.mountable:
            return {
                "msg": _(
                    "This plugin is not supported by this backend yet and cannot be activated"
                ),
                # The generic message is what the interface shows; the specific
                # one is what makes it actionable.
                "detail": manifest.problem,
            }, 400

    mongo = _mongo()
    record = mongo.get_record(COLLECTION, {"name": "active_plugins"}) or {}
    current = list(record.get("data") or [])

    if active and slug not in current:
        current.append(slug)
    elif not active and slug in current:
        current.remove(slug)
    else:
        return {"msg": _("No changes were made")}, 200

    mongo.update_record(COLLECTION, {"name": "active_plugins"}, {"data": current})
    clear_system_cache()
    _register_log(current_user, "system_update", {"plugin": slug, "active": active})

    # Which plugins are active decides what is mounted and which tasks are
    # registered, and both are read once at startup - so the change is not
    # visible anywhere until every process restarts. Requesting it here is what
    # makes the switch in the admin screen take effect; leaving the operator to
    # restart by hand means the plugin they just enabled appears to do nothing.
    _request_restart("plugin_status_updated")

    return {"msg": _("Plugin successfully updated, restart requested")}, 200


def _request_restart(reason: str) -> None:
    """Ask every process of the deployment to restart, including this one.

    Never fatal: the setting has already been written, so a failure to schedule
    the restart must not be reported as a failure to save. It is logged, and the
    operator can still restart from the system settings screen.
    """
    from archihub.core.runtime_restart import request_runtime_restart, schedule_local_restart

    try:
        request_runtime_restart(reason)
        schedule_local_restart()
    except Exception:
        logger.exception("Could not request a runtime restart (%s)", reason)


def restart_system(user: str | None = None) -> tuple[dict, int]:
    """Restart every process of the deployment.

    Reached from the button in the system settings screen. The revision counter
    this writes is shared through the database, so workers on other machines
    stop too - a restart that only reached the process handling the request
    would leave the deployment running two configurations at once.
    """
    from archihub.core.runtime_restart import request_runtime_restart, schedule_local_restart

    try:
        request_runtime_restart("manual_restart")
    except Exception:
        logger.exception("Could not record the restart request")
        return {"msg": _("Error while processing the request")}, 500

    _register_log(user, "system_restart", {})
    schedule_local_restart()
    return {"msg": _("System restart requested successfully")}, 200


def toggle_plugin(slug: str, current_user: str) -> tuple[dict, int]:
    """Flip a plugin's activation, refusing a slug that is not installed.

    Existence is a question about the plugins directory. Whether the plugin can
    be *mounted* is a different question, asked by ``set_plugin_active`` and
    only in the activating direction - so this route can always switch one off.
    """
    from archihub.plugins.framework.discovery import _validate_slug, is_installed

    try:
        _validate_slug(slug)
    except Exception:
        return {"msg": _("Plugin does not exist")}, 404

    record = get_setting("active_plugins") or {}
    currently_active = slug in (record.get("data") or [])

    if not currently_active and not is_installed(slug):
        return {"msg": _("Plugin does not exist")}, 404

    return set_plugin_active(slug, not currently_active, current_user)


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


def clear_system_cache() -> None:
    """Drop cached settings-derived state within this process."""
    from archihub.core.i18n import reset_locale_cache

    reset_locale_cache()


def clear_cache(user: str | None = None, *, via: str = "admin") -> tuple[dict, int]:
    """Flush the application cache.

    Only this application's cached entries go (``infra.cache.KEY_PREFIX``); the
    Celery broker shares the Redis database and its queued jobs are untouched.
    """
    from archihub.infra.cache import get_cache

    get_cache().clear_cache()
    clear_system_cache()
    _register_log(user, "cache_clear", {"via": via})
    return {"msg": _("Cache cleared successfully")}, 200


# ---------------------------------------------------------------------------
# Index maintenance
# ---------------------------------------------------------------------------
# These four queue the long-running jobs in `archihub/worker/tasks/`. Each
# returns as soon as the message is on the broker; the admin screen then follows
# it through `/tasks`. The work itself, and what changed in it, is documented in
# those task modules - not here.


def _queue(task, user: str, action: str, name: str, message: str, *args) -> tuple[dict, int]:
    """Queue a task, record it against ``user``, audit it, and report it as accepted.

    A broker that is down answers 503, not 200 and not 500. The distinction is
    for the operator reading it: 503 says the queue is unreachable, where a
    generic 500 carrying a connection string says only that something broke.
    """
    try:
        queued = task.delay(*args)
    except Exception:
        logger.exception("Could not queue %s", name)
        return {"msg": _("The task queue is unavailable")}, 503

    try:
        from archihub.api.tasks.services import add_task

        add_task(queued.id, name, user, "msg")
    except Exception:
        # The job is already queued. Failing the request now would tell the
        # operator it had not started when it had, and they would start it again.
        logger.warning("Task %s queued but not recorded", queued.id)

    _register_log(user, action, {"task": name, "taskId": queued.id})
    return {"msg": message}, 200


def _require_indexing(missing_msg: str, disabled_msg: str) -> tuple[dict, int] | None:
    """``None`` when indexing is on; the refusal to return otherwise."""
    record = get_setting("index_management")
    if not record:
        return {"msg": missing_msg}, 404
    if not get_setting_value("index_management", "index_activation", 0):
        return {"msg": disabled_msg}, 400
    return None


def regenerate_index(user: str) -> tuple[dict, int]:
    """Queue a rebuild of the resources index under the current schema."""
    from archihub.api.search.mapping import build_resources_mapping
    from archihub.worker.tasks.indexing import regenerate_index_task

    refusal = _require_indexing(
        _("The field for the index management doesn't exists in the system"),
        _("Indexing is deactivated"),
    )
    if refusal:
        return refusal

    from archihub.api.forms.services import resources_schema
    from archihub.core.errors import ValidationError

    # Built from the forms as they are now, never from a stored copy: the
    # mapping must describe the fields the forms declare at the moment of the
    # rebuild, and a copy is only as current as whatever last wrote it.
    try:
        schema = resources_schema()
    except ValidationError as exc:
        return {"msg": exc.message}, 400

    mapping = build_resources_mapping(schema)

    return _queue(
        regenerate_index_task,
        user,
        "index_regenerate",
        "system.regenerate_index",
        _("The process has been added to the processing queue"),
        mapping,
        user,
    )


def index_resources(user: str) -> tuple[dict, int]:
    """Queue a full reindex of every resource."""
    from archihub.worker.tasks.indexing import index_resources_task

    refusal = _require_indexing(
        _("The index_management record does not exist"), _("Indexing is not enabled")
    )
    if refusal:
        return refusal

    return _queue(
        index_resources_task,
        user,
        "index_resources",
        "system.index_resources",
        _("The full content indexing task was added to the processing queue"),
    )


def regenerate_index_geometries(user: str) -> tuple[dict, int]:
    """Queue a rebuild of the geometry index.

    Deliberately NOT gated on `index_activation`: the boundary layer is drawn
    from Elasticsearch whether or not resource search is switched on.
    """
    from archihub.worker.tasks.geometries import regenerate_index_shapes

    return _queue(
        regenerate_index_shapes,
        user,
        "geo_index_regenerate",
        "geosystem.regenerate_index_shapes",
        _("Geometry regeneration started"),
    )


def index_geometries(user: str) -> tuple[dict, int]:
    """Queue an indexing pass over the stored boundary shapes."""
    from archihub.worker.tasks.geometries import index_shapes

    return _queue(
        index_shapes, user, "geo_index", "geosystem.index_shapes", _("Geometry indexing started")
    )


def _register_log(user: str, action_key: str, metadata: dict) -> None:
    try:
        from archihub.api.logs.services import register_log

        register_log(user, action_key, metadata)
    except ImportError:
        logger.debug("logs domain not ported yet; audit entry %s not written", action_key)

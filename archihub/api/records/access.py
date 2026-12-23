"""Who may see a record.

A record is a file, and a file is visible through the resources it belongs to.
Two things gate it: the record's own ``accessRights``, and the *effective*
access right of each resource it hangs off - which is itself inherited from that
resource's ancestors (see ``archihub/api/resources/access.py``).

THE RULE IS STATED ONCE, here. Administrators may read any record: that is a
*role* check. Access rights are a separate vocabulary, and no access right is
named ``admin``.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

#: What the rules below read off a record. Every projection of a record whose
#: visibility is going to be decided includes these.
RULE_FIELDS = {
    "accessRights": 1, "parent": 1, "status": 1, "temporary": 1, "createdBy": 1, "updatedBy": 1,
}


def _mongo():
    from archihub.infra.mongo import get_mongo

    return get_mongo()


def user_access_rights(username: str | None) -> list:
    from archihub.api.resources.access import user_access_rights as rights_of

    return rights_of(username)


def holds(username: str, required) -> bool:
    """Whether the caller holds a required access right.

    ``required`` is a single id on records, but list-valued documents exist -
    the same shape question as on resources - so both are handled.
    """
    if not required:
        return True

    held = set(user_access_rights(username))
    if isinstance(required, list):
        return bool(set(required) & held)
    return required in held


def may_view_record(
    username: str | None, record: dict, is_admin: bool, *, parent_permits=None
) -> bool:
    """Whether this caller may see a record and its derivatives.

    Administrators may. Everyone else must hold the record's own access right,
    if it declares one, **and** the effective right of every resource it is
    filed under - a file reachable from a reserved series is reserved, however
    it was reached. A ``None`` caller holds no right at all.

    ``parent_permits`` answers for one containing resource in place of reading
    it, for a caller that has already loaded them: see :func:`visible_records`.
    """
    parent_permits = parent_permits or _parent_permits
    if is_admin:
        return True

    if record.get("temporary"):
        # A temporary upload belongs to whoever made it; nobody made it for None.
        if not username:
            return False
        return record.get("createdBy") == username or record.get("updatedBy") == username

    if record.get("status") == "deleted":
        # Retired: it hangs off no resource that could still speak for it.
        from archihub.api.resources.access import may_see_deleted

        if not may_see_deleted(username, is_admin):
            return False

    if not holds(username, record.get("accessRights")):
        return False

    return all(parent_permits(username, parent) for parent in _containing_parents(record))


def visible_records(username: str | None, records: list[dict], is_admin: bool) -> list[dict]:
    """Those of ``records`` that :func:`may_view_record` admits, in order.

    The resources they are filed under, and the ancestors of those, are each
    read in one query however many records there are. Each record needs
    :data:`RULE_FIELDS`.
    """
    from bson.objectid import ObjectId

    from archihub.api.resources.access import governing_access_rights

    if is_admin:
        return records

    ids = {
        str(parent["id"])
        for record in records
        for parent in _containing_parents(record)
        if isinstance(parent, dict) and ObjectId.is_valid(str(parent.get("id")))
    }
    resources = (
        list(
            _mongo().get_all_records(
                "resources",
                {"_id": {"$in": [ObjectId(one) for one in ids]}},
                fields={"accessRights": 1, "parents": 1},
            )
        )
        if ids
        else []
    )
    rights = {
        str(resource["_id"]): right
        for resource, right in zip(resources, governing_access_rights(resources))
    }

    def permits(caller, parent) -> bool:
        # A parent that cannot be resolved neither grants nor denies.
        parent_id = parent.get("id") if isinstance(parent, dict) else None
        return holds(caller, rights.get(str(parent_id)))

    return [r for r in records if may_view_record(username, r, False, parent_permits=permits)]


def public_records(records: list[dict]) -> list[dict]:
    """Those of ``records`` that :func:`is_public` admits, in order.

    A resource shared by several of them is read once.
    """
    decided: dict[str, bool] = {}

    def parent_is_public(parent) -> bool:
        key = str(parent.get("id")) if isinstance(parent, dict) else ""
        if key not in decided:
            decided[key] = _parent_is_public(parent)
        return decided[key]

    return [r for r in records if is_public(r, parent_is_public=parent_is_public)]


def is_public(record: dict, *, parent_is_public=None) -> bool:
    """Whether an anonymous caller may see this record.

    A record is public when it restricts nothing itself **and** every resource
    it is filed under is public - which carries the published check and the
    inherited access right with it, through ``resources.access.is_public``.

    A file attached to an unpublished draft is not public, even to someone who
    knows its id: ids are not secret, they appear in the authenticated listing.
    """
    if record.get("accessRights") or record.get("temporary") or record.get("status") == "deleted":
        return False

    parents = _containing_parents(record)
    if not parents:
        # A record filed nowhere is reachable through no public resource, so
        # nothing publishes it.
        return False

    return all((parent_is_public or _parent_is_public)(parent) for parent in parents)


def _containing_parents(record: dict) -> list:
    """The entries in ``record["parent"]`` that actually place it in the archive.

    Attaching a file as a saved view's thumbnail reuses the same attach
    machinery resources use, so it appends an entry here too - but a view
    lives in its own collection, is never a member of the resources
    hierarchy, and grants no access right of its own. Left in, it reads to
    both rules above as an ordinary parent that can never be resolved, which
    denies (`is_public`) or is silently permitted (`may_view_record`) for the
    wrong reason - a record used as a view's thumbnail must be judged solely
    by the resources it is genuinely filed under.
    """
    from archihub.api.views.services import VIEW_POST_TYPE

    return [
        parent
        for parent in record.get("parent") or []
        if not (isinstance(parent, dict) and parent.get("post_type") == VIEW_POST_TYPE)
    ]


def _parent_is_public(parent) -> bool:
    from archihub.api.resources.access import is_public as resource_is_public

    if not isinstance(parent, dict) or not parent.get("id"):
        return False

    resource = _load_resource(parent["id"], public=True)
    if not resource:
        return False

    return resource_is_public(resource)


def _parent_permits(username: str, parent) -> bool:
    from archihub.api.resources.access import effective_access_right

    if not isinstance(parent, dict) or not parent.get("id"):
        return True

    resource = _load_resource(parent["id"])
    if not resource:
        # A dangling parent reference. It cannot grant access, and it must not
        # deny it either - the record's other parents decide.
        return True

    return holds(username, effective_access_right(resource))


def _load_resource(resource_id: str, public: bool = False):
    from bson.objectid import ObjectId

    try:
        object_id = ObjectId(resource_id)
    except Exception:
        return None

    fields = {"accessRights": 1, "parents": 1}
    if public:
        # The public rule additionally needs the publication state and the type,
        # so it can apply the same three gates the authenticated rule does.
        fields.update({"status": 1, "post_type": 1})

    return _mongo().get_record("resources", {"_id": object_id}, fields=fields)

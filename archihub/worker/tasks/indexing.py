"""Search-index maintenance tasks.

Three tasks, all long-running and all triggered from the admin settings screen:

    system.regenerate_index         rebuild the index under a new mapping
    system.index_resources          (re)index resources into it
    system.index_resources_delete   drop one resource from it

The dotted names are stable identifiers: a message already queued in Redis, and
every row in the `tasks` collection, resolves by this string.

WHAT A RUN GUARANTEES ---------------------

**A failed resource is counted as a failure.** Incrementing the counter before
the work and swallowing exceptions means a run in which every document was
rejected still finishes with "Indexing finished for 12000 resources" and no
error anywhere - the only symptom being an empty search. Failures are counted
separately and named in the result.

**A filtered run stays filtered.** Applying the caller's filter to the first page
and querying ``{}`` for the rest is correct only while the result fits in one
page - so it works for a single resource and silently walks the entire
collection for anything larger.

**Documents go in batches.** One HTTP round trip per resource is what a full
reindex of a real archive spends its time on. ``bulk_index`` sends a page at a
time and reports which ids the cluster refused.

**Types are resolved once per run**, not once per resource.

**The indexed access right is the effective one.** A resource with no access
right of its own is governed by its nearest restricted ancestor, and search
filters on this field. Ancestors are read once per page.
"""

from __future__ import annotations

import logging

from celery import shared_task

logger = logging.getLogger(__name__)

#: Resources read - and indexed - per batch.
PAGE_SIZE = 1000

RESOURCES_INDEX = "resources"


def _mongo():
    from archihub.infra.mongo import get_mongo

    return get_mongo()


def _client():
    from archihub.infra.search import get_search

    return get_search()


@shared_task(ignore_result=False, name="system.regenerate_index")
def regenerate_index_task(mapping: dict, user: str | None = None) -> str:
    """Rebuild the resources index under ``mapping``.

    ``user`` is unused and kept only because callers pass it positionally.
    """
    from archihub.core.i18n import gettext as _

    name, created = _client().regenerate_index(RESOURCES_INDEX, mapping)
    if created:
        return _("Main index %(index)s created", index=name)
    return _("Main index %(index)s updated", index=name)


@shared_task(ignore_result=False, name="system.index_resources")
def index_resources_task(body: dict | None = None) -> str:
    """Index resources into the search index.

    With no body, the whole collection is rebuilt and documents for resources
    that no longer exist are removed at the end. With ``{"_id": ...}`` or any
    other Mongo filter, only the matching resources are reindexed.
    """
    from bson.objectid import ObjectId

    from archihub.core.i18n import gettext as _

    body = body or {}
    # A string `_id` names one resource; anything else under `_id` is already a
    # filter clause (an `$in` over several) and is passed through as one, with
    # string ids - the form a queued message can carry - read as ObjectIds.
    filters = {"_id": ObjectId(body["_id"])} if isinstance(body.get("_id"), str) else dict(body)
    wanted = filters.get("_id")
    if isinstance(wanted, dict) and isinstance(wanted.get("$in"), list):
        filters["_id"] = {
            "$in": [ObjectId(v) if isinstance(v, str) and ObjectId.is_valid(v) else v
                    for v in wanted["$in"]]
        }
    full_rebuild = not filters

    client = _client()
    # Every document records when it was built. A full run replaces documents
    # in place and, once every resource has been written, removes the ones it
    # did not renew - so search keeps answering while the run is in progress.
    run_started = _now_iso()

    indexed = 0
    skipped = 0
    failed = 0
    types = _TypeCache()

    for page in _pages(filters):
        documents = []
        record_types = _record_types(page)
        ancestor_rights = _ancestor_rights(page)

        for resource in page:
            try:
                document = _document_for(resource, types, record_types, ancestor_rights)
                document[INDEXED_AT_FIELD] = _now_iso()
            except _Skip:
                skipped += 1
                continue
            except Exception:
                logger.exception("Could not build an index document for %s", resource.get("_id"))
                failed += 1
                continue
            documents.append((str(resource["_id"]), document))

        try:
            failures = client.bulk_index(RESOURCES_INDEX, documents)
        except Exception:
            # The batch never reached the cluster. Every document in it is a
            # failure; the run continues so a transient problem on one page
            # does not discard the rest.
            logger.exception("Bulk write failed for a page of %d resources", len(documents))
            failed += len(documents)
            continue

        for doc_id, reason in failures:
            logger.warning("Elasticsearch rejected resource %s: %s", doc_id, reason)
        failed += len(failures)
        indexed += len(documents) - len(failures)

    if full_rebuild:
        if failed:
            # A resource that could not be rebuilt keeps its previous document
            # rather than disappearing from search.
            logger.warning("Full indexing run had failures; stale documents were kept")
        else:
            client.delete_all_documents(RESOURCES_INDEX, _stale_since(run_started))

    message = _("Indexing finished for %(count)s resources", count=indexed)
    if failed or skipped:
        message = _(
            "Indexing finished for %(count)s resources (%(failed)s failed, %(skipped)s skipped)",
            count=indexed,
            failed=failed,
            skipped=skipped,
        )
        logger.warning("Indexing run finished with %d failures and %d skipped", failed, skipped)
    return message


#: The field each document's build time is stored in.
INDEXED_AT_FIELD = "indexedAt"


def _now_iso() -> str:
    from archihub.core.clock import isoformat_utc, utcnow

    return isoformat_utc(utcnow())


def _stale_since(run_started: str) -> dict:
    """Documents not written since ``run_started``."""
    return {
        "bool": {
            "should": [
                {"range": {INDEXED_AT_FIELD: {"lt": run_started}}},
                {"bool": {"must_not": {"exists": {"field": INDEXED_AT_FIELD}}}},
            ],
            "minimum_should_match": 1,
        }
    }


@shared_task(ignore_result=False, name="system.index_resources_delete")
def index_resources_delete_task(body: dict | None = None) -> str:
    """Remove one resource from the search index."""
    from archihub.core.i18n import gettext as _

    resource_id = (body or {}).get("_id")
    if not resource_id:
        raise ValueError("index_resources_delete requires an _id")

    result = _client().delete_document(RESOURCES_INDEX, str(resource_id))
    if result.get("result") not in ("deleted", "not_found"):
        raise RuntimeError(f"Unexpected delete result for {resource_id}: {result.get('result')!r}")

    return _("Resource %(id)s deleted from index", id=str(resource_id))


@shared_task(ignore_result=False, name="system.index_resources_delete_by_type")
def index_resources_delete_by_type_task(body: dict | None = None) -> str:
    """Remove every resource of one content type from the search index.

    Fired when a content type is deleted. Its resources go to the recycle bin
    in one ``update_records`` call, so there is no per-resource delete to hang
    the index removal on - and the index would otherwise go on returning them
    under the status they had before.
    """
    from archihub.core.i18n import gettext as _

    post_type = (body or {}).get("post_type")
    if not isinstance(post_type, str) or not post_type:
        raise ValueError("index_resources_delete_by_type requires a post_type")

    result = _client().delete_all_documents(
        RESOURCES_INDEX, {"term": {"post_type.keyword": post_type}}
    )
    return _(
        "%(count)s resources of type %(type)s deleted from index",
        count=result.get("deleted", 0),
        type=post_type,
    )


# ---------------------------------------------------------------------------
# Building one document
# ---------------------------------------------------------------------------


class _Skip(Exception):
    """This resource is deliberately not indexed."""


class _TypeCache:
    """Content-type metadata, resolved once per type rather than per resource."""

    def __init__(self) -> None:
        self._fields: dict[str, list[dict]] = {}
        self._is_article: dict[str, bool] = {}
        self._unknown: set[str] = set()

    def for_type(self, slug: str) -> tuple[list[dict], bool]:
        """The type's fields and whether it is an article.

        Resources outlive their type in the recycle bin. They are skipped, not
        failed: a failure stops a full run from removing stale documents.
        """
        if slug in self._unknown:
            raise _Skip("content type does not exist")
        if slug not in self._fields:
            from archihub.api.types import services as types_services

            post_type = types_services.get_by_slug(slug)
            try:
                metadata = types_services.get_metadata(slug)
            except types_services.UnknownPostType as exc:
                self._unknown.add(slug)
                raise _Skip("content type does not exist") from exc
            self._fields[slug] = (metadata or {}).get("fields") or []
            self._is_article[slug] = bool((post_type or {}).get("isArticle"))
        return self._fields[slug], self._is_article[slug]


def _document_for(
    resource: dict,
    types: _TypeCache,
    record_types: dict[str, str],
    ancestor_rights: dict[str, str | None],
) -> dict:
    from archihub.api.resources.access import inherited_access_right
    from archihub.api.search.documents import (
        NotIndexable,
        build_resource_document,
        resolve_records,
    )
    from archihub.core.hooks import get_hook_handler

    post_type = resource.get("post_type")
    if not post_type:
        raise _Skip("resource has no content type")

    fields, is_article = types.for_type(post_type)

    try:
        return build_resource_document(
            resource,
            fields,
            is_article=is_article,
            records=resolve_records(resource, record_types),
            centroid_lookup=_centroid,
            access_right=inherited_access_right(resource, ancestor_rights),
            hook_call=get_hook_handler().call,
        )
    except NotIndexable as exc:
        raise _Skip(str(exc)) from exc


def _centroid(ident: str, parent: str | None, level: int):
    from archihub.api.geosystem import services as geo_services

    return geo_services.get_shape_centroid(ident, parent, level)


def _pages(filters: dict):
    """Yield pages of resources matching ``filters``.

    Paginates by ``_id`` rather than by ``skip``. A ``skip``-based walk re-runs
    the query for every page and re-scans everything it has already returned, so
    the cost of a full reindex grows with the square of the collection; it is
    also unstable, because a document inserted or removed mid-run shifts the
    window and silently skips or repeats a resource.
    """
    from bson.objectid import ObjectId

    mongo = _mongo()
    last_id: ObjectId | None = None

    while True:
        query = dict(filters)
        if last_id is not None:
            existing = query.get("_id")
            clause = {"$gt": last_id}
            if existing is not None:
                # A caller-supplied _id filter is kept and combined, never
                # overwritten - otherwise page two would ignore it.
                query["$and"] = [{"_id": existing}, {"_id": clause}]
                query.pop("_id")
            else:
                query["_id"] = clause

        page = list(mongo.get_all_records("resources", query, sort=[("_id", 1)], limit=PAGE_SIZE))
        if not page:
            return

        yield page

        if len(page) < PAGE_SIZE:
            return
        last_id = page[-1]["_id"]


def _ancestor_rights(resources: list[dict]) -> dict[str, str | None]:
    """``{ancestor id: its own accessRights}`` for every ancestor on this page.

    One query per page instead of one per resource.
    """
    from archihub.api.resources.access import ancestor_object_ids

    object_ids = ancestor_object_ids(resources)
    if not object_ids:
        return {}

    rows = _mongo().get_all_records(
        "resources", {"_id": {"$in": object_ids}}, fields={"_id": 1, "accessRights": 1}
    )
    return {str(row["_id"]): row.get("accessRights") for row in rows}


def _record_types(resources: list[dict]) -> dict[str, str]:
    """``{record id: fileProcessing type}`` for every file on this page.

    One query per page instead of one per resource.
    """
    from bson.objectid import ObjectId

    ids: set[str] = set()
    for resource in resources:
        for entry in resource.get("filesObj") or []:
            if isinstance(entry, dict) and entry.get("id"):
                ids.add(str(entry["id"]))
    if not ids:
        return {}

    object_ids = []
    for value in ids:
        try:
            object_ids.append(ObjectId(value))
        except Exception:
            logger.warning("Skipping unusable record id %r on a resource", value)

    if not object_ids:
        return {}

    rows = _mongo().get_all_records(
        "records",
        {"_id": {"$in": object_ids}},
        fields={"_id": 1, "processing.fileProcessing.type": 1},
    )

    resolved: dict[str, str] = {}
    for row in rows:
        kind = ((row.get("processing") or {}).get("fileProcessing") or {}).get("type")
        if kind:
            resolved[str(row["_id"])] = kind
    return resolved

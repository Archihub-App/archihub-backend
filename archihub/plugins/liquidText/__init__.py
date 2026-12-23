"""liquidText — turn a transcription into an editable, exportable text.

WHAT IT DOES. An audio or video record that has been transcribed carries its
transcript under ``processing``. This plugin copies that text into a
``liquidText`` processing entry that a person can then edit in the viewer, and
exports the result as DOCX, PDF or plain text.

THE CROSS-PLUGIN DEPENDENCY IS BEHIND AN INTERFACE. PDF export needs LibreOffice,
which lives in ``filesProcessing``. The conversion is looked up through
``archihub.plugins.framework.interop``, which answers a clear refusal when no
plugin provides it. Importing across plugin package boundaries instead couples
the two to each other's file layout, bypasses activation entirely — the import
succeeds whether or not the providing plugin is switched on — and reports its
failure as a sentence about a Python import from inside a Celery task.
"""

from __future__ import annotations

import logging
import os
import re
import uuid

from celery import shared_task
from fastapi import Body, Depends
from fastapi.responses import JSONResponse

from archihub.core.clock import utcnow
from archihub.core.i18n import gettext as _
from archihub.core.responses import json_response
from archihub.core.security.jwt import CurrentUser
from archihub.plugins.framework import data as plugin_data
from archihub.plugins.framework.base import (
    ArchiPlugin,
    BrokerUnavailable,
    as_response,
    object_ids,
    queue,
    require_roles,
    resource_filters,
    task_result_file,
)

logger = logging.getLogger(__name__)

SLUG = "liquidText"

TASK_GENERATE = "liquidText.generateLiquidText"
TASK_DOWNLOAD = "liquidText.downloadLiquidText"

#: Export formats. An ALLOWLIST indexed by the request, never a value pasted
#: into a filename: `format` reaches an extension and a code path.
FORMATS = ("doc", "pdf", "txt")

PROCESSING_KEY = "liquidText"

#: The processing entry kinds whose text this plugin can start from.
TRANSCRIPT_TYPES = ("av_transcribe",)


class LiquidText(ArchiPlugin):
    def add_routes(self) -> None:
        plugin = self

        @self.router.post(
            "/bulk",
            status_code=201,
            responses={201: {"description": "Queued"}, 503: {"description": "Queue unavailable"}},
        )
        def generate(
            body: dict = Body(...),
            current_user: CurrentUser = Depends(require_roles("admin", "processing")),
        ) -> JSONResponse:
            """Queue generation of liquid text for a set of records."""
            try:
                if body.get("records"):
                    object_ids(body["records"], "records")
                else:
                    resource_filters(body)
            except ValueError as exc:
                return json_response({"msg": str(exc)}, 400)

            try:
                queue(
                    generate_task,
                    TASK_GENERATE,
                    current_user.username,
                    "msg",
                    body,
                    current_user.username,
                )
            except BrokerUnavailable:
                return json_response({"msg": _("The task queue is unavailable")}, 503)

            return json_response({"msg": _("The task was added to the processing queue")}, 201)

        @self.router.post(
            "/download",
            status_code=201,
            responses={201: {"description": "Queued"}, 400: {"description": "Unsupported format"}},
        )
        def download(
            body: dict = Body(...),
            current_user: CurrentUser = Depends(
                require_roles("admin", "processing", "editor", "transcriber")
            ),
        ) -> JSONResponse:
            """Queue an export of one record's liquid text.

            The format is checked HERE, not in the task, so a typo is a 400 rather
            than a failed background job minutes later.
            """
            if body.get("format") not in FORMATS:
                return json_response({"msg": _("Unsupported format")}, 400)

            refusal = _refuse_unseen_records(body.get("records"), current_user.username)
            if refusal is not None:
                return json_response(*refusal)

            try:
                queue(
                    download_task,
                    TASK_DOWNLOAD,
                    current_user.username,
                    "file_download",
                    body,
                    current_user.username,
                )
            except BrokerUnavailable:
                return json_response({"msg": _("The task queue is unavailable")}, 503)

            return json_response({"msg": _("The task was added to the processing queue")}, 201)

        @self.router.get(
            "/filedownload/{task_id}",
            responses={200: {"description": "The generated file"}, 404: {"description": "Unknown task"}},
        )
        def file_download(
            task_id: str,
            current_user: CurrentUser = Depends(
                require_roles("admin", "processing", "editor", "transcriber")
            ),
        ):
            """Download a completed export."""
            from archihub.api.users.services import has_role
            from archihub.core.responses import file_response

            result, status_code = task_result_file(
                task_id, current_user.username, is_admin=has_role(current_user.username, "admin")
            )
            if status_code != 200:
                return json_response(result, status_code)

            return file_response(
                result,
                download_name=os.path.basename(str(result)),
                as_attachment=True,
            )

        @self.router.post(
            "/save",
            status_code=201,
            responses={201: {"description": "Saved"}, 404: {"description": "Unknown record"}},
        )
        def save(
            body: dict = Body(...),
            current_user: CurrentUser = Depends(
                require_roles("admin", "processing", "editor", "transcriber")
            ),
        ) -> JSONResponse:
            """Save edited liquid text back onto a record."""
            return as_response(plugin.save_text(body, current_user.username))

    def save_text(self, body: dict, user: str) -> tuple[dict, int]:
        """Store an edited transcript against a record.

        THE RECORD'S OWN VISIBILITY IS CHECKED, not just the caller's global
        role: the write path composes the same visibility rule the read path
        applies.
        """
        from archihub.api.records import services as record_services

        record_id = body.get("id")
        if not record_id:
            return {"msg": _("You must specify a {field}", field="id")}, 400

        text = body.get("text")
        if not isinstance(text, str):
            return {"msg": _("You must specify a {field}", field="text")}, 400

        record, error = record_services.load_visible(str(record_id), user)
        if error:
            return error

        stored = record.get("processing") or {}
        source = body.get("slug")
        if source and source not in stored:
            return {"msg": _("Record has not been processed with {slug}", slug=source)}, 404

        plugin_data.store_processing_result(
            str(record["_id"]),
            PROCESSING_KEY,
            {
                "type": PROCESSING_KEY,
                "result": {
                    "text": text,
                    "status": "completed",
                    "date": utcnow(),
                },
            },
        )

        name = record.get("displayName") or record.get("name") or str(record["_id"])
        return {"msg": _("Liquid text saved for {resource}", resource=name)}, 201


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------


def _mongo():
    from archihub.infra.mongo import get_mongo

    return get_mongo()


@shared_task(ignore_result=False, name=TASK_GENERATE)
def generate_task(body: dict, user: str) -> str:
    """Copy each matching record's transcript into a liquid-text entry."""
    filters = _record_filters(body)

    if body.get("overwrite"):
        pass  # every matching record, whether or not it already has one
    else:
        filters["processing.liquidText"] = {"$exists": False}

    records = list(
        _mongo().get_all_records(
            "records", filters, fields={"_id": 1, "processing": 1}
        )
    )

    written = 0
    for record in records:
        text = _transcript_of(record)
        if text is None:
            continue
        plugin_data.store_processing_result(
            str(record["_id"]),
            PROCESSING_KEY,
            {
                "type": PROCESSING_KEY,
                "result": {
                    "text": text,
                    "status": "completed",
                    "date": utcnow(),
                },
            },
        )
        written += 1

    logger.info("liquidText: wrote %d of %d candidate records", written, len(records))
    return _("Liquid text generated for {count} records", count=written)


def _refuse_unseen_records(records, user: str) -> tuple[dict, int] | None:
    """The refusal for a record this caller may not open, or ``None``.

    The records route's own rule, ``records.services.load_visible``.
    """
    from archihub.api.records.services import load_visible

    if not isinstance(records, list) or len(records) != 1 or not isinstance(records[0], str):
        return {"msg": _("Select exactly one record to export")}, 400

    _record, error = load_visible(records[0], user)
    return error


@shared_task(ignore_result=False, name=TASK_DOWNLOAD)
def download_task(body: dict, user: str) -> str:
    """Export one record's liquid text, returning the path relative to the user root."""
    from archihub.core import files as filestore
    from archihub.core.settings import get_settings

    fmt = body.get("format")
    if fmt not in FORMATS:
        raise ValueError(f"Unsupported format: {fmt!r}")

    record_ids = object_ids(body.get("records") or [], "records")
    if len(record_ids) != 1:
        # "None" and "more than one" mean the same thing to the caller.
        raise ValueError("Select exactly one record to export")

    record = _mongo().get_record(
        "records",
        {"_id": record_ids[0]},
        fields={"_id": 1, "processing": 1, "name": 1, "displayName": 1},
    )
    if not record:
        raise ValueError("Record not found")

    entry = (record.get("processing") or {}).get(PROCESSING_KEY) or {}
    text = (entry.get("result") or {}).get("text")
    if not text:
        raise ValueError("This record has no liquid text to export")

    settings = get_settings()
    # `user` reaches a directory name. It is an authenticated username rather
    # than free text, but it is still data, so it goes through resolve_within.
    directory = filestore.resolve_within(settings.user_files_path, user, "liquidText")
    directory.mkdir(parents=True, exist_ok=True)

    title = record.get("displayName") or record.get("name") or str(record["_id"])
    stem = str(record["_id"])

    if fmt == "txt":
        destination = directory / f"{stem}.txt"
        destination.write_text(plain_text(text), encoding="utf-8")
    elif fmt == "doc":
        destination = directory / f"{stem}.docx"
        write_docx(text, title, destination)
    else:
        destination = _export_pdf(text, title, stem, directory, settings)

    return f"/{user}/liquidText/{destination.name}"


def _export_pdf(text: str, title: str, stem: str, directory, settings):
    """DOCX first, then LibreOffice. Cleans up after itself either way."""
    from pathlib import Path

    from archihub.core import files as filestore
    from archihub.plugins.framework import interop

    # Its own name: two people may be exporting the same record.
    scratch = filestore.resolve_within(settings.temporal_files_path, f"{uuid.uuid4()}.docx")
    Path(scratch).parent.mkdir(parents=True, exist_ok=True)
    write_docx(text, title, scratch)

    destination = Path(directory) / f"{stem}.pdf"
    try:
        interop.convert_to_pdf(scratch, destination)
    finally:
        # The intermediate DOCX is removed on failure too.
        filestore.remove_quietly(scratch)

    if not destination.is_file():
        raise RuntimeError("PDF conversion produced no file")
    return destination


#: Tags that start a paragraph of their own.
_BLOCK_TAGS = frozenset(
    {"p", "div", "li", "blockquote", "pre", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6"}
)

#: The inline emphasis that is carried over, and the run attribute it sets.
_EMPHASIS = {"b": "bold", "strong": "bold", "i": "italic", "em": "italic", "u": "underline"}

#: Characters an XML document, which a Word file is, cannot hold.
_UNWRITABLE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _paragraphs(html: str) -> list[tuple[int, list[tuple[str, frozenset]]]]:
    """The stored fragment as ``(heading level or 0, [(text, emphasis)])``.

    Every piece of text is in some paragraph: a transcript nobody has edited yet
    is plain text with no tags at all, and each of its lines is one.
    """
    from bs4 import BeautifulSoup
    from bs4.element import NavigableString, PreformattedString, Tag

    paragraphs: list[tuple[int, list[tuple[str, frozenset]]]] = [(0, [])]

    def visit(node, emphasis: frozenset, in_block: bool) -> None:
        for child in node.children:
            if isinstance(child, PreformattedString):
                continue  # a comment or a declaration, not text
            if isinstance(child, NavigableString):
                lines = [str(child)] if in_block else str(child).split("\n")
                for index, line in enumerate(lines):
                    if index:
                        paragraphs.append((0, []))
                    if line:
                        paragraphs[-1][1].append((line, emphasis))
            elif not isinstance(child, Tag) or child.name in ("script", "style"):
                continue
            elif child.name == "br":
                paragraphs[-1][1].append(("\n", emphasis))
            elif child.name in _BLOCK_TAGS:
                level = int(child.name[1]) if re.fullmatch(r"h[1-6]", child.name) else 0
                paragraphs.append((level, []))
                visit(child, emphasis, True)
                paragraphs.append((0, []))
            else:
                held = _EMPHASIS.get(child.name)
                visit(child, emphasis | {held} if held else emphasis, in_block)

    visit(BeautifulSoup(_UNWRITABLE.sub("", html), "html.parser"), frozenset(), False)
    return [
        (level, runs) for level, runs in paragraphs if "".join(text for text, _set in runs).strip()
    ]


def plain_text(html: str) -> str:
    """The stored fragment as text, one paragraph per line."""
    return "\n".join(
        "".join(text for text, _set in runs) for _level, runs in _paragraphs(html)
    ) + "\n"


def write_docx(html: str, title: str, path) -> None:
    """Render the stored HTML fragment into a Word document.

    Only the inline emphasis the editor can produce is carried over; anything
    else becomes plain text.
    """
    from docx import Document

    document = Document()
    document.add_heading(_UNWRITABLE.sub("", title), 0)

    for level, runs in _paragraphs(html):
        container = document.add_heading(level=level) if level else document.add_paragraph()
        for text, emphasis in runs:
            run = container.add_run(text)
            for attribute in emphasis:
                setattr(run, attribute, True)

    document.save(str(path))


def _transcript_of(record: dict) -> str | None:
    """The record's transcript text, if it has one."""
    for entry in (record.get("processing") or {}).values():
        if not isinstance(entry, dict):
            continue
        if entry.get("type") in TRANSCRIPT_TYPES:
            text = (entry.get("result") or {}).get("text")
            if isinstance(text, str) and text:
                return text
    return None


def _record_filters(body: dict) -> dict:
    """Which records a bulk run covers.

    Either an explicit list of record ids, or every record filed under the
    resources a content-type/parent selection matches.
    """
    if body.get("records"):
        return {"_id": {"$in": object_ids(body["records"], "records")}}

    filters = resource_filters(body)
    matched = list(_mongo().get_all_records("resources", filters, fields={"_id": 1}))
    return {"parent.id": {"$in": [str(row["_id"]) for row in matched]}}


plugin_info = {
    "name": "Generar texto líquido",
    "description": "Generar texto líquido a partir de los archivos catalogados en el sistema",
    "version": "0.1",
    "author": "",
    "type": [],
    "settings": {"settings_bulk": []},
    "actions": [
        {
            "placement": "detail_record",
            "record_type": ["audio", "video"],
            "label": "Crear texto líquido",
            "roles": ["admin", "processing", "editor"],
            "endpoint": "bulk",
            "icon": "WaterDrop, Article",
            "extraOpts": [
                {
                    "type": "checkbox",
                    "label": "Sobreescribir procesamientos existentes",
                    "id": "overwrite",
                    "default": False,
                    "required": False,
                }
            ],
        },
        {
            "placement": "detail_record",
            "record_type": ["audio", "video"],
            "label": "Descargar texto líquido",
            "roles": ["admin", "processing", "editor"],
            "endpoint": "download",
            "icon": "Download, WaterDrop",
            "extraOpts": [
                {
                    "type": "select",
                    "label": "Formato del archivo",
                    "id": "format",
                    "default": "pdf",
                    "options": [
                        {"value": "pdf", "label": "PDF"},
                        {"value": "doc", "label": "DOC"},
                        {"value": "txt", "label": "TXT"},
                    ],
                    "required": False,
                }
            ],
        },
    ],
}


def build() -> LiquidText:
    return LiquidText(SLUG, plugin_info, module_file=__file__)

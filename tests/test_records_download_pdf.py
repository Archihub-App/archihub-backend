"""Which version of a PDF a download hands out."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from archihub.api.records import media


@pytest.fixture
def roots(tmp_path, monkeypatch):
    original, web = tmp_path / "original", tmp_path / "web"
    for root in (original, web):
        (root / "2026").mkdir(parents=True)
    settings = SimpleNamespace(original_files_path=str(original), web_files_path=str(web))
    monkeypatch.setattr(media, "get_settings", lambda: settings)
    return original, web


def record(filepath):
    processing = {"fileProcessing": {"type": "document", "path": "2026/a"}}
    return {"name": "acta", "filepath": filepath, "processing": processing}


@pytest.mark.parametrize("kind", media.DOWNLOAD_KINDS)
def test_a_pdf_with_a_safe_copy_is_served_from_it(roots, kind):
    original, web = roots
    (original / "2026/a.pdf").write_bytes(b"master")
    (web / "2026/a.pdf").write_bytes(b"safe")

    path, name = media.download_path(record("2026/a.pdf"), kind)

    assert path.read_bytes() == b"safe"
    assert name == "acta.pdf"


def test_a_pdf_that_needed_no_copy_is_served_as_archived(roots):
    original, _web = roots
    (original / "2026/a.pdf").write_bytes(b"master")

    assert media.download_path(record("2026/a.pdf"), "original")[0].read_bytes() == b"master"


def test_another_document_is_never_replaced_by_a_pdf(roots):
    original, web = roots
    (original / "2026/a.docx").write_bytes(b"master")
    (web / "2026/a.pdf").write_bytes(b"safe")

    path, name = media.download_path(record("2026/a.docx"), "original")

    assert path.read_bytes() == b"master"
    assert name == "acta.docx"

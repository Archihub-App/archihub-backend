"""Exporting a record's liquid text needs the right to open that record."""

from __future__ import annotations

import pytest

liquid = pytest.importorskip("archihub.plugins.liquidText")

RECORD_ID = "6a70b833497d4440325c94b1"


def test_a_record_the_caller_may_not_open_is_not_exported(monkeypatch):
    import archihub.api.records.services as records

    monkeypatch.setattr(records, "load_visible", lambda rid, user: (None, ({"msg": "no"}, 404)))

    assert liquid._refuse_unseen_records([RECORD_ID], "alice") == ({"msg": "no"}, 404)


def test_a_visible_record_may_be_exported(monkeypatch):
    import archihub.api.records.services as records

    monkeypatch.setattr(records, "load_visible", lambda rid, user: ({"_id": rid}, None))

    assert liquid._refuse_unseen_records([RECORD_ID], "alice") is None


@pytest.mark.parametrize("records", [None, [], [RECORD_ID, RECORD_ID], [{"$ne": None}]])
def test_exactly_one_record_id_is_required(records):
    assert liquid._refuse_unseen_records(records, "alice")[1] == 400


# ---------------------------------------------------------------------------
# What an export holds
# ---------------------------------------------------------------------------


def _docx(tmp_path, html, title="T"):
    from docx import Document

    path = tmp_path / "x.docx"
    liquid.write_docx(html, title, path)
    return Document(str(path)).paragraphs[1:]


@pytest.mark.parametrize(
    "html,expected",
    [
        ("<p>Uno</p><p>Dos</p>", ["Uno", "Dos"]),
        ("primera línea\nsegunda línea", ["primera línea", "segunda línea"]),
        ("antes <b>de</b> todo<p>Uno</p>después", ["antes de todo", "Uno", "después"]),
        ("<ul><li>a</li><li><p>b</p></li></ul>", ["a", "b"]),
        ('<p>un <span>dato <a href="x">enlazado</a></span></p>', ["un dato enlazado"]),
        ("<p>a<br>b</p>", ["a\nb"]),
        ("<p>a\x00\x0bb</p><!-- nota --><script>x()</script>", ["ab"]),
        ("  \n ", []),
    ],
)
def test_every_text_of_the_transcript_is_exported(tmp_path, html, expected):
    assert [p.text for p in _docx(tmp_path, html, "con\x01trol")] == expected
    assert liquid.plain_text(html) == "\n".join(expected) + "\n"


def test_nested_emphasis_and_headings_are_kept(tmp_path):
    heading, paragraph = _docx(tmp_path, "<h2>S</h2><p>a <b>b <i>c</i></b></p>")
    assert heading.style.name == "Heading 2"
    assert [(r.text, bool(r.bold), bool(r.italic)) for r in paragraph.runs] == [
        ("a ", False, False), ("b ", True, False), ("c", True, True),
    ]


def test_two_exports_of_one_record_do_not_share_a_scratch_file(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from archihub.plugins.framework import interop

    used = []

    def convert(source, destination):
        used.append(source)
        destination.write_bytes(b"%PDF")

    monkeypatch.setattr(interop, "convert_to_pdf", convert)
    settings = SimpleNamespace(temporal_files_path=tmp_path)
    for _ in range(2):
        liquid._export_pdf("<p>a</p>", "T", RECORD_ID, tmp_path, settings)
    assert used[0] != used[1] and not any(path.exists() for path in used)

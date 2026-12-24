"""filesProcessing: which branch a file takes, the reindex after a run, and
its stored settings."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from archihub.plugins.filesProcessing import media


def build(slug: str):
    from archihub.plugins.framework.mounting import build_plugin

    return build_plugin(slug)


class FakeMongo:
    """Records the settings writes a plugin makes, and answers reads with one document."""

    def __init__(self, record=None):
        self.record = record
        self.operations: list[tuple[dict, dict]] = []

    def get_record(self, collection, filters=None, fields=None):
        return self.record

    def update_record_operator(self, collection, filters, operator, **kwargs):
        self.operations.append((filters, operator))
        return None


@pytest.fixture
def mongo(monkeypatch):
    fake = FakeMongo()
    monkeypatch.setattr("archihub.infra.mongo.get_mongo", lambda: fake)
    return fake



@pytest.mark.parametrize(
    "mime,path,expected",
    [
        ("audio/wav", "a/b/master.wav", "audio"),
        ("video/mp4", "a/b/master.mp4", "video"),
        ("image/tiff", "a/b/master.tif", "image"),
        ("application/pdf", "a/b/doc.pdf", "pdf"),
        ("text/plain", "a/b/notes.txt", "document"),
        ("application/msword", "a/b/report.doc", "document"),
        ("text/csv", "a/b/data.csv", "csv"),
        # More than one dot in the name is still a CSV.
        ("text/plain", "a/b/interview.final.csv", "csv"),
        ("application/vnd.ms-excel", "a/b/book.xls", "spreadsheet"),
        # A JPEG under a name `mimetypes` knows only from a system mime.types
        # file. The extension decides, so no derivative depends on libmagic
        # being installed or on what the uploader called the type.
        ("image/jpeg", "a/b/photo.jfif", "image"),
        ("application/octet-stream", "a/b/photo.jfif", "image"),
        (None, "a/b/photo.jfif", "image"),
        # Camera RAW sniffs as a TIFF, as a vendor type, or as nothing at all
        # depending on the format and the libmagic version. The extension decides.
        ("image/tiff", "a/b/shot.nef", "image"),
        ("image/x-canon-cr2", "a/b/shot.cr2", "image"),
        ("application/octet-stream", "a/b/shot.cr3", "image"),
        (None, "a/b/shot.ARW", "image"),
        ("application/octet-stream", "a/b/thing.bin", None),
        (None, "a/b/thing", None),
    ],
)
def test_a_file_is_classified_by_allowlist_not_by_substring(mime, path, expected):
    from archihub.plugins.filesProcessing import classify

    assert classify(mime, path) == expected


@pytest.fixture
def processing_run(monkeypatch):
    """filesProcessing with processing and the reindex it triggers stubbed."""
    import types

    import archihub.plugins.filesProcessing as files_processing
    from archihub.worker.tasks import indexing

    state = types.SimpleNamespace(reindexed=[], outcome={})

    def process(record):
        outcome = state.outcome.get(record["_id"], True)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(files_processing, "process_record", process)
    monkeypatch.setattr("archihub.api.search.services.indexing_enabled", lambda: True)
    monkeypatch.setattr(indexing, "index_resources_task", lambda body: state.reindexed.append(body))
    state.run = files_processing._process_all
    return state


def _file(record_id, *parents):
    return {"_id": record_id, "parent": [{"id": p, "post_type": "gallery"} for p in parents]}


def test_resources_are_reindexed_once_their_files_are_processed(processing_run):
    """A resource's search document lists only processed files, and it is
    written when the resource is saved - before processing - so an image search
    cannot find the resource until the document is rebuilt."""
    from bson.objectid import ObjectId

    first, second = str(ObjectId()), str(ObjectId())

    processed = processing_run.run([_file("r1", first), _file("r2", first, second)])

    assert processed == 2
    assert processing_run.reindexed == [{"_id": {"$in": sorted([ObjectId(first), ObjectId(second)])}}]


def test_only_resources_with_a_processed_file_are_reindexed(processing_run):
    from bson.objectid import ObjectId

    done, skipped, failed = str(ObjectId()), str(ObjectId()), str(ObjectId())
    processing_run.outcome = {"r2": False, "r3": media.ProcessingFailed("no")}

    processing_run.run([_file("r1", done), _file("r2", skipped), _file("r3", failed)])

    assert processing_run.reindexed == [{"_id": {"$in": [ObjectId(done)]}}]


def test_nothing_is_reindexed_when_nothing_was_processed_or_indexing_is_off(processing_run, monkeypatch):
    from bson.objectid import ObjectId

    processing_run.outcome = {"r1": False}
    processing_run.run([_file("r1", str(ObjectId()))])
    assert processing_run.reindexed == []

    monkeypatch.setattr("archihub.api.search.services.indexing_enabled", lambda: False)
    processing_run.run([_file("r2", str(ObjectId()))])
    assert processing_run.reindexed == []


def test_a_failed_reindex_does_not_fail_the_processing_run(processing_run, monkeypatch):
    from bson.objectid import ObjectId

    from archihub.worker.tasks import indexing

    def unavailable(body):
        raise ConnectionError("search is down")

    monkeypatch.setattr(indexing, "index_resources_task", unavailable)

    assert processing_run.run([_file("r1", str(ObjectId()))]) == 1


def test_a_raw_image_is_derived_from_decoded_sensor_data(tmp_path, monkeypatch):
    """A RAW file never reaches vips' file loaders, which cannot decode it."""
    import sys
    import types

    np = pytest.importorskip("numpy")
    pyvips = pytest.importorskip("pyvips")
    # Portrait pixels, as LibRaw returns them once the orientation is applied.
    pixels = np.full((60, 40, 3), 128, dtype=np.uint8)

    class FakeRaw:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def postprocess(self, **kwargs):
            return pixels

    monkeypatch.setitem(sys.modules, "rawpy", types.SimpleNamespace(imread=lambda path: FakeRaw()))
    monkeypatch.setattr(media, "_exif", lambda source: {"Model": "test"})

    def refuse(*args, **kwargs):
        raise AssertionError("a RAW file was handed to a vips file loader")

    monkeypatch.setattr(pyvips.Image, "thumbnail", refuse)
    monkeypatch.setattr(pyvips.Image, "new_from_file", refuse)

    source = tmp_path / "shot.CR2"
    source.write_bytes(b"not decodable by vips")

    metadata, has_tiles = media.image(source, tmp_path / "shot")

    assert metadata == {"Model": "test"}
    assert has_tiles is False
    for suffix, _edge, _quality in media.IMAGE_SIZES:
        derived = pyvips.Image.new_from_buffer((tmp_path / f"shot{suffix}.jpg").read_bytes(), "")
        assert derived.height > derived.width


def test_hook_order_is_stored_as_a_number(mongo):
    """The hook bus sorts registrations, and sorting a mix of strings and numbers
    raises TypeError when the hook fires - taking the upload with it."""
    plugin = build("filesProcessing")

    plugin.save_settings({"types_activation": [{"type": "carpeta", "order": "3"}]})

    _, operator = mongo.operations[0]
    stored = operator["$set"]["plugins_settings.filesProcessing"]
    assert stored["types_activation"][0]["order"] == 3


def test_ffmpeg_runs_bounded_by_a_timeout(monkeypatch):
    import subprocess
    from types import SimpleNamespace

    seen = {}

    def fake_run(command, **kwargs):
        seen.update(kwargs, command=command)
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_run)

    class Stream:
        def overwrite_output(self):
            return self

        def compile(self):
            return ["ffmpeg", "-i", "in", "out"]

    media._run_ffmpeg(Stream())

    assert seen["timeout"] == media.FFMPEG_TIMEOUT
    assert seen["command"][0] == "ffmpeg"


def test_a_failed_ffmpeg_does_not_carry_its_output_in_the_error(monkeypatch):
    import subprocess
    from types import SimpleNamespace


    monkeypatch.setattr(
        subprocess, "run",
        lambda command, **kw: SimpleNamespace(returncode=1, stderr=b"/srv/secret/path"),
    )

    class Stream:
        def overwrite_output(self):
            return self

        def compile(self):
            return ["ffmpeg"]

    with pytest.raises(RuntimeError) as exc:
        media._run_ffmpeg(Stream())
    assert "/srv/secret" not in str(exc.value)


# ---------------------------------------------------------------------------
# Documents and tables
# ---------------------------------------------------------------------------


@pytest.fixture
def libreoffice(monkeypatch):
    """A LibreOffice that writes what it is asked for, and the commands it got."""
    from types import SimpleNamespace

    commands = []

    def run(command, **_):
        commands.append(command)
        outdir = Path(command[command.index("--outdir") + 1])
        target = command[command.index("--convert-to") + 1]
        if target == "xlsx":
            import pandas as pd

            pd.DataFrame([{"a": 1}]).to_excel(outdir / f"{Path(command[-1]).stem}.xlsx", index=False)
        else:
            (outdir / f"{Path(command[-1]).stem}.{target}").write_bytes(b"%PDF")
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(media.subprocess, "run", run)
    return commands


def test_a_conversion_leaves_the_archive_alone_and_has_its_own_profile(tmp_path, libreoffice):
    originals, output = tmp_path / "originals", tmp_path / "out"
    originals.mkdir()
    source = originals / "a.docx"
    source.write_bytes(b"x")

    for name in ("1.pdf", "2.pdf"):
        media.convert_to_pdf(source, output / name)

    assert [path.name for path in originals.iterdir()] == ["a.docx"]
    assert sorted(path.name for path in output.iterdir()) == ["1.pdf", "2.pdf"]
    profiles = [arg for command in libreoffice for arg in command if "UserInstallation" in arg]
    assert len(set(profiles)) == 2


def test_the_intermediate_pdf_of_a_document_is_removed(tmp_path, libreoffice, monkeypatch):
    source = tmp_path / "a.docx"
    source.write_bytes(b"x")
    seen = []
    monkeypatch.setattr(media, "pdf_pages", lambda pdf, root: seen.append(pdf.is_file()) or True)

    media.document(source, tmp_path / "scratch", tmp_path / "web")
    assert seen == [True] and not (tmp_path / "scratch.pdf").exists()


def _pdf(path, *, open_action=None, annotation=None, attachment=False, field_script=False):
    from pypdf import PdfWriter
    from pypdf.generic import ArrayObject, DictionaryObject, NameObject, TextStringObject

    def action(kind):
        return DictionaryObject({
            NameObject("/S"): NameObject(kind),
            NameObject("/JS" if kind == "/JavaScript" else "/F"): TextStringObject("qa-payload"),
        })

    writer = PdfWriter()
    page = writer.add_blank_page(width=100, height=100)
    if open_action:
        writer.root_object[NameObject("/OpenAction")] = writer._add_object(action(open_action))
    if annotation:
        note = DictionaryObject({
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Link"),
            NameObject("/A"): DictionaryObject({
                NameObject("/S"): NameObject("/URI"),
                NameObject("/URI"): TextStringObject("https://example.test/"),
                NameObject("/Next"): ArrayObject([action(annotation)]),
            }),
        })
        page[NameObject("/Annots")] = ArrayObject([writer._add_object(note)])
    if field_script:
        page[NameObject("/AA")] = DictionaryObject({NameObject("/O"): action("/JavaScript")})
    if attachment:
        writer.add_attachment("run.exe", b"qa-payload")
    with open(path, "wb") as handle:
        writer.write(handle)
        # Rewriting the document would drop this trailing comment.
        handle.write(b"% scanned by the archive\n")
    return path


@pytest.mark.parametrize(
    "content",
    [
        {"open_action": "/JavaScript"},
        {"open_action": "/Launch"},
        {"annotation": "/JavaScript"},
        {"annotation": "/Launch"},
        {"field_script": True},
        {"attachment": True},
    ],
)
def test_the_copy_handed_out_has_no_active_content(tmp_path, content):
    """The archived file keeps its bytes: its hash was stored when it arrived."""
    from pypdf import PdfReader

    source = _pdf(tmp_path / "a.pdf", **content)
    before = source.read_bytes()
    copy = tmp_path / "web.pdf"

    assert media.safe_pdf(source, copy) is True

    assert source.read_bytes() == before
    reader = PdfReader(str(copy))
    assert len(reader.pages) == 1
    assert b"qa-payload" not in copy.read_bytes()
    assert not media._remove_active_content(reader.trailer["/Root"])
    if "annotation" in content:
        link = reader.pages[0]["/Annots"][0].get_object()
        assert link["/A"]["/URI"] == "https://example.test/"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["a.pdf", "web.pdf"]


def test_a_pdf_without_active_content_needs_no_copy(tmp_path):
    source = _pdf(tmp_path / "a.pdf")
    copy = tmp_path / "web.pdf"
    copy.write_bytes(b"from an earlier run")

    assert media.safe_pdf(source, copy) is False
    assert not copy.exists()


def test_a_pdf_that_cannot_be_inspected_is_redrawn_or_refused(tmp_path, monkeypatch):
    source = tmp_path / "a.pdf"
    source.write_bytes(b"not a document")
    copy = tmp_path / "web.pdf"
    drawn = SimpleNamespace(returncode=0, stderr=b"")

    def redraw(command, **kwargs):
        assert kwargs["timeout"]
        Path(command[-1]).write_bytes(b"redrawn")
        return drawn

    monkeypatch.setattr(media.subprocess, "run", redraw)
    assert media.safe_pdf(source, copy) is True
    assert copy.read_bytes() == b"redrawn"

    drawn.returncode = 1
    with pytest.raises(media.ProcessingFailed):
        media.safe_pdf(source, copy)
    assert [path.name for path in tmp_path.iterdir()] == ["a.pdf"]


def test_processing_a_pdf_makes_its_safe_copy(tmp_path, monkeypatch):
    import archihub.plugins.filesProcessing as plugin

    source = _pdf(tmp_path / "a.pdf", open_action="/JavaScript")
    monkeypatch.setattr(media, "pdf_pages", lambda pdf, root: True)
    (tmp_path / "web").mkdir()

    plugin._derive("pdf", source, tmp_path / "web" / "a", None, "2026", "a")

    assert (tmp_path / "web" / "a.pdf").is_file()


def test_the_pages_are_those_of_this_version_of_the_document(tmp_path, monkeypatch):
    import pdf2image
    from PIL import Image

    big = tmp_path / "web" / "big"
    small = tmp_path / "web" / "small"
    small.mkdir(parents=True)
    big.mkdir()
    for directory in (big, small):
        (directory / "page_0001-09.jpg").write_bytes(b"old")

    def convert(source, *, output_folder, paths_only, timeout, **_):
        assert paths_only and timeout
        path = Path(output_folder) / "page_0001-1.jpg"
        Image.new("RGB", (400, 300)).save(path)
        return [str(path)]

    monkeypatch.setattr(pdf2image, "convert_from_path", convert)
    media.pdf_pages(tmp_path / "a.pdf", tmp_path)

    for directory in (big, small):
        assert [path.name for path in directory.iterdir()] == ["page_0001-1.jpg"]
    with Image.open(small / "page_0001-1.jpg") as thumbnail:
        assert max(thumbnail.size) == 100


@pytest.mark.parametrize(
    "name,content",
    [
        ("a.csv", "año,lugar\n1950,Bogotá\n".encode()),
        ("a.csv", "año,lugar\n1950,Bogotá\n".encode("cp1252")),
        ("a.csv", "año;lugar\n1950;Bogotá\n".encode("utf-8-sig")),
        ("a.tsv", "año\tlugar\n1950\tBogotá\n".encode()),
    ],
)
def test_a_table_is_read_whatever_program_wrote_it(tmp_path, name, content):
    source = tmp_path / name
    source.write_bytes(content)
    media.tabular(source, tmp_path / "out", spreadsheet=False)

    for output in ("out.csv", "out_min.csv"):
        assert (tmp_path / output).read_text(encoding="utf-8").split() == ["año,lugar", "1950,Bogotá"]


def test_a_single_column_is_not_split_at_a_letter_or_a_space(tmp_path):
    source = tmp_path / "a.csv"
    source.write_text("nota\n" + "una; dos\n" * 40)
    media.tabular(source, tmp_path / "out", spreadsheet=False)
    assert (tmp_path / "out_min.csv").read_text().splitlines()[1] == "una; dos"


@pytest.mark.parametrize("name", ["a.xls", "a.ods"])
def test_an_older_spreadsheet_is_converted_before_it_is_read(tmp_path, libreoffice, name):
    source = tmp_path / name
    source.write_bytes(b"x")
    media.tabular(source, tmp_path / "out", spreadsheet=True)
    assert (tmp_path / "out.csv").read_text().split() == ["a", "1"]
    assert not (tmp_path / "out_converted.xlsx").exists()

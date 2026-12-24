"""Deriving web-ready versions of an archived file.

The archived file is only ever read: its stored hash must keep matching it.

One function per media kind. What differs between them (the tool, the arguments,
the outputs) is data below; the error handling is shared.

A failure is logged with its traceback and raised as ``ProcessingFailed``
carrying only what the file was, never an underlying exception's text, which
would send a path on the server's disk to whoever reads the job list.

Every external tool runs with a timeout, output captured rather than inherited,
and a non-zero exit treated as failure - the same guards as ``records/media.py``.
A LibreOffice waiting on a dialog for a malformed document cannot hold a Celery
worker indefinitely.
"""

from __future__ import annotations

import io
import logging
import os
import subprocess
import tempfile
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)


class ProcessingFailed(RuntimeError):
    """A derivative could not be produced."""


#: LibreOffice conversions are minutes on a large document and never hours.
LIBREOFFICE_TIMEOUT = 900

#: Rendering every page of one PDF.
PDF_RENDER_TIMEOUT = 3600

#: Rewriting one PDF whose structure could not be read.
PDF_REWRITE_TIMEOUT = 900

#: PDF actions that run code, open programs or send data when a document is read.
ACTIVE_ACTIONS = frozenset({"/JavaScript", "/Launch", "/ImportData", "/SubmitForm"})

#: Entries that only ever hold scripts or attached files.
ACTIVE_ENTRIES = frozenset({"/JavaScript", "/JS", "/OnInstantiate", "/XFA", "/EmbeddedFiles", "/EF"})

#: One ffmpeg transcode of an archival master. Long recordings take a while at
#: the derivative sizes below, but not this long.
FFMPEG_TIMEOUT = 4 * 3600

#: Beyond this dimension an image gets deep-zoom tiles as well as flat versions.
DZI_THRESHOLD = 4096

#: (suffix, longest edge, JPEG quality) for the flat image derivatives.
IMAGE_SIZES = (("_large", 2500, 90), ("_medium", 1100, 80), ("_small", 110, 80))

#: Camera RAW formats. libvips has no RAW decoder: it opens most of these as the
#: TIFF container they are, finds only the embedded preview strips, and fails.
#: They are demosaiced from the sensor data by LibRaw instead.
RAW_EXTENSIONS = frozenset({".cr2", ".cr3", ".arw", ".srf", ".nef", ".nrw", ".dng"})

#: Rows a CSV/Excel preview keeps. The viewer paginates beyond this from the
#: full copy; the preview exists so opening a 400MB spreadsheet is not a
#: 400MB download.
PREVIEW_ROWS = 99


def audio(source: Path, output_stem: Path) -> bool:
    """MP3 and Ogg Vorbis versions of an audio master."""
    import ffmpeg

    try:
        _run_ffmpeg(
            ffmpeg.input(str(source)).output(
                f"{output_stem}.mp3", acodec="libmp3lame", ab="128k"
            )
        )
        _run_ffmpeg(
            ffmpeg.input(str(source)).output(
                f"{output_stem}.ogg", acodec="libvorbis", **{"q:a": 4}
            )
        )
    except Exception as exc:
        raise ProcessingFailed(f"Could not derive audio from {source.name}") from exc

    return True


def video(source: Path, output_stem: Path) -> tuple[bool, bool]:
    """MP4 + WebM if there is a video stream, MP3 + Ogg if it is audio only.

    Returns ``(has_audio, has_video)``.
    """
    import ffmpeg

    has_video, has_audio = _streams(source)

    try:
        if has_video:
            for extension, video_codec, audio_codec in (
                ("mp4", "libx264", "aac"),
                ("webm", "libvpx", "libvorbis"),
            ):
                _run_ffmpeg(
                    ffmpeg.input(str(source)).output(
                        f"{output_stem}.{extension}",
                        vcodec=video_codec,
                        acodec=audio_codec,
                        vf="scale=480:trunc(ow/a/2)*2",
                    )
                )
        elif has_audio:
            audio(source, output_stem)
    except ProcessingFailed:
        raise
    except Exception as exc:
        raise ProcessingFailed(f"Could not derive video from {source.name}") from exc

    return has_audio, has_video


def _run_ffmpeg(stream) -> None:
    """Run one ffmpeg command line, bounded by ``FFMPEG_TIMEOUT``.

    Raises on a non-zero exit or a timeout; stderr goes to the log, never into
    the exception.
    """
    command = stream.overwrite_output().compile()
    try:
        completed = subprocess.run(
            command, capture_output=True, timeout=FFMPEG_TIMEOUT, check=False
        )
    except subprocess.TimeoutExpired:
        logger.error("ffmpeg timed out after %ss", FFMPEG_TIMEOUT)
        raise
    if completed.returncode != 0:
        logger.error("ffmpeg failed: %s", completed.stderr.decode(errors="replace")[-2000:])
        raise RuntimeError("ffmpeg exited with an error")


def _streams(source: Path) -> tuple[bool, bool]:
    """``(has_video, has_audio)`` for a media file.

    Probing failures are assumed to mean video: the remaining path transcodes
    both, so guessing wrong costs time rather than correctness.
    """
    try:
        import ffprobe3

        metadata = ffprobe3.FFProbe(str(source))
    except Exception:
        logger.warning("Could not probe %s; assuming it has video", source.name)
        return True, False

    has_video = any(stream.is_video() for stream in metadata.streams)
    has_audio = any(stream.is_audio() for stream in metadata.streams)
    return has_video, has_audio


def media_metadata(source: Path) -> dict:
    """Duration and bit rate, or ``{}`` when the file cannot be probed."""
    try:
        import ffmpeg

        probe = ffmpeg.probe(str(source))
    except Exception:
        return {}

    container = probe.get("format") or {}
    metadata: dict = {}

    duration = container.get("duration")
    if duration is not None:
        try:
            metadata["duration_ms"] = int(float(duration) * 1000)
        except (TypeError, ValueError):
            pass

    bit_rate = container.get("bit_rate")
    if bit_rate is not None:
        try:
            metadata["bit_rate"] = int(float(bit_rate))
        except (TypeError, ValueError):
            pass

    return metadata


def image(source: Path, output_stem: Path) -> tuple[dict | None, bool]:
    """Flat JPEG derivatives, plus deep-zoom tiles for a large image.

    Returns ``(exif metadata, whether tiles were produced)``.

    THE EXIF IS RETURNED WHOLE and stored whole. It carries GPS coordinates,
    camera serial numbers and owner names — which is why the records API
    summarises and filters `processing` rather than serving it. Storing it is
    the archival decision; not serving it is the access-control one, and they
    are separate on purpose.
    """
    import pyvips

    try:
        metadata = _exif(source)

        if source.suffix.lower() in RAW_EXTENSIONS:
            full = _decode_raw(source)
            for suffix, edge, quality in IMAGE_SIZES:
                full.thumbnail_image(edge).write_to_file(
                    f"{output_stem}{suffix}.jpg", Q=quality, optimize_coding=True
                )
        else:
            for suffix, edge, quality in IMAGE_SIZES:
                thumbnail = pyvips.Image.thumbnail(str(source), edge)
                thumbnail.write_to_file(
                    f"{output_stem}{suffix}.jpg", Q=quality, optimize_coding=True
                )

            # Sequential access: the tiler streams the image rather than holding
            # it, which is what makes a 2GB TIFF possible at all.
            full = pyvips.Image.new_from_file(str(source), access="sequential")

        needs_tiles = max(full.width, full.height) >= DZI_THRESHOLD
        if needs_tiles:
            full.dzsave(f"{output_stem}_tiles")
    except Exception as exc:
        raise ProcessingFailed(f"Could not derive images from {source.name}") from exc

    return metadata, needs_tiles


def _decode_raw(source: Path):
    """A camera RAW file as an upright 8-bit sRGB vips image.

    LibRaw applies the camera's white balance and the orientation recorded in
    the file, so the derivatives face the way the photographer held the camera.
    The decoded image is held in memory; a 60-megapixel frame is under 200MB.
    """
    import pyvips
    import rawpy

    with rawpy.imread(str(source)) as raw:
        pixels = raw.postprocess(use_camera_wb=True, output_bps=8)

    return pyvips.Image.new_from_array(pixels, interpretation="srgb")


def _exif(source: Path) -> dict | None:
    """EXIF for one file, or ``None``. A missing exiftool is not fatal: the
    derivatives are still produced."""
    try:
        import exiftool

        with exiftool.ExifToolHelper() as tool:
            found = tool.get_metadata([str(source)])
        return found[0] if found else None
    except Exception:
        logger.warning("Could not read EXIF from %s", source.name)
        return None


def pdf_pages(source: Path, output_root: Path) -> bool:
    """Page images for a PDF, at the two sizes the viewer requests.

    The directory names are ``web/big`` and ``web/small``, which is the contract
    ``records/viewers.py``'s ``PAGE_DIRECTORIES`` allowlist reads.
    """
    from PIL import Image
    from pdf2image import convert_from_path

    big = output_root / "web" / "big"
    small = output_root / "web" / "small"

    try:
        big.mkdir(parents=True, exist_ok=True)
        small.mkdir(parents=True, exist_ok=True)

        # Paths, not images: an open image per page runs out of file
        # descriptors on a long document.
        pages = convert_from_path(
            str(source), output_folder=str(big), fmt="jpg", output_file="page_",
            paths_only=True, timeout=PDF_RENDER_TIMEOUT,
        )

        for path in pages:
            with Image.open(path) as page:
                page.thumbnail((100, 100))
                page.save(str(small / f"{Path(path).stem}.jpg"), "JPEG")

        # The viewer counts the files: a page left by a previous, longer version
        # of the document would be shown as one of this one.
        rendered = {Path(path).stem for path in pages}
        for directory in (big, small):
            for leftover in directory.glob("page_*.jpg"):
                if leftover.stem not in rendered:
                    leftover.unlink(missing_ok=True)
    except Exception as exc:
        raise ProcessingFailed(f"Could not render pages from {source.name}") from exc

    return True


def safe_pdf(source: Path, destination: Path) -> bool:
    """Write the version of a PDF that is handed out, when it needs one.

    A document with scripts, launch actions or attached files gets a copy
    without them at ``destination``; the archived file keeps its bytes. Returns
    whether there is a copy. One whose structure cannot be read is redrawn page
    by page, so no document is handed out unchecked.
    """
    import pypdf

    destination.unlink(missing_ok=True)
    scratch = destination.with_name(f"{destination.name}.{uuid.uuid4().hex}.partial")
    try:
        try:
            writer = pypdf.PdfWriter(clone_from=str(source))
            if not _remove_active_content(writer.root_object):
                return False
            # What was unlinked is still in the document until its orphans go.
            writer.compress_identical_objects(remove_duplicates=False, remove_unreferenced=True)
            with open(scratch, "wb") as handle:
                writer.write(handle)
        except Exception:
            logger.warning("Could not inspect %s; redrawing it", source.name, exc_info=True)
            _redraw_pdf(source, scratch)
        os.replace(scratch, destination)
        return True
    finally:
        scratch.unlink(missing_ok=True)


def _remove_active_content(root) -> int:
    """Delete every active entry reachable from ``root``; returns how many."""
    from pypdf.generic import ArrayObject, DictionaryObject

    def is_active(value) -> bool:
        value = value.get_object() if value is not None else None
        return isinstance(value, DictionaryObject) and value.get("/S") in ACTIVE_ACTIONS

    removed = 0
    pending, seen = [root], set()
    while pending:
        node = pending.pop()
        node = node.get_object() if node is not None else None
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, DictionaryObject):
            for key in list(node):
                if key in ACTIVE_ENTRIES or is_active(node.raw_get(key)):
                    del node[key]
                    removed += 1
            pending.extend(node.raw_get(key) for key in node)
        elif isinstance(node, ArrayObject):
            kept = [item for item in list.__iter__(node) if not is_active(item)]
            if len(kept) != len(node):
                removed += len(node) - len(kept)
                node[:] = kept
            pending.extend(kept)
    return removed


def _redraw_pdf(source: Path, destination: Path) -> None:
    """The pages of a PDF drawn again into a new one, without anything else."""
    try:
        result = subprocess.run(
            ["pdftocairo", "-pdf", str(source), str(destination)],
            capture_output=True, timeout=PDF_REWRITE_TIMEOUT, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ProcessingFailed(f"Could not make {source.name} safe to download") from exc
    if result.returncode != 0 or not destination.is_file():
        logger.error("pdftocairo failed on %s: %s", source.name,
                     result.stderr.decode("utf-8", "replace")[:500])
        raise ProcessingFailed(f"Could not make {source.name} safe to download")


def _libreoffice(source: Path, target: str, destination: Path) -> None:
    """Convert ``source`` to the ``target`` format, writing ``destination``.

    Everything is done in a directory of its own: nothing is written beside the
    archived file, and conversions running at once do not share the user profile
    LibreOffice locks.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="convert_", dir=destination.parent) as scratch:
        result = subprocess.run(
            [
                "libreoffice",
                f"-env:UserInstallation={(Path(scratch) / 'profile').as_uri()}",
                "--headless",
                "--convert-to",
                target,
                "--outdir",
                scratch,
                str(source),
            ],
            capture_output=True,
            timeout=LIBREOFFICE_TIMEOUT,
            check=False,
        )

        produced = Path(scratch) / f"{source.stem}.{target}"
        if result.returncode != 0 or not produced.is_file():
            # stderr goes to the log, never to the caller: LibreOffice prints
            # absolute paths and profile directories.
            logger.error(
                "LibreOffice failed on %s (exit %s): %s",
                source.name,
                result.returncode,
                result.stderr.decode("utf-8", "replace")[:500],
            )
            raise ProcessingFailed(f"Could not convert {source.name} to {target.upper()}")

        os.replace(produced, destination)


def convert_to_pdf(source, destination) -> None:
    """Convert a document to PDF with LibreOffice, into ``destination``."""
    _libreoffice(Path(source), "pdf", Path(destination).resolve())


def document(source: Path, scratch_stem: Path, output_root: Path) -> bool:
    """A Word or text document: convert to PDF, then render its pages."""
    pdf = Path(f"{scratch_stem}.pdf")
    try:
        convert_to_pdf(source, pdf)
        return pdf_pages(pdf, output_root)
    finally:
        pdf.unlink(missing_ok=True)


def _read_csv(source: Path):
    """``(frame, whether it is plain UTF-8 with commas)`` for a delimited file.

    Spreadsheet programs export in the encoding and with the separator of the
    computer they run on, so neither is assumed.
    """
    import csv

    import pandas as pd

    raw = source.read_bytes()
    for encoding in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue

    if source.suffix.lower() == ".tsv":
        separator = "\t"
    else:
        try:
            separator = csv.Sniffer().sniff(text[:65536], delimiters=",;\t|").delimiter
        except csv.Error:
            separator = ","
        if separator not in text.partition("\n")[0]:
            separator = ","

    frame = pd.read_csv(io.StringIO(text), sep=separator)
    return frame, encoding == "utf-8-sig" and separator == ","


def _read_spreadsheet(source: Path, output_stem: Path):
    """The first sheet of a spreadsheet.

    The older and the OpenDocument formats are converted first: only the current
    one is read directly.
    """
    import pandas as pd

    if source.suffix.lower() not in (".xls", ".ods"):
        return pd.read_excel(source)

    converted = Path(f"{output_stem}_converted.xlsx")
    try:
        _libreoffice(source, "xlsx", converted.resolve())
        return pd.read_excel(converted)
    finally:
        converted.unlink(missing_ok=True)


def tabular(source: Path, output_stem: Path, *, spreadsheet: bool) -> bool:
    """A CSV or spreadsheet: a full CSV copy plus a short preview.

    ``pandas`` is imported inside the function because it is the single heaviest
    import in the dependency set and most processing runs never touch it.
    """
    import shutil

    try:
        if spreadsheet:
            frame = _read_spreadsheet(source, output_stem)
            standard = False
        else:
            frame, standard = _read_csv(source)

        if standard:
            shutil.copy(source, f"{output_stem}.csv")
        else:
            frame.to_csv(f"{output_stem}.csv", index=False, header=True)

        frame.head(PREVIEW_ROWS).to_csv(f"{output_stem}_min.csv", index=False, header=True)
    except Exception as exc:
        raise ProcessingFailed(f"Could not derive a preview from {source.name}") from exc

    return True

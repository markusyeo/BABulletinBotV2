"""Convert a downloaded PDF or DOCX into a device-sized EPUB or KEPUB, with a disk cache."""

import hashlib
import logging
import os
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass

from app.services.ebook.devices import DeviceProfile
from app.services.ebook.docx_reader import read_docx
from app.services.ebook.epub_writer import write_epub
from app.services.ebook.model import Book
from app.services.ebook.pdf_reader import read_pdf
from app.utils.common import CACHE_DIR, ensure_dir

LOGGER = logging.getLogger(__name__)

EBOOK_CACHE_DIR = os.path.join(CACHE_DIR, "ebooks")
FORMATS = {"epub": ".epub", "kepub": ".kepub.epub"}
SUPPORTED_EXTENSIONS = {".pdf", ".docx"}
# Part of every cache key: bump it when a change to the converter should replace books already made
# (on disk and in Telegram's cache), not only books made from now on.
CONVERTER_VERSION = 2
# Readings kept in memory. Reading a PDF (laying out its text, rendering its photos) is most of a
# conversion, and EPUB and KEPUB, or two devices with the same screen, need the same reading:
# the warm-up builds this week's bulletin for each device and format people use.
READ_CACHE_SIZE = 4


class UnsupportedSource(Exception):
    pass


@dataclass(frozen=True)
class ConvertedBook:
    path: str
    filename: str
    cache_key: str


def convert_to_ebook(
    source_path: str,
    device: DeviceProfile,
    fmt: str,
    author: str,
    cache_dir: str = EBOOK_CACHE_DIR,
) -> ConvertedBook:
    if fmt not in FORMATS:
        raise ValueError(f"Unknown ebook format: {fmt}")
    ext = os.path.splitext(source_path)[1].lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise UnsupportedSource(f"{ext or 'this file type'} cannot be converted; only PDF and DOCX are supported.")

    with open(source_path, "rb") as fh:
        digest = hashlib.sha1(f"v{CONVERTER_VERSION}:".encode() + fh.read()).hexdigest()[:12]
    stem = os.path.splitext(os.path.basename(source_path))[0]
    cache_key = f"{digest}-{device.key}-{fmt}"
    filename = _safe(f"{stem} ({device.name})") + FORMATS[fmt]
    ensure_dir(cache_dir)
    output = os.path.join(cache_dir, f"{cache_key}{FORMATS[fmt]}")

    result = ConvertedBook(path=output, filename=filename, cache_key=cache_key)
    # Two people asking for the same book at once: the second waits and gets the first one's file.
    with _lock_for(output):
        if os.path.exists(output):
            LOGGER.info("Ebook cache hit: %s", output)
            return result

        LOGGER.info("Converting %s -> %s for %s", source_path, fmt, device.name)
        book = _read(source_path, ext, digest, stem, device)
        tmp = f"{output}.{os.getpid()}.{threading.get_ident()}.part"
        try:
            write_epub(book, tmp, kepub=(fmt == "kepub"), author=author)
            os.replace(tmp, output)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
    return result


_readings: OrderedDict[tuple, Book] = OrderedDict()


def _read(source_path: str, ext: str, digest: str, stem: str, device: DeviceProfile) -> Book:
    """Read the source, or reuse a recent reading of it. Writing a book never changes the reading."""
    # A PDF's reading depends on the device only through the size and colour its images are rendered at.
    key = (digest, stem, device.screen_width, device.colour) if ext == ".pdf" else (digest, stem)
    with _lock_for(f"read:{key}"):
        with _locks_guard:
            book = _readings.get(key)
            if book is not None:
                _readings.move_to_end(key)
                return book
        book = read_pdf(source_path, device, stem) if ext == ".pdf" else read_docx(source_path, stem)
        with _locks_guard:
            _readings[key] = book
            while len(_readings) > READ_CACHE_SIZE:
                _readings.popitem(last=False)
        return book


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(path: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(path, threading.Lock())


def _safe(name: str) -> str:
    """Strip characters that file systems or Telegram clients reject in file names."""
    return re.sub(r"[\\/:*?\"<>|]+", "-", name).strip(" -") or "document"

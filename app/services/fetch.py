"""Where each file comes from, and how to get it into a chat as fast as possible.

Fastest first:
1. "cached": Telegram already has the file, so it is resent by file id (well under a second).
2. "link": Telegram fetches a direct Drive link itself (seconds; size limit 20 MB).
3. "upload": the bot downloads the file and uploads it (slowest; up to 50 MB).
Whatever way a file first goes out, its Telegram file id is kept, so the next request is case 1.
"""

import asyncio
import hashlib
import logging
import os
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional, Tuple

from telegram.error import BadRequest

from app.services.cache import CACHE, CacheStore
from app.services.downloads import download_songbook
from app.services.drive import (
    download_outline,
    extract_drive_file_id,
    extract_outline_file_id,
    extract_pdf_link_from_google,
    folder_cache_age,
    get_drive_folder,
)
from app.services.linktree import fetch_linktree, find_songbook_link
from app.utils.common import CACHE_DIR

LOGGER = logging.getLogger(__name__)

CACHED, LINK, UPLOAD = "cached", "link", "upload"
# A folder listing this old may predate an outline uploaded just now, so a miss is checked again live.
RECHECK_MISSING_AFTER_SECONDS = 10.0
OUTLINE_MIMES_BY_KIND = {"pdf": ("application/pdf",), "doc": ("wordprocessingml", "msword")}


class FileUnavailable(Exception):
    pass


@dataclass
class FileSource:
    key: str                                                      # file id cache key
    label: str
    direct_link: Optional[Callable[[], Awaitable[Optional[str]]]] = None
    download: Optional[Callable[[], Awaitable[Tuple[str, str]]]] = None   # -> (path, filename)


# send(document, filename) puts the document in the right chat and returns the sent Message.
SendFn = Callable[[Any, Optional[str]], Awaitable[Any]]


def is_cached(source: FileSource, cache: CacheStore = CACHE) -> bool:
    return cache.get_file_id(source.key) is not None


async def send_file(send: SendFn, source: FileSource, cache: CacheStore = CACHE) -> str:
    """Send the file the fastest way available; returns CACHED, LINK or UPLOAD."""
    for _ in range(3):
        if await _send_cached(send, source, cache):
            return CACHED
        async with cache.lock(source.key):
            if cache.get_file_id(source.key) is None:
                return await _send_fresh(send, source, cache)
        # Someone else sent it while this request waited for the lock. Resend their copy outside
        # the lock, so everyone who was waiting gets it at the same moment rather than one by one.
    async with cache.lock(source.key):
        return await _send_fresh(send, source, cache)


async def _send_fresh(send: SendFn, source: FileSource, cache: CacheStore) -> str:
    """First send of a file: by direct link if Telegram can fetch it, else by upload. Hold the lock."""
    if source.direct_link is not None:
        link = await source.direct_link()
        if link:
            try:
                _remember(cache, source, await send(link, None))
                return LINK
            except BadRequest as exc:
                if not _is_file_error(exc):
                    raise
                LOGGER.warning("Telegram could not fetch the link for %s (%s); uploading it instead",
                               source.label, exc)
    if source.download is None:
        raise FileUnavailable(source.label)
    path, filename = await source.download()
    with open(path, "rb") as fh:
        _remember(cache, source, await send(fh, filename))
    return UPLOAD


async def _send_cached(send: SendFn, source: FileSource, cache: CacheStore) -> bool:
    file_id = cache.get_file_id(source.key)
    if not file_id:
        return False
    try:
        await send(file_id, None)
        return True
    except BadRequest as exc:
        # Only a complaint about the file itself means the saved id is bad. Anything else (the user
        # deleted the message being replied to, say) must not cost the next person a slow resend.
        if not _is_file_error(exc):
            raise
        LOGGER.warning("Telegram rejected the saved file id for %s (%s); sending it afresh", source.label, exc)
        cache.forget_file_id(source.key)
        return False


# Telegram's wording for a file it can't use: a bad or expired file id, or a URL it couldn't fetch.
_FILE_ERRORS = ("file identifier", "file_id", "file reference", "http url", "web page content",
                "failed to get", "file is too big", "wrong type")


def _is_file_error(exc: BadRequest) -> bool:
    message = str(exc).lower()
    return any(fragment in message for fragment in _FILE_ERRORS)


def _remember(cache: CacheStore, source: FileSource, sent) -> None:
    document = getattr(sent, "document", None)
    if document is not None and document.file_id:
        cache.set_file_id(source.key, document.file_id)


# Sources --------------------------------------------------------------------------------------

def drive_file_source(url: str, label: str, prefix: str, cache: CacheStore = CACHE) -> FileSource:
    """A Drive file Linktree points at: a bulletin or another file command."""
    file_id = extract_drive_file_id(url)
    key = f"drive:{file_id}" if file_id else f"url:{url}"

    async def direct_link() -> Optional[str]:
        return await _direct_link(url, cache)

    async def download() -> Tuple[str, str]:
        return await download_drive_file(file_id, prefix, cache)

    return FileSource(key, label, direct_link, download if file_id else None)


async def outline_file_source(folder_url: Optional[str], kind: str, label: str,
                              cache: CacheStore = CACHE) -> Optional[FileSource]:
    """The PDF ("pdf") or Word ("doc") outline in a gathering's folder; None if the folder has none."""
    html = await get_drive_folder(folder_url)
    file_id = _outline_file_id(html, kind)
    if not file_id and (folder_cache_age(folder_url) or 0) > RECHECK_MISSING_AFTER_SECONDS:
        file_id = _outline_file_id(await get_drive_folder(folder_url, force=True), kind)
    if not file_id:
        return None

    view_url = f"https://drive.google.com/file/d/{file_id}/view?usp=sharing"
    prefix = "outline" if kind == "pdf" else "outline_doc"

    async def direct_link() -> Optional[str]:
        return await _direct_link(view_url, cache)

    async def download() -> Tuple[str, str]:
        return await download_drive_file(file_id, prefix, cache)

    return FileSource(f"drive:{file_id}", label, direct_link if kind == "pdf" else None, download)


async def songbook_source(cache: CacheStore = CACHE) -> Optional[FileSource]:
    html = await asyncio.to_thread(fetch_linktree)
    link = find_songbook_link(html)
    if not link:
        return None

    async def download() -> Tuple[str, str]:
        return await download_songbook_file(link, cache)

    return FileSource(f"url:{link}", "Songbook", None, download)


def _outline_file_id(html: str, kind: str) -> Optional[str]:
    for mime in OUTLINE_MIMES_BY_KIND[kind]:
        file_id = extract_outline_file_id(html, mime)
        if file_id:
            return file_id
    return None


async def _direct_link(view_url: str, cache: CacheStore) -> Optional[str]:
    link = cache.get_direct_link(view_url)
    if not link:
        link = await asyncio.to_thread(extract_pdf_link_from_google, view_url)
        if link:
            cache.set_direct_link(view_url, link)
    return link


async def download_drive_file(file_id: str, prefix: str, cache: CacheStore = CACHE) -> Tuple[str, str]:
    """Download a Drive file once; later calls (the e-reader converter, a retry) reuse it."""
    key = f"drive:{file_id}"
    path = cache.get_download(key)
    if path:
        return path, os.path.basename(path)
    async with cache.lock(f"download:{key}"):
        path = cache.get_download(key)
        if path:
            return path, os.path.basename(path)
        # A folder per file: two gatherings' outlines are often both called "Sermon Outline.docx".
        folder = os.path.join(CACHE_DIR, "drive", file_id)
        path, filename = await asyncio.to_thread(download_outline, file_id, filename_prefix=prefix, cache_dir=folder)
        cache.set_download(key, path)
        return path, filename


async def download_songbook_file(url: str, cache: CacheStore = CACHE) -> Tuple[str, str]:
    key = f"url:{url}"
    path = cache.get_download(key)
    if path:
        return path, os.path.basename(path)
    async with cache.lock(f"download:{key}"):
        path = cache.get_download(key)
        if path:
            return path, os.path.basename(path)
        folder = os.path.join(CACHE_DIR, "songbook", hashlib.sha1(url.encode()).hexdigest()[:12])
        path, filename = await asyncio.to_thread(download_songbook, url, cache_dir=folder)
        cache.set_download(key, path)
        return path, filename

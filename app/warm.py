"""Send this week's files to Telegram before anyone asks, so every request is a fast resend.

Files the commands serve go first; then e-reader books for the devices people use.

Each file not yet cached is sent silently to the admin chat and deleted straight away: the message
disappears, but Telegram keeps the file and its id, which is all the bot needs. Files that are
already cached are skipped, so a run usually sends nothing.
"""

import logging
import os
import time

from app.admin import admin_chat_id
from app.bot import OUTLINE_KINDS, bulletin_links, other_drive_links
from app.ebook_flow import ebook_file_source, prepare_ebook
from app.services.ebook import DEVICES, UnsupportedSource, get_device
from app.services.ebook.convert import EBOOK_CACHE_DIR, FORMATS
from app.services.fetch import (
    FileSource,
    FileUnavailable,
    drive_file_source,
    is_cached,
    outline_file_source,
    send_file,
    songbook_source,
)
from app.services.outlines import discover_outline_services_async
from app.services.sources import SourceUnavailable, list_sources

LOGGER = logging.getLogger(__name__)


async def warm_all(application) -> None:
    await warm_cache(application)
    await warm_ebooks(application)


async def warm_cache(application) -> list[str]:
    """Cache every file the commands serve; returns the labels that were sent just now."""
    chat_id = admin_chat_id()
    if chat_id is None:
        return []
    warmed: list[str] = []
    for source in await _sources(application):
        if is_cached(source):
            continue
        try:
            await send_file(_sender(application.bot, chat_id), source)
            warmed.append(source.label)
        except FileUnavailable:
            LOGGER.info("Warm-up: %s isn't available yet", source.label)
        except Exception as exc:
            LOGGER.warning("Warm-up failed for %s: %s", source.label, exc)
    if warmed:
        LOGGER.info("Warm-up cached: %s", "; ".join(warmed))
    return warmed


async def _sources(application) -> list[FileSource]:
    links = bulletin_links(application) + other_drive_links(application)
    sources = [drive_file_source(link.url, link.label, link.command) for link in links]
    try:
        for service in await discover_outline_services_async():
            for kind, kind_label in OUTLINE_KINDS.items():
                source = await outline_file_source(service.folder_url, kind, f"{service.title} ({kind_label})")
                if source is not None:
                    sources.append(source)
    except Exception as exc:
        LOGGER.warning("Warm-up could not read the outline folder: %s", exc)
    try:
        songbook = await songbook_source()
        if songbook is not None:
            sources.append(songbook)
    except Exception as exc:
        LOGGER.warning("Warm-up could not find the songbook: %s", exc)
    return sources


def _sender(bot, chat_id: int):
    async def send(document, filename):
        sent = await bot.send_document(
            chat_id=chat_id, document=document, filename=filename, disable_notification=True
        )
        try:
            await sent.delete()
        except Exception as exc:
            LOGGER.info("Warm-up message stays in the admin chat (could not delete it): %s", exc)
        return sent
    return send


# --- e-reader books ------------------------------------------------------------

EBOOK_DEVICES_LOOKBACK_DAYS = 56


async def warm_ebooks(application) -> list[str]:
    """Convert this week's files for the e-readers people used recently, and cache them in Telegram.

    The first person to ask for a book otherwise waits for the conversion (2-8 s) and the upload.
    """
    chat_id = admin_chat_id()
    if chat_id is None:
        return []
    formats = recent_ebook_formats()
    warmed: list[str] = []
    for source in list_sources(application) if formats else []:
        for device_key, fmt in formats:
            try:
                book = await prepare_ebook(application, source.id, get_device(device_key), fmt)
            except (SourceUnavailable, UnsupportedSource):
                break  # not a convertible file this week; no device will change that
            except Exception as exc:
                LOGGER.warning("Warm-up could not convert %s for %s: %s", source.label, device_key, exc)
                break
            book_source = ebook_file_source(book, f"{source.label} ({device_key} {fmt})")
            if is_cached(book_source):
                continue
            try:
                await send_file(_sender(application.bot, chat_id), book_source)
                warmed.append(book_source.label)
            except Exception as exc:
                LOGGER.warning("Warm-up could not send %s: %s", book.filename, exc)
    if warmed:
        LOGGER.info("Warm-up converted: %s", "; ".join(warmed))
    return warmed


def recent_ebook_formats(folder: str = EBOOK_CACHE_DIR, now: float | None = None) -> list[tuple[str, str]]:
    """(device, format) pairs someone converted in the last eight weeks, read off the cached file names."""
    cutoff = (now if now is not None else time.time()) - EBOOK_DEVICES_LOOKBACK_DAYS * 86400
    found: set[tuple[str, str]] = set()
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return []
    for entry in entries:
        # "<hash>-<device>-<format>.epub", where the device key may itself contain a hyphen
        stem = entry.name.split(".", 1)[0]
        _, _, rest = stem.partition("-")
        device_key, _, fmt = rest.rpartition("-")
        if device_key in DEVICES and fmt in FORMATS and entry.stat().st_mtime >= cutoff:
            found.add((device_key, fmt))
    return sorted(found)

import asyncio
import codecs
import json
import logging
import os
import re
import time
from typing import Optional, Tuple

import requests
from tenacity import retry, stop_after_attempt, wait_fixed

from app.utils.common import CACHE_DIR, ensure_dir, get_file_checksum, resolve_filename, write_file
from app.utils.http import http_headers

LOGGER = logging.getLogger(__name__)


def clean_google_drive_link(raw_url: str) -> str:
    """Decode unicode escapes and strip extra quotes from Drive URLs."""
    if not raw_url:
        return ""
    try:
        cleaned = codecs.decode(raw_url, "unicode_escape")
    except Exception:
        cleaned = raw_url
    return cleaned.strip('"').strip("'")


@retry(stop=stop_after_attempt(3), wait=wait_fixed(2))
def _extract_viewer_url(drive_url: str) -> Optional[str]:
    response = requests.get(drive_url, headers=http_headers(), timeout=60)
    response.raise_for_status()
    match = re.search(
        r"(https://drive\.google\.com/viewer/upload[^\"]+)", response.text)
    if not match:
        LOGGER.warning("Could not find viewer URL in Drive HTML")
        return None
    return match.group(1)


@retry(stop=stop_after_attempt(3), wait=wait_fixed(2))
def _extract_pdf_link_from_viewer(viewer_url: str) -> Optional[str]:
    response = requests.get(viewer_url, headers=http_headers(), timeout=60)
    response.raise_for_status()
    content = response.text
    if content.startswith(")]}'"):
        content = content[4:].strip()
    return content


def extract_pdf_link_from_google(drive_url: str) -> Optional[str]:
    try:
        viewer_url = _extract_viewer_url(drive_url)
        if not viewer_url:
            return None
        cleaned_url = clean_google_drive_link(viewer_url)
        content = _extract_pdf_link_from_viewer(cleaned_url)
        if not content:
            return None

        data = json.loads(content)
        return data.get("pdf")
    except Exception as exc:
        LOGGER.error("Error extracting direct PDF link: %s", exc)
        return None


def extract_drive_file_id(drive_url: str) -> Optional[str]:
    """Extract a Google Drive file id from common file URL formats."""
    patterns = [
        r"/file/d/([a-zA-Z0-9_-]+)",
        r"[?&]id=([a-zA-Z0-9_-]+)",
    ]
    for pattern in patterns:
        match = re.search(pattern, drive_url)
        if match:
            return match.group(1)
    return None


@retry(stop=stop_after_attempt(3), wait=wait_fixed(2))
def fetch_drive_folder(url: Optional[str] = None) -> str:
    if url is None:
        url = os.getenv("OUTLINE_FOLDER_URL")
        if not url:
            raise ValueError(
                "OUTLINE_FOLDER_URL environment variable is not set")

    response = requests.get(url, headers=http_headers(), timeout=60)
    response.raise_for_status()
    return response.text


# A Drive folder page takes about a second to load, and /outline used to load it twice per request.
# A listing younger than FOLDER_FRESH_SECONDS is used as is; an older one, up to FOLDER_STALE_SECONDS,
# is still used right away while a fresh copy loads in the background.
FOLDER_FRESH_SECONDS = 60.0
FOLDER_STALE_SECONDS = 15 * 60.0
_folder_cache: dict[str, tuple[float, str]] = {}
_folder_fetches: dict[str, asyncio.Task] = {}
_now = time.monotonic  # tests swap this out


async def get_drive_folder(url: Optional[str] = None, force: bool = False) -> str:
    """The folder page's HTML, from the short-lived cache when possible."""
    key = url or os.getenv("OUTLINE_FOLDER_URL") or ""
    entry = _folder_cache.get(key)
    if entry and not force:
        age = _now() - entry[0]
        if age < FOLDER_FRESH_SECONDS:
            return entry[1]
        if age < FOLDER_STALE_SECONDS:
            _start_folder_fetch(key, url)
            return entry[1]
    return await _start_folder_fetch(key, url)


def folder_cache_age(url: Optional[str] = None) -> Optional[float]:
    entry = _folder_cache.get(url or os.getenv("OUTLINE_FOLDER_URL") or "")
    return None if entry is None else _now() - entry[0]


def clear_folder_cache() -> None:
    _folder_cache.clear()


def _start_folder_fetch(key: str, url: Optional[str]) -> asyncio.Task:
    """One fetch per folder at a time; everyone who needs it waits on the same one."""
    task = _folder_fetches.get(key)
    if task is None or task.done():
        task = asyncio.create_task(_fetch_folder_into_cache(key, url))
        task.add_done_callback(_log_fetch_failure)  # logged once per fetch, however many wait on it
        _folder_fetches[key] = task
    return task


async def _fetch_folder_into_cache(key: str, url: Optional[str]) -> str:
    html = await asyncio.to_thread(fetch_drive_folder, url)
    _folder_cache[key] = (_now(), html)
    return html


def _log_fetch_failure(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        LOGGER.warning("Drive folder fetch failed: %s", task.exception())


FOLDER_MIME = "application/vnd.google-apps.folder"


def list_folder_items(html_content: str) -> list[tuple[str, str, str]]:
    """Parse a public Drive folder page into (file id, name, mime type) tuples."""
    match = re.search(r"window\['_DRIVE_ivd'\] = '([^']+)'", html_content)
    if not match:
        LOGGER.error("Could not find _DRIVE_ivd in HTML")
        return []

    encoded_json = match.group(1)
    try:
        decoded_json = encoded_json.encode("utf-8").decode("unicode_escape")
        data = json.loads(decoded_json)
    except Exception as exc:
        LOGGER.error("Error decoding Drive JSON: %s", exc)
        return []

    if not data or not isinstance(data, list) or not data[0]:
        return []

    # item[0] = file id, item[2] = name, item[3] = mime type
    return [
        (item[0], item[2], item[3])
        for item in data[0]
        if len(item) > 3 and isinstance(item[3], str)
    ]


def extract_outline_file_id(html_content: str, mime_type_fragment: str) -> Optional[str]:
    """Parse the Drive folder HTML and return the first file id matching a mime fragment."""
    for file_id, _name, mime_type in list_folder_items(html_content):
        if mime_type_fragment in mime_type:
            return file_id
    return None


@retry(stop=stop_after_attempt(3), wait=wait_fixed(2))
def download_outline(file_id: str, filename_prefix: str = "outline", cache_dir: str = CACHE_DIR) -> Tuple[str, str]:
    ensure_dir(cache_dir)
    download_url = f"https://drive.google.com/uc?export=download&id={file_id}"

    response = requests.get(download_url, headers=http_headers(), allow_redirects=True, timeout=60)
    response.raise_for_status()
    content = response.content

    checksum_fallback = f"{filename_prefix}_{get_file_checksum(content)}"
    filename = resolve_filename(response, checksum_fallback)

    filepath = os.path.join(cache_dir, filename)
    write_file(filepath, content)
    return filepath, filename

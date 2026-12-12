"""What the bot remembers about files between requests.

Telegram file ids are the big one: once a file has been sent, resending it by file id takes a
fraction of a second, while sending it by URL or upload takes seconds. File ids and downloaded
paths are written to disk so a restart doesn't make the next person wait; direct Drive links
expire after a few hours, so they stay in memory only.
"""

import asyncio
import json
import logging
import os
from typing import Dict, Optional

from app.utils.common import CACHE_DIR

LOGGER = logging.getLogger(__name__)


class CacheStore:
    def __init__(self, path: Optional[str] = None) -> None:
        self._path = path
        self._file_ids: Dict[str, str] = {}
        self._downloads: Dict[str, str] = {}
        self._direct_links: Dict[str, str] = {}
        self._locks: Dict[str, asyncio.Lock] = {}
        self._load()

    # Telegram file ids, keyed by what the file is: "drive:<id>", "url:<url>" or "name:<name>".
    def get_file_id(self, key: str) -> Optional[str]:
        return self._file_ids.get(key)

    def set_file_id(self, key: str, file_id: str) -> None:
        if self._file_ids.get(key) != file_id:
            self._file_ids[key] = file_id
            self._save()

    def forget_file_id(self, key: str) -> None:
        if self._file_ids.pop(key, None) is not None:
            self._save()

    # Files already downloaded to disk, keyed the same way as file ids.
    def get_download(self, key: str) -> Optional[str]:
        path = self._downloads.get(key)
        if path and os.path.exists(path):
            return path
        return None

    def set_download(self, key: str, path: str) -> None:
        if self._downloads.get(key) != path:
            self._downloads[key] = path
            self._save()

    def get_direct_link(self, url: str) -> Optional[str]:
        return self._direct_links.get(url)

    def set_direct_link(self, url: str, direct_link: str) -> None:
        self._direct_links[url] = direct_link

    def lock(self, key: str) -> asyncio.Lock:
        """One lock per file, so ten people asking for an uncached file cause one upload, not ten."""
        lock = self._locks.get(key)
        if lock is None:
            lock = self._locks[key] = asyncio.Lock()
        return lock

    def clear_all(self) -> None:
        self._file_ids.clear()
        self._downloads.clear()
        self._direct_links.clear()
        self._save()

    def _load(self) -> None:
        if not self._path or not os.path.exists(self._path):
            return
        try:
            with open(self._path, encoding="utf-8") as fh:
                data = json.load(fh)
            self._file_ids = dict(data.get("file_ids", {}))
            self._downloads = dict(data.get("downloads", {}))
        except Exception as exc:
            LOGGER.warning("Ignoring unreadable file cache %s: %s", self._path, exc)

    def _save(self) -> None:
        if not self._path:
            return
        tmp = f"{self._path}.tmp"
        try:
            os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"file_ids": self._file_ids, "downloads": self._downloads}, fh)
            os.replace(tmp, self._path)
        except OSError as exc:
            LOGGER.warning("Could not save file cache %s: %s", self._path, exc)


CACHE = CacheStore(os.path.join(CACHE_DIR, "file_ids.json"))

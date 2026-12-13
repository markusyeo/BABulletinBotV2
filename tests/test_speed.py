import asyncio
import os
from collections import OrderedDict
from types import SimpleNamespace as NS

from telegram.error import BadRequest

from app.services import drive
from app.services.cache import CacheStore
from app.services.fetch import CACHED, LINK, UPLOAD, FileSource, FileUnavailable, send_file


class Chat:
    """Stands in for Telegram: records what was sent and hands back a file id."""

    def __init__(self, reject=()):
        self.sent, self.reject = [], set(reject)

    async def send(self, document, filename):
        await asyncio.sleep(0.01)
        doc = document if isinstance(document, str) else f"upload:{filename}"
        if doc in self.reject:
            raise BadRequest("Wrong file identifier/http url specified")
        self.sent.append(doc)
        return NS(document=NS(file_id=f"tg-{len(self.sent)}"))


def _source(tmp_path, link="https://drive/direct"):
    path = tmp_path / "bulletin.pdf"
    path.write_bytes(b"%PDF")
    calls = {"link": 0, "download": 0}

    async def direct_link():
        calls["link"] += 1
        return link

    async def download():
        calls["download"] += 1
        return str(path), "bulletin.pdf"

    return FileSource("drive:abc", "Bulletin", direct_link, download), calls


def test_first_send_uses_link_then_file_id(tmp_path):
    cache, chat = CacheStore(), Chat()
    source, calls = _source(tmp_path)

    async def run():
        return [await send_file(chat.send, source, cache) for _ in range(3)]

    assert asyncio.run(run()) == [LINK, CACHED, CACHED]
    assert chat.sent == ["https://drive/direct", "tg-1", "tg-1"]
    assert calls == {"link": 1, "download": 0}


def test_rejected_link_falls_back_to_upload(tmp_path):
    cache, chat = CacheStore(), Chat(reject={"https://drive/direct"})
    source, calls = _source(tmp_path)
    assert asyncio.run(send_file(chat.send, source, cache)) == UPLOAD
    assert chat.sent == ["upload:bulletin.pdf"] and cache.get_file_id("drive:abc") == "tg-1"


def test_rejected_file_id_is_forgotten_and_resent(tmp_path):
    cache, chat = CacheStore(), Chat(reject={"stale-id"})
    cache.set_file_id("drive:abc", "stale-id")
    source, _ = _source(tmp_path)
    assert asyncio.run(send_file(chat.send, source, cache)) == LINK
    assert cache.get_file_id("drive:abc") == "tg-1"


def test_many_people_at_once_cause_one_fetch(tmp_path):
    cache, chat = CacheStore(), Chat()
    source, calls = _source(tmp_path)

    async def run():
        return await asyncio.gather(*(send_file(chat.send, source, cache) for _ in range(8)))

    results = asyncio.run(run())
    assert sorted(results) == [CACHED] * 7 + [LINK]
    assert calls["link"] == 1 and chat.sent.count("https://drive/direct") == 1


def test_nothing_to_send_raises(tmp_path):
    source = FileSource("drive:x", "Gone", None, None)
    try:
        asyncio.run(send_file(Chat().send, source, CacheStore()))
    except FileUnavailable:
        return
    raise AssertionError("expected FileUnavailable")


def test_file_ids_survive_a_restart(tmp_path):
    path = str(tmp_path / "file_ids.json")
    first = CacheStore(path)
    first.set_file_id("drive:abc", "tg-1")
    (tmp_path / "x.pdf").write_bytes(b"x")
    first.set_download("drive:abc", str(tmp_path / "x.pdf"))
    first.set_direct_link("https://view", "https://direct")

    second = CacheStore(path)
    assert second.get_file_id("drive:abc") == "tg-1"
    assert second.get_download("drive:abc") == str(tmp_path / "x.pdf")
    assert second.get_direct_link("https://view") is None  # direct links expire, so they aren't kept

    second.clear_all()
    assert CacheStore(path).get_file_id("drive:abc") is None


def test_folder_listing_is_reused_then_refreshed_in_background(monkeypatch):
    fetches = []
    clock = {"now": 1000.0}

    def fake_fetch(url=None):
        fetches.append(url)
        return f"html-{len(fetches)}"

    monkeypatch.setattr(drive, "fetch_drive_folder", fake_fetch)
    monkeypatch.setattr(drive, "_now", lambda: clock["now"])
    drive.clear_folder_cache()

    async def run():
        first = await drive.get_drive_folder("https://folder")
        again = await drive.get_drive_folder("https://folder")      # fresh: no fetch
        clock["now"] += drive.FOLDER_FRESH_SECONDS + 1
        stale = await drive.get_drive_folder("https://folder")      # stale: served now, refreshed behind
        await asyncio.sleep(0.05)
        refreshed = await drive.get_drive_folder("https://folder")
        clock["now"] += drive.FOLDER_STALE_SECONDS + 1
        expired = await drive.get_drive_folder("https://folder")    # too old: waits for a new copy
        return first, again, stale, refreshed, expired

    assert asyncio.run(run()) == ("html-1", "html-1", "html-1", "html-2", "html-3")
    assert len(fetches) == 3
    drive.clear_folder_cache()


def test_unrelated_error_keeps_the_saved_file_id(tmp_path):
    cache = CacheStore()
    cache.set_file_id("drive:abc", "good-id")
    source, calls = _source(tmp_path)

    async def send(document, filename):
        raise BadRequest("Message to be replied not found")

    try:
        asyncio.run(send_file(send, source, cache))
    except BadRequest:
        pass
    assert cache.get_file_id("drive:abc") == "good-id" and calls["link"] == 0


def test_same_book_requested_twice_at_once_converts_once(tmp_path, bulletin_pdf, monkeypatch):
    import threading
    from app.services.ebook import DEVICES, convert

    converted = []
    real_read = convert.read_pdf
    monkeypatch.setattr(convert, "read_pdf", lambda *a: converted.append(1) or real_read(*a))
    monkeypatch.setattr(convert, "_readings", OrderedDict())
    device = next(iter(DEVICES.values()))
    results = []
    threads = [threading.Thread(target=lambda: results.append(
        convert.convert_to_ebook(bulletin_pdf, device, "kepub", "x", cache_dir=str(tmp_path / "out"))))
        for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(converted) == 1 and results[0].path == results[1].path
    assert not [p for p in (tmp_path / "out").iterdir() if p.name.endswith(".part")]


def test_formats_and_devices_with_the_same_screen_share_one_reading(tmp_path, bulletin_pdf, monkeypatch):
    from app.services.ebook import convert, get_device

    reads = []
    real_read = convert.read_pdf
    monkeypatch.setattr(convert, "read_pdf", lambda path, device, title: reads.append(device.key) or real_read(path, device, title))
    monkeypatch.setattr(convert, "_readings", OrderedDict())
    for device, fmt in [("clara-bw", "epub"), ("clara-bw", "kepub"), ("kindle", "epub"), ("clara-colour", "kepub")]:
        convert.convert_to_ebook(bulletin_pdf, get_device(device), fmt, "x", cache_dir=str(tmp_path))
    # Kindle has Clara BW's screen; Clara Colour's images are rendered in colour, so it reads again.
    assert reads == ["clara-bw", "clara-colour"]


def test_drive_files_with_the_same_name_do_not_overwrite_each_other(tmp_path, monkeypatch):
    import app.services.fetch as fetch_module

    monkeypatch.setattr(fetch_module, "CACHE_DIR", str(tmp_path))

    def fake_download(file_id, filename_prefix, cache_dir):
        os.makedirs(cache_dir, exist_ok=True)
        path = os.path.join(cache_dir, "Sermon Outline.docx")  # both gatherings use this name
        with open(path, "w") as fh:
            fh.write(file_id)
        return path, "Sermon Outline.docx"

    monkeypatch.setattr(fetch_module, "download_outline", fake_download)
    cache = CacheStore(str(tmp_path / "ids.json"))
    first, _ = asyncio.run(fetch_module.download_drive_file("morning", "outline", cache))
    second, _ = asyncio.run(fetch_module.download_drive_file("afternoon", "outline", cache))
    assert open(first).read() == "morning" and open(second).read() == "afternoon"


def test_a_stale_ebook_file_id_is_replaced_by_a_fresh_upload(tmp_path):
    from app.ebook_flow import ebook_file_source
    from app.services.ebook import ConvertedBook

    path = tmp_path / "book.kepub.epub"
    path.write_bytes(b"book")
    book = ConvertedBook(path=str(path), filename="Bulletin.kepub.epub", cache_key="abc-clara-bw-kepub")
    cache = CacheStore(str(tmp_path / "ids.json"))
    cache.set_file_id("name:abc-clara-bw-kepub", "expired-id")
    sent = []

    async def send(document, filename):
        if document == "expired-id":
            raise BadRequest("Wrong file identifier/http url specified")
        sent.append(filename)
        return NS(document=NS(file_id="new-id"))

    assert asyncio.run(send_file(send, ebook_file_source(book, "Bulletin"), cache)) == UPLOAD
    assert sent == ["Bulletin.kepub.epub"] and cache.get_file_id("name:abc-clara-bw-kepub") == "new-id"


def test_warm_up_converts_for_the_devices_used_recently(tmp_path):
    import time

    from app.warm import recent_ebook_formats

    for name, age_days in (("a1b2c3-clara-bw-kepub.kepub.epub", 3), ("d4e5f6-phone-epub.epub", 10),
                           ("0a0b0c-libra-colour-epub.epub", 90), ("notes.txt", 1), ("x-unknown-epub.epub", 1)):
        path = tmp_path / name
        path.write_bytes(b"")
        stamp = time.time() - age_days * 86400
        os.utime(path, (stamp, stamp))
    assert recent_ebook_formats(str(tmp_path)) == [("clara-bw", "kepub"), ("phone", "epub")]

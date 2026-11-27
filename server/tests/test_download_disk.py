"""Browser downloads and the disk (owner Q-B2, 2026-11-22): no size limit, but a download that would leave the disk with less than the
upload margin (DISK_KEEP_FREE_BYTES) free is stopped - only that one, checked while it runs; the browser deletes its partial file, and
the tab's next reading carries the words for the user in their language."""

import asyncio
import json
from pathlib import Path

from assistant import i18n
from assistant.hosting.capacity import DISK_KEEP_FREE_BYTES
from assistant.tools.browser import BrowserSession
from assistant.tools.downloads import DISK_STOP_TEXT, DownloadArea

MB = 1024**2


class Disk:
    """The free bytes the download area sees; a test moves it."""
    def __init__(self, free):
        self.free = free

    def __call__(self):
        return self.free


def test_a_download_stops_when_the_disk_falls_below_the_margin_mid_download(tmp_path):
    disk = Disk(DISK_KEEP_FREE_BYTES + 500 * MB)
    area = DownloadArea(tmp_path, free_bytes=disk)
    d = area.begin("task:w1", {"guid": "g-11111111", "url": "https://x.example/a.zip", "suggestedFilename": "a.zip"})
    assert d.state == "in_progress"
    assert area.progress({"guid": "g-11111111", "state": "inProgress", "receivedBytes": 10 * MB, "totalBytes": 0}) is None
    disk.free = DISK_KEEP_FREE_BYTES - 1                                       # something else filled the disk meanwhile
    tok = i18n.use("ko")
    try:
        got = area.progress({"guid": "g-11111111", "state": "inProgress", "receivedBytes": 20 * MB, "totalBytes": 0})
    finally:
        i18n.reset(tok)
    assert got is d and d.state == "canceled" and d.disk_full and "디스크" in d.reason and "a.zip" in d.reason


def test_a_download_whose_size_would_leave_too_little_free_stops_before_it_fills_the_disk(tmp_path):
    disk = Disk(DISK_KEEP_FREE_BYTES + 100 * MB)
    area = DownloadArea(tmp_path, free_bytes=disk)
    area.begin("owner", {"guid": "g-22222222", "url": "https://x.example/b.zip", "suggestedFilename": "b.zip"})
    assert area.progress({"guid": "g-22222222", "state": "inProgress", "receivedBytes": 50 * MB, "totalBytes": 140 * MB}) is None  # 90 MB to go
    assert area.progress({"guid": "g-22222222", "state": "inProgress", "receivedBytes": 50 * MB, "totalBytes": 160 * MB}).disk_full
    assert area.progress({"guid": "g-22222222", "state": "inProgress", "receivedBytes": 60 * MB, "totalBytes": 160 * MB}) is None  # stopped once


def test_a_download_does_not_start_on_a_disk_that_is_already_too_full(tmp_path):
    area = DownloadArea(tmp_path, free_bytes=Disk(DISK_KEEP_FREE_BYTES - 1))
    d = area.begin("owner", {"guid": "g-33333333", "url": "https://x.example/c.zip", "suggestedFilename": "c.zip"})
    assert d.state == "canceled" and d.disk_full


def test_an_unknown_free_space_never_stops_a_download(tmp_path):
    area = DownloadArea(tmp_path, free_bytes=Disk(None))
    area.begin("owner", {"guid": "g-44444444", "url": "https://x.example/d.zip", "suggestedFilename": "d.zip"})
    assert area.progress({"guid": "g-44444444", "state": "inProgress", "receivedBytes": 3 * 1024 * MB, "totalBytes": 0}) is None


async def test_only_the_download_that_hit_the_full_disk_stops_its_partial_file_goes_and_the_tab_is_told(tmp_path):
    disk = Disk(DISK_KEEP_FREE_BYTES + 500 * MB)
    s = BrowserSession(connect=None)
    s.downloads = DownloadArea(tmp_path, free_bytes=disk)
    sent = []

    class BCdp:   # the browser: a cancelled download's partial file is deleted (Chrome does this, brief step 3 check)
        async def send(self, m, p=None):
            sent.append((m, p))
            if m == "Browser.cancelDownload":
                (tmp_path / f"{p['guid']}.crdownload").unlink(missing_ok=True)

    s._dl_cdp = BCdp()
    s._targets = {"task:w1": ("FRAME1", "CTX"), "owner": ("FRAME0", "CTX")}
    for guid, frame, name in (("g-11111111", "FRAME1", "a.zip"), ("g-22222222", "FRAME0", "b.zip")):
        s._download_began({"guid": guid, "frameId": frame, "url": f"https://x.example/{name}", "suggestedFilename": name})
        (tmp_path / f"{guid}.crdownload").write_bytes(b"x" * 10)
    disk.free = DISK_KEEP_FREE_BYTES - 1
    tok = i18n.use("ko")
    try:
        s._download_moved({"guid": "g-11111111", "state": "inProgress", "receivedBytes": 30 * MB, "totalBytes": 0})
    finally:
        i18n.reset(tok)
    await asyncio.sleep(0)
    disk.free = DISK_KEEP_FREE_BYTES + 400 * MB                                 # the stopped download's space came back
    s._download_moved({"guid": "g-22222222", "state": "inProgress", "receivedBytes": 5 * MB, "totalBytes": 0})
    s._download_moved({"guid": "g-22222222", "state": "completed", "receivedBytes": 6 * MB, "totalBytes": 6 * MB})
    await asyncio.sleep(0)
    assert sent == [("Browser.cancelDownload", {"guid": "g-11111111"})]
    assert not (tmp_path / "g-11111111.crdownload").exists() and (tmp_path / "g-22222222.crdownload").exists()
    assert [r["state"] for r in s.downloads.list("task:w1")] == ["canceled"]
    assert [r["state"] for r in s.downloads.list("owner")] == ["completed"]
    note = " ".join(s._notes.get("task:w1", []))
    assert "disk was almost full" in note and "Tell the user in these words" in note and "디스크" in note
    assert s._notes.get("owner") is None


def test_the_download_disk_text_is_translated_in_every_language():
    folder = Path(i18n.__file__).parent / "locales"
    langs = sorted(p.stem for p in folder.glob("*.json"))
    assert len(langs) == 19
    for lang in langs:
        got = json.loads((folder / f"{lang}.json").read_text(encoding="utf-8")).get(DISK_STOP_TEXT, "")
        assert got and got != DISK_STOP_TEXT and "{name}" in got, lang


# ---- follow-ups (Kelo Bot review 11-22): a running download's known size stays its own; a cancel the browser did not take is sent again --
def test_a_later_download_of_known_size_counts_what_an_earlier_one_still_has_to_write(tmp_path):
    area = DownloadArea(tmp_path, free_bytes=Disk(DISK_KEEP_FREE_BYTES + 300 * MB))
    a = area.begin("owner", {"guid": "g-55555555", "url": "https://x.example/a.zip", "suggestedFilename": "a.zip"})
    assert area.progress({"guid": "g-55555555", "state": "inProgress", "receivedBytes": 0, "totalBytes": 200 * MB}) is None
    b = area.begin("task:w1", {"guid": "g-66666666", "url": "https://x.example/b.zip", "suggestedFilename": "b.zip"})
    got = area.progress({"guid": "g-66666666", "state": "inProgress", "receivedBytes": 0, "totalBytes": 200 * MB})
    assert got is b and b.state == "canceled" and b.disk_full        # 200 + 200 MB still to write, 300 MB above the margin
    assert area.progress({"guid": "g-55555555", "state": "inProgress", "receivedBytes": 50 * MB, "totalBytes": 200 * MB}) is None
    assert a.state == "in_progress"                                   # the earlier download goes on


def test_a_later_download_never_stops_an_earlier_one_and_a_finished_one_holds_nothing(tmp_path):
    area = DownloadArea(tmp_path, free_bytes=Disk(DISK_KEEP_FREE_BYTES + 300 * MB))
    area.begin("owner", {"guid": "g-55555555", "url": "https://x.example/a.zip", "suggestedFilename": "a.zip"})
    assert area.progress({"guid": "g-55555555", "state": "inProgress", "receivedBytes": 0, "totalBytes": 200 * MB}) is None
    area.begin("owner", {"guid": "g-66666666", "url": "https://x.example/b.zip", "suggestedFilename": "b.zip"})
    assert area.progress({"guid": "g-66666666", "state": "inProgress", "receivedBytes": 0, "totalBytes": 100 * MB}) is None  # fits after a
    assert area.progress({"guid": "g-55555555", "state": "inProgress", "receivedBytes": 10 * MB, "totalBytes": 200 * MB}) is None
    assert area.progress({"guid": "g-55555555", "state": "completed", "receivedBytes": 200 * MB, "totalBytes": 200 * MB}) is None
    area.begin("owner", {"guid": "g-77777777", "url": "https://x.example/c.zip", "suggestedFilename": "c.zip"})
    assert area.progress({"guid": "g-77777777", "state": "inProgress", "receivedBytes": 0, "totalBytes": 150 * MB}) is None  # a is done


async def test_a_cancel_the_browser_did_not_take_is_sent_again_on_its_next_progress_event(tmp_path):
    disk = Disk(DISK_KEEP_FREE_BYTES + 500 * MB)
    s = BrowserSession(connect=None)
    s.downloads = DownloadArea(tmp_path, free_bytes=disk)
    sent, fails = [], [True]

    class BCdp:   # the browser: the first cancel fails (a busy or briefly lost DevTools session), the next one is taken
        async def send(self, m, p=None):
            sent.append((m, p))
            if m == "Browser.cancelDownload" and fails and fails.pop(0):
                raise RuntimeError("Browser.cancelDownload failed")

    s._dl_cdp = BCdp()
    s._targets = {"owner": ("FRAME0", "CTX")}
    s._download_began({"guid": "g-88888888", "frameId": "FRAME0", "url": "https://x.example/big.zip", "suggestedFilename": "big.zip"})
    disk.free = DISK_KEEP_FREE_BYTES - 1
    s._download_moved({"guid": "g-88888888", "state": "inProgress", "receivedBytes": 10 * MB, "totalBytes": 0})
    await asyncio.sleep(0)                                                       # that cancel failed
    s._download_moved({"guid": "g-88888888", "state": "inProgress", "receivedBytes": 20 * MB, "totalBytes": 0})   # still writing
    await asyncio.sleep(0)
    s._download_moved({"guid": "g-88888888", "state": "inProgress", "receivedBytes": 21 * MB, "totalBytes": 0})   # late, cancel taken
    s._download_moved({"guid": "g-88888888", "state": "canceled", "receivedBytes": 21 * MB, "totalBytes": 0})
    await asyncio.sleep(0)
    assert sent == [("Browser.cancelDownload", {"guid": "g-88888888"})] * 2
    assert len(s._notes.get("owner", [])) == 1                                   # the tab is told once
    assert [r["state"] for r in s.downloads.list("owner")] == ["canceled"]

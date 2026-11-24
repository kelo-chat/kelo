"""The user's library of results ("Results" in the app): files the agent made for them, kept in `files/` of the agent's home.

- Files arrive from the work room (workroom_run copies what the code wrote to $OUT_DIR) and are never overwritten: a second
  `report.xlsx` becomes `report-1.xlsx`.
- Deleting moves a file to `.trash/` (hidden from the agent), where it is kept TRASH_DAYS days and can be restored; a daily job
  purges what is older.
- A share link makes one file downloadable by anyone with the link for SHARE_HOURS hours. Each link is made on purpose (the user in
  the app, or an approval card for the agent each time; never remembered), can be revoked, and dies with the file.
Everything counts toward the assistant's storage cap (quota.py).
A save writes a hidden `.<name>.part` file next to its target and renames it when whole. The saves in progress are known to this
process (CLAIMS): two at once never take the same name and together never pass the storage cap or the free-disk margin. A part file
no save holds (the server stopped in the middle of a copy) is removed when the server starts and by the daily clean-up.
"""

from __future__ import annotations

import errno
import json
import mimetypes
import re
import secrets
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from .home import TRASH, TRASH_DAYS, Home, HomeError

DIR = "files"
SHARES = ".shares.json"
ORIGINS = ".origins.json"   # library file -> the connector it was saved from (connector_data.py); the trash entry keeps it while trashed
SHARE_HOURS = 48
NAME = re.compile(r"[^A-Za-z0-9._\-가-힣 ()]+")
KINDS = {"document": {".pdf", ".docx", ".doc", ".odt", ".rtf", ".txt", ".md", ".html", ".pptx", ".odp", ".epub"},
         "spreadsheet": {".xlsx", ".xls", ".ods", ".csv", ".tsv"},
         "image": {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".bmp", ".tif", ".tiff", ".heic"},
         "audio": {".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac", ".opus"},
         "video": {".mp4", ".mov", ".webm", ".mkv", ".avi", ".gif"},
         "data": {".json", ".jsonl", ".xml", ".yaml", ".yml", ".parquet", ".sqlite", ".db"},
         "archive": {".zip", ".tar", ".gz", ".tgz", ".7z"}}
TEXT_SUFFIXES = {".txt", ".md", ".csv", ".tsv", ".json", ".jsonl", ".xml", ".yaml", ".yml", ".html", ".svg", ".log", ".py", ".js", ".sh"}
DISK_FULL = {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}   # the disk (or the user's disk quota) filled while writing


class LibraryFileError(HomeError):
    """A missing or refused library file. The message is safe to show."""


class LibraryClaims:
    """The library saves in progress in this server process: for each one its hidden part file, its target and its size. One per
    process (CLAIMS), shared by every Deliverables: the server is the only process that writes files/ (only it mounts its state).
    Read and change it under `lock`."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self._live: dict[Path, tuple[Path, int]] = {}    # part file -> (target, bytes claimed)

    def add(self, tmp: Path, target: Path, size: int) -> None:
        self._live[tmp] = (target, size)

    def remove(self, tmp: Path) -> None:
        self._live.pop(tmp, None)

    def has(self, tmp: Path) -> bool:
        return tmp in self._live

    def holds(self, target: Path) -> bool:
        return any(t == target for t, _ in self._live.values())

    def outstanding(self) -> int:
        """Bytes the saves in progress have still to write: what each claimed minus what its part file already holds."""
        left = 0
        for tmp, (_, size) in self._live.items():
            try:
                written = tmp.stat().st_size
            except OSError:
                written = 0
            left += max(0, size - written)
        return left


CLAIMS = LibraryClaims()


def clean_name(name: str) -> str:
    base = NAME.sub("_", Path(str(name).replace("\\", "/")).name).strip(" .")
    return base[:120] or "file"


def kind_of(name: str) -> str:
    suf = Path(name).suffix.lower()
    return next((k for k, s in KINDS.items() if suf in s), "other")


def type_of(name: str) -> str:
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


class Deliverables:
    def __init__(self, home: Home, clock: Any = time.time):
        self.home, self.clock = home, clock
        self.dir = home.root / DIR
        self.trash_dir = home.root / TRASH

    # ------------------------------------------------------------------ files
    def _file(self, name: str) -> Path:
        base = Path(str(name).replace("\\", "/")).name
        p = self.dir / base
        if not base or base.startswith(".") or not p.is_file() or p.is_symlink():
            raise LibraryFileError(f"no file named {base!r} in your library")
        return p

    def path(self, name: str) -> Path:
        return self._file(name)

    def _reserve(self, base: str, size: int) -> tuple[Path, Path]:
        """Room for `size` more bytes (on top of what other saves in progress still have to write), a free name in files/ and its
        hidden .part file, all in one step under CLAIMS.lock: two saves at the same time (one of them a long copy in a thread) never
        pick the same name and never pass the storage cap or the free disk together. Returns (target, part file); end it with
        _keep() or _drop(). Raises HomeFull."""
        with CLAIMS.lock:
            held = CLAIMS.outstanding()
            if held and self.home.quota:
                self.home.quota.invalidate()      # what the other saves already wrote is counted from the disk; `held` is the rest
            self.home.room_for(size, held=held)
            self.dir.mkdir(exist_ok=True, mode=0o700)
            n = 0
            while True:
                target = self.dir / (base if n == 0 else f"{Path(base).stem}-{n}{Path(base).suffix}")
                n += 1
                tmp = target.with_name("." + target.name + ".part")
                if target.exists() or CLAIMS.holds(target):
                    continue
                try:
                    with tmp.open("xb"):
                        pass
                except FileExistsError:
                    continue
                CLAIMS.add(tmp, target, size)
                return target, tmp

    def _keep(self, tmp: Path, target: Path, origin: str) -> str:
        with CLAIMS.lock:                         # the rename and the end of the claim together: no other save sees the name free between
            try:
                tmp.replace(target)
            except BaseException:
                tmp.unlink(missing_ok=True)       # the save failed: nothing of it stays, and its room is free again
                raise
            finally:
                CLAIMS.remove(tmp)
        if origin:
            self.note_origin(target.name, origin)
        if self.home.quota:
            self.home.quota.wrote()
        return target.name

    def _drop(self, tmp: Path) -> None:
        with CLAIMS.lock:
            tmp.unlink(missing_ok=True)
            CLAIMS.remove(tmp)

    def drop_leftovers(self) -> int:
        """Remove part files no save in this process holds: a copy the server did not live through (it stopped or was killed in the
        middle). They are hidden from the list but count toward the storage cap. Returns how many went."""
        if not self.dir.is_dir():
            return 0
        n = 0
        with CLAIMS.lock:
            for p in self.dir.iterdir():
                if p.name.startswith(".") and p.name.endswith(".part") and p.is_file() and not p.is_symlink() and not CLAIMS.has(p):
                    p.unlink(missing_ok=True)
                    n += 1
        if n and self.home.quota:
            self.home.quota.wrote()
        return n

    def save(self, name: str, data: bytes, origin: str = "") -> str:
        """Keep one result. Returns the name it was kept under (never replaces an earlier file). `origin`: the connector it came from."""
        base = clean_name(name)
        if not data:
            raise LibraryFileError("empty file")
        target, tmp = self._reserve(base, len(data))
        try:
            tmp.write_bytes(data)
        except BaseException:
            self._drop(tmp)
            raise
        return self._keep(tmp, target, origin)

    def save_from(self, name: str, source: Path, origin: str = "") -> str:
        """Keep one result that is already a file on this machine (a finished browser download): copied on disk, never read into memory
        whole. Same naming, storage cap and free-disk check as save(); its size stays claimed until the copy ends. Takes as long as the
        copy: async callers run it in a thread. Raises LibraryFileError (empty), HomeFull (no room before the copy, or the disk filled
        during it) and FileNotFoundError (the source is gone; the caller says what was lost). Returns the name it was kept under."""
        base = clean_name(name)
        size = source.stat().st_size
        if not size:
            raise LibraryFileError("empty file")
        target, tmp = self._reserve(base, size)
        try:
            shutil.copyfile(source, tmp)
        except BaseException as e:
            self._drop(tmp)
            if isinstance(e, OSError) and e.errno in DISK_FULL:
                raise self.home.disk_full(size) from None
            raise
        return self._keep(tmp, target, origin)

    def origins(self) -> dict[str, str]:
        """{library file name: connector id} for the files that were saved from a connector (only those; others are not listed)."""
        try:
            raw = json.loads((self.home.root / ORIGINS).read_text(encoding="utf-8"))
            return {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, str) and v}
        except (OSError, ValueError, AttributeError):
            return {}

    def note_origin(self, name: str, connector: str) -> None:
        origins = self.origins()
        origins[Path(str(name)).name] = str(connector)
        self._save_origins(origins)

    def _save_origins(self, origins: dict[str, str]) -> None:
        tmp = self.home.root / (ORIGINS + ".tmp")
        tmp.write_text(json.dumps(origins), encoding="utf-8")
        tmp.replace(self.home.root / ORIGINS)

    def list(self) -> list[dict[str, Any]]:
        """Newest first: {"name", "path", "bytes", "type", "kind", "created", "shared_until"}."""
        if not self.dir.is_dir():
            return []
        shares = self._shares()
        now = self.clock()
        out = []
        for p in self.dir.iterdir():
            if not p.is_file() or p.is_symlink() or p.name.startswith("."):
                continue
            st = p.stat()
            until = max((s["expires_at"] for s in shares.values() if s["name"] == p.name and s["expires_at"] > now), default=None)
            out.append({"name": p.name, "path": f"{DIR}/{p.name}", "bytes": st.st_size, "type": type_of(p.name), "kind": kind_of(p.name),
                        "created": st.st_mtime, "shared_until": until})
        return sorted(out, key=lambda r: (-r["created"], r["name"]))

    def read_text(self, name: str, limit: int = 12_000) -> str:
        p = self._file(name)
        if p.suffix.lower() not in TEXT_SUFFIXES:
            raise LibraryFileError(f"{p.name} is not a text file; describe it from what the code printed, or open it in the work room")
        data = p.read_bytes()
        text = data[:limit].decode("utf-8", "replace")
        return text + (f"\n[showing the first {limit} bytes of {len(data)}]" if len(data) > limit else "")

    # ------------------------------------------------------------------ trash
    def _trash_index(self) -> list[dict[str, Any]]:
        try:
            rows = json.loads((self.trash_dir / "index.json").read_text(encoding="utf-8"))
            return [r for r in rows if isinstance(r, dict) and r.get("id") and r.get("name")]
        except (OSError, ValueError):
            return []

    def _save_trash_index(self, rows: list[dict[str, Any]]) -> None:
        self.trash_dir.mkdir(exist_ok=True, mode=0o700)
        tmp = self.trash_dir / "index.json.tmp"
        tmp.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.trash_dir / "index.json")

    def trash(self, name: str) -> dict[str, Any]:
        """Move a file to the trash (its share links stop working). Returns its trash entry."""
        p = self._file(name)
        rows = self._trash_index()
        entry = {"id": secrets.token_hex(6), "name": p.name, "bytes": p.stat().st_size, "deleted_at": self.clock()}
        origin = self.origins()
        if p.name in origin:
            entry["origin"] = origin.pop(p.name)   # kept with the trash entry, so a restore brings it back as the connector's
            self._save_origins(origin)
        self.trash_dir.mkdir(exist_ok=True, mode=0o700)
        p.replace(self.trash_dir / f"{entry['id']}-{p.name}")
        self._save_trash_index([*rows, entry])
        self.unshare(p.name)
        return {**entry, "purge_at": entry["deleted_at"] + TRASH_DAYS * 86400}

    def trashed(self) -> list[dict[str, Any]]:
        return sorted(({**{k: v for k, v in r.items() if k != "origin"}, "purge_at": r["deleted_at"] + TRASH_DAYS * 86400}
                        for r in self._trash_index() if (self.trash_dir / f"{r['id']}-{r['name']}").is_file()), key=lambda r: -r["deleted_at"])

    def restore(self, name: str) -> str:
        """Bring back the most recently deleted file of that name (or trash id). Returns the name it is kept under now."""
        rows = self._trash_index()
        pick = next((r for r in sorted(rows, key=lambda r: -r["deleted_at"]) if r["id"] == name or r["name"] == name), None)
        src = self.trash_dir / f"{pick['id']}-{pick['name']}" if pick else None
        if not pick or not src.is_file():
            raise LibraryFileError(f"nothing named {name!r} in the trash")
        self.dir.mkdir(exist_ok=True, mode=0o700)
        with CLAIMS.lock:                         # a save in progress keeps its name; nothing is replaced
            target, n = self.dir / pick["name"], 1
            while target.exists() or CLAIMS.holds(target):
                target = self.dir / f"{Path(pick['name']).stem}-{n}{Path(pick['name']).suffix}"
                n += 1
            src.replace(target)
        self._save_trash_index([r for r in rows if r["id"] != pick["id"]])
        if pick.get("origin"):
            self.note_origin(target.name, pick["origin"])
        return target.name

    def forget_trashed(self, ids: set[str]) -> None:
        """Drop these trash entries from the index (their files were removed for good by storage_cleanup.py)."""
        rows = self._trash_index()
        keep = [r for r in rows if r["id"] not in ids]
        if len(keep) != len(rows):
            self._save_trash_index(keep)

    def purge(self) -> int:
        """Delete trash older than TRASH_DAYS (the daily job). Returns how many files went."""
        now, rows, keep, n = self.clock(), self._trash_index(), [], 0
        for r in rows:
            blob = self.trash_dir / f"{r['id']}-{r['name']}"
            if now - float(r.get("deleted_at") or 0) >= TRASH_DAYS * 86400:
                blob.unlink(missing_ok=True)
                n += 1
            elif blob.is_file():
                keep.append(r)
        if self.trash_dir.is_dir():
            known = {f"{r['id']}-{r['name']}" for r in keep} | {"index.json"}
            for p in self.trash_dir.iterdir():   # a file left behind by a crash between the move and the index write
                if p.is_file() and p.name not in known and now - p.stat().st_mtime >= TRASH_DAYS * 86400:
                    p.unlink(missing_ok=True)
        if n or len(keep) != len(rows):
            self._save_trash_index(keep)
        self._save_shares({t: s for t, s in self._shares().items() if s["expires_at"] > now})   # expired links are forgotten too
        self.drop_leftovers()                     # part files of copies the server did not live through
        if n and self.home.quota:
            self.home.quota.wrote()
        return n

    # ------------------------------------------------------------------ share links
    def _shares(self) -> dict[str, dict[str, Any]]:
        try:
            raw = json.loads((self.home.root / SHARES).read_text(encoding="utf-8"))
            return {t: s for t, s in raw.items() if isinstance(s, dict) and "name" in s and "expires_at" in s}
        except (OSError, ValueError, AttributeError):
            return {}

    def _save_shares(self, shares: dict[str, dict[str, Any]]) -> None:
        tmp = self.home.root / (SHARES + ".tmp")
        tmp.write_text(json.dumps(shares), encoding="utf-8")
        tmp.replace(self.home.root / SHARES)

    def share(self, name: str, hours: float = SHARE_HOURS) -> dict[str, Any]:
        """A new link for one file: {"token", "name", "created_at", "expires_at"}. Valid `hours` (at most SHARE_HOURS)."""
        p = self._file(name)
        now = self.clock()
        shares = {t: s for t, s in self._shares().items() if s["expires_at"] > now}
        token = secrets.token_urlsafe(32)
        shares[token] = {"name": p.name, "created_at": now, "expires_at": now + min(float(hours), SHARE_HOURS) * 3600}
        self._save_shares(shares)
        return {"token": token, **shares[token]}

    def unshare(self, name: str) -> int:
        """Revoke every link to a file. Returns how many there were."""
        shares = self._shares()
        left = {t: s for t, s in shares.items() if s["name"] != Path(str(name)).name}
        if len(left) != len(shares):
            self._save_shares(left)
        return len(shares) - len(left)

    def shared(self, token: str) -> Path | None:
        """The file a link opens, or None (unknown, revoked, expired, or the file is gone)."""
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{20,100}", token):
            return None
        for t, s in self._shares().items():
            if secrets.compare_digest(t, token):
                if s["expires_at"] <= self.clock():
                    return None
                try:
                    return self._file(s["name"])
                except LibraryFileError:
                    return None
        return None

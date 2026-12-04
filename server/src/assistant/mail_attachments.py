"""Files that go with an email (card p-chat-output-cap-loop, part C): the model names a file by its path under uploads/ or files/ (as
list_files shows it) and the SERVER reads the bytes at send time. A file never passes through the model's output, so a long document is no
longer typed into the body (where the output limit cut it).

`MailFiles(home, files)` resolves a path to the one real file: exactly uploads/<name> or files/<name> (one name, no folders, no `..`, no
absolute path, no hidden file), a regular file (never a symlink) of the owner's own uploads or library. Anything else is refused with the
reason. `describe` gives the card its names and sizes; `digests` gives the frozen send and the done_once fingerprint the content hash, so a
file that changed after the card was approved asks again. The sizes are the provider's to refuse (SMTP, Graph): no number of ours."""

from __future__ import annotations

import hashlib
import mimetypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .i18n import t

HASH_CHUNK = 1 << 20


class AttachmentError(ValueError):
    """The reason a path cannot be attached: shown to the model as it is."""


@dataclass(frozen=True)
class Blob:
    """One attached file as it was read, ONCE, when the send was frozen: exactly these bytes go out."""
    name: str
    content_type: str
    data: bytes
    sha256: str


@dataclass(frozen=True)
class Attachment:
    shown: str      # the path as the model named it (uploads/x.pdf)
    name: str       # the file name the mail carries
    path: Path
    size: int

    @property
    def content_type(self) -> tuple[str, str]:
        guess = mimetypes.guess_type(self.name)[0] or "application/octet-stream"
        main, _, sub = guess.partition("/")
        return main, sub or "octet-stream"

    def sha256(self) -> str:
        h = hashlib.sha256()
        with self.path.open("rb") as f:
            while chunk := f.read(HASH_CHUNK):
                h.update(chunk)
        return h.hexdigest()


def human_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


KEEP_CALLS = 20   # sends whose frozen files are held at once (a card nobody answered is dropped when newer ones come)


class MailFiles:
    def __init__(self, home: Any, files: Any) -> None:
        self.home, self.files = home, files   # home.upload_path (uploads/), files.path (the library)
        self.kept: dict[str, list[Blob]] = {}   # tool call id -> the files as they were when the send was last frozen
        self.missing: dict[str, list[str]] = {}   # tool call id -> the names of the files that were gone when it was last frozen

    def resolve(self, raw: Any) -> Attachment:
        shown = str(raw or "").strip().replace("\\", "/")
        folder, _, name = shown.partition("/")
        if folder not in ("uploads", "files") or not name or "/" in name or name.startswith(".") or ".." in shown.split("/"):
            raise AttachmentError(f"{shown or '(empty)'!r}: only a file of the user's uploads or library can be attached, by its path "
                                  "uploads/<name> or files/<name> as list_files shows it")
        try:
            if folder == "uploads":
                if self.home is None:
                    raise AttachmentError(f"{shown!r}: this server has no uploads")
                real = self.home.upload_path(name)
            else:
                if self.files is None:
                    raise AttachmentError(f"{shown!r}: this server has no library")
                real = self.files.path(name)
            if real.is_symlink() or not real.is_file():
                raise AttachmentError(f"{shown!r} is not a regular file of the user's own")
            size = real.stat().st_size
        except AttachmentError:
            raise
        except Exception as e:  # noqa: BLE001 - HomeError, LibraryFileError, OSError: the reason as it is
            raise AttachmentError(f"{shown!r}: {e}") from e
        return Attachment(shown, real.name, real, size)

    def resolve_all(self, raw: Any) -> list[Attachment]:
        if raw is None or raw == []:
            return []
        if not isinstance(raw, list):
            raise AttachmentError("attachments must be a list of paths (uploads/<name> or files/<name>)")
        out: list[Attachment] = []
        for item in raw:
            a = self.resolve(item)
            if all(a.path != b.path for b in out):
                out.append(a)
        return out

    def check(self, raw: Any) -> str | None:
        """The refusal for the model, or None when every path can be attached."""
        try:
            self.resolve_all(raw)
        except AttachmentError as e:
            return str(e)
        return None

    def describe(self, raw: Any) -> str:
        """For the card: each file's name and size, one line (names and sizes, never a path of the server). A file that is no longer there
        is named as gone, never left out."""
        out: list[str] = []
        seen: set[str] = set()
        for item in raw if isinstance(raw, list) else []:
            shown = _shown(item)
            if shown in seen:
                continue
            seen.add(shown)
            try:
                a = self.resolve(item)
                out.append(f"{a.name} ({human_size(a.size)})")
            except AttachmentError:
                out.append(f"{shown.rsplit('/', 1)[-1]} ({t('no longer there')})")
        return ", ".join(out)

    def read_all(self, raw: Any) -> list[Blob]:
        """Every attached file read ONCE (here, and in a thread when the caller is async): name, type, bytes and their hash. A path that
        cannot be read now leaves no entry (`read_each` says which)."""
        return self.read_each(raw)[0]

    def read_each(self, raw: Any) -> tuple[list[Blob], list[str]]:
        """(the files read, the names of the files that are gone): every path asked for is in one of the two lists."""
        out: list[Blob] = []
        gone: list[str] = []
        seen: set[str] = set()
        for item in raw if isinstance(raw, list) else []:
            shown = _shown(item)
            if shown in seen:
                continue
            seen.add(shown)
            try:
                a = self.resolve(item)
                data = a.path.read_bytes()
            except (AttachmentError, OSError):
                gone.append(shown.rsplit("/", 1)[-1] or shown)
                continue
            main, sub = a.content_type
            out.append(Blob(a.name, f"{main}/{sub}", data, hashlib.sha256(data).hexdigest()))
        return out, gone

    def digests(self, raw: Any, keep: bool = False) -> list[tuple[str, str]]:
        """The frozen send's attachments: (file name, sha256 of its bytes now), sorted. With `keep` the bytes read here are held for this
        tool call: the sender uses exactly them (not a second read), so a file swapped after the hash check is never sent. A path that
        cannot be resolved leaves no entry: a file that vanished after the card changes the digest and asks again."""
        blobs, gone = self.read_each(raw)
        if keep:
            call = _call_id()
            if call:
                if len(self.kept) >= KEEP_CALLS and call not in self.kept:
                    self.kept.pop(next(iter(self.kept)), None)
                self.kept[call] = blobs
                self.missing[call] = gone
        return sorted([(b.name, b.sha256) for b in blobs] + [(name, "gone") for name in gone])   # a file that vanished changes the digest

    def kept_digests(self, raw: Any) -> list[tuple[str, str]] | None:
        """The digests of the files held for the running tool call (no read at all), or None when none are held for it."""
        call = _call_id()
        if not call or call not in self.kept:
            return None
        return sorted([(b.name, b.sha256) for b in self.kept[call]] + [(name, "gone") for name in self.missing.get(call, [])])

    def take(self, raw: Any) -> list[Blob]:
        """The files for the send that is running: the ones frozen for this tool call. Outside a tool call (no card, no approval to bypass)
        they are read now. After Allow the files must be the files the card showed: one that is gone stops the send (nothing is sent)."""
        call = _call_id()
        if call and call in self.kept:
            blobs, gone = self.kept.pop(call), self.missing.pop(call, [])
            if gone:
                raise AttachmentError(f"nothing was sent: {', '.join(gone)} {'is' if len(gone) == 1 else 'are'} gone (no longer in the user's "
                                      "uploads or library) since the card was shown. Tell the user which file is missing and ask what to do")
            return blobs
        if call:
            raise AttachmentError("the files were not prepared for this send: nothing was sent")
        blobs, gone = self.read_each(raw)
        if gone:
            raise AttachmentError(f"nothing was sent: {', '.join(gone)} {'is' if len(gone) == 1 else 'are'} gone")
        return blobs

    def drop(self) -> None:
        """The call was declined: the files held for it are released."""
        call = _call_id()
        if call:
            self.kept.pop(call, None)
            self.missing.pop(call, None)


def _shown(item: Any) -> str:
    """The path as asked for (a dict item names its file by name / filename / path)."""
    if isinstance(item, dict):
        item = item.get("name") or item.get("filename") or item.get("path") or ""
    return str(item or "").strip().replace("\\", "/")


def _call_id() -> str:
    from .agent.loop import current_call
    return str(current_call.get() or "")


# The files an outgoing mail carries are judged by their CONTENT where the send is frozen and fingerprinted (prepared_send, done_once): the
# server's own resolver, set by mail_tools(). Without one (a build with no mail tools) only the names count.
current: MailFiles | None = None


def content_digests(raw: Any, keep: bool = False) -> list[tuple[str, str]]:
    """(name, sha256) of each attached file now, sorted; none when no resolver is set (the names are in the fingerprint anyway). `keep`
    (the frozen send only): the bytes read are held for the tool call that sends them."""
    if current is None:
        return []
    if not keep and (held := current.kept_digests(raw)) is not None:   # the fingerprint of the approved bytes, no second read
        return held
    return current.digests(raw, keep)


def attachments_line(items: list[Attachment]) -> str:
    return t("Attachments: {files}", files=", ".join(f"{a.name} ({human_size(a.size)})" for a in items))

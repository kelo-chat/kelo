"""The server machine's setup files (compose.yml): what a compose.yml defines, whether it is one Kelo shipped, and the upgrade to the
release's own compose.yml (the updater image carries it at /opt/kelo/compose.yml). Standard library only: the updater image copies this
file (docker/updater.Dockerfile)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import secrets
import tarfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .release import ReleaseError, compose_level

OWN_COMPOSE = Path("/opt/kelo/compose.yml")          # in the updater image: the release's own compose.yml
OWN_KNOWN = Path("/opt/kelo/compose-hashes.json")    # in the updater image: releases/compose-hashes.json
KNOWN_IN_REPO = "releases/compose-hashes.json"       # on the server machine (terminal code)
SETUP_DIR = ".setup"                                 # under instances/
STATE = "setup.json"


class SetupRefused(Exception):
    """The setup files cannot be upgraded safely; the message is for the owner (no path to a secret, no token)."""


# Owner 2026-11-25 (Q1): a hand-edited compose.yml is left as it is, and the owner is told.
MODIFIED = ("compose.yml on the server machine was changed by hand, so Kelo did not replace it. Run the installer again to get the "
            "new setup files (your data is kept), then update.")
DROPPED = "the new setup file no longer has the volume {names}; Kelo did not replace compose.yml (your data stays as it is)"

_TOP = re.compile(r"^([A-Za-z0-9_.-]+):")             # a top-level key (column 0)
_SECOND = re.compile(r"^  ([A-Za-z0-9_.-]+):")        # a key two spaces in (a service or a volume)
_PROFILES = re.compile(r"^    profiles:")


_PROFILE_ANY = re.compile(r"(^|\s)#.*$")


def normalized(text: str) -> str:
    """The compose file without what does not change how it runs: CRLF as LF, comments, trailing blanks and empty lines."""
    lines = [_PROFILE_ANY.sub("", line).rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    return "\n".join(line for line in lines if line) + "\n"


def fingerprint(text: str) -> str:
    return hashlib.sha256(normalized(text).encode("utf-8")).hexdigest()


def known_fingerprints(path: Path) -> dict[str, str]:
    """{fingerprint: where it came from} from releases/compose-hashes.json; a missing or unreadable file gives none."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


@dataclass(frozen=True)
class Plan:
    from_level: int
    to_level: int
    new_text: str
    added_services: tuple[str, ...]
    added_volumes: tuple[str, ...]


def plan(local_text: str, new_text: str, known: Any) -> Plan | None:
    """What replacing the local compose.yml with the release's file would do, or None when it is not needed.
    `known` holds the fingerprints of the files Kelo shipped (a dict or a set). Raises SetupRefused (Owner Q1: a hand-edited file stays)."""
    try:
        from_level = compose_level(local_text, default=1)
        to_level = compose_level(new_text)
    except ReleaseError as e:
        raise SetupRefused(f"the setup file is not readable ({e})") from None
    if to_level <= from_level:
        return None
    if fingerprint(local_text) not in known:
        raise SetupRefused(MODIFIED)
    old, new = layout(local_text), layout(new_text)
    dropped = sorted(old.volumes - new.volumes)
    if dropped:
        raise SetupRefused(DROPPED.format(names=", ".join(dropped)))
    added_services = tuple(s for s, profiled in new.services.items() if not profiled and s not in old.services)
    added_volumes = tuple(sorted(new.volumes - old.volumes))
    return Plan(from_level, to_level, new_text, added_services, added_volumes)


def image_file(run: Callable[..., Any], image: str, path: str) -> bytes:
    """One file out of an image, read without starting it (docker create + docker cp + docker rm). The archive must hold exactly one
    regular member, which is returned whole. Any failure raises SetupRefused."""
    def text(x: Any) -> str:
        return x.decode("utf-8", "replace") if isinstance(x, bytes) else str(x or "")

    cid = ""
    try:
        r = run(["docker", "create", "--name", f"kelo-setup-read-{secrets.token_hex(4)}", image, "true"], capture_output=True)
        if r.returncode != 0:
            raise SetupRefused("could not read the new setup file from the release's updater image")
        cid = text(r.stdout).strip()
        r = run(["docker", "cp", f"{cid}:{path}", "-"], capture_output=True)
        if r.returncode != 0:
            raise SetupRefused("could not read the new setup file from the release's updater image")
        with tarfile.open(fileobj=io.BytesIO(r.stdout), mode="r:") as tf:
            members = [m for m in tf.getmembers() if m.isreg()]
            if len(members) != 1:
                raise SetupRefused("could not read the new setup file from the release's updater image")
            data = tf.extractfile(members[0])
            assert data is not None
            return data.read()
    except SetupRefused:
        raise
    except Exception:  # noqa: BLE001 - any failure reading the file refuses the upgrade, with one message
        raise SetupRefused("could not read the new setup file from the release's updater image") from None
    finally:
        if cid:
            run(["docker", "rm", "-f", cid], capture_output=True)


def _private(path: Path, data: bytes, mode: int) -> None:
    """Writes a file atomically in its own folder: a temp file, fsync, the mode, then os.replace."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


class SetupFiles:
    """The compose.yml of one server machine and its setup folder (instances/.setup: backups and setup.json)."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.dir = self.root / "instances" / SETUP_DIR
        self.compose = self.root / "compose.yml"

    def text(self) -> str:
        try:
            return self.compose.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return ""

    def backup(self, stamp: str) -> dict[str, Any]:
        """Copies compose.yml to instances/.setup/compose-<stamp>.yml (0600 in a 0700 folder). Returns the record a point keeps."""
        text = self.text()
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        name = f"compose-{stamp}.yml"
        raw = self.compose.read_bytes() if self.compose.is_file() else b""
        _private(self.dir / name, raw, 0o600)
        try:
            level: int | None = compose_level(text, default=1)
        except ReleaseError:
            level = None
        return {"stamp": stamp, "file": name, "fingerprint": fingerprint(text), "level": level}

    def write(self, text: str) -> None:
        mode = 0o644
        try:
            mode = os.stat(self.compose).st_mode & 0o7777
        except OSError:
            pass
        _private(self.compose, text.encode("utf-8"), mode)

    def restore(self, record: dict[str, Any]) -> bool:
        """Puts the backup back when compose.yml differs from it. True when it wrote the file."""
        if not record or not record.get("file") or fingerprint(self.text()) == record.get("fingerprint"):
            return False
        try:
            data = (self.dir / str(record["file"])).read_bytes()
        except OSError:
            raise SetupRefused(f"the setup file backup {record['file']} is missing, so compose.yml could not be put back; "
                               "the copies keep the setup they run") from None
        mode = 0o644
        try:
            mode = os.stat(self.compose).st_mode & 0o7777
        except OSError:
            pass
        _private(self.compose, data, mode)
        return True

    def state(self) -> dict[str, Any]:
        try:
            data = json.loads((self.dir / STATE).read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_state(self, **fields: Any) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        data = {**self.state(), **fields}
        _private(self.dir / STATE, (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8"), 0o600)


@dataclass(frozen=True)
class Layout:
    services: dict[str, bool]      # service name -> True when it only runs with a profile
    volumes: frozenset[str]


def layout(text: str) -> Layout:
    """The services and top-level volumes of a compose.yml written the way Kelo writes it (two-space indents, one key per line).
    A file with no services gives an empty Layout."""
    services: dict[str, bool] = {}
    volumes: set[str] = set()
    top = ""
    current = ""
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = _TOP.match(line)
        if m:
            top, current = m.group(1), ""
            continue
        if top == "services":
            m = _SECOND.match(line)
            if m:
                current = m.group(1)
                services[current] = False
            elif current and _PROFILES.match(line):
                services[current] = True
        elif top == "volumes":
            m = _SECOND.match(line)
            if m:
                volumes.add(m.group(1))
    return Layout(services, frozenset(volumes))

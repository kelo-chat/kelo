"""`assistant update | rollback | backups`: update a copy with a backup and an automatic rollback.

An update of one copy (the main one, or `assistant update <name>`; `assistant instance update` does every extra copy) runs:

 0. Work check (update_gate.py): the running server of each copy is asked what runs or starts before the restart
    (GET /api/server-update/work). When something does, it is listed with its reason, and in a terminal the update asks
    "Update anyway? [y/N]:" (`--yes` goes on without asking; without a terminal the list is printed and the update goes on). It asks
    again right before the restart about work that started during the build, and a "no" there puts the shared tags and the rollback
    points back, as after a failed build.
 1. Preflight: the running server's version and database schema (GET /api/about), and free disk on the Docker disk for the backups of
    every copy in this run plus what the build writes (the current size of each image it rebuilds, or what the last builds of those
    images were measured to use, whichever is more). When it is short, old rollback sets and Kelo's dangling images go first; when it
    is still short, the update stops here, before anything changed.
 2. Rollback point: the image each of its containers runs (server, browser, egress, work room, Claude/agy sidecars) is tagged
    `<repo>:rollback-<copy>-<time>` so it cannot be pruned, and written to `instances/<copy>/rollback.json` with its id. Each copy keeps its
    newest KELO_ROLLBACK_SETS rollback points (its env file; default 2, `assistant backups [copy] --rollback-sets N` sets it):
    rollback.json and its `earlier`; older rollback tags of that copy are removed after every update, good or failed.
    When an update changes compose.yml (the setup file), its point also names the file as it was (`setup`), and a point without one
    goes back to the file the next newer setup change replaced: a rollback puts back the images and the setup file together. The
    setup catch-up (updater_service.py) changes only the file under the images that run, so its own point is never a way back: the
    point it keeps is the release before, with the file from before the catch-up (Updater._way_back).
 3. Backup, inside the data volume (`/state/.backups/<time>/`, made by the server's own user with umask 077, so it stays exactly as
    private as the live data): a consistent copy of assistant.db made with SQLite's backup API (checked with integrity_check), and
    every other file of the state (home folder, notes, uploads, installed packages, master.key when there is one) as a tar.gz.
    Left out, and left in place by a restore: the published app installers (downloads/; they come from the release builds), the
    browser's step pictures (browser-history/) and the upload previews (.thumbs/, made again on demand).
    The newest 3 backups are kept, plus the one the rollback point needs. Nothing secret is printed.
 4. The shared images are built (once for all copies being updated), the copy is restarted on them, and it must pass a health check
    before a deadline: the containers run, /healthz answers, /api/about says the database opened with its migrations done, and a
    request that needs no model (GET /api/profile) works.
 5. Any failure after the rollback point rolls back by itself: the copy is held at its previous images (KELO_*_IMAGE in its env
    file), the backup is put back when the database schema changed (the new server migrated it), the copy is restarted and checked
    again, and the message says what failed and what was rolled back. A failed build changes nothing in the copy, and the shared tags
    go back to what they were, so another copy never picks up a broken build when it restarts. A run that fails before the restart
    puts every copy's rollback.json back and removes its own tags and Kelo's dangling images, so it leaves nothing behind.

`assistant rollback [copy]` goes back to the last rollback point on purpose, images and setup file (`--to <id>` goes to the earlier
point); it is the only way to downgrade. `assistant backups [copy]` lists the backups (`--rollback-sets N` sets how many rollback sets the copy keeps). The next `assistant update` of a held copy clears the hold and brings it to the newest images.

THE MIGRATION RULE. The schema is upgraded in place at start-up (store.py and the modules that own a table: CREATE TABLE IF NOT
EXISTS, then ALTER TABLE ADD COLUMN for a missing column). There is no down-migration, and an older server is not guaranteed to work on
a database a newer one changed. So the database and the images move together: whenever the schema fingerprint (store.py
schema_fingerprint, the same formula as HELPER below) differs from the one saved with the rollback point, going back to the older
images also puts back the backup taken with that point (data written after it is lost, and the user is told). When the fingerprint is
the same, the current data is kept. `assistant rollback --keep-data` skips the restore at the operator's own risk.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Self

from .cli import CLIS, ensure_keyring_token, read_env, remove_env, write_env
from .installers import INSTALLERS_HELPER, tidy_installers
from .instances import IMAGE_VARS, MAIN, Instance, InstanceError, Instances
from .setup_files import SetupFiles, SetupRefused, fingerprint, layout

KEEP_BACKUPS = 3
HEALTH_TIMEOUT = 180.0
GiB = 1024 ** 3
KEEP_ROLLBACK_SETS = 2      # rollback sets kept per copy: rollback.json's point and one earlier (owner 2026-11-20)
ROLLBACK_SETS_VAR = "KELO_ROLLBACK_SETS"   # in the copy's env file: how many rollback sets it keeps (1 or more); unset = KEEP_ROLLBACK_SETS
BUILD_HEADROOM = 2 * GiB    # free room a local build needs besides what build_need() counts: the contexts of builds running at the same
                            # time (~0.3 GB each), downloads inside a step before the step deletes them, the copies' own writes meanwhile
MARGIN_NO_BUILD = GiB // 2  # release images are pulled finished: no build
BUILD_PEAK_FILE = "build-peak.json"   # in instances/: the disk each local build of an image set used (FreeWatch), newest KEEP_PEAKS
KEEP_PEAKS = 5
FREE_EVERY = 15.0           # seconds between two looks at the Docker disk's free space while a build runs
KELO_LABEL = "chat.kelo.image"                         # every Kelo Dockerfile sets it; a container inherits its image's labels
COMPOSE_PROJECT_LABEL = "com.docker.compose.project"   # every container of a copy has it, build step containers never do
CLI_VAR = {"claude": "KELO_CLI_CLAUDE_IMAGE", "agy": "KELO_CLI_AGY_IMAGE"}

# Runs inside the copy's server container (its own user, its /state volume) with `python -c HELPER <command> ...`. It only uses the
# standard library, so it works in an image older than this file. It prints one JSON line and never prints a value from the state.
HELPER = r'''
import hashlib, json, os, shutil, sqlite3, sys, tarfile, time
S = os.environ.get("KELO_STATE", "/state"); B = os.path.join(S, ".backups"); DB = os.path.join(S, "assistant.db"); KEEP = int(os.environ.get("KELO_KEEP_BACKUPS", "3"))
SKIP = {".backups", "assistant.db", "assistant.db-journal", "assistant.db-wal", "assistant.db-shm"}
LEAVE_OUT = {"downloads", "browser-history", ".thumbs"}   # not in a backup, left in place by a restore (docs/disk-growth.md)
os.umask(0o077)

def fp(con):
    rows = con.execute("SELECT type, name, tbl_name, COALESCE(sql, '') FROM sqlite_master "
                       "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name").fetchall()
    return hashlib.sha256("\n".join("\t".join(str(c) for c in r) for r in rows).encode()).hexdigest()[:16]

def schema(path):
    if not os.path.exists(path):
        return None
    con = sqlite3.connect("file:" + path + "?mode=ro", uri=True)
    try:
        return fp(con)
    finally:
        con.close()

def size(root, skip=()):
    total = 0
    for d, dirs, files in os.walk(root):
        if d == root:
            dirs[:] = [x for x in dirs if x not in skip]
        for f in files:
            try:
                total += os.lstat(os.path.join(d, f)).st_size
            except OSError:
                pass
    return total

def backups():
    out = []
    if os.path.isdir(B):
        for n in sorted(os.listdir(B)):
            m = os.path.join(B, n, "meta.json")
            if not n.startswith(".") and os.path.isfile(m):
                with open(m) as f:
                    out.append(json.load(f))
    return out

def backup(bid, label, meta, protect):
    os.makedirs(B, 0o700, exist_ok=True)
    os.chmod(B, 0o700)
    tmp = os.path.join(B, "." + bid + ".part")
    shutil.rmtree(tmp, ignore_errors=True)
    os.mkdir(tmp, 0o700)
    try:
        out = dict(meta, id=bid, label=label, created=time.time(), schema=None)
        if os.path.exists(DB):
            src = sqlite3.connect("file:" + DB + "?mode=ro", uri=True)
            dst = sqlite3.connect(os.path.join(tmp, "assistant.db"))
            try:
                src.backup(dst)
                if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise SystemExit("the copy of the database failed its integrity check")
                out["schema"] = fp(dst)
            finally:
                src.close(); dst.close()
        with tarfile.open(os.path.join(tmp, "state.tar.gz"), "w:gz", compresslevel=1) as t:
            for n in sorted(os.listdir(S)):
                if n not in SKIP and n not in LEAVE_OUT:
                    t.add(os.path.join(S, n), arcname=n)
        out["bytes"] = size(tmp)
        with open(os.path.join(tmp, "meta.json"), "w") as f:
            json.dump(out, f)
        os.rename(tmp, os.path.join(B, bid))
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    keep = set([b["id"] for b in backups()][-KEEP:]) | set(protect) | {bid}
    for n in os.listdir(B):
        if (n.startswith(".") and n.endswith(".part")) or (not n.startswith(".") and n not in keep):
            shutil.rmtree(os.path.join(B, n), ignore_errors=True)
    return out

def restore(bid):
    d = os.path.join(B, bid)
    with open(os.path.join(d, "meta.json")) as f:
        meta = json.load(f)
    work, old = os.path.join(B, ".restore-" + bid), os.path.join(B, ".replaced-" + bid)
    for p in (work, old):
        shutil.rmtree(p, ignore_errors=True)
        os.mkdir(p, 0o700)
    with tarfile.open(os.path.join(d, "state.tar.gz")) as t:
        members = [m for m in t.getmembers() if m.name.split("/", 1)[0] not in LEAVE_OUT]   # an older backup may still hold them
        try:
            t.extractall(work, members=members, filter="tar")
        except TypeError:
            t.extractall(work, members=members)
    if meta.get("schema") is not None:
        shutil.copy2(os.path.join(d, "assistant.db"), os.path.join(work, "assistant.db"))
    for n in os.listdir(S):
        if n != ".backups" and n not in LEAVE_OUT:
            os.rename(os.path.join(S, n), os.path.join(old, n))
    for n in os.listdir(work):
        os.rename(os.path.join(work, n), os.path.join(S, n))
    shutil.rmtree(work, ignore_errors=True)
    shutil.rmtree(old, ignore_errors=True)
    return {"id": bid, "schema": schema(DB)}

cmd, args = sys.argv[1], sys.argv[2:]
if cmd == "info":
    st = os.statvfs(S)
    res = {"schema": schema(DB), "free": st.f_bavail * st.f_frsize, "state": size(S, {".backups"} | LEAVE_OUT), "backups": size(B)}
elif cmd == "backup":
    res = backup(args[0], args[1], json.loads(args[2]), args[3:])
elif cmd == "list":
    res = backups()
elif cmd == "restore":
    res = restore(args[0])
elif cmd == "free":
    st = os.statvfs(S)
    res = {"free": st.f_bavail * st.f_frsize}
else:
    raise SystemExit("unknown command")
print(json.dumps(res))
'''



# Opt-in services built from this checkout (profile -> service). An update builds each one a copy has in COMPOSE_PROFILES: on
# 2026-11-14 the android bridge was not built, the restart found no image and the update rolled back (and the server was down).
LOCAL_PROFILE_BUILDS = {"android": "android", "updater": "updater"}
LOCAL_PROFILE_IMAGES = {
    "android": ("KELO_ANDROID_IMAGE", "assistant-android:local"),
    "updater": ("KELO_UPDATER_IMAGE", "assistant-updater:local"),
}   # compose.yml: the image each one is built to

class UpdateError(Exception):
    """A step failed; the message says which one and why (never a secret)."""


def _http_get(url: str, headers: dict[str, str] | None = None, timeout: float = 5.0) -> tuple[int, Any]:
    import httpx
    try:
        r = httpx.get(url, headers=headers or {}, timeout=timeout)
    except httpx.HTTPError:
        return 0, None
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, None


def lift_unset_workroom_caps(env: Path) -> list[str]:
    """A copy set up before 2026-11-22 caps the work room at 2 GB through its compose.yml when nothing is set. Writes 0 (no cap)
    for each work room size the owner never set, so the next start has none; a size the owner chose stays. Returns what was written."""
    wrote = {k: "0" for k in ("WORKROOM_MEMORY", "WORKROOM_DISK") if not read_env(env, k)}
    if wrote:
        write_env(env, wrote)
    return sorted(wrote)


def _size(n: int | float | None) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _when(ts: float | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "?"


def _repo(tag: str) -> str:
    """'assistant:local' -> 'assistant'; 'registry:5000/x:tag' -> 'registry:5000/x'."""
    head, _, last = tag.rpartition(":")
    return head if head and "/" not in last else tag


class FreeWatch:
    """The Docker disk's free space while a build runs: `probe()` (free bytes, or None when it cannot tell) is called once at the start,
    every `every` seconds from a daemon thread, and once at the end. `first` is the first answer, `low` the smallest, `used` is
    first - low (None when either is unknown). A probe that raises counts as no answer; the watch itself never raises."""

    def __init__(self, probe: Callable[[], int | None], every: float = FREE_EVERY):
        self.probe, self.every = probe, every
        self.first: int | None = None
        self.low: int | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _take(self) -> None:
        try:
            v = self.probe()
        except Exception:  # noqa: BLE001 - a look that fails is no answer
            v = None
        if v is None:
            return
        with self._lock:
            if self.first is None:
                self.first = v
            self.low = v if self.low is None else min(self.low, v)

    def _loop(self) -> None:
        while not self._stop.wait(self.every):
            self._take()

    def __enter__(self) -> Self:
        self._take()
        self._thread = threading.Thread(target=self._loop, name="kelo-build-free-watch", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> bool:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=60)
        self._take()
        return False

    @property
    def used(self) -> int | None:
        return None if self.first is None or self.low is None else max(0, self.first - self.low)


class Updater:
    """`source`: where the new images come from. None = built here from the source files (step 4 above); otherwise an object with
    `prepare(updater, copies, clis)` that puts the new images on the shared tags or raises UpdateError before changing anything
    (updater_service.RegistrySource: signed release images, pulled and checked). `step(name)` is told each stage as it starts
    (preflight, backup, build, restart, health, rollback, done), and `result` says how the last update or rollback ended."""

    def __init__(self, m: Instances, *, http: Callable[..., tuple[int, Any]] = _http_get, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.time, monotonic: Callable[[], float] = time.monotonic,
                 health_timeout: float = HEALTH_TIMEOUT, source: Any = None, step: Callable[[str], None] | None = None,
                 free_every: float = FREE_EVERY):
        self.m, self.http, self.sleep, self.clock, self.monotonic = m, http, sleep, clock, monotonic
        self.health_timeout = health_timeout
        self.free_every = free_every
        self.out = m.out
        self.source = source
        self.step = step or (lambda name: None)
        self.result: dict[str, Any] = {}
        self.gate: Any = None   # WorkGate (update_gate.py) set by run_command; None: no check (the updater container, direct calls)

    # ------------------------------------------------------------------ docker plumbing
    def _run(self, cmd: list[str], *, env: dict[str, str] | None = None, check: bool = False) -> Any:
        r = self.m.run(cmd, cwd=self.m.root, capture_output=True, text=True, env=env or dict(os.environ))
        if check and r.returncode != 0:
            raise UpdateError(f"`{' '.join(cmd[:4])} ...` failed (exit {r.returncode}): {self._tail(r)}")
        return r

    def _run_raw(self, cmd: list[str], *, capture_output: bool = True, env: dict[str, str] | None = None) -> Any:
        """Like _run, with the output as bytes (a file read out of an image). `capture_output` is accepted for setup_files.image_file."""
        return self.m.run(cmd, cwd=self.m.root, capture_output=True, env=env or dict(os.environ))

    @staticmethod
    def _tail(r: Any) -> str:
        lines = [ln for ln in ((getattr(r, "stderr", "") or "") + "\n" + (getattr(r, "stdout", "") or "")).splitlines() if ln.strip()]
        return (lines[-1].strip() if lines else "no output")[:300]

    def _who(self, inst: Instance) -> str:
        return "the main copy" if inst.is_main else inst.name

    def _kind(self, build: bool, clis: list[str] | None) -> str:
        """What kind of update this is: how long it took until its restart is remembered per kind (update_gate.UpdateTimes)."""
        return "release" if self.source is not None else "cli" if clis else "build" if build else "no-build"

    def _flag(self, inst: Instance) -> str:
        return "" if inst.is_main else f" {inst.name}"

    def dir(self, inst: Instance) -> Path:
        d = self.m.dir / inst.name            # "main" can never be an extra copy's name, so the folder is free
        d.mkdir(parents=True, exist_ok=True)
        d.chmod(0o700)
        return d

    def prune_old_releases(self, insts: list[Instance]) -> None:
        """After a good registry update: remove the release images of Kelo's own repositories (the source's release lists them) that
        neither the shared tags (the new release), a container, a copy's rollback point nor a hold uses. A release image pulled by
        tag stays tagged, so the dangling prune never reaches it (without this every release left ~4 GB). Only images that carry
        the label chat.kelo.release, removed by exact tag or ID: never `image prune -a`, never an image of the owner's."""
        release = getattr(self.source, "release", None)
        repos = {i.repo for i in getattr(release, "images", {}).values()}
        if not repos:
            return
        r = self._run(["docker", "image", "ls", "--digests", "--no-trunc", "--format",
                       "{{.ID}}\t{{.Repository}}\t{{.Tag}}\t{{.Digest}}"])
        if r.returncode != 0:
            return
        refs: dict[str, list[str]] = {}
        for line in (r.stdout or "").splitlines():
            iid, _, rest = line.partition("\t")
            repo, tag, digest = (rest.split("\t") + ["", "", ""])[:3]
            if repo in repos:
                ref = f"{repo}:{tag}" if tag not in ("", "<none>") else f"{repo}@{digest}" if digest not in ("", "<none>") else ""
                if iid and ref:
                    refs.setdefault(iid, []).append(ref)
        if not refs:
            return
        from .updater_service import incoming_updater_image, shared_updater_image   # the updater's own tags: running, and waiting for the swap
        keep = {self.image_id(self.m.shared_image(v)) for v in IMAGE_VARS} | {self.image_id(shared_updater_image()), self.image_id(incoming_updater_image())}
        for inst in {i.name: i for i in [*insts, *(self.m.load(n) for n in [MAIN, *self.m.names()])]}.values():
            keep |= {i.get("id") for p in self.points(inst) for i in p.get("images", {}).values()}
            keep |= {self.image_id(read_env(inst.env, v)) for v in IMAGE_VARS if read_env(inst.env, v)}
        c = self._run(["docker", "container", "ls", "-a", "-q", "--no-trunc"])
        ids = (c.stdout or "").split() if c.returncode == 0 else None
        if ids is None:
            return                                  # cannot tell what runs: remove nothing
        if ids:
            used = self._run(["docker", "inspect", "-f", "{{.Image}}", *ids])
            if used.returncode != 0:
                return
            keep |= set((used.stdout or "").split())
        for iid, names in refs.items():
            if iid in keep:
                continue
            labels = self._run(["docker", "image", "inspect", "-f", "{{json .Config.Labels}}", iid])
            try:
                mine = labels.returncode == 0 and "chat.kelo.release" in (json.loads(labels.stdout or "null") or {})
            except ValueError:
                mine = False
            if mine:
                for ref in names:
                    self._run(["docker", "image", "rm", ref])

    def point(self, inst: Instance) -> dict[str, Any] | None:
        p = self.m.dir / inst.name / "rollback.json"
        try:
            return json.loads(p.read_text()) if p.is_file() else None
        except ValueError:
            return None

    def _save_point(self, inst: Instance, point: dict[str, Any]) -> None:
        p = self.dir(inst) / "rollback.json"
        tmp = p.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(point, f, indent=1)
        os.replace(tmp, p)

    def keep_sets(self, inst: Instance) -> int:
        """How many rollback sets this copy keeps: ROLLBACK_SETS_VAR in its env file when it is a whole number of 1 or more, else
        KEEP_ROLLBACK_SETS (owner 2026-11-20: default 2, a copy may keep 1)."""
        raw = read_env(inst.env, ROLLBACK_SETS_VAR).strip()
        return int(raw) if raw.isascii() and raw.isdigit() and int(raw) >= 1 else KEEP_ROLLBACK_SETS

    def _kept(self, insts: list[Instance]) -> str:
        """'each copy keeps its newest 2', or 'the main copy keeps its newest 1, operator keeps its newest 2'."""
        ns = {i.name: self.keep_sets(i) for i in insts}
        if len(set(ns.values())) <= 1:
            return f"each copy keeps its newest {next(iter(ns.values()), KEEP_ROLLBACK_SETS)}"
        return ", ".join(f"{self._who(i)} keeps its newest {ns[i.name]}" for i in insts)

    def points(self, inst: Instance) -> list[dict[str, Any]]:
        """The copy's rollback points, newest first: rollback.json and its `earlier` list (at most keep_sets(inst)), each with the
        setup file it goes back to (_with_setups)."""
        p = self.point(inst)
        if not p or not p.get("images"):
            return []
        earlier = [e for e in p.get("earlier") or [] if isinstance(e, dict) and e.get("images")]
        return self._with_setups([{k: v for k, v in p.items() if k != "setup_run"}, *earlier])[:self.keep_sets(inst)]

    def targets(self, inst: Instance, *, server: str | None = None) -> list[dict[str, Any]]:
        """The points a rollback goes to, newest first.
        - A copy held at a rollback point (KELO_IMAGE in its env file names a point's server image tag) is offered that point, the
          one in use, and the older ones: the offer never moves further back by itself, and never forward to a version it left.
        - Otherwise a newest point whose own update raised the setup file (its record's stamp is its id) and that holds the server
          image the copy runs was saved by the setup catch-up merged before 0.10.9: it is not a previous version, so it is left out
          (its record is on the next older point already, _with_setups; without one nothing is offered). Only such a point needs the
          running server image: `server` when the caller has it (status), else one look.
        """
        pts = self.points(inst)
        pin = read_env(inst.env, "KELO_IMAGE")
        if pin:
            used = next((n for n, p in enumerate(pts) if (p.get("images") or {}).get("KELO_IMAGE", {}).get("tag") == pin), None)
            return pts[used:] if used is not None else pts
        top = pts[0] if pts else {}
        setup = top.get("setup")
        if isinstance(setup, dict) and setup.get("stamp") == top.get("id"):
            now = server if server is not None else self.current_id(inst, "KELO_IMAGE")
            if (top.get("images") or {}).get("KELO_IMAGE", {}).get("id") == now:
                return pts[1:]
        return pts

    @staticmethod
    def _with_setups(chain: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """A chain of points, newest first, where each point without a setup record gets the record of the nearest newer point that
        has one. A point without a record means its update left compose.yml as it was, so going back to it puts back the file the
        next newer setup change replaced."""
        out: list[dict[str, Any]] = []
        carry: dict[str, Any] | None = None
        for p in chain:
            if isinstance(p.get("setup"), dict) and p["setup"].get("file"):
                carry = p["setup"]
            elif carry is not None:
                p = {**p, "setup": carry}
            out.append(p)
        return out

    @staticmethod
    def _chain(prev: dict[str, Any] | None) -> list[dict[str, Any]]:
        """rollback.json as a list of points, newest first (without its `earlier` and `setup_run` keys)."""
        if not prev:
            return []
        return [{k: v for k, v in prev.items() if k not in ("earlier", "setup_run")},
                *[e for e in prev.get("earlier") or [] if isinstance(e, dict)]]

    @classmethod
    def _earlier(cls, prev: dict[str, Any] | None, images: dict[str, dict[str, str]], keep: int = KEEP_ROLLBACK_SETS,
                 setup: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """The points a new point keeps as `earlier`: the previous point and its earlier ones, minus any with the very same images
        (that is the same set, not a second one), at most keep - 1. `setup`: the new point's own setup record. Setup records are
        carried down first (_with_setups), so a point that goes never takes its setup file with it."""
        ids = {v: i["id"] for v, i in images.items()}
        chain = cls._with_setups([{"setup": setup}, *cls._chain(prev)])[1:]
        chain = [p for p in chain if p.get("images") and {v: i.get("id") for v, i in p["images"].items()} != ids]
        return chain[:max(0, keep - 1)]

    def _way_back(self, inst: Instance, run: dict[str, Any], before: dict[str, Any] | None) -> dict[str, Any]:
        """The rollback point a copy keeps after a setup catch-up: the newest earlier point whose images differ from the ones that run
        now (the release before), with the setup file from before the catch-up, and its earlier ones (keep_sets). The catch-up's own
        point (`run`) holds the images that run now, so it is never a way back: without an older point the copy keeps none ({})."""
        older = self._earlier(before, run["images"], self.keep_sets(inst) + 1, setup=run.get("setup"))
        return {**older[0], "earlier": older[1:]} if older else {}

    def _put_points_back(self, insts: list[Instance], before: dict[str, dict[str, Any] | None]) -> None:
        """A run that did not change these copies leaves their rollback.json as it found it (none stays none)."""
        for inst in insts:
            if inst.name not in before:
                continue
            p = before[inst.name]
            if p:
                self._save_point(inst, p)
            else:
                (self.m.dir / inst.name / "rollback.json").unlink(missing_ok=True)

    def _free(self, insts: list[Instance]) -> int | None:
        """Free bytes on the Docker disk (statvfs of the first copy's data volume, which lives on it); None when it cannot be read."""
        try:
            return int(self.helper(insts[0], "free").get("free"))
        except Exception:  # noqa: BLE001 - only used for messages and the disk check's second look
            return None

    def _docker_usage(self) -> str:
        """'; Docker counts images 40GB (12GB reclaimable), build cache 18GB (18GB reclaimable)', or '' (read only; never raises)."""
        try:
            r = self._run(["docker", "system", "df", "--format", "{{.Type}}\t{{.Size}}\t{{.Reclaimable}}"])
            if r.returncode != 0:
                return ""
            parts = []
            for line in (r.stdout or "").splitlines():
                kind, _, rest = line.partition("\t")
                size, _, rec = rest.partition("\t")
                if kind in ("Images", "Build Cache") and size:
                    parts.append(f"{kind.lower()} {size} ({rec.split(' ')[0] or '?'} reclaimable)")
            return "; Docker counts " + ", ".join(parts) if parts else ""
        except Exception:  # noqa: BLE001
            return ""

    def used_vars(self, inst: Instance) -> list[str]:
        if inst.site_only:   # only the server runs here (instances.py SITE_ONLY_OFF): no CLI or work room image is used
            return ["KELO_IMAGE"]
        clis = [c for c in read_env(inst.env, "COMPOSE_PROFILES").split(",") if c in CLIS]
        return ["KELO_IMAGE", "KELO_WORKROOM_IMAGE", *(CLI_VAR[c] for c in CLIS if c in clis)]

    def services(self, inst: Instance) -> list[str]:
        """The containers of ours this copy runs, which must all be up after a restart."""
        if inst.site_only:
            return ["server"]
        out = ["server", "workroom", "vpn", "voice", *(["browser", "egress"] if inst.browser else [])]
        if inst.browser:                       # Instances.start leaves the sidecars out for a copy without a browser
            out += [svc for var in self.used_vars(inst) if var.startswith("KELO_CLI_") for svc in IMAGE_VARS[var][1]]
        defined = self.defined_services()      # an older setup (compose.yml) has fewer services: only those are checked
        return [s for s in out if not defined or s in defined]

    def defined_services(self) -> frozenset[str]:
        """The services compose.yml defines (setup_files.layout); empty when it cannot be read or names none (then services() keeps
        its fixed list)."""
        try:
            return frozenset(layout((self.m.root / "compose.yml").read_text(encoding="utf-8")).services)
        except OSError:
            return frozenset()

    def image_id(self, ref: str) -> str | None:
        r = self._run(["docker", "image", "inspect", "-f", "{{.Id}}", ref])
        return (r.stdout or "").strip() or None if r.returncode == 0 else None

    def running(self, inst: Instance) -> list[str]:
        r = self._run(self.m.compose(inst, "ps", "--status", "running", "--services"), env=self.m.compose_env(inst))
        return [s for s in (r.stdout or "").split() if s] if r.returncode == 0 else []

    def container_image(self, inst: Instance, service: str) -> str | None:
        r = self._run(self.m.compose(inst, "ps", "-a", "-q", service), env=self.m.compose_env(inst))
        cid = next(iter((r.stdout or "").split()), "") if r.returncode == 0 else ""
        if not cid:
            return None
        r = self._run(["docker", "inspect", "-f", "{{.Image}}", cid])
        return (r.stdout or "").strip() or None if r.returncode == 0 else None

    def helper(self, inst: Instance, *args: str, fresh: bool = False) -> Any:
        """HELPER inside the copy's server container: `exec` when it runs, else a one-off container of the server service (its image,
        user and volumes; no ports). `fresh` always uses a one-off container (the server is stopped for a restore)."""
        env = self.m.compose_env(inst)
        live = not fresh and "server" in self.running(inst)
        cmd = (self.m.compose(inst, "exec", "-T", "server", "python", "-c", HELPER, *args) if live else
               self.m.compose(inst, "run", "--rm", "--no-deps", "-T", "--entrypoint", "python", "server", "-c", HELPER, *args))
        r = self._run(cmd, env=env)
        if r.returncode != 0:
            raise UpdateError(f"the {args[0]} step inside the server container failed: {self._tail(r)}")
        try:
            return json.loads((r.stdout or "").strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise UpdateError(f"the {args[0]} step inside the server container gave no answer") from None

    # ------------------------------------------------------------------ 1. preflight
    def builds_locally(self, build: bool) -> bool:
        """Does this run build images on this disk (the big margin)? Without a source it builds when asked to; a source says for
        itself (`builds`, default True for an unknown one): the registry source only pulls finished images."""
        if self.source is None:
            return build
        return bool(getattr(self.source, "builds", True))

    def image_size(self, ref: str) -> int | None:
        """Bytes the image takes (all its layers), or None when it is not on this computer."""
        r = self._run(["docker", "image", "inspect", "-f", "{{.Size}}", ref])
        try:
            return int((r.stdout or "").strip()) if r.returncode == 0 else None
        except ValueError:
            return None

    def build_need(self, insts: list[Instance], clis: list[str] | None) -> tuple[int, str]:
        """Room this run's local build needs on the Docker disk, and the words that say why. The worst case is a build that reuses no
        layer (a changed base image or early Dockerfile line rebuilds every later layer, without warning): it writes about as much as
        the images it replaces take now, so this counts the current size of each image build_steps() writes; one not built yet counts
        as big as the largest. When the last measured builds of the same images used more (build-peak.json), that counts instead.
        BUILD_HEADROOM on top in both cases."""
        tags = [t for _, ts in self.build_steps(insts, clis) for t in ts]
        sizes = [self.image_size(t) for t in tags]
        guess = max((s for s in sizes if s), default=0) or max(
            (self.image_size(self.m.shared_image(v)) or 0 for v in IMAGE_VARS), default=0)
        images = sum(s or guess for s in sizes)
        peak = self.last_peak(tags)
        why = (f"room to build {', '.join(_repo(t) for t in tags)} (their images take {_size(images)} now"
               + (f"; the last such builds used up to {_size(peak)}" if peak else "") + ")")
        return max(images, peak or 0) + BUILD_HEADROOM, why

    @staticmethod
    def _peak_key(tags: list[str]) -> str:
        return ",".join(sorted(set(tags)))

    def _peaks(self) -> dict[str, Any]:
        try:
            data = json.loads((self.m.dir / BUILD_PEAK_FILE).read_text())
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def last_peak(self, tags: list[str]) -> int | None:
        """The most a recent build of exactly these images used (the largest of the newest KEEP_PEAKS), or None."""
        row = self._peaks().get(self._peak_key(tags))
        used = [u for u in (row.get("used") if isinstance(row, dict) else None) or [] if isinstance(u, int) and u > 0]
        return max(used) if used else None

    def _save_peak(self, tags: list[str], used: int | None) -> None:
        """Remember what a build of these images used (newest KEEP_PEAKS per image set). Never raises."""
        if not used or not tags:
            return
        try:
            data = self._peaks()
            key = self._peak_key(tags)
            row = data.get(key) if isinstance(data.get(key), dict) else {}
            old = [u for u in row.get("used") or [] if isinstance(u, int) and u > 0]
            data[key] = {"used": [*old, int(used)][-KEEP_PEAKS:], "at": self.clock()}
            self.m.dir.mkdir(parents=True, exist_ok=True)
            p = self.m.dir / BUILD_PEAK_FILE
            tmp = p.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(data, f, indent=1)
            os.replace(tmp, p)
        except (OSError, ValueError, TypeError):
            pass

    def _free_live(self, inst: Instance) -> int | None:
        """Free bytes on the Docker disk from the copy's RUNNING server only (exec): a build is never joined by a one-off container."""
        if "server" not in self.running(inst):
            return None
        return int(self.helper(inst, "free").get("free"))

    def preflight(self, inst: Instance, *, build: bool) -> dict[str, Any]:
        live = "server" in self.running(inst)
        info: dict[str, Any] = {"running": live, "version": None, "schema": None}
        if live:
            token = read_env(inst.env, "ASSISTANT_TOKEN")
            code, about = self.http(f"{inst.local_url}/api/about", {"Authorization": f"Bearer {token}"})
            if code == 200 and isinstance(about, dict):
                info["version"] = about.get("version")
                db = about.get("db") if isinstance(about.get("db"), dict) else {}
                info["schema"] = db.get("schema")
            else:
                self.out(f"{self._who(inst)}: could not read its version (HTTP {code or 'no answer'}); going on.")
        disk = self.helper(inst, "info")
        info["schema"] = disk.get("schema") or info["schema"]
        info.update(free=int(disk.get("free") or 0), state=int(disk.get("state") or 0))
        return info

    def room(self, insts: list[Instance], pre: dict[str, dict[str, Any]], *, build: bool, clis: list[str] | None = None) -> None:
        """1b. One Docker disk holds every copy's volume and all images, so it must take a backup of EVERY copy in this run plus what the
        build writes (build_need) or, for release images that are pulled, MARGIN_NO_BUILD. When it does not, old rollback sets (beyond
        what each copy keeps (keep_sets)) and Kelo's dangling images go first, and it says so; when it still does not,
        UpdateError before anything was tagged, backed up or built."""
        state = sum(int(pre[i.name].get("state") or 0) for i in insts)
        extra, why = self.build_need(insts, clis) if build else (MARGIN_NO_BUILD, "room for the new images")
        need = state + extra
        free = min(int(pre[i.name].get("free") or 0) for i in insts)
        if free >= need:
            return
        self.out(f"Only {_size(free)} is free on the Docker disk and this update needs {_size(need)}: removing old rollback sets "
                 f"({self._kept(insts)}) and unused Kelo images first.")
        self.tidy(insts, why="disk check")
        now = self._free(insts)
        free = now if now is not None else free
        if free >= need:
            self.out(f"Now {_size(free)} is free; going on.")
            return
        raise UpdateError(
            f"not enough free disk for a safe update of {', '.join(self._who(i) for i in insts)}: it needs {_size(need)} (a backup of "
            f"{_size(state)} plus {why}), only {_size(free)} is free even after removing old rollback sets and unused "
            f"Kelo images{self._docker_usage()}. The rollback sets each copy keeps ({self._kept(insts)}) stay on purpose. To make "
            "room: `docker system df` shows what uses the disk, and `docker builder prune` removes the build cache (the next build then "
            "takes longer)")

    # ------------------------------------------------------------------ 2. rollback point
    def current_id(self, inst: Instance, var: str, env: dict[str, str] | None = None) -> str | None:
        """The image id the copy runs for `var`: its container's image, else the image its env names (None when there is none)."""
        env = env if env is not None else self.m.image_env(inst)
        return next((i for i in (self.container_image(inst, s) for s in IMAGE_VARS[var][1]) if i), None) or self.image_id(env[var])

    def record(self, inst: Instance, stamp: str) -> dict[str, dict[str, str]]:
        env = self.m.image_env(inst)
        images: dict[str, dict[str, str]] = {}
        for var in self.used_vars(inst):
            iid = self.current_id(inst, var, env)
            if not iid:
                continue                       # never built (a sidecar switched on but not built yet): nothing to go back to
            tag = f"{_repo(self.m.shared_image(var))}:rollback-{inst.name}-{stamp}"
            self._run(["docker", "tag", iid, tag], check=True)
            images[var] = {"tag": tag, "id": iid}
        if "KELO_IMAGE" not in images:
            raise UpdateError(f"{self._who(inst)} has no server image yet, so there is nothing to roll back to; start it once first")
        return images

    # ------------------------------------------------------------------ 3. backup
    def backup(self, inst: Instance, stamp: str, label: str, meta: dict[str, Any], protect: list[str] | None = None) -> dict[str, Any]:
        b = self.helper(inst, "backup", stamp, label, json.dumps(meta), *(protect or []))
        self.out(f"{self._who(inst)}: backed up the data ({_size(b.get('bytes'))}, kept in its own volume as backup {b.get('id')}).")
        return b

    # ------------------------------------------------------------------ 4. build and health
    def build_steps(self, insts: list[Instance], clis: list[str] | None) -> list[tuple[list[str], list[str]]]:
        """This run's local build: each compose build command with the image tags it writes, in order. A full update builds the server,
        the work room, each opt-in service a copy has on (LOCAL_PROFILE_BUILDS) and the Claude/agy sidecars the copies use, all with
        Docker's cache: a CLI image's layers are rebuilt when its inputs change, and the CLI itself stays current from the app
        (providers/cli_update.py), as on release copies. `clis` (`assistant update --cli`) rebuilds just those sidecars from scratch
        (--pull --no-cache) for the newest CLI in the image."""
        f = ["docker", "compose", "-f", str(self.m.root / "compose.yml")]
        steps: list[tuple[list[str], list[str]]] = []
        if not clis:
            steps += [([*f, "build", "server"], [self.m.shared_image("KELO_IMAGE")]),
                      ([*f, "build", "workroom"], [self.m.shared_image("KELO_WORKROOM_IMAGE")])]
            for prof, service in sorted(LOCAL_PROFILE_BUILDS.items()):   # built with the rest, else the restart finds no image and rolls back
                if any(prof in [p.strip() for p in read_env(i.env, "COMPOSE_PROFILES").split(",")] for i in insts):
                    var, default = LOCAL_PROFILE_IMAGES[prof]
                    steps.append(([*f, "--profile", prof, "build", service], [os.environ.get(var) or default]))
        wanted = clis or sorted({c for i in insts for c in CLIS if CLI_VAR[c] in self.used_vars(i)}, key=CLIS.index)
        fresh = ["--pull", "--no-cache"] if clis else []
        for c in wanted:   # one build per sidecar, in order (a single parallel compose build pulled the big wheels all at once on a slow network)
            steps.append(([*f, "--profile", c, "build", *fresh, f"{c}-cli"], [self.m.shared_image(CLI_VAR[c])]))   # its profile on, as before
        return steps

    def build(self, insts: list[Instance], clis: list[str] | None) -> None:
        env = {**os.environ, **{v: self.m.shared_image(v) for v in IMAGE_VARS}}   # builds always go to the shared tags, never to a hold
        steps = self.build_steps(insts, clis)
        watch = FreeWatch(lambda: self._free_live(insts[0]), self.free_every)
        try:
            with watch:
                for cmd, _ in steps:
                    self.out("$ " + " ".join(cmd[3:] if cmd[2] == "-f" else cmd))
                    r = self.m.run(cmd, cwd=self.m.root, env=env)      # the build log streams to the terminal
                    if r.returncode != 0:
                        raise UpdateError(f"building the images failed (exit {r.returncode}); see the build output above")
        finally:                                    # a failed build is measured too: the next disk check learns from a full disk
            self._save_peak([t for _, ts in steps for t in ts], watch.used)

    def healthy(self, inst: Instance, *, need_db: bool = True, need: Sequence[str] = (), volumes: Sequence[str] = ()) -> str | None:
        """None when the copy works, else what is wrong at the deadline. `need`: services the new setup adds (they must run);
        `volumes`: volumes the new setup adds (they must exist)."""
        deadline = self.monotonic() + self.health_timeout
        auth = {"Authorization": f"Bearer {read_env(inst.env, 'ASSISTANT_TOKEN')}"}
        problem = "it did not start"
        while True:
            up = self.running(inst)
            missing = [s for s in self.services(inst) if s not in up]
            missing += [s for s in need if s not in up and s not in missing]
            if "server" in missing:
                problem = "the server container is not running (see: docker compose logs server)"
            else:
                code, _ = self.http(f"{inst.local_url}/healthz")
                if code != 200:
                    problem = f"the server does not answer /healthz (HTTP {code or 'no answer'})"
                else:
                    code, about = self.http(f"{inst.local_url}/api/about", auth)
                    db = about.get("db") if isinstance(about, dict) else None
                    if code != 200:
                        problem = f"/api/about failed (HTTP {code or 'no answer'})"
                    elif need_db and not (isinstance(db, dict) and db.get("ok") and db.get("migrations") == "done"):
                        problem = "the database did not open or its migrations did not finish"
                    elif not getattr(inst, "site_only", False) and (code := self.http(f"{inst.local_url}/api/profile", auth)[0]) != 200:   # a site copy answers 404 there by design (site_only.py)
                        problem = f"a request without a model (GET /api/profile) failed (HTTP {code or 'no answer'})"
                    elif missing:
                        problem = f"not running: {', '.join(missing)}"
                    elif (vol := self._missing_volume(inst, volumes)):
                        problem = f"volume {vol} is missing"
                    else:
                        return None
            if self.monotonic() >= deadline:
                return f"{problem}, after {int(self.health_timeout)} seconds"
            self.sleep(2)

    def _missing_volume(self, inst: Instance, volumes: Sequence[str]) -> str | None:
        """The first of `volumes` the copy's project does not have (`docker volume inspect <project>_<name>`), else None."""
        if not volumes:
            return None
        r = self._run(self.m.compose(inst, "config", "--format", "json"), env=self.m.compose_env(inst))
        try:
            project = str(json.loads(r.stdout or "{}").get("name") or "")
        except ValueError:
            project = ""
        for vol in volumes:
            if not project or self._run(["docker", "volume", "inspect", f"{project}_{vol}"]).returncode != 0:
                return vol
        return None

    # ------------------------------------------------------------------ going back
    def _hold(self, inst: Instance, point: dict[str, Any]) -> None:
        """Pin the copy to the point's images (re-tagging them from their id when the tag went away)."""
        pins = {}
        for var, img in point["images"].items():
            if self.image_id(img["tag"]) != img["id"]:
                if not self.image_id(img["id"]):
                    raise UpdateError(f"the previous image {img['id'][:19]} is no longer on this computer")
                self._run(["docker", "tag", img["id"], img["tag"]], check=True)
            pins[var] = img["tag"]
        write_env(inst.env, pins)

    def _go_back(self, inst: Instance, point: dict[str, Any], *, restore_data: bool) -> bool:
        """Hold the copy at the point's images; put the backup back when the schema moved; restart. True when data was restored.
        A point from an update that changed compose.yml puts that file back first, and the copy starts without services the old file
        does not define."""
        pins = {v: read_env(inst.env, v) for v in IMAGE_VARS}
        self._hold(inst, point)                # first: a copy held at the point is left alone by the setup catch-up, even when cut here
        if point.get("setup"):
            try:
                if SetupFiles(self.m.root).restore(point["setup"]):
                    self.out("compose.yml is back to the version it had before the update.")
            except (SetupRefused, OSError) as e:   # the file cannot go back: the pins go back to what they were, nothing is half done
                write_env(inst.env, {v: x for v, x in pins.items() if x})
                remove_env(inst.env, [v for v, x in pins.items() if not x])
                raise UpdateError(str(e)) from None
        restored = False
        if restore_data:
            self._run(self.m.compose(inst, "stop", "server"), env=self.m.compose_env(inst))
            now = self.helper(inst, "info", fresh=True).get("schema")
            if point.get("schema") is not None and now != point.get("schema"):   # no schema in the backup: no data to put back
                if not point.get("backup"):
                    raise UpdateError("the database changed and there is no backup to put back")
                self.helper(inst, "restore", point["backup"], fresh=True)
                restored = True
        self.m.start(inst.name, build_if_missing=False, remove_orphans=bool(point.get("setup")))
        return restored

    def _restore_shared(self, before: dict[str, str | None]) -> None:
        for var, iid in before.items():
            tag = self.m.shared_image(var)
            if iid and self.image_id(tag) != iid:
                self._run(["docker", "tag", iid, tag])

    def prune_tags(self, inst: Instance) -> list[str]:
        """Remove this copy's rollback tags except its kept points (rollback.json and its `earlier`) and its hold. Only tags named
        exactly <repo>:rollback-<copy>-<YYYYmmdd-HHMMSS>: Docker's filter `rollback-rev-*` also lists copy rev-1's tags, which are never
        touched. By exact tag and never forced: Docker refuses to remove an image a container still uses (running or stopped), and
        such a tag simply stays. Returns the tags that went."""
        keep = {img.get("tag") for p in self.points(inst) for img in p.get("images", {}).values()}
        keep |= {read_env(inst.env, v) for v in IMAGE_VARS}
        keep -= {"", None}
        own = re.compile(rf"rollback-{re.escape(inst.name)}-\d{{8}}-\d{{6}}")
        removed: list[str] = []
        for repo in sorted({_repo(self.m.shared_image(v)) for v in IMAGE_VARS}):
            r = self._run(["docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}", "--filter",
                           f"reference={repo}:rollback-{inst.name}-*"])
            for tag in (r.stdout or "").split() if r.returncode == 0 else []:
                tag_repo, _, label = tag.rpartition(":")
                if tag in keep or tag_repo != repo or not own.fullmatch(label):
                    continue
                if self._run(["docker", "image", "rm", tag]).returncode == 0:
                    removed.append(tag)
        return removed

    def containers_now(self) -> set[str] | None:
        """Every container's full id (running or not), or None when Docker cannot list them."""
        r = self._run(["docker", "container", "ls", "-a", "-q", "--no-trunc"])
        return set((r.stdout or "").split()) if r.returncode == 0 else None

    def remove_build_leftovers(self, before: set[str] | None) -> None:
        """After a failed local build: remove the stopped containers that build left. Docker's classic builder (used when the buildx
        plugin is missing) runs each Dockerfile step in a container and leaves them all when a step fails (8 containers, ~3 GB on
        2026-11-20); they also hold the half-built layers, so this runs before the dangling-image prune. A container goes only when it
        was not in `before` (the list taken right before the build), is created or exited (never running), carries KELO_LABEL and has
        no COMPOSE_PROJECT_LABEL. By id, never forced. Nothing when `before` is None (could not tell what is new). Never raises."""
        if before is None:
            return
        try:
            r = self._run(["docker", "container", "ls", "-a", "--no-trunc", "--filter", f"label={KELO_LABEL}",
                           "--filter", "status=created", "--filter", "status=exited",
                           "--format", '{{.ID}}\t{{.Label "' + COMPOSE_PROJECT_LABEL + '"}}'])
            if r.returncode != 0:
                return
            ids = []
            for line in (r.stdout or "").splitlines():
                cid, _, project = line.partition("\t")
                if cid.strip() and cid.strip() not in before and not project.strip():
                    ids.append(cid.strip())
            if not ids:
                return
            gone = self._run(["docker", "container", "rm", *ids]).returncode == 0
            n = f"{len(ids)} stopped build container{'' if len(ids) == 1 else 's'}"
            self.out(f"Removed {n} that the failed build left behind (Docker's classic builder leaves them; with the buildx plugin "
                     "installed Docker builds with BuildKit, which leaves none)." if gone else
                     f"Could not remove {n} that the failed build left behind; `docker container ls -a` shows them.")
        except Exception as e:  # noqa: BLE001
            self.out(f"Removing the failed build's containers was skipped ({type(e).__name__}); this does not change the result.")

    def prune_untagged(self) -> None:
        """After a good update: delete Kelo's own image layers nothing points at any more (the image a rebuild or a new release
        replaced, minus the rollback point, which keeps its tag). Only images labelled chat.kelo.image, never the owner's other
        images. Without this every update left several GB behind until the disk filled (owner, 2026-11-15)."""
        self._run(["docker", "image", "prune", "-f", "--filter", "dangling=true", "--filter", "label=chat.kelo.image"])

    def prune_setup_backups(self) -> list[str]:
        """Removes instances/.setup/compose-<stamp>.yml backups that no kept rollback point of any copy names and that an upgrade in
        progress does not need (setup.json record). The same keep rule as the rollback points (2.5). Returns the names removed."""
        files = SetupFiles(self.m.root)
        if not files.dir.is_dir():
            return []
        keep: set[str] = set()
        for name in [MAIN, *self.m.names()]:
            for p in self.points(self.m.load(name)):
                if isinstance(p.get("setup"), dict) and p["setup"].get("file"):
                    keep.add(str(p["setup"]["file"]))
        st = files.state()
        if st.get("state") in ("writing", "restarting") and isinstance(st.get("record"), dict) and st["record"].get("file"):
            keep.add(str(st["record"]["file"]))
        removed = []
        for f in sorted(files.dir.glob("compose-*.yml")):
            if f.name not in keep:
                f.unlink(missing_ok=True)
                removed.append(f.name)
        return removed

    def tidy(self, insts: list[Instance], *, why: str, releases: bool = False) -> None:
        """Cleanup after an update (good or failed), a rollback, or in the disk check: each copy's rollback sets beyond its newest
        what it keeps (keep_sets), old release images (after a good registry update), Kelo's dangling images. Says which sets went and the
        Docker disk's free space before and after. Never raises: a failed cleanup never changes how the update ended. The build cache is
        never pruned (shared with every other build on this Docker; see docs/disk-growth.md)."""
        try:
            before = self._free(insts)
            removed = {i.name: self.prune_tags(i) for i in insts}
            if releases:
                self.prune_old_releases(insts)
            self.prune_untagged()
            setup_backups = self.prune_setup_backups()
            after = self._free(insts)
        except Exception as e:  # noqa: BLE001
            self.out(f"Cleanup after the {why} was skipped ({type(e).__name__}); this does not change the result.")
            return
        for inst in insts:
            stamps = sorted({t.rpartition(":")[2][-15:] for t in removed.get(inst.name, [])})
            if stamps:
                n = self.keep_sets(inst)
                self.out(f"{self._who(inst)}: removed {len(stamps)} old rollback set{'' if len(stamps) == 1 else 's'} "
                         f"({', '.join(stamps)}); the newest {n} {'is' if n == 1 else 'are'} kept.")
        if setup_backups:
            self.out(f"Cleanup after the {why}: {len(setup_backups)} old setup file backup{'' if len(setup_backups) == 1 else 's'} removed.")
        if before is not None and after is not None:
            self.out(f"Cleanup after the {why}: unused Kelo images removed; Docker disk free {_size(before)} -> {_size(after)}.")

    def tidy_installers(self, insts: list[Instance]) -> None:
        """After a good update: each copy's downloads folder keeps, per platform, only the installer its manifest names
        (installers.tidy_installers, run inside its server container). Silent when nothing goes; never raises."""
        for inst in insts:
            folder = read_env(inst.env, "ASSISTANT_DOWNLOADS_DIR") or "/state/downloads"

            def run(args: list[str], as_root: bool, inst: Instance = inst) -> Any:
                return self._run(self.m.compose(inst, "exec", "-T", *(["-u", "0"] if as_root else []), "server", "python", "-c",
                                                INSTALLERS_HELPER, *args), env=self.m.compose_env(inst))
            try:
                gone = tidy_installers(run, folder)
            except Exception as e:  # noqa: BLE001 - never changes how the update ended
                self.out(f"{self._who(inst)}: removing older app installers was skipped ({type(e).__name__}); this does not change "
                         "the result.")
                continue
            if gone:
                self.out(f"{self._who(inst)}: removed {len(gone)} older app installer{'' if len(gone) == 1 else 's'} from its downloads "
                         "folder (each platform keeps only the published file).")

    # ------------------------------------------------------------------ commands
    def update(self, names: list[str], *, build: bool = True, clis: list[str] | None = None) -> int:
        insts = [self.m.load(n) for n in names]
        if not insts:
            self.out("No copies to update.")
            return 0
        if clis:
            for inst in insts:
                missing = [c for c in clis if CLI_VAR[c] not in self.used_vars(inst)]
                if missing:
                    raise InstanceError(f"{self._who(inst)} has no {missing[0]} container yet: download it in the app (My -> Model), "
                                        f"or on the server computer: kelo instance cli {inst.name} download {missing[0]}")
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(self.clock()))
        self.result = {"outcome": "failed", "changed": False, "data_restored": False, "problem": None, "stamp": stamp, "updated": []}
        kind = self._kind(build, clis)
        if self.gate is not None:
            try:
                go = self.gate.first(insts, kind)                          # work runs there: shown, and the operator said no
            except (EOFError, KeyboardInterrupt):                          # an interrupt or a closed input is a "no" (nothing changed yet)
                go = False
                self.out("Nothing was changed.")
            if not go:
                self.result["problem"] = "work is running"
                return 1
        t0 = self.monotonic()                  # the measure starts after the first question (update_gate.UpdateTimes)
        self.step("preflight")
        try:                                   # 1. nothing changed yet when this fails
            pre = {i.name: self.preflight(i, build=self.builds_locally(build)) for i in insts}
            self.room(insts, pre, build=self.builds_locally(build), clis=clis)
        except UpdateError as e:
            self.out(f"Update stopped before changing anything: {e}.")
            self.result["problem"] = str(e)
            return 1
        for inst in insts:   # a copy made before the key container existed gets its shared secret before it restarts
            ensure_keyring_token(inst.env)
            lift_unset_workroom_caps(inst.env)  # the work room has no default cap since 2026-11-22: older setups get it lifted before they restart
        shared_before = {v: self.image_id(self.m.shared_image(v)) for v in IMAGE_VARS}
        before_points = {i.name: self.point(i) for i in insts}
        points: dict[str, dict[str, Any]] = {}
        self.step("backup")
        try:                                   # 2 + 3: tags and backups only; the copies keep running untouched
            for inst in insts:
                images = self.record(inst, stamp)
                earlier = self._earlier(before_points[inst.name], images, self.keep_sets(inst))
                p = pre[inst.name]
                meta = {"instance": inst.name, "version": p["version"], "images": {v: i["id"] for v, i in images.items()}}
                b = self.backup(inst, stamp, "before update", meta, protect=[e["backup"] for e in earlier if e.get("backup")])
                points[inst.name] = {"id": stamp, "instance": inst.name, "created": self.clock(), "version": p["version"],
                                     "schema": b.get("schema"), "backup": b.get("id"), "images": images, "earlier": earlier}
                self._save_point(inst, points[inst.name])
        except UpdateError as e:
            self._put_points_back([i for i in insts if i.name in points], before_points)
            self.tidy(insts, why="stopped update")
            self.out(f"Update stopped before changing anything: {e}.")
            self.result["problem"] = str(e)
            return 1
        if build or self.source is not None:
            self.step("build")
            before_build = self.containers_now() if self.source is None else None      # what existed before a local build
            try:
                if self.source is not None:
                    self.source.prepare(self, insts, clis)
                else:
                    self.build(insts, clis)
            except Exception as e:  # noqa: BLE001 - whatever stopped it, the shared tags go back and nothing else changed
                self.remove_build_leftovers(before_build)                              # before the tidy's dangling prune
                self._restore_shared(shared_before)
                self._put_points_back(insts, before_points)
                self.tidy(insts, why="failed update")
                why = str(e) if isinstance(e, UpdateError) else f"{type(e).__name__}: {e}"[:300]
                self.out(f"Update failed: {why}. Nothing was changed: "
                         + ", ".join(self._who(i) for i in insts) + " keep running the version they had.")
                self.result["problem"] = why
                return 1
        t1 = self.monotonic()                  # the measure ends before the second look: questions and looks are not in it
        try:
            go = self.gate is None or self.gate.again(insts)                # work started during the build, and the operator's answer
        except (EOFError, KeyboardInterrupt):  # an interrupt or a closed input here is a "no": everything goes back
            go = False
        if not go:
            self._restore_shared(shared_before)
            self._put_points_back(insts, before_points)
            self.tidy(insts, why="stopped update")
            self.out("Nothing was restarted: " + ", ".join(self._who(i) for i in insts) + " keep running the version they had.")
            self.result["problem"] = "work is running"
            return 1
        took = t1 - t0                                                   # the time until the restart (update_gate.UpdateTimes)
        change = getattr(self.source, "setup_plan", None)                # the release needs newer setup files (compose.yml)
        setup_files = SetupFiles(self.m.root)
        setup_rec: dict[str, Any] | None = None
        if change is not None:                 # compose.yml and the images change in one update: one backup, one rollback point
            release_version = getattr(getattr(self.source, "release", None), "version", None)
            setup_files.save_state(state="writing", stamp=stamp, from_level=change.from_level, to_level=change.to_level,
                                   release=release_version, reason=None, to_fingerprint=fingerprint(change.new_text),
                                   from_fingerprint=None, record=None)
            setup_rec = setup_files.backup(stamp)
            for inst in insts:
                points[inst.name]["setup"] = setup_rec
                self._save_point(inst, points[inst.name])
            setup_files.write(change.new_text)
            setup_files.save_state(state="restarting", record=setup_rec, from_fingerprint=setup_rec["fingerprint"],
                                   to_fingerprint=fingerprint(change.new_text))
        done: list[str] = []
        for inst in insts:
            point = points[inst.name]
            self.step("restart")
            self.out(f"{self._who(inst)}: restarting on the new images...")
            self.result["changed"] = True
            remove_env(inst.env, list(IMAGE_VARS))             # an update ends any hold from an earlier rollback
            try:
                self.m.start(inst.name, build_if_missing=False, remove_orphans=change is not None)
                self.step("health")
                problem = self.healthy(inst, need=change.added_services, volumes=change.added_volumes) if change else self.healthy(inst)
            except Exception as e:  # noqa: BLE001 - any failure here must still roll back
                code = getattr(e, "returncode", None)
                problem = f"restarting the containers failed ({f'exit {code}' if code is not None else type(e).__name__})"
            if problem is None:
                done.append(inst.name)
                self.result["updated"] = list(done)
                self.out(f"{self._who(inst)} is updated and healthy. To go back to the previous version: assistant rollback{self._flag(inst)}")
                continue
            rest = [i for i in insts if i.name not in done and i is not inst]
            self._put_points_back(rest, before_points)        # not restarted: their rollback points stay what they were
            if change is None:
                return self._failed(inst, point, problem, shared_before if not done else None, rest=rest, everyone=insts)
            return self._failed_setup(inst, point, problem, rest=rest, everyone=insts, done=[i for i in insts if i.name in done],
                                      points=points, setup_rec=setup_rec, setup_files=setup_files)
        if change is not None:
            setup_files.save_state(state="done")
        self.tidy(insts, why="update", releases=True)
        self.tidy_installers(insts)
        self.result.update(outcome="done")
        from .update_gate import UpdateTimes
        UpdateTimes(self.m.dir).save(kind, took)
        finish = getattr(self.source, "finish", None)
        if finish is not None:                 # e.g. the updater container itself moves to the new release, last
            finish(self)
        self.step("done")
        return 0

    def _failed_setup(self, inst: Instance, point: dict[str, Any], problem: str, *, rest: list[Instance], everyone: list[Instance],
                      done: list[Instance], points: dict[str, dict[str, Any]], setup_rec: dict[str, Any] | None,
                      setup_files: SetupFiles) -> int:
        """A failed update that changed compose.yml: compose.yml goes back first (it is shared), then every copy already restarted
        and the failed one go back to their points. Copies not restarted keep their points (the caller put them back). The setup
        state keeps the outcome: rolled_back (retried at the next look) or rollback_failed (final, reported)."""
        back_ok = True
        if setup_rec is not None:
            try:
                setup_files.restore(setup_rec)
            except SetupRefused:
                back_ok = False
        for d in done:                                    # the copies that already ran the new setup
            try:
                self._go_back(d, points[d.name], restore_data=True)
                if self.healthy(d, need_db=False) is not None:
                    back_ok = False
            except (UpdateError, InstanceError, OSError):
                back_ok = False
        rc = self._failed(inst, point, problem, None, rest=rest, everyone=everyone)
        if not back_ok:
            self.result["outcome"] = "rollback_failed"
        self._save_setup_outcome(setup_files, problem)
        return rc

    def _save_setup_outcome(self, setup_files: SetupFiles, problem: str) -> None:
        """Saves what happened to the setup update: rolled_back (tried again when the server's nightly check asks the updater) or
        rollback_failed (final, reported in the job)."""
        if self.result.get("outcome") == "rolled_back":
            setup_files.save_state(state="rolled_back", reason=problem)
        else:
            setup_files.save_state(state="rollback_failed", reason=problem)

    def setup_upgrade(self, insts: list[Instance], change: Any, *, release_version: str | None, stamp: str,
                      resume: bool = False) -> int:
        """The setup catch-up (2.2 A): compose.yml is replaced by the release's own file with the images that already run. `change` is
        setup_files.Plan. `resume` continues an upgrade that stopped after it began: what is missing is done (the record and the
        points are kept; the file is written only when it is still the file the record holds). Returns 0 when every copy is healthy on
        the new setup, else 1 (the copies are back on their previous setup)."""
        files = SetupFiles(self.m.root)
        self.result = {"outcome": "failed", "changed": False, "data_restored": False, "problem": None, "stamp": stamp, "updated": []}
        new_fp = fingerprint(change.new_text)
        if not resume:
            self.step("backup")
            files.save_state(state="writing", stamp=stamp, from_level=change.from_level, to_level=change.to_level,
                             release=release_version, reason=None, to_fingerprint=new_fp, from_fingerprint=None, record=None)
            rec = files.backup(stamp)
            files.save_state(record=rec, from_fingerprint=rec["fingerprint"])
        else:
            rec = files.state().get("record") or {}
        for inst in insts:                                    # every copy's point of THIS run is saved before any copy restarts
            cur = self.point(inst) or {}
            run = cur.get("setup_run") if isinstance(cur.get("setup_run"), dict) else None
            if run is not None and run.get("id") == stamp:
                continue                                      # saved by this run before it was cut
            if cur.get("id") == stamp and cur.get("setup"):   # saved by this run with the code merged before 0.10.9 (no setup_run)
                run, before = {k: v for k, v in cur.items() if k != "earlier"}, None
                if cur.get("earlier"):
                    before = {**cur["earlier"][0], "earlier": cur["earlier"][1:]}
            else:
                images = self.record(inst, stamp)
                b = self.backup(inst, stamp, "before setup update", {"instance": inst.name, "version": release_version,
                                "images": {v: i["id"] for v, i in images.items()}},
                                protect=[p["backup"] for p in self.points(inst) if p.get("backup")])
                run = {"id": stamp, "instance": inst.name, "created": self.clock(), "version": release_version,
                       "schema": b.get("schema"), "backup": b.get("id"), "images": images, "setup": rec}
                before = cur or None
            # rollback.json is the way back from the start (the release before, with the setup file before this run); this run's own
            # point (the images that run now, this run's backup) and the file as it was (`before`) ride along until the run ends
            self._save_point(inst, {**self._way_back(inst, run, before), "setup_run": {**run, "before": before}})
        if fingerprint(files.text()) != new_fp:              # the release's file is written unless a cut run already wrote it
            files.write(change.new_text)
        files.save_state(state="restarting", record=rec, from_fingerprint=rec.get("fingerprint"), to_fingerprint=new_fp)
        mine = {i.name: (self.point(i) or {}).get("setup_run") for i in insts}   # this run's points (its stamp, never an older one)
        for inst in insts:
            self.step("restart")
            self.out(f"{self._who(inst)}: restarting on the new setup files...")
            self.result["changed"] = True
            try:
                self.m.start(inst.name, build_if_missing=False)
                self.step("health")
                problem = self.healthy(inst, need=change.added_services, volumes=change.added_volumes)
            except Exception as e:  # noqa: BLE001 - any failure here must still roll back
                code = getattr(e, "returncode", None)
                problem = f"restarting the containers failed ({f'exit {code}' if code is not None else type(e).__name__})"
            if problem is not None:
                break
            self.result["updated"] = [*self.result["updated"], inst.name]
        else:
            files.save_state(state="done", reason=None)
            self._end_run(insts, stamp, keep=True)
            self.tidy(insts, why="setup update")
            self.result.update(outcome="done")
            self.out("compose.yml is the release's own setup file now; every copy is healthy.")
            return 0
        # back: compose.yml first, then each copy on its old setup with the images it has (no services the old file does not define).
        # One copy's error does not stop the others; every problem is kept for the owner.
        self.step("rollback")
        problems = [problem]
        try:
            files.restore(rec)
        except (SetupRefused, OSError) as e:
            problems.append(f"compose.yml could not be put back: {e}")
        for inst in insts:
            point = mine.get(inst.name)
            try:
                self.m.start(inst.name, build_if_missing=False, remove_orphans=True)
                again = self.healthy(inst, need_db=False)
                if again is not None and point and point.get("images"):
                    # the images that ran just before, with the backup this run took: the data is put back only when the schema moved
                    # after that backup (never an older point's backup, which would drop the changes made since)
                    try:
                        if self._go_back(inst, point, restore_data=True):
                            self.result["data_restored"] = True
                    finally:                   # the images of this run's own point are the ones the copy ran unheld: no pin of its own
                        remove_env(inst.env, list(IMAGE_VARS))
                    again = self.healthy(inst, need_db=False)
            except Exception as e:  # noqa: BLE001 - reported with the copy; the other copies are still rolled back
                again = f"rolling back stopped: {str(e) or type(e).__name__}"[:300]
            if again is not None:
                who = "the main copy" if inst.is_main else "another copy"      # as O5: another person's copy is not named
                problems.append(f"{who} is not healthy after rolling back ({again})")
        outcome = "rolled_back" if len(problems) == 1 else "rollback_failed"
        problem = "; ".join(problems)
        self.result.update(outcome=outcome, problem=problem)
        self._save_setup_outcome(files, problem)
        self._end_run(insts, stamp, keep=False)
        self.out(f"The server's setup update did not work ({problems[0]}); Kelo runs the earlier setup.")
        return 1

    def _end_run(self, insts: list[Instance], stamp: str, *, keep: bool) -> None:
        """The end of a setup catch-up, after setup.json has its outcome: each copy's rollback.json drops this run's own point
        (`keep`: the setup file stays the release's, so the way back stays) or is put back exactly as the run found it."""
        for inst in insts:
            p = self.point(inst) or {}
            run = p.get("setup_run")
            if not isinstance(run, dict) or run.get("id") != stamp:
                continue
            way = {k: v for k, v in p.items() if k != "setup_run"}
            if keep and way.get("images"):
                self._save_point(inst, way)
            elif keep:
                (self.m.dir / inst.name / "rollback.json").unlink(missing_ok=True)   # no release before: no rollback point
            elif run.get("before"):
                self._save_point(inst, run["before"])
            else:
                (self.m.dir / inst.name / "rollback.json").unlink(missing_ok=True)

    def _failed(self, inst: Instance, point: dict[str, Any], problem: str, shared_before: dict[str, str | None] | None,
                rest: list[Instance], everyone: list[Instance] | None = None) -> int:
        who = self._who(inst)
        self.out(f"Update of {who} failed: {problem}.")
        self.out(f"Rolling {who} back to the images it ran before...")
        self.step("rollback")
        try:
            restored = self._go_back(inst, point, restore_data=True)
            if shared_before is not None:      # nobody runs the new build: the shared tags go back too
                self._restore_shared(shared_before)
            again = self.healthy(inst, need_db=False)
        except (UpdateError, InstanceError, OSError) as e:
            restored, again = False, f"rolling back stopped: {e}"
        except Exception as e:  # noqa: BLE001
            restored, again = False, f"rolling back stopped ({type(e).__name__})"
        self.tidy(everyone or [inst], why="rollback")
        self.result.update(outcome="rolled_back" if again is None else "rollback_failed", data_restored=restored, problem=problem,
                           failed=inst.name, not_updated=[i.name for i in rest])
        data = (f" and its data was restored from the backup taken at {_when(point.get('created'))} (changes made after that are not kept)"
                if restored else " (its data was kept: the database was not changed)")
        if again is None:
            self.out(f"ROLLED BACK: the update of {who} failed ({problem}). {'The main copy' if inst.is_main else who} runs the previous images again{data}, "
                     f"and it is healthy. It stays on that version until the next `assistant update{self._flag(inst)}`.")
        else:
            self.out(f"ROLLBACK INCOMPLETE: the update of {who} failed ({problem}), and after rolling back it is still not healthy: {again}. "
                     f"Its backups are kept (`assistant backups{self._flag(inst)}`); see `docker compose logs server`.")
        if rest:
            self.out("Not updated (they keep running what they had): " + ", ".join(self._who(i) for i in rest) + ".")
        return 1

    def rollback(self, name: str | None, *, yes: bool, ask: Callable[[str], str] | None, keep_data: bool = False,
                 to: str | None = None) -> int:
        inst = self.m.load(name)
        who, pts = self._who(inst), self.points(inst)
        if not pts:
            raise InstanceError(f"{who} has no rollback point yet; `assistant update{self._flag(inst)}` makes one before it changes anything")
        if not to and not self.targets(inst):
            raise InstanceError(f"{who} has no previous version to go back to; `assistant update{self._flag(inst)}` makes a rollback "
                                "point before it changes anything")
        point = next((p for p in pts if p.get("id") == to), None) if to else self.targets(inst)[0]
        if point is None:
            one = ("; it keeps only its newest rollback set (`assistant backups" + self._flag(inst) + " --rollback-sets 2` keeps one "
                   "more from the next update on)") if self.keep_sets(inst) == 1 else ""
            raise InstanceError(f"{who} has no rollback point {to}{one}; `assistant backups{self._flag(inst)}` lists them")
        img = point["images"].get("KELO_IMAGE", {})
        self.out(f"Rollback point of {who}: made {_when(point.get('created'))} before an update; version {point.get('version') or '?'}, "
                 f"image {img.get('id', '?')[7:19]}; backup {point.get('backup') or '(none)'}.")
        self.out("Its containers go back to those images"
                 + (", and compose.yml to the setup file they ran with" if point.get("setup") else "") +
                 ". If the database layout changed since, the data is put back from that backup "
                 "and anything changed after it is lost" + (" (--keep-data: the current data is kept as it is)." if keep_data else
                                                            " (the current data is backed up first)."))
        if not yes:
            if ask is None:
                raise InstanceError("rolling back asks for confirmation, so it needs a terminal. Add --yes to roll back without asking.")
            if ask("Roll back now? [y/N]: ").strip().lower() not in ("y", "yes"):
                self.out("Nothing was changed.")
                return 1
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(self.clock()))
        self.result = {"outcome": "failed", "changed": False, "data_restored": False, "problem": None, "stamp": stamp}
        self.step("backup")
        try:
            self.backup(inst, stamp, "before rollback", {"instance": inst.name, "version": None, "images": {}},
                        protect=[p["backup"] for p in pts if p.get("backup")])
            self.step("rollback")
            self.result["changed"] = True
            restored = self._go_back(inst, point, restore_data=not keep_data)
            self.result["data_restored"] = restored
            self.step("health")
            problem = self.healthy(inst, need_db=False)
        except UpdateError as e:
            self.out(f"Rollback of {who} failed: {e}.")
            self.result.update(outcome="rollback_failed" if self.result["changed"] else "failed", problem=str(e))
            return 1
        self.tidy([inst], why="rollback")
        if problem:
            self.out(f"Rolled {who} back, but it is not healthy: {problem}. Its backups are kept (`assistant backups{self._flag(inst)}`).")
            self.result.update(outcome="rollback_failed", problem=problem)
            return 1
        self.result.update(outcome="done", version=point.get("version"))
        self.step("done")
        self.out(f"Rolled back: {who} runs the images from {_when(point.get('created'))}"
                 + (", with the data from that backup" if restored else ", with its current data") +
                 f". It stays there until the next `assistant update{self._flag(inst)}`.")
        return 0

    def set_rollback_sets(self, name: str | None, n: int) -> int:
        """`assistant backups [copy] --rollback-sets N`: save how many rollback sets the copy keeps (its env file) and remove the
        sets beyond that at once (tidy)."""
        inst = self.m.load(name)
        if n < 1:
            raise InstanceError("--rollback-sets must be 1 or more: an update always keeps the point it rolls back to by itself")
        write_env(inst.env, {ROLLBACK_SETS_VAR: str(n)})
        self.out(f"Rollback sets kept for {self._who(inst)}: {n} (each is a full set of its images, about 10 GB for a whole copy)"
                 + ("; `assistant rollback --to` then has no earlier point." if n == 1 else "."))
        self.tidy([inst], why="setting change")
        return 0

    def list_backups(self, name: str | None) -> int:
        inst = self.m.load(name)
        rows = self.helper(inst, "list")
        pts = self.targets(inst)
        held = read_env(inst.env, "KELO_IMAGE")
        newer = self.points(inst)[:len(self.points(inst)) - len(pts)] if held else []   # kept points newer than the one in use
        marks = {p.get("backup"): "  <- rollback point" if n == 0 else "  <- earlier rollback point"
                 for n, p in enumerate(pts) if p.get("backup")}
        marks.update({p.get("backup"): "  <- newer rollback point" for p in newer if p.get("backup")})
        who = self._who(inst)
        if not rows:
            self.out(f"{who} has no backups yet; `assistant update{self._flag(inst)}` makes one before it changes anything.")
        else:
            self.out(f"Backups of {who} (inside its data volume, newest last; the newest {KEEP_BACKUPS} are kept, plus those of its "
                     "rollback points):")
            for b in rows:
                mark = marks.get(b.get("id"), "")
                self.out(f"  {b.get('id')}  {_when(b.get('created'))}  {_size(b.get('bytes')):>9}  {b.get('label', '')}"
                         f"{'  version ' + str(b['version']) if b.get('version') else ''}{mark}")
        if pts:
            n = self.keep_sets(inst)
            self.out(f"Rollback sets kept: {n} (`assistant backups{self._flag(inst)} --rollback-sets N` changes it)"
                     + ("; with 1 there is no earlier point to go to." if n == 1 else "."))
        for p in newer:
            self.out(f"Newer rollback point: {_when(p.get('created'))} (`assistant rollback{self._flag(inst)} --to {p.get('id')}`)"
                     + self._with_file(p))
        for p in pts[1:]:
            self.out(f"Earlier rollback point: {_when(p.get('created'))} (`assistant rollback{self._flag(inst)} --to {p.get('id')}`)"
                     + self._with_file(p))
        if pts:
            self.out(f"Rollback point: {_when(pts[0].get('created'))} (`assistant rollback{self._flag(inst)}`)" + self._with_file(pts[0])
                     + ("; it is held at a rollback point now" if held else ""))
        return 0

    @staticmethod
    def _with_file(point: dict[str, Any]) -> str:
        return ", with the setup file (compose.yml) it ran with" if point.get("setup") else ""


def run_command(args: Any, manager: Instances | None = None, updater: Updater | None = None,
                ask: Callable[[str], str] | None = None) -> int:
    """`assistant update [name]`, `assistant rollback [name]`, `assistant backups [name]`, `assistant instance update`."""
    import subprocess
    import sys

    env_file = getattr(args, "env_file", None)
    m = manager or Instances(Path.cwd(), main_env=Path(env_file).resolve() if env_file else None)
    u = updater or Updater(m, health_timeout=float(getattr(args, "timeout", None) or HEALTH_TIMEOUT))
    lock = UpdateLock(m)
    try:
        lock.acquire()
        try:
            if args.cmd in ("update", "instance") and updater is None and not getattr(args, "clis", None) \
                    and not getattr(args, "no_build", False):
                from .updater_service import terminal_source   # copies on signed release images update from the release list
                u.source = terminal_source(m, getattr(args, "source", None) or "auto")
            if args.cmd in ("update", "instance"):
                from .update_gate import UpdateTimes, WorkGate
                interactive = ask is not None or sys.stdin.isatty()
                u.gate = WorkGate(u, yes=bool(getattr(args, "yes", False)), ask=(ask or input) if interactive else None,
                                  times=UpdateTimes(m.dir))
            if args.cmd == "update":
                return u.update([getattr(args, "name", None) or MAIN], build=not getattr(args, "no_build", False),
                                clis=getattr(args, "clis", None))
            if args.cmd == "instance":         # `assistant instance update`: every extra copy, one build
                from . import limits
                for n, size in limits.migrate_all(m):
                    m.out(f"{n}: sizes moved to today's numbers for {size} (applies the next time it starts).")
                return u.update(m.names(), build=not getattr(args, "no_build", False))
            if args.cmd == "rollback":
                interactive = ask is not None or sys.stdin.isatty()
                return u.rollback(args.name, yes=args.yes, ask=(ask or input) if interactive else None, keep_data=args.keep_data,
                                  to=getattr(args, "to", None))
            if getattr(args, "rollback_sets", None) is not None:
                return u.set_rollback_sets(args.name, args.rollback_sets)
            return u.list_backups(args.name)
        finally:
            lock.release()
    except (EOFError, KeyboardInterrupt):
        m.out("\nCancelled.")
        return 1
    except (InstanceError, UpdateError) as e:
        m.out(f"error: {e}")
        return 1
    except subprocess.CalledProcessError as e:
        m.out(f"error: a docker command failed (exit {e.returncode}); see the output above")
        return 1


LOCK_STALE = 15 * 60   # a lock held from another host (the updater container) that was not touched this long was left behind


class UpdateLock:
    """instances/.update.lock: one update or rollback at a time, whether it runs from the terminal or in the updater container.

    The file holds "<pid>@<host>". A holder on this same host is checked by its process number; one on another host (the updater
    container has its own process numbers) counts as long as it keeps the file fresh (touch() at least every few minutes) and is
    stale after LOCK_STALE. A plain number (an older file) is a process on this host."""

    def __init__(self, m: Instances, *, host: str | None = None, clock: Callable[[], float] = time.time):
        import socket

        self.path = m.dir / ".update.lock"
        self.host = host or socket.gethostname()
        self.clock = clock
        self.held = False

    def holder(self) -> str | None:
        """Who holds a live lock ("process N" / "process N on <host>"), else None (no lock, or a stale one)."""
        try:
            text, mtime = self.path.read_text().strip(), self.path.stat().st_mtime
        except OSError:
            return None
        pid, _, host = text.partition("@")
        if not pid.isdigit():
            return None
        if not host or host == self.host:
            return f"process {pid}" if _alive(int(pid)) else None
        return f"process {pid} on {host}" if self.clock() - mtime < LOCK_STALE else None

    def acquire(self) -> None:
        self.path.parent.mkdir(exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                who = self.holder()
                if who:
                    raise InstanceError(f"another update or rollback is running ({who}); wait for it to finish") from None
                self.path.unlink(missing_ok=True)
                continue
            with os.fdopen(fd, "w") as f:
                f.write(f"{os.getpid()}@{self.host}")
            self.held = True
            return
        raise InstanceError("another update or rollback just started; wait for it to finish")

    def touch(self) -> None:
        if self.held:
            try:
                os.utime(self.path)
            except OSError:
                pass

    def release(self) -> None:
        if self.held:
            self.path.unlink(missing_ok=True)
            self.held = False


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True

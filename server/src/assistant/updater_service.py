"""The updater: updates this computer's Kelo copies to the newest signed release when the owner presses Update in the app.

It runs as its own container (compose service `updater`, profile `updater`, started with the main copy) and it is the ONLY container
that has the Docker socket. It has no AI, no model keys of its own, and reads no web pages or mail. It listens on the internal network
`updater-net`, which only the main copy's server shares (the updater attaches that one container to it, attach_server(), so the other
copies never get the network; no port is published; it reaches the internet only through `updater-out`,
for the release list and the signature checks), and it answers only requests that carry UPDATER_TOKEN, a secret made by
`assistant setup` (like CLI_RUNNER_TOKEN for the CLI sidecars) that only the main copy's server and this container get.

The commands are fixed and take no parameters (a body other than nothing or `{}` is refused):

    GET  /healthz     liveness (no token)
    GET  /status      mode (registry | local), current and latest version, the running or last job with its steps, rollback point,
                      restart_after (seconds from a release update's start to its restart, measured in past updates; 0 if none)
    GET  /cli         Claude and agy sidecar status (state, step, error, restart, cancel_late, last removal, measured build size and
                      duration); profile / image / running are null when docker could not be read
    POST /cli/<cli>/download           build (or reuse) + start the Claude or agy sidecar of the main copy   202 + /cli body | 200 (already
                                       ready) | 409 {"detail", "code"} (busy, disk, error) | 403 (review or site copy)
    POST /cli/<cli>/remove             stop + profile off + untag when no copy uses it; the sign-in stays     202 + /cli body | 409 (busy:
                                       also while a download runs)
    POST /cli/<cli>/remove-with-login  the same, and that copy's sign-in volume                               202 + /cli body | 409
    POST /cli/<cli>/cancel             cancel the running download                                            202 + /cli body (a download
                                       runs; it ends at the next step it can stop) | 200 (nothing runs, nothing changed) | 409 (a removal runs)
    POST /check       read the release list again (kelo.chat/download/latest.json, key "server"; KELO_RELEASES_URL)
    POST /update      update every copy to the release in that list            202 + status | 409 {"detail", "code"}
    POST /rollback    go back to the release before (its images, and the setup file it ran with)   202 + status | 409 {"detail", "code"}
    POST /setup-retry the server's nightly ask: try a rolled-back setup upgrade again {"asked": bool}   202 | 200 (nothing to ask)

CLI sidecars: download = build (or reuse the image this computer has) + profile on + start for the main copy; remove = stop + profile
off + untag when no copy uses it; only remove-with-login also removes that copy's sign-in volume. One job at a time with updates
(UpdateLock). A docker lookup that fails is "unknown", never "no" (cli_images.LookupFailed): a job stops before it changes anything,
and GET /cli shows it as failed with the reason instead of ready or absent.

An update runs exactly the flow of `assistant update` (updates.Updater, the same code): preflight, rollback point, backup, then the
new images, restart, health check, and a rollback by itself on failure. Only the step that gets the images differs: RegistrySource
pulls Kelo's own images of the release (server, which also runs the browser and egress roles, workroom, updater; the Claude / agy
CLI sidecars hold proprietary programs, so they are never published: they stay built on this machine as they are, and each CLI
updates itself from the app) by its digest from the configured registry (KELO_REGISTRY, ghcr.io/kelo-chat by default), checks
the digest, the cosign signature and the version label (release.Verifier), and only then puts them on the shared tags. Nothing
in the release list is ever run as a command, mounted or used as a free-form tag: it can only name `<registry>/<component>@sha256:..`.
The main copy is updated first, then every extra copy (they share the images; one shared updater for the computer, so a copy's
owner cannot update the other people's copies: only the main copy's server reaches it).

The updater updates itself last: when every copy is healthy, it starts a one-shot container of the NEW updater image (no network,
the socket and the Kelo folder only) that tags it, recreates the `updater` service, waits for it to be healthy, and puts the old
image back if it is not (`swap` below). The job's state lives in instances/.updater/state.json, so the new updater reports how the
old one's job ended.

A copy whose images were built here from the source files (no `chat.kelo.release` label) is reported as mode "local": update it
from the source with `kelo update`; the app shows that and no button. The same goes for an image built with Google Chrome.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import release as rel
from . import setup_files as sf
from .cli import CLIS, read_env, remove_env
from .cli_images import CliCancelled, CliImages, LookupFailed, stop_step
from .instances import IMAGE_VARS, MAIN, Instance, InstanceError, Instances
from .update_gate import UpdateTimes, WorkGate
from .setup_files import SetupFiles
from .updates import UpdateError, UpdateLock, Updater, _size

PORT = 9400
UPDATER_VAR = "KELO_UPDATER_IMAGE"
UPDATER_IMAGE = "assistant-updater:local"
STATE = "state.json"
MAX_LOG = 200
HEARTBEAT = 60.0
SWAP_TIMEOUT = 120.0
# how far along the app's progress bar each step is (the restart and health steps repeat for each copy)
PROGRESS = {"queued": 1, "preflight": 5, "backup": 12, "build": 20, "download": 25, "verify": 50, "restart": 65, "health": 75,
            "rollback": 85, "self_update": 95, "done": 100}
APP_STEP = {"build": "download"}           # updates.Updater's "build" is the download when the images come from a release
COMPONENT_OF_VAR = {v: c for c, v in rel.COMPONENTS.items()}


CLI_NAMES = {"claude": "Claude", "agy": "Antigravity"}   # the names the app shows (the terminal says `claude` / `agy`)
# Owner 2026-11-25 (Q4): while work runs, the setup catch-up looks again every 2 minutes. The first look has no waiting time of
# its own: it runs as soon as no update or swap is running and the main copy's server passes the update health check (setup_tick).
SETUP_RETRY_SECONDS = 120
_UNFINISHED_SETUP = ("writing", "restarting", "rolled_back", "rollback_failed", "refused")   # states that end when nothing is left to change


class Refused(Exception):
    def __init__(self, code: str, detail: str, status: int = 409, extra: dict[str, Any] | None = None):
        super().__init__(detail)
        self.code, self.detail, self.status, self.extra = code, detail, status, extra or {}



def shared_updater_image() -> str:
    return os.environ.get(UPDATER_VAR) or UPDATER_IMAGE


def incoming_updater_image() -> str:
    """Where a new updater image waits until the swap (never the tag the running updater uses: compose would recreate it mid-job)."""
    tag = shared_updater_image()
    head, _, last = tag.rpartition(":")
    repo = head if head and "/" not in last else tag
    return f"{repo}:incoming"


# ---------------------------------------------------------------------------------------------------------------- health over exec
# Runs inside a copy's server container (`docker compose exec server python -c EXEC_GET <path> <auth>`): a request to the server's own
# 127.0.0.1:8080, with that container's own ASSISTANT_TOKEN when asked, so the token never passes a command line or this container.
EXEC_GET = r'''
import json, os, sys, urllib.error, urllib.request
path, auth = sys.argv[1], sys.argv[2] == "1"
h = {"Authorization": "Bearer " + os.environ.get("ASSISTANT_TOKEN", "")} if auth else {}
try:
    with urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:8080" + path, headers=h), timeout=5) as r:
        code, body = r.status, r.read(1000000)
except urllib.error.HTTPError as e:
    code, body = e.code, b""
except Exception:
    code, body = 0, b""
print(json.dumps({"code": code, "body": body.decode("utf-8", "replace")}))
'''


class ExecHttp:
    """updates.Updater's `http` inside the updater container. The copies publish their servers on the host's 127.0.0.1, which a
    container cannot reach, so each request is made from inside the copy's own server container instead (see EXEC_GET)."""

    def __init__(self, m: Instances):
        self.m = m

    def _inst(self, port: int) -> Instance | None:
        for name in [MAIN, *self.m.names()]:
            try:
                inst = self.m.load(name)
            except InstanceError:
                continue
            if inst.server_port == port:
                return inst
        return None

    def __call__(self, url: str, headers: dict[str, str] | None = None, timeout: float = 5.0) -> tuple[int, Any]:
        u = urlsplit(url)
        inst = self._inst(u.port or 80)
        path = u.path + (f"?{u.query}" if u.query else "")
        if inst is None or not re.fullmatch(r"/[A-Za-z0-9/_.?=&-]*", path):
            return 0, None
        auth = "1" if headers and "Authorization" in headers else "0"
        try:
            r = self.m.run(self.m.compose(inst, "exec", "-T", "server", "python", "-c", EXEC_GET, path, auth), cwd=self.m.root,
                           capture_output=True, text=True, env=self.m.compose_env(inst), timeout=timeout + 20)
        except (subprocess.TimeoutExpired, OSError):
            return 0, None
        if r.returncode != 0:
            return 0, None
        try:
            got = json.loads((r.stdout or "").strip().splitlines()[-1])
            body = json.loads(got["body"]) if got.get("body") else None
        except (ValueError, IndexError, KeyError, TypeError):
            return 0, None
        return int(got.get("code") or 0), body


# ---------------------------------------------------------------------------------------------------------------- the images
class RegistrySource:
    """updates.Updater's image step for a release: pull Kelo's images (server, which also runs browser and egress, workroom,
    updater) by digest, check them, then tag them. The CLI sidecars are never pulled: they are built locally and left alone.

    The updater image goes to the `incoming` tag, never to the tag the running updater uses (`self_update` there: the swap tags it
    later). From the terminal (`assistant update` on release images) `finish()` moves the updater container too, since nothing
    there runs inside it."""

    builds = False      # pulls finished, signed images: the disk preflight needs no room for a build

    def __init__(self, release: rel.Release, verifier: rel.Verifier, *, terminal: bool = False):
        self.release, self.verifier, self.terminal = release, verifier, terminal
        self.updater_id: str | None = None
        self.setup_plan: sf.Plan | None = None     # set when the release needs newer setup files (Updater.update applies it)

    def needed(self, u: Updater, insts: list[Instance]) -> list[str]:
        """Kelo's own images only. The Claude / agy sidecars are built on this machine (they hold proprietary CLIs that are never
        published) and stay as they are: compose does not recreate them, and each CLI updates itself from the app."""
        return ["server", "workroom", "updater"]

    def prepare(self, u: Updater, insts: list[Instance], clis: list[str] | None) -> None:
        if clis:
            raise UpdateError("a release updates every image together; --cli only works for images built here")
        local = (u.m.root / "compose.yml").read_text() if (u.m.root / "compose.yml").is_file() else ""
        try:
            have = rel.compose_level(local, default=1)          # a compose.yml from before levels existed is level 1
        except rel.ReleaseError as e:
            raise UpdateError(f"the setup files on the server machine are not readable ({e}): run the installer there again "
                              "(it keeps your data), then update") from None
        if any(read_env(i.env, "BROWSER") == "chrome" for i in insts):
            raise UpdateError("this computer uses Google Chrome, which is built here and never published: update it from the source "
                              "with `kelo update --from-source`")
        comps = self.needed(u, insts)
        missing = [c for c in comps if c not in self.release.images]
        if missing:
            raise UpdateError(f"release {self.release.version} has no image for {', '.join(missing)}")
        for comp in comps:                     # everything is fetched and checked before any tag moves
            image = self.release.images[comp]
            u.out(f"Downloading and checking {image.repo} {self.release.version}...")
            try:
                self.verifier.fetch_and_check(image, self.release.version, u.step)
            except rel.ReleaseError as e:
                raise UpdateError(str(e)) from None
        if rel.needed_level(self.release) > have:   # the setup file comes with the updater image, which is checked by now
            self.setup_plan = self._plan_setup(u, local, rel.needed_level(self.release))
        for comp in comps:
            image = self.release.images[comp]
            var = rel.COMPONENTS[comp]
            tag = incoming_updater_image() if comp == "updater" else u.m.shared_image(var)
            u._run(["docker", "tag", image.ref, tag], check=True)
            if comp == "updater":
                self.updater_id = u.image_id(image.ref)
        u.out(f"Release {self.release.version}: every image is the official one (digest and signature checked).")

    def _plan_setup(self, u: Updater, local: str, need: int) -> sf.Plan:
        """The release's own compose.yml (in its updater image, checked) against this computer's: the upgrade, or a refusal."""
        try:
            text = sf.image_file(u._run_raw, self.release.images["updater"].ref, str(sf.OWN_COMPOSE)).decode("utf-8")
        except (sf.SetupRefused, UnicodeDecodeError) as e:
            raise UpdateError(str(e) if isinstance(e, sf.SetupRefused) else "could not read the new setup file from the release's "
                              "updater image") from None
        known = sf.known_fingerprints(sf.OWN_KNOWN) or sf.known_fingerprints(u.m.root / sf.KNOWN_IN_REPO)
        try:
            change = sf.plan(local, text, known)
        except sf.SetupRefused as e:
            raise UpdateError(str(e)) from None
        if change is None:                       # the release's file is not at the level the release says: never guessed
            raise UpdateError(f"release {self.release.version}: its setup file is level {rel.compose_level(text, default=1)}, "
                              f"the release says {need}")
        return change

    def finish(self, u: Updater) -> None:
        if not self.terminal or not self.updater_id:
            return
        u._run(["docker", "tag", self.updater_id, shared_updater_image()], check=True)
        main = u.m.load(MAIN)
        if "updater" in u.running(main):       # nothing runs inside it here, so it is simply recreated on the new image
            u._run(u.m.compose(main, "up", "-d", "--no-deps", "--force-recreate", "updater"), env=u.m.compose_env(main))
            u.out("The updater container runs the new release too.")


def image_labels(run: Callable[..., Any], ref: str) -> dict[str, str]:
    return rel.Verifier(run).labels(ref)


def current_release(m: Instances, u: Updater) -> dict[str, Any]:
    """What the main copy runs: {"mode": registry|local, "version", "image", "reason"}."""
    main = m.load(MAIN)
    iid = u.container_image(main, "server") or u.image_id(m.image_env(main)["KELO_IMAGE"])
    labels = image_labels(m.run, iid) if iid else {}
    if read_env(main.env, "BROWSER") == "chrome":
        return {"mode": "local", "version": labels.get(rel.VERSION_LABEL) or None, "image": iid, "reason": "chrome"}
    if labels.get(rel.RELEASE_LABEL):
        return {"mode": "registry", "version": labels.get(rel.VERSION_LABEL) or labels[rel.RELEASE_LABEL], "image": iid, "reason": None}
    return {"mode": "local", "version": labels.get(rel.VERSION_LABEL) or None, "image": iid, "reason": "local_build"}


def terminal_source(m: Instances, choice: str = "auto") -> RegistrySource | None:
    """`assistant update` from the terminal: None (build here from the source) unless the copy runs release images (or
    --from-release asks for them). Uses cosign from this computer, or the official cosign image."""
    if choice == "source":
        return None
    u = Updater(m)
    try:
        now = current_release(m, u)
    except InstanceError:
        return None
    if choice != "release" and now["mode"] != "registry":
        return None
    env = m.load(MAIN).env
    registry = read_env(env, "KELO_REGISTRY") or rel.DEFAULT_REGISTRY
    url = read_env(env, "KELO_RELEASES_URL") or rel.DEFAULT_RELEASES_URL
    try:
        release = rel.fetch(url, registry)
    except rel.ReleaseError as e:
        raise UpdateError(f"could not read the release list: {e}") from None
    if not rel.newer(release.version, now["version"]) and choice != "release":
        raise UpdateError(f"already up to date (version {now['version']}); nothing to do")
    key = read_env(env, "KELO_COSIGN_KEY") or None
    m.out(f"Updating to release {release.version} from {registry} (signed images; nothing is built here).")
    return RegistrySource(release, rel.Verifier(m.run, cosign=rel.cosign_command(), key=key), terminal=True)


# ---------------------------------------------------------------------------------------------------------------- the service
def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


class Service:
    def __init__(self, root: str | Path, *, token: str, registry: str = rel.DEFAULT_REGISTRY, releases_url: str = rel.DEFAULT_RELEASES_URL,
                 run: Callable[..., Any] = subprocess.run, verifier: rel.Verifier | None = None,
                 fetch: Callable[[str, str], rel.Release] | None = None, clock: Callable[[], float] = time.time,
                 health_timeout: float = 180.0, host: str | None = None, swap: Callable[[dict[str, Any]], None] | None = None,
                 updater_factory: Callable[..., Updater] | None = None, threaded: bool = True,
                 popen: Callable[..., Any] = subprocess.Popen, own_compose: Path = sf.OWN_COMPOSE, own_known: Path = sf.OWN_KNOWN):
        if len(token) < 16:
            raise RuntimeError("UPDATER_TOKEN must be set (16+ characters); `assistant setup` creates it")
        self.root = Path(root).resolve()
        self.token = token
        self.registry = rel.check_registry(registry)
        self.releases_url = releases_url
        self.run, self.clock, self.health_timeout = run, clock, health_timeout
        self.verifier = verifier or rel.Verifier(run, key=os.environ.get("KELO_COSIGN_KEY") or None)
        self.fetch = fetch or (lambda url, registry: rel.fetch(url, registry))
        self.host = host or socket.gethostname()
        self.swap_fn = swap or self._launch_swap
        self.updater_factory = updater_factory or Updater
        self.threaded = threaded
        self.popen = popen
        self.cli_threads: dict[str, threading.Thread] = {}
        self.cli_cancel: dict[str, threading.Event] = {}
        self.cli_procs: dict[str, Any] = {}
        self.dir = self.root / "instances" / ".updater"
        self.lock = threading.Lock()          # state.json read-modify-write
        self.starting = threading.Lock()      # one start at a time
        self.thread: threading.Thread | None = None
        self.own_compose, self.own_known = Path(own_compose), Path(own_known)   # the release's setup file and its known list
        self.setup_thread: threading.Thread | None = None
        self.setup_next = 0.0                  # the clock time of the next setup look (SETUP_RETRY_SECONDS apart while busy)
        self.setup_finished = False            # True once a look got an answer that ends the catch-up for this start
        self.setup_retry_asked = False         # the server's nightly check asked for a retry of a rolled-back setup upgrade (decision D)
        self.setup_note: dict[str, str] | None = None   # why the setup upgrade waits (shown in status as setup_upgrade)

    # ------------------------------------------------------------------ state
    def load(self) -> dict[str, Any]:
        try:
            data = json.loads((self.dir / STATE).read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def save(self, data: dict[str, Any]) -> None:
        _write_json(self.dir / STATE, data)

    def _patch_job(self, **changes: Any) -> dict[str, Any]:
        with self.lock:
            st = self.load()
            job = dict(st.get("job") or {})
            job.update(changes)
            st["job"] = job
            self.save(st)
            return job

    def manager(self, out: Callable[[str], None] = lambda s: None) -> Instances:
        m = Instances(self.root, run=self.run, out=out)
        m.skip_services = frozenset({"updater"})
        return m

    def updater(self, m: Instances, **kw: Any) -> Updater:
        return self.updater_factory(m, http=ExecHttp(m), clock=self.clock, health_timeout=self.health_timeout, **kw)

    # ------------------------------------------------------------------ reading
    def status(self) -> dict[str, Any]:
        st = self.load()
        m = self.manager()
        u = self.updater(m)
        try:
            now = current_release(m, u)
        except InstanceError:
            now = {"mode": "local", "version": None, "reason": "not_set_up"}
        latest = st.get("latest") if isinstance(st.get("latest"), dict) else None
        job = st.get("job") if isinstance(st.get("job"), dict) else None
        if job and job.get("state") == "running" and not self._job_alive(job):
            job = self._patch_job(state="failed", error="the updater stopped in the middle of this job; see `kelo backups`",
                                  finished_at=self.clock())
        point = next(iter(u.targets(m.load(MAIN), server=now.get("image"))), None) if (self.root / ".env").is_file() else None
        return {
            "mode": now["mode"], "reason": now.get("reason"), "current": now.get("version"),
            "latest": latest, "update_available": bool(now["mode"] == "registry" and latest and rel.newer(latest.get("version"), now.get("version"))),
            "checked_at": st.get("checked_at"), "check_error": st.get("check_error"),
            "job": {k: v for k, v in job.items() if k != "log"} | {"log": (job.get("log") or [])[-30:]} if job else None,
            "rollback": {"available": bool(point and point.get("images")), "version": (point or {}).get("version"),
                         "created_at": (point or {}).get("created")},
            "registry": self.registry,
            "restart_after": self._restart_after(),
            "setup_upgrade": self.setup_note,
            "setup_retry_pending": self._setup_held() and not self.setup_retry_asked,
        }

    def _restart_after(self) -> float:
        """How long a release update took from its start to its restart, measured in past updates (update_gate.UpdateTimes);
        0.0 when none was measured. The server's auto-update uses it as the window for work that starts by itself (R3.1)."""
        return UpdateTimes(self.root / "instances").expected("release")

    def _job_alive(self, job: dict[str, Any]) -> bool:
        """A job marked running is real while this process runs it, or while the swap container finishes it (its heartbeat)."""
        if self.thread is not None and self.thread.is_alive():
            return True
        beat = float(job.get("heartbeat") or job.get("started_at") or 0)
        return self.clock() - beat < 3 * HEARTBEAT + (SWAP_TIMEOUT if job.get("step") == "self_update" else 0)

    def check(self) -> dict[str, Any]:
        try:
            r = self.fetch(self.releases_url, self.registry)
        except rel.ReleaseError as e:
            with self.lock:
                st = self.load()
                st.update(checked_at=self.clock(), check_error=str(e))
                self.save(st)
            return self.status()
        with self.lock:
            st = self.load()
            st.update(checked_at=self.clock(), check_error=None,
                      latest={"version": r.version, "date": r.date, "channel": r.channel, "notes": r.notes, "min_app": r.min_app})
            self.save(st)
        return self.status()

    # ------------------------------------------------------------------ starting a job
    def _cli_download_running(self) -> str | None:
        """The CLI whose download is running in this process (its thread is alive), or None."""
        for cli, th in self.cli_threads.items():
            if th is not None and th.is_alive():
                return cli
        return None

    def _busy(self) -> bool:
        if self.thread is not None and self.thread.is_alive():
            return True
        if any(th is not None and th.is_alive() for th in self.cli_threads.values()):
            return True
        job = self.load().get("job") or {}
        return job.get("state") == "running" and self._job_alive(job)

    def start(self, action: str) -> dict[str, Any]:
        if action not in ("update", "rollback"):
            raise Refused("unknown", "unknown command", 404)
        if not self.starting.acquire(blocking=False):
            raise Refused("busy", "an update or rollback is already starting")
        try:
            return self._start(action)
        finally:
            self.starting.release()

    def _start(self, action: str) -> dict[str, Any]:
        with self.lock:
            if self._busy():
                cli = self._cli_download_running()
                if cli:
                    raise Refused(
                        "busy",
                        f"a {CLI_NAMES[cli]} download is running: cancel it in the app (My -> Model) or run `kelo updater off` on the server computer"
                        " (do not turn the updater off while the step is restarting the server)",
                    )
                raise Refused("busy", "an update or rollback is already running")
            holder = UpdateLock(self.manager(), host=self.host).holder()
            if holder:
                raise Refused("busy", f"an update or rollback started on the server machine is running ({holder})")
        m = self.manager()
        u = self.updater(m)
        now = current_release(m, u)
        target: str | None = None
        release: rel.Release | None = None
        if now["mode"] != "registry":
            raise Refused("local", "this computer builds Kelo from the source files: update or roll it back there with `kelo update` / `kelo rollback`")
        if action == "update":
            try:
                release = self.fetch(self.releases_url, self.registry)
            except rel.ReleaseError as e:
                raise Refused("no_release", f"could not read the release list: {e}") from None
            if not rel.newer(release.version, now.get("version")):
                raise Refused("up_to_date", f"already up to date (version {now.get('version')})")
            target = release.version
        else:
            point = next(iter(u.targets(m.load(MAIN), server=now.get("image"))), None)
            if not point or not point.get("images"):
                raise Refused("no_rollback", "there is no rollback point yet (an update makes one before it changes anything)")
            target = point.get("version")
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(self.clock()))
        job = {"id": f"{stamp}-{secrets.token_hex(2)}", "action": action, "state": "running", "step": "queued", "progress": PROGRESS["queued"],
               "from": now.get("version"), "to": target, "error": None, "data_restored": False, "started_at": self.clock(),
               "heartbeat": self.clock(), "finished_at": None, "log": [], "self_update": None}
        with self.lock:
            st = self.load()
            if release is not None:
                st.update(checked_at=self.clock(), check_error=None,
                          latest={"version": release.version, "date": release.date, "channel": release.channel, "notes": release.notes,
                                  "min_app": release.min_app})
            st["job"] = job
            self.save(st)
        if self.threaded:
            self.thread = threading.Thread(target=self._job, args=(action, release), daemon=True, name=f"kelo-{action}")
            self.thread.start()
        else:
            self._job(action, release)
        return self.status()

    # ------------------------------------------------------------------ running a job
    def _log(self, line: str) -> None:
        with self.lock:
            st = self.load()
            job = st.get("job") or {}
            job["log"] = [*(job.get("log") or []), line[:500]][-MAX_LOG:]
            job["heartbeat"] = self.clock()
            st["job"] = job
            self.save(st)

    def _step(self, name: str) -> None:
        step = APP_STEP.get(name, name)
        with self.lock:
            st = self.load()
            job = st.get("job") or {}
            job.update(step=step, progress=max(int(job.get("progress") or 0), PROGRESS.get(step, 0)), heartbeat=self.clock())
            st["job"] = job
            self.save(st)

    def _job(self, action: str, release: rel.Release | None) -> None:
        m = self.manager(out=self._log)
        lock = UpdateLock(m, host=self.host)
        stop = threading.Event()
        try:
            lock.acquire()
        except InstanceError as e:
            self._patch_job(state="failed", error=str(e), finished_at=self.clock())
            return

        def beat() -> None:
            while not stop.wait(HEARTBEAT):
                lock.touch()
                self._patch_job(heartbeat=self.clock())
        threading.Thread(target=beat, daemon=True).start()
        swapping = False
        try:
            if action == "update":
                assert release is not None
                swapping = self._update(m, release)
            else:
                self._rollback(m)
        except Exception as e:  # noqa: BLE001 - the job always ends with a state the app can show
            self._log(f"error: {type(e).__name__}: {e}")
            self._patch_job(state="failed", error=f"{type(e).__name__}: {e}"[:300], finished_at=self.clock())
        finally:
            stop.set()
            lock.release()
        if swapping:
            self._start_swap()

    def _update(self, m: Instances, release: rel.Release) -> bool:
        """True when the updater itself moves to the new release next (the swap)."""
        source = RegistrySource(release, self.verifier)
        u = self.updater(m, source=source, step=self._step)
        names = [MAIN, *m.names()]            # the main copy first: the rest only when it came back healthy
        u.update(names)
        res = u.result
        outcome = res.get("outcome")
        if outcome != "done":
            if res.get("failed") and res.get("failed") != MAIN:
                outcome = "done"               # the main copy runs the new release; one extra copy went back
                self._patch_job(warning=f"the copy {res['failed']} could not start on {release.version} and went back: {res.get('problem')}")
            else:
                self._patch_job(state=outcome or "failed", error=res.get("problem"), data_restored=bool(res.get("data_restored")),
                                finished_at=self.clock(), progress=100)
                return False
        with self.lock:
            st = self.load()
            st["release"] = {"version": release.version, "images": {c: i.digest for c, i in release.images.items()}, "at": self.clock()}
            self.save(st)
        mine = self.own_image()
        if source.updater_id and mine and source.updater_id != mine:
            self._patch_job(step="self_update", progress=PROGRESS["self_update"],
                            self_update={"state": "pending", "from": mine, "to": source.updater_id})
            return True
        self._patch_job(state="done", step="done", progress=100, finished_at=self.clock())
        return False

    def _rollback(self, m: Instances) -> None:
        u = self.updater(m, step=self._step)
        main = m.load(MAIN)
        point = next(iter(u.targets(main)), {})
        names = [MAIN, *[n for n in m.names() if self._goes_back_with(next(iter(u.targets(m.load(n))), {}), point)]]
        restored = False
        for name in names:
            rc = u.rollback(name, yes=True, ask=None)
            restored = restored or bool(u.result.get("data_restored"))
            if rc != 0:
                self._patch_job(state="rollback_failed" if u.result.get("changed") else "failed", error=u.result.get("problem"),
                                data_restored=restored, finished_at=self.clock(), progress=100)
                return
        self._patch_job(state="done", step="done", progress=100, data_restored=restored, finished_at=self.clock())

    @staticmethod
    def _goes_back_with(point: dict[str, Any], main: dict[str, Any]) -> bool:
        """An extra copy goes back with the main copy when its point is from the same update, or when it puts back the same setup
        file (compose.yml is shared by every copy)."""
        if point.get("id") and point.get("id") == main.get("id"):
            return True
        mine, theirs = point.get("setup"), main.get("setup")
        return isinstance(mine, dict) and isinstance(theirs, dict) and bool(mine.get("file")) and mine.get("file") == theirs.get("file")

    # ------------------------------------------------------------------ the setup catch-up (2.2 A, 2.3 steps 7-11)
    def setup_tick(self) -> None:
        """Called every few seconds by attach_loop; never blocks (the round runs in its own thread). It starts nothing while an update,
        a rollback or the swap runs (the swap holds the update lock until this updater is healthy), nor before setup_next."""
        if self.setup_finished or (self.setup_thread is not None and self.setup_thread.is_alive()):
            return
        if self.clock() < self.setup_next:
            return
        if self._setup_held() and not self.setup_retry_asked:     # a rolled-back upgrade waits for the server's nightly ask (D)
            return
        if self._busy() or UpdateLock(self.manager(), host=self.host).holder():
            return
        if self.threaded:
            self.setup_thread = threading.Thread(target=self.run_setup_round, daemon=True, name="setup")
            self.setup_thread.start()
        else:
            self.run_setup_round()

    def run_setup_round(self) -> str:
        """One round: the health gate (not for a resumed upgrade), then catch_up_setup. Returns the round's result."""
        try:
            if not self.own_compose.is_file():
                result = "not_needed"
            else:
                if SetupFiles(self.root).state().get("state") not in ("writing", "restarting"):
                    m = self.manager()
                    problem = self.updater(m).healthy(m.load(MAIN))
                    if problem is not None:
                        print(f"setup catch-up: the server is not healthy yet ({problem})"[:300], flush=True)
                        self.setup_note = {"state": "waiting", "reason": f"the server is not healthy yet ({problem}); Kelo looks again "
                                           f"in {SETUP_RETRY_SECONDS // 60} minutes"}
                        self.setup_next = self.clock() + SETUP_RETRY_SECONDS
                        return "not_healthy"
                result = self.catch_up_setup()
        except Exception as e:  # noqa: BLE001 - printed without secrets; the next look tries again
            print(f"setup catch-up: {type(e).__name__}: {e}"[:300], flush=True)
            result = "busy"
            self.setup_note = {"state": "waiting", "reason": f"the setup update stopped with an error ({type(e).__name__}); Kelo looks "
                               f"again in {SETUP_RETRY_SECONDS // 60} minutes"}
        if result in ("waiting_for_work", "busy"):
            self.setup_next = self.clock() + SETUP_RETRY_SECONDS
        elif result != "rolled_back":                                   # rolled back: held until the server's nightly ask (D)
            self.setup_finished = True
        if result not in ("waiting_for_work", "busy", "not_healthy"):
            self.setup_note = None
            self.setup_retry_asked = False                              # a rolled-back upgrade waits again for the next ask
        return result

    def _setup_held(self) -> bool:
        """True while setup.json says the last setup upgrade was rolled back or its rollback did not work (kept across restarts). Only
        the server's nightly ask (setup_retry) starts it again; a restart never does (Decision D, review 3 point 1)."""
        return SetupFiles(self.root).state().get("state") in ("rolled_back", "rollback_failed")

    def setup_retry(self) -> bool:
        """Decision D: the server's nightly check asks for a rolled-back setup upgrade to be tried again. Returns False when none waits.
        Only this call retries it: a restart of the updater never does."""
        if not self._setup_held():
            return False
        self.setup_retry_asked, self.setup_next, self.setup_finished = True, 0.0, False
        return True

    def catch_up_setup(self) -> str:
        """Upgrades compose.yml to the release's own file when the copies already run that release (the images came with an
        older updater). Returns not_needed, busy, waiting_for_work, refused, done, rolled_back or rollback_failed."""
        if not self.own_compose.is_file():
            return "not_needed"
        files = SetupFiles(self.root)
        st = files.state()
        resuming = st.get("state") in ("writing", "restarting")       # an upgrade that stopped after it began (2.5)
        m = self.manager()
        u = self.updater(m)
        if self._busy() or UpdateLock(m, host=self.host).holder():
            return "busy"
        now = current_release(m, u)
        if now.get("mode") != "registry":
            return "not_needed"
        own = image_labels(self.run, self.own_image() or "").get(rel.VERSION_LABEL)
        if not own or now.get("version") != own:                      # the copies run another release: nothing to match
            return "not_needed"
        try:
            own_text = self.own_compose.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return "not_needed"
        known = sf.known_fingerprints(self.own_known) or sf.known_fingerprints(self.root / sf.KNOWN_IN_REPO)
        insts = [m.load(name) for name in [MAIN, *m.names()]]
        if resuming:                                                   # a pin on the images of the cut run's own point was written by its
            for i in insts:                                            # own failure rollback (cut before it dropped it): not a hold
                run = (u.point(i) or {}).get("setup_run")
                if (isinstance(run, dict) and run.get("id") == st.get("stamp")
                        and read_env(i.env, "KELO_IMAGE") == (run.get("images") or {}).get("KELO_IMAGE", {}).get("tag")):
                    remove_env(i.env, list(IMAGE_VARS))
        if any(read_env(i.env, "KELO_IMAGE") for i in insts):         # a copy held at a rollback point is never raised (on every path,
            return "not_needed"                                        # a cut run too); the next update clears the holds and the setup
        if resuming:
            old = self._recorded_text(files, st)
            if old is None:                                            # the backup record is gone or does not match its file
                if st.get("to_fingerprint") == sf.fingerprint(files.text()):
                    return self._finish_unrecorded(m, u, insts, files, own)
                resuming = False                                       # compose.yml was not replaced yet: nothing to undo, plan again
            else:
                disk = sf.fingerprint(files.text())                    # what is on disk decides which steps are left (point A)
                if disk not in (sf.fingerprint(old), sf.fingerprint(own_text)):
                    return self._refuse_resume(files, own)             # changed by hand since the cut: left as it is
                try:
                    change = sf.plan(old, own_text, known)
                except sf.SetupRefused as e:                           # a refusal is not "already done": reported as refused
                    return self._refuse_resume(files, own, f"the setup update was cut off and Kelo did not finish it: {e}")
                if change is None:                                     # the file is the release's already: nothing is left to do
                    files.save_state(state="done", reason="already the release's setup file")
                    return "not_needed"
                stamp = str(st.get("stamp") or time.strftime("%Y%m%d-%H%M%S", time.localtime(self.clock())))
        if not resuming:
            local = files.text()
            try:
                change = sf.plan(local, own_text, known)
            except sf.SetupRefused as e:
                fp = sf.fingerprint(local)
                if files.state().get("refused_fingerprint") != fp:            # one failed job per hand-changed file, not one per look
                    self._setup_job(files, "failed", str(e), own)
                    files.save_state(state="refused", refused_fingerprint=fp, reason=str(e))
                return "refused"
            if change is None:
                if st.get("state") in _UNFINISHED_SETUP:                  # nothing left to change: a state left behind is cleared (H, review 3 point 2)
                    files.save_state(state="done", reason="already the release's setup file")
                return "not_needed"
            for inst in insts:                                             # no copy may be in the middle of work (Q4: wait)
                items, problem = WorkGate(u, yes=True, ask=None).read(inst, UpdateTimes(self.root / "instances").expected("release"))
                if items or problem:
                    # O5: another person's copy shows kind, state and time only (WorkGate.line with names only on the main copy)
                    shown = [WorkGate.line(i, inst.is_main).strip()[2:] for i in items]
                    names = ", ".join(shown) if shown else "the work list"
                    self.setup_note = {"state": "waiting", "reason": f"work is running ({names}): the setup update waits until nothing "
                                       f"runs; Kelo looks again in {SETUP_RETRY_SECONDS // 60} minutes"}
                    return "waiting_for_work"
            stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(self.clock()))
        lock = UpdateLock(m, host=self.host)
        try:
            lock.acquire()
        except InstanceError:
            return "busy"
        try:
            t = self.clock()
            job = {"id": f"{stamp}-{secrets.token_hex(2)}", "action": "update", "state": "running", "step": "queued",
                   "progress": PROGRESS["queued"], "from": own, "to": own, "error": None, "data_restored": False, "started_at": t,
                   "heartbeat": t, "finished_at": None, "log": [], "self_update": None}
            with self.lock:
                cur = self.load()
                cur["job"] = job
                self.save(cur)
            u2 = self.updater(m, step=self._step)
            rc = u2.setup_upgrade(insts, change, release_version=own, stamp=stamp, resume=resuming)
            outcome = str(u2.result.get("outcome") or "failed")
            self._patch_job(state=outcome, step="done" if rc == 0 else "rollback", progress=100, finished_at=self.clock(),
                            error=None if rc == 0 else u2.result.get("problem"), data_restored=bool(u2.result.get("data_restored")))
            return outcome
        except Exception as e:  # noqa: BLE001 - the job always ends with a state the app can show
            self._patch_job(state="failed", error=f"{type(e).__name__}: {e}"[:300], finished_at=self.clock(), progress=100)
            return "failed"
        finally:
            lock.release()

    def _refuse_resume(self, files: SetupFiles, own: str, reason: str | None = None) -> str:
        """A cut-off upgrade that cannot go on (compose.yml is neither the file it replaced nor the release's, or its file cannot be
        checked): nothing is changed; the owner is told."""
        reason = reason or ("the setup update was cut off and compose.yml was changed by hand since, so Kelo did not replace it "
                            "(run the installer again to get the new setup files, then update)")
        self._setup_job(files, "failed", reason, own)
        files.save_state(state="refused", refused_fingerprint=sf.fingerprint(files.text()), reason=reason)
        return "refused"

    @staticmethod
    def _recorded_text(files: SetupFiles, st: dict[str, Any]) -> str | None:
        """The text of the backup an interrupted upgrade recorded, when the file is there and matches its fingerprint; else None."""
        rec = st.get("record")
        if not isinstance(rec, dict) or not rec.get("file"):
            return None
        try:
            text = (files.dir / str(rec["file"])).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        return text if sf.fingerprint(text) == rec.get("fingerprint") else None

    def _finish_unrecorded(self, m: Instances, u: Updater, insts: list[Instance], files: SetupFiles, own: str) -> str:
        """An upgrade cut off after compose.yml was replaced, whose backup record is gone: the file cannot be undone. Every copy is
        checked against the always-on services and the volumes of the file that is there. The outcome is recorded either way."""
        lay = sf.layout(files.text())
        need = tuple(s for s, profiled in lay.services.items() if not profiled)
        lock = UpdateLock(m, host=self.host)
        try:
            lock.acquire()
        except InstanceError:
            return "busy"
        try:
            problems = [p for p in (u.healthy(inst, need=need, volumes=tuple(sorted(lay.volumes))) for inst in insts) if p]
            if not problems:
                files.save_state(state="done", reason="finished after a cut-off: its backup record was missing")
                self._setup_job(files, "done", "finished after a cut-off (the backup record was missing)", own)
                return "done"
            reason = f"the setup update was cut off and its backup record is missing, so it cannot be undone: {problems[0]}"
            files.save_state(state="rollback_failed", reason=reason)
            self._setup_job(files, "rollback_failed", reason, own)
            return "rollback_failed"
        finally:
            lock.release()

    def _setup_job(self, files: SetupFiles, job_state: str, message: str, own: str) -> None:
        """Writes a finished job that tells the owner about the setup update: a refusal (Q1, state failed) or an outcome that needs a
        look. The caller saves setup.json."""
        t = self.clock()
        job = {"id": f"setup-{secrets.token_hex(2)}", "action": "update", "state": job_state, "step": "queued" if job_state == "failed"
               else "done", "progress": 0 if job_state == "failed" else 100, "from": own, "to": own, "error": message if job_state != "done"
               else None, "data_restored": False, "started_at": t, "heartbeat": t, "finished_at": t, "log": [], "self_update": None}
        with self.lock:
            cur = self.load()
            cur["job"] = job
            self.save(cur)

    # ------------------------------------------------------------------ the main copy's server on updater-net
    def _networks(self, container: str) -> list[str]:
        r = self.run(["docker", "inspect", "-f", "{{json .NetworkSettings.Networks}}", container], capture_output=True, text=True)
        try:
            nets = json.loads((r.stdout or "").strip() or "{}") if r.returncode == 0 else {}
        except ValueError:
            nets = {}
        return list(nets) if isinstance(nets, dict) else []

    def attach_server(self) -> bool:
        """Connects the main copy's server container to this updater's internal network (updater-net), which compose.yml gives to
        the updater only, so no other copy has it. Checked every few seconds: a recreated server container is attached again.
        True when it attached one just now."""
        net = next((n for n in self._networks(self.host) if n.endswith("_updater-net")), None)
        if not net:
            return False
        m = self.manager()
        try:
            main = m.load(MAIN)
        except InstanceError:
            return False
        r = self.run(m.compose(main, "ps", "-q", "server"), cwd=m.root, capture_output=True, text=True, env=m.compose_env(main))
        cid = next(iter((r.stdout or "").split()), "") if r.returncode == 0 else ""
        if not cid or net in self._networks(cid):
            return False
        return self.run(["docker", "network", "connect", net, cid], capture_output=True, text=True).returncode == 0

    # ------------------------------------------------------------------ CLI sidecars
    def _patch_cli_job(self, cli: str, **changes: Any) -> dict[str, Any]:
        with self.lock:
            st = self.load()
            jobs = st.setdefault("cli_jobs", {}).setdefault(MAIN, {})
            job = dict(jobs.get(cli) or {})
            job.update(changes)
            jobs[cli] = job
            self.save(st)
            return job

    def _cli_log(self, cli: str, line: str) -> None:
        """One line of a job's log. Only a job that is still listed gets it (a job that has ended is never brought back)."""
        with self.lock:
            st = self.load()
            jobs = st.get("cli_jobs", {}).get(MAIN, {})
            job = jobs.get(cli)
            if job is None:
                return
            job = dict(job)
            job["log"] = [*(job.get("log") or []), line[:500]][-MAX_LOG:]
            job["heartbeat"] = self.clock()
            jobs[cli] = job
            self.save(st)

    def _touch_cli_job(self, cli: str) -> None:
        """The heartbeat of a job that is still listed: it never writes a job back once it has ended."""
        with self.lock:
            st = self.load()
            jobs = st.get("cli_jobs", {}).get(MAIN, {})
            job = jobs.get(cli)
            if job is None:
                return
            jobs[cli] = {**job, "heartbeat": self.clock()}
            self.save(st)

    def cli_status(self) -> dict[str, Any]:
        m = self.manager()
        u = self.updater(m)
        images = CliImages(m, u, popen=self.popen, wait_limit=HEARTBEAT)
        try:
            inst = m.load(MAIN)
        except InstanceError:
            inst = None

        st = self.load()
        cli_jobs = st.get("cli_jobs", {}).get(MAIN, {})
        cli_measured = st.get("cli_measured", {})

        # the copy's running services, read once: None = unknown (inside the updater the updater itself always runs in the main
        # copy's project, so an empty answer cannot mean "the copy is stopped"; only a failed lookup could, and it is unknown)
        services: list[str] | None = []
        services_error: str | None = None
        if inst is not None:
            try:
                services = images.services_running(inst)
            except LookupFailed as e:
                services, services_error = None, str(e)

        res: dict[str, Any] = {}
        for cli in CLIS:
            job = cli_jobs.get(cli)
            if job and job.get("state") in ("downloading", "removing"):
                th = self.cli_threads.get(cli)
                alive = th is not None and th.is_alive()
                beat = float(job.get("heartbeat") or job.get("started_at") or 0)
                if not alive and self.clock() - beat >= 3 * HEARTBEAT:
                    job = self._patch_cli_job(
                        cli,
                        state="failed",
                        error="the updater stopped in the middle of this job",
                        finished_at=self.clock(),
                    )

            # each fact: True / False, or None when its docker lookup failed (unknown is never "no")
            unknown: list[str] = []
            profile: bool | None = images.profile_on(inst, cli) if inst is not None else False
            image: bool | None = False
            if inst is not None:
                try:
                    image = images.image_present(images.tag(inst, cli))
                except LookupFailed as e:
                    image = None
                    unknown.append(str(e))
            running: bool | None = (f"{cli}-cli" in services) if services is not None else None
            if running is None and services_error:
                unknown.append(services_error)
            facts = (profile, image, running)
            if job and job.get("state") in ("downloading", "removing"):
                state = job["state"]
            elif all(f is True for f in facts):              # real state wins: a failed record next to a ready copy is stale
                state = "ready"
            elif False not in facts:                         # nothing says "not ready", but something could not be read
                state = "failed"
            elif job and job.get("state") == "failed":
                state = "failed"
            else:
                state = "absent"
            error = None
            if state == "failed":
                error = ("; ".join(unknown) if False not in facts and unknown else job.get("error") if job else None)
            restart = False
            if inst is not None and state in ("absent", "failed"):
                try:
                    restart = images.restart_needed(inst)
                except LookupFailed:
                    restart = True                           # unknown is never "no restart": the confirm says it may come

            meas = cli_measured.get(cli) or {}
            last_rm = st.get("cli_last_remove", {}).get(cli) or {}
            res[cli] = {
                "state": state,
                # the first start restarts the server when the copy has no runner token: the app and the terminal say so beforehand
                "restart": restart,
                "step": job.get("step") if job and job.get("state") in ("downloading", "removing") else None,
                "error": error,
                "started_at": job.get("started_at") if job else 0.0,
                "finished_at": job.get("finished_at") if job else 0.0,
                "profile": profile,
                "image": image,
                "running": running,
                "login_removed": last_rm.get("login_removed"),
                "warning": last_rm.get("warning"),
                "remove_error": last_rm.get("error") if last_rm.get("ok") is False else None,
                "cancel_late": bool(st.get("cli_late_cancel", {}).get(cli)),
                "measured": {
                    "bytes": meas.get("bytes"),
                    "seconds": meas.get("seconds"),
                },
            }
        return res

    def cli_start(self, cli: str, action: str) -> tuple[int, dict[str, Any]]:
        if cli not in CLIS or action not in ("download", "remove", "remove-with-login", "cancel"):
            raise Refused("unknown", "unknown command", 404)
        m = self.manager()
        u = self.updater(m)
        images = CliImages(m, u, popen=self.popen, wait_limit=HEARTBEAT)
        inst = m.load(MAIN)
        code = images.refuse(inst)
        if code:
            raise Refused(code, f"this copy cannot manage subscription CLIs ({code})", 403)
        if action == "cancel":
            return self._cancel_cli(cli)
        if action == "download" and self.cli_status()[cli]["state"] == "ready":
            return 200, self.cli_status()

        if not self.starting.acquire(blocking=False):
            raise Refused("busy", "an update or download is already starting")
        try:
            with self.lock:
                if self._busy():
                    raise Refused("busy", "an update, rollback or CLI job is already running")
                holder = UpdateLock(self.manager(), host=self.host).holder()
                if holder:
                    raise Refused("busy", f"an update or rollback started on the server machine is running ({holder})")
                if any(t is not None and t.is_alive() for t in self.cli_threads.values()):
                    raise Refused("busy", "another CLI job is currently running")

            if action == "download":
                # a lookup that fails here raises LookupFailed: 409 {"code": "error"} before any job or change
                if not images.image_present(images.tag(inst, cli)):
                    need, free = images.need(inst, cli)
                    if free is not None and free < need:
                        raise Refused(
                            "disk",
                            f"not enough free disk: {_size(need)} needed, {_size(free)} free",
                            409,
                            extra={"need": need, "free": free},
                        )

            with self.lock:
                st = self.load()
                st.setdefault("cli_last_remove", {}).pop(cli, None)
                st.setdefault("cli_late_cancel", {}).pop(cli, None)
                job = {
                    "state": "downloading" if action == "download" else "removing",
                    "step": "preparing",
                    "error": None,
                    "started_at": self.clock(),
                    "heartbeat": self.clock(),
                    "finished_at": None,
                    "log": [],
                }
                st.setdefault("cli_jobs", {}).setdefault(MAIN, {})[cli] = job
                self.save(st)

            if action == "download":
                self.cli_cancel[cli] = threading.Event()        # only a download is cancelled (the app's cancel); a removal is not
            else:
                self.cli_cancel.pop(cli, None)                  # an earlier download's event is not this job's cancel
            if self.threaded:
                th = threading.Thread(target=self._cli_job, args=(cli, action), daemon=True, name=f"kelo-cli-{cli}")
                self.cli_threads[cli] = th
                th.start()
            else:
                self._cli_job(cli, action)
            return 202, self.cli_status()
        finally:
            self.starting.release()

    def _cancel_cli(self, cli: str) -> tuple[int, dict[str, Any]]:
        """The app's cancel of a download; it answers what is true.
        - A download runs (its record says downloading): the cancel is set and stops the step that can be stopped, 202. A second
          cancel only sets the same event again: the undo of a start is never registered for the cancel, so it runs to its end.
        - A removal runs: 409 busy (a removal is not cancelled).
        - The download's record is gone but its thread runs and nothing cancelled it: the start has ended (ready), so the cancel
          is too late: cancel_late is recorded, 202.
        - Everything else (nothing runs; or the thread only finishes a job that ended failed, cancelled or as a removal): nothing
          changes, 200 + the status as it is (cancel_late only as recorded by a cancel that reached a running download)."""
        th = self.cli_threads.get(cli)
        if th is None or not th.is_alive():
            return 200, self.cli_status()
        stop = None
        answer = 200
        with self.lock:
            st = self.load()
            job = st.get("cli_jobs", {}).get(MAIN, {}).get(cli)
            state = (job or {}).get("state")
            ev = self.cli_cancel.get(cli)
            if state == "removing":
                raise Refused("busy", "a removal is running; it cannot be cancelled")
            if ev is not None and state == "downloading":
                ev.set()
                stop, answer = self.cli_procs.get(cli), 202
            elif ev is not None and job is None and not ev.is_set():
                st.setdefault("cli_late_cancel", {})[cli] = True        # the start has ended: a late cancel
                self.save(st)
                ev.set()
                stop, answer = self.cli_procs.get(cli), 202
        if stop is not None:
            stop_step(stop)
        return answer, self.cli_status()

    def _cli_job(self, cli: str, action: str) -> None:
        held = False
        u: Updater | None = None
        lock: UpdateLock | None = None
        stop = threading.Event()
        beat_thread: threading.Thread | None = None
        try:
            m = self.manager()
            lock = UpdateLock(m, host=self.host)
            u = self.updater(m)
            images = CliImages(m, u, popen=self.popen, wait_limit=HEARTBEAT)
            inst = m.load(MAIN)
            lock.acquire()
            held = True

            def beat() -> None:
                while not stop.wait(HEARTBEAT):
                    lock.touch()
                    self._touch_cli_job(cli)

            beat_thread = threading.Thread(target=beat, daemon=True)
            beat_thread.start()
            if action == "download":
                self._cli_download(m, u, images, inst, cli)
            else:
                res = images.remove(inst, cli, login=(action == "remove-with-login"))
                self._finish_remove(cli, res=res)
        except CliCancelled:
            with self.lock:
                st = self.load()
                st.get("cli_jobs", {}).get(MAIN, {}).pop(cli, None)
                self.save(st)
        except BaseException as e:
            error = str(e) if isinstance(e, UpdateError) else f"{type(e).__name__}: {e}"   # our own reasons are sentences already
            self._cli_log(cli, f"error: {error}")
            if action == "download":
                self._patch_cli_job(cli, state="failed", error=error[:300], finished_at=self.clock())
            else:
                self._finish_remove(cli, error=error)
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise
        finally:
            stop.set()
            if beat_thread is not None:
                beat_thread.join()
            if held and lock is not None:
                lock.release()

    def _cli_download(self, m: Instances, u: Updater, images: CliImages, inst: Instance, cli: str) -> None:
        """Build (unless this computer has the image), then start. A cancel that comes after the build ends keeps the image and
        starts nothing; a cancel that comes after the start ended is too late: the copy is ready, and GET /cli says cancel_late."""
        tag = images.tag(inst, cli)
        cancel_ev = self.cli_cancel.get(cli) or threading.Event()
        if not images.image_present(tag):                       # LookupFailed: the job fails before anything is built
            self._patch_cli_job(cli, step="building", heartbeat=self.clock())
            t0 = self.clock()
            try:
                images.build(
                    cli,
                    log=lambda line: self._cli_log(cli, line),
                    cancelled=cancel_ev,
                    inst=inst,
                    procs=self.cli_procs,
                )
            except BaseException:                               # a failed or cancelled build: Kelo's dangling layers go (F1-5)
                self._prune_after_failed_download(u)
                raise
            measured_bytes = u.image_size(tag)
            measured_seconds = round(self.clock() - t0, 1)
            with self.lock:
                st = self.load()
                st.setdefault("cli_measured", {})[cli] = {
                    "bytes": measured_bytes,
                    "seconds": measured_seconds,
                    "at": self.clock(),
                }
                self.save(st)
        if cancel_ev.is_set():
            raise CliCancelled(f"download of {cli} was cancelled")
        images.turn_on(
            inst, cli, cancelled=cancel_ev, procs=self.cli_procs, log=lambda line: self._cli_log(cli, line),
            step=lambda name: self._patch_cli_job(cli, step=name, heartbeat=self.clock()),
        )
        with self.lock:
            st = self.load()
            if cancel_ev.is_set():
                st.setdefault("cli_late_cancel", {})[cli] = True
            st.get("cli_jobs", {}).get(MAIN, {}).pop(cli, None)
            self.save(st)

    def _prune_after_failed_download(self, u: Updater) -> None:
        """A failed or cancelled build can leave Kelo's dangling layers: the existing safe prune (Kelo's own images only)."""
        try:
            u.prune_untagged()
        except Exception:
            pass

    def _finish_remove(self, cli: str, *, res: dict[str, Any] | None = None, error: str | None = None) -> None:
        """A removal ends: its job goes, and cli_last_remove says whether it worked (the app shows a failure, GET /cli `remove_error`)."""
        with self.lock:
            st = self.load()
            jobs = st.get("cli_jobs", {}).get(MAIN, {})
            jobs.pop(cli, None)
            if error is None:
                st.setdefault("cli_last_remove", {})[cli] = {"ok": True, **(res or {})}
            else:
                st.setdefault("cli_last_remove", {})[cli] = {
                    "ok": False, "error": error[:300], "login_removed": False, "warning": None,
                }
            self.save(st)

    # ------------------------------------------------------------------ the updater updating itself
    def own_image(self) -> str | None:
        r = self.run(["docker", "inspect", "-f", "{{.Image}}", self.host], capture_output=True, text=True)
        return (r.stdout or "").strip() or None if r.returncode == 0 else None

    def _start_swap(self) -> None:
        job = self.load().get("job") or {}
        try:
            self.swap_fn(job)
        except Exception as e:  # noqa: BLE001 - the copies are updated; only the updater stays on its old image
            self._patch_job(state="done", step="done", progress=100, finished_at=self.clock(),
                            self_update={**(job.get("self_update") or {}), "state": "failed", "error": f"{type(e).__name__}: {e}"[:200]})

    def _launch_swap(self, job: dict[str, Any]) -> None:
        su = job.get("self_update") or {}
        new, old = su.get("to"), su.get("from")
        if not (isinstance(new, str) and isinstance(old, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", new) and re.fullmatch(r"sha256:[0-9a-f]{64}", old)):
            raise UpdateError("no updater image to move to")
        # Docker-only (the user and group ids below map the container to its host user); moves into DockerHost in phase 1
        sock = os.environ.get("KELO_DOCKER_SOCKET") or "/var/run/docker.sock"
        groups = sorted(set(os.getgroups()) - {os.getgid()})
        env = [a for v in (UPDATER_VAR, *IMAGE_VARS) if os.environ.get(v) for a in ("-e", f"{v}={os.environ[v]}")]
        cmd = ["docker", "run", "-d", "--rm", "--name", f"kelo-updater-swap-{job.get('id', 'x')}", "--network", "none", "--read-only",
               "--tmpfs", "/tmp", "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true", "--label", "chat.kelo.updater-swap=1",
               "--user", f"{os.getuid()}:{os.getgid()}", *(a for g in groups for a in ("--group-add", str(g))),
               "-v", f"{sock}:/var/run/docker.sock", "-v", f"{os.environ.get('KELO_ROOT_HOST') or self.root}:{self.root}", "-w", str(self.root),
               *(["-e", f"KELO_ROOT_HOST={os.environ['KELO_ROOT_HOST']}"] if os.environ.get("KELO_ROOT_HOST") else []),
               "-e", "HOME=/tmp", "-e", "DOCKER_CONFIG=/tmp/.docker", *env,
               "--entrypoint", "python", new, "-m", "assistant.updater_service", "swap", "--root", str(self.root),
               "--new", new, "--old", old]
        r = self.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            raise UpdateError(f"could not start the one-shot updater: {((r.stderr or '').strip().splitlines() or ['?'])[-1][:200]}")
        self._log("The new updater is taking over (one-shot container).")


def swap(root: Path, new: str, old: str, *, run: Callable[..., Any] = subprocess.run, clock: Callable[[], float] = time.time,
         sleep: Callable[[float], None] = time.sleep, timeout: float = SWAP_TIMEOUT) -> int:
    """The one-shot copy of the NEW updater image: tag it, recreate the `updater` service on it, wait until it is healthy, and put the
    old image back when it is not. Writes how it went into the job of state.json."""
    svc = Service(root, token="x" * 16, run=run, clock=clock, threaded=False)
    m = svc.manager(out=svc._log)
    main = m.load(MAIN)
    lock = UpdateLock(m, host=socket.gethostname())
    for _ in range(30):
        try:
            lock.acquire()
            break
        except InstanceError:
            sleep(1)
    tag = shared_updater_image()

    def up(image: str) -> bool:
        run(["docker", "tag", image, tag], capture_output=True, text=True)
        r = run(m.compose(main, "up", "-d", "--no-deps", "--force-recreate", "updater"), cwd=m.root, capture_output=True, text=True,
                env=m.compose_env(main))
        if r.returncode != 0:
            return False
        deadline = clock() + timeout
        while clock() < deadline:
            ps = run(m.compose(main, "ps", "-q", "updater"), cwd=m.root, capture_output=True, text=True, env=m.compose_env(main))
            cid = (ps.stdout or "").split()[0] if ps.returncode == 0 and (ps.stdout or "").split() else ""
            if cid:
                h = run(["docker", "inspect", "-f", "{{.Image}} {{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}", cid],
                        capture_output=True, text=True)
                got = (h.stdout or "").split()
                if len(got) == 2 and got[0] == image and got[1] in ("healthy", "running"):
                    return True
            svc._patch_job(heartbeat=clock())
            sleep(2)
        return False

    try:
        if up(new):
            svc._patch_job(state="done", step="done", progress=100, finished_at=clock(),
                           self_update={"state": "done", "from": old, "to": new})
            svc._log("The updater runs the new release.")
            return 0
        svc._log("The new updater did not become healthy; putting the previous one back.")
        back = up(old)
        svc._patch_job(state="done", step="done", progress=100, finished_at=clock(),
                       self_update={"state": "failed", "from": old, "to": new, "restored": back,
                                    "error": "the new updater did not become healthy"})
        return 1
    finally:
        lock.release()


# ---------------------------------------------------------------------------------------------------------------- HTTP
CLI_PATHS = {f"/cli/{c}/{a}": (c, a) for c in CLIS for a in ("download", "remove", "remove-with-login", "cancel")}


class Handler(BaseHTTPRequestHandler):
    server_version = "kelo-updater"
    sys_version = ""
    service: Service

    def log_message(self, format: str, *args: Any) -> None:   # noqa: A002 - no request log (nothing secret, but nothing useful)
        return

    def _send(self, code: int, body: dict[str, Any]) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self) -> bool:
        scheme, _, value = (self.headers.get("Authorization") or "").partition(" ")
        return scheme.lower() == "bearer" and secrets.compare_digest(value.encode(), self.service.token.encode())

    def _no_input(self) -> bool:
        """Every command is fixed: no query string, and no body other than nothing or {}."""
        if urlsplit(self.path).query:
            return False
        n = self.headers.get("Content-Length")
        if self.headers.get("Transfer-Encoding"):
            return False
        try:
            size = int(n or 0)
        except ValueError:
            return False
        if size > 64:
            return False
        raw = self.rfile.read(size) if size else b""
        if not raw.strip():
            return True
        try:
            return json.loads(raw) == {}
        except ValueError:
            return False

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if path == "/healthz":
            return self._send(200, {"ok": True})
        if path not in ("/status", "/cli"):
            return self._send(404, {"detail": "not found"})
        if not self._authorized():
            return self._send(401, {"detail": "invalid or missing bearer token"})
        if urlsplit(self.path).query:
            return self._send(422, {"detail": "this updater takes no parameters"})
        if path == "/status":
            return self._send(200, self.service.status())
        if path == "/cli":
            return self._send(200, self.service.cli_status())

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        cli_action = CLI_PATHS.get(path)
        if path not in ("/check", "/update", "/rollback", "/setup-retry") and cli_action is None:
            return self._send(404, {"detail": "not found"})
        if not self._authorized():
            return self._send(401, {"detail": "invalid or missing bearer token"})
        if not self._no_input():
            return self._send(422, {"detail": "this updater takes no parameters"})
        try:
            if cli_action is not None:
                cli, action = cli_action
                code, body = self.service.cli_start(cli, action)
                return self._send(code, body)
            if path == "/check":
                return self._send(200, self.service.check())
            if path == "/setup-retry":                       # decision D: the nightly ask for a rolled-back setup upgrade
                asked = self.service.setup_retry()
                return self._send(202 if asked else 200, {"asked": asked})
            return self._send(202, self.service.start(path[1:]))
        except Refused as e:
            return self._send(e.status, {"detail": e.detail, "code": e.code, **e.extra})
        except (InstanceError, UpdateError, rel.ReleaseError) as e:
            return self._send(409, {"detail": str(e), "code": "error"})

    def _refuse(self) -> None:
        self._send(405, {"detail": "method not allowed"})

    do_PUT = do_DELETE = do_PATCH = _refuse   # noqa: N815


def make_server(service: Service, host: str = "0.0.0.0", port: int = PORT) -> ThreadingHTTPServer:   # noqa: S104 - internal network only
    handler = type("BoundHandler", (Handler,), {"service": service})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    return srv


def attach_loop(service: Service, every: float = 5.0) -> None:
    while True:
        try:
            service.attach_server()
        except Exception:  # noqa: BLE001 - the next look tries again
            pass
        try:
            service.setup_tick()               # the setup catch-up (never blocks: its round runs in its own thread)
        except Exception:  # noqa: BLE001 - the next look tries again
            pass
        time.sleep(every)


KELO_REFRESH_SECONDS = 6 * 3600


def kelo_loop(service: Service, every: float = KELO_REFRESH_SECONDS, *, refresh: Callable[..., Any] | None = None,
              sleep: Callable[[float], None] = time.sleep, rounds: int | None = None) -> None:
    """Every few hours: each copy on a Kelo address asks for its own name again (kelo_address.kelo_refresh), so a tunnel the broker parked
    while the copy was offline, or one that is gone, is made again and the tunnel container gets the new token by itself."""
    from . import kelo_address     # not connect: that needs httpx and segno, which the updater image does not have
    refresh = refresh or kelo_address.kelo_refresh
    n = 0
    while rounds is None or n < rounds:
        n += 1
        try:
            m = service.manager()
            for name in [MAIN, *m.names()]:
                try:
                    note = refresh(m, m.load(name))
                    if note:
                        print(f"kelo address of {name}: {note}", flush=True)
                except Exception:  # noqa: BLE001 - the next copy, and the next round, go on
                    pass
        except Exception:  # noqa: BLE001
            pass
        sleep(every)


def main(argv: list[str] | None = None) -> int:
    import argparse

    p = argparse.ArgumentParser(prog="kelo-updater")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--port", type=int, default=PORT)
    w = sub.add_parser("swap")
    w.add_argument("--root", required=True)
    w.add_argument("--new", required=True)
    w.add_argument("--old", required=True)
    h = sub.add_parser("healthcheck")
    h.add_argument("--port", type=int, default=PORT)
    args = p.parse_args(argv)
    root = Path(os.environ.get("KELO_ROOT") or "/kelo-not-set-up")
    if args.cmd == "healthcheck":
        import urllib.request
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{args.port}/healthz", timeout=3)   # noqa: S310
            return 0
        except OSError:
            return 1
    if args.cmd == "swap":
        return swap(Path(args.root), args.new, args.old)
    if not os.environ.get("KELO_ROOT") or not (root / "compose.yml").is_file():
        print("error: KELO_ROOT is not set or has no compose.yml: run `assistant updater setup` on the server machine "
              "(it mounts the Kelo folder at the same path as on the host)", file=sys.stderr)
        return 1
    service = Service(root, token=os.environ.get("UPDATER_TOKEN", ""), registry=os.environ.get("KELO_REGISTRY") or rel.DEFAULT_REGISTRY,
                      releases_url=os.environ.get("KELO_RELEASES_URL") or rel.DEFAULT_RELEASES_URL)
    srv = make_server(service, port=args.port)
    threading.Thread(target=attach_loop, args=(service,), daemon=True, name="attach").start()
    threading.Thread(target=kelo_loop, args=(service,), daemon=True, name="kelo").start()
    print(f"kelo updater listening on :{args.port} (registry {service.registry})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

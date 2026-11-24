"""The work room's own small program: runs code and installs packages for the assistant server, inside the `workroom` container.

Standard library only (the work room image does not carry this project's dependencies). It listens on a Unix socket in a volume
that only the server and the work room mount; the work room has no network at all (compose: network_mode none). Nothing secret is
ever in this container: no ASSISTANT_TOKEN, no keys, no database. The server sends code and input files, gets back the output and the
files the code wrote to $OUT_DIR, and the pictures it wrote to $VIEW_DIR (those go back to the model only; the server never keeps them).
Every job starts from an empty /work, and every process a job left behind is killed after it.

Installing (pip / npm into /tools, the persistent volume) is the only time anything leaves the machine: the agent opens a loopback
port that forwards to the server's install proxy (proxy.sock in the same volume), which lets through only package registries, and
only while the server has armed it for this one install with a one-time password. /work is empty during an install.

    POST /run      {"language": python|bash|node, "code", "files": [{"name", "b64"}], "timeout_s"?, "job"?}   (no time limit unless timeout_s is given)
                   -> {"exit_code", "stdout", "stderr", "timed_out", "killed_for", "duration_s", "files": [{"name", "bytes", "b64"}],
                       "skipped": [{"name", "bytes", "reason"}], "views": [{"name", "bytes", "b64"}],
                       "skipped_views": [{"name", "bytes", "reason"}]}
    POST /stop     {"job"?, "wait"?} -> {"ok"}   (ends that job, or whatever runs; with "wait" answers once the room is free)
    POST /install  {"kind": pip|npm, "packages": [...], "proxy_password", "timeout_s", "job"?} -> {"exit_code", "output", "killed_for", "installed": [{"name", "version"}]}
    POST /uninstall {"kind", "packages"} -> {"exit_code", "output"}
    POST /list     {"kind"?} -> {"pip": [{"name", "version"}], "npm": [...]}
    POST /reset    {} -> {"ok"}   (empties /tools/py and /tools/npm, for a reinstall after an update)
    GET  /health   -> {"ok", "build", "busy", "tools_bytes"}

A job also ends when the server closes the connection it was asked on (nobody waits for its result any more).
"""

from __future__ import annotations

import base64
import ctypes
import json
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

from assistant.hosting import processes
from assistant.hosting.capacity import DISK_KEEP_FREE_BYTES
from assistant.hosting.channels import LocalChannel, workroom_agent_channel, workroom_proxy_channel

SOCK_DIR = Path(os.environ.get("WORKROOM_SOCKET_DIR", "/run/workroom"))

WORK = Path(os.environ.get("WORKROOM_WORK", "/work"))
TOOLS = Path(os.environ.get("WORKROOM_TOOLS", "/tools"))
def _build_id() -> str:
    try:   # stamped when the image's programs were installed: a new stamp means user-installed packages must be put back
        return Path("/opt/workroom/build").read_text().strip() or "dev"
    except OSError:
        return os.environ.get("WORKROOM_BUILD", "dev")


BUILD = _build_id()
PY_SITE = f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"


def disk_limit(environ: Any) -> int | None:
    """Bytes one job may write under /work (and /tools may hold): WORKROOM_DISK when the owner set a size; unset or 0 = no cap."""
    raw = str(environ.get("WORKROOM_DISK") or "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else None


DISK_LIMIT = disk_limit(os.environ)

OUT_KEEP_HEAD, OUT_KEEP_TAIL = 48_000, 16_000      # characters of stdout / stderr returned (start and end)
MAX_OUT_FILES, MAX_OUT_FILE, MAX_OUT_TOTAL = 20, 20 * 1024**2, 50 * 1024**2
MAX_VIEWS, MAX_VIEW_BYTES, MAX_VIEW_TOTAL = 8, 8 * 1024**2, 24 * 1024**2     # pictures in $VIEW_DIR, shown to the model only
VIEW_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp")
MAX_REQUEST = 120 * 1024**2
INSTALL_TIMEOUT = 600
LANGS = {"python": ("main.py", ["python3", "main.py"]), "bash": ("main.sh", ["bash", "main.sh"]), "node": ("main.js", ["node", "main.js"])}
# what pip / npm accept as a package to install: a name with an optional version (no URLs, paths, options or extras with spaces)
PIP_SPEC = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}(\[[A-Za-z0-9,._-]{1,60}\])?((==|>=|<=|~=|!=|<|>)[A-Za-z0-9.*+!_-]{1,40})?$")
NPM_SPEC = re.compile(r"^(@[a-z0-9][a-z0-9._-]{0,60}/)?[a-z0-9][a-z0-9._-]{0,100}(@[A-Za-z0-9.^~<>=*_+-]{1,40})?$")
SAFE_NAME = re.compile(r"[^A-Za-z0-9._\-가-힣 ()]+")

UNFINISHED = ".unfinished-install"   # in /tools while pip or npm changes it; left there only when that did not end by itself


def requester_gone(conn: Any) -> bool:
    """True when the server closed the connection it sent the running job on (it stopped waiting: the turn was stopped, its request
    broke, or the server process ended). Never blocks. False when the connection cannot be looked at."""
    try:
        ready, _, _ = select.select([conn], [], [], 0)
    except (OSError, ValueError, TypeError):
        return False
    if not ready:
        return False
    try:
        return conn.recv(1, socket.MSG_PEEK) == b""       # the request body was read whole: readable now means closed
    except BlockingIOError:
        return False
    except OSError:
        return True


class JobStop:
    """Who holds the work room, and whether that job must end now: the server asked (POST /stop, for this job or for whatever runs),
    or the server that asked for the job is gone. One job at a time: begin() takes the room and names its job in one step, so a stop
    can never fall between the two. run_process() asks is_set() each time it looks at the job. One per agent (JOB_STOP)."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._asked = threading.Event()
        self._held = False             # a job holds the room (begin() to end())
        self._job = ""                 # id the server gave the running job ("" = none given)
        self._conn: Any = None         # the running job's connection to the server
        self._early: set[str] = set()  # ids stopped before their job took the room

    def begin(self, job: str, conn: Any, timeout: float | None = None) -> bool:
        """Wait up to `timeout` seconds (None: as long as it takes) for the room, then hold it for `job`. False when it stayed busy."""
        with self._cond:
            if not self._cond.wait_for(lambda: not self._held, timeout):
                return False
            self._held, self._job, self._conn = True, job, conn
            self._asked.clear()
            if job and job in self._early:
                self._early.discard(job)
                self._asked.set()
            return True

    def end(self) -> None:
        with self._cond:
            self._held, self._job, self._conn = False, "", None
            self._asked.clear()
            self._cond.notify_all()

    def busy(self) -> bool:
        with self._cond:
            return self._held

    def wait_free(self) -> None:
        """Return once no job holds the room."""
        with self._cond:
            self._cond.wait_for(lambda: not self._held)

    def ask(self, job: str = "") -> None:
        """POST /stop. Without an id: whatever holds the room now (nothing, when it is free). With an id: that job, now or when it starts."""
        with self._cond:
            if not job:
                if self._held:
                    self._asked.set()
            elif self._held and job == self._job:
                self._asked.set()
            else:
                self._early.add(job)

    def is_set(self) -> bool:
        conn = self._conn
        return self._asked.is_set() or (conn is not None and requester_gone(conn))


JOB_STOP = JobStop()


def safe_name(name: str) -> str:
    base = SAFE_NAME.sub("_", Path(str(name).replace("\\", "/")).name).strip(" .")
    return base[:120] or "file"


def clip(text: str) -> str:
    if len(text) <= OUT_KEEP_HEAD + OUT_KEEP_TAIL:
        return text
    return text[:OUT_KEEP_HEAD] + f"\n[... {len(text) - OUT_KEEP_HEAD - OUT_KEEP_TAIL} characters cut ...]\n" + text[-OUT_KEEP_TAIL:]


def tree_bytes(root: Path) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total


def empty_dir(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for p in root.iterdir():
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p, ignore_errors=True)
        else:
            try:
                p.unlink()
            except OSError:
                pass


def sweep() -> int:
    """Kill every process in this container except this program and PID 1 (tini): nothing a job started outlives it."""
    me, n = os.getpid(), 0
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or int(entry) in (me, 1):
            continue
        try:
            os.kill(int(entry), signal.SIGKILL)
            n += 1
        except (ProcessLookupError, PermissionError):
            pass
    return n


def job_env(job: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    """The whole environment a job sees, built from nothing (never this program's own environment)."""
    env = {
        "PATH": f"{TOOLS}/py/bin:{TOOLS}/npm/node_modules/.bin:/usr/local/bin:/usr/bin:/bin",
        "HOME": str(job / "home"), "TMPDIR": str(job / "tmp"), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
        "PYTHONPATH": str(TOOLS / "py" / PY_SITE), "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1",
        "NODE_PATH": f"{TOOLS}/npm/node_modules", "MPLBACKEND": "Agg", "MPLCONFIGDIR": str(job / "home" / ".mpl"),
        "IN_DIR": str(job / "in"), "OUT_DIR": str(job / "out"), "VIEW_DIR": str(job / "view"), "SAL_USE_VCLPLUGIN": "svp",
    }
    env.update(extra or {})
    return env


def job_limits() -> processes.ProcessLimits:
    """What every job's process may not do: dump core, write a file bigger than the disk cap, create files others can read."""
    return processes.ProcessLimits(file_size_limit_bytes=DISK_LIMIT, allow_core_dumps=False, umask=0o077)


def disk_left(path: Path) -> int | None:
    """Free bytes on the disk that holds `path` (what this program may still write there), or None when it cannot be read."""
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None


def disk_almost_full(path: Path) -> bool:
    """True when the disk under `path` has less than DISK_KEEP_FREE_BYTES free: a job writing there is stopped before it takes the
    room the Kelo server's database and the system need (the same margin uploads and the library keep)."""
    left = disk_left(path)
    return left is not None and left < DISK_KEEP_FREE_BYTES


def run_process(argv: list[str], cwd: Path, env: dict[str, str], timeout: float | None, watch: Path | None = None, *,
                stop: Any = None, keep_free: Path | None = None) -> dict[str, Any]:
    """Run one job's program. `watch`: the folder a run writes (the owner's WORKROOM_DISK size is checked there); `keep_free`: the
    folder whose disk must keep DISK_KEEP_FREE_BYTES free (default: `watch`). killed_for: "stopped", "timeout", "disk", "disk_full"."""
    started = time.monotonic()
    free_on = keep_free if keep_free is not None else watch
    proc = processes.start_group(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 limits=job_limits())
    bufs: dict[str, list[bytes]] = {"out": [], "err": []}
    sizes = {"out": 0, "err": 0}
    cap = (OUT_KEEP_HEAD + OUT_KEEP_TAIL) * 4

    def reader(stream: Any, key: str) -> None:
        tail = bytearray()
        for chunk in iter(lambda: stream.read1(65536), b""):
            if sizes[key] < cap:
                bufs[key].append(chunk[: cap - sizes[key]])
            else:
                tail = (tail + chunk)[-OUT_KEEP_TAIL * 4:]
            sizes[key] += len(chunk)
        if tail:
            bufs[key].append(b"\n[... output cut ...]\n" + bytes(tail))

    threads = [threading.Thread(target=reader, args=(proc.stdout, "out"), daemon=True),
               threading.Thread(target=reader, args=(proc.stderr, "err"), daemon=True)]
    for t in threads:
        t.start()
    killed_for = ""
    while proc.poll() is None:
        if stop is not None and stop.is_set():
            killed_for = "stopped"
        elif timeout is not None and time.monotonic() - started > timeout:
            killed_for = "timeout"
        elif watch is not None and DISK_LIMIT is not None and tree_bytes(watch) > DISK_LIMIT:
            killed_for = "disk"
        elif free_on is not None and disk_almost_full(free_on):
            killed_for = "disk_full"
        if killed_for:
            processes.stop_group(proc)
            break
        time.sleep(0.2)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
    for t in threads:
        t.join(timeout=5)
    dec = lambda k: clip(b"".join(bufs[k]).decode("utf-8", "replace"))  # noqa: E731
    return {"exit_code": proc.returncode, "stdout": dec("out"), "stderr": dec("err"), "timed_out": killed_for == "timeout",
            "killed_for": killed_for, "duration_s": round(time.monotonic() - started, 2)}


def collect_outputs(out: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Files the code left in $OUT_DIR (subfolders flattened into names), within the size caps."""
    files, skipped, total = [], [], 0
    found = []
    for dirpath, dirs, names in os.walk(out):
        dirs[:] = sorted(d for d in dirs if not os.path.islink(os.path.join(dirpath, d)))
        for n in sorted(names):
            p = Path(dirpath) / n
            if p.is_symlink() or not p.is_file():
                continue
            rel = p.relative_to(out).as_posix()
            found.append((rel, p))
    for rel, p in found:
        size = p.stat().st_size
        name = safe_name(rel.replace("/", "_"))
        if size == 0:
            skipped.append({"name": name, "bytes": 0, "reason": "empty"})
        elif len(files) >= MAX_OUT_FILES:
            skipped.append({"name": name, "bytes": size, "reason": f"more than {MAX_OUT_FILES} files"})
        elif size > MAX_OUT_FILE:
            skipped.append({"name": name, "bytes": size, "reason": f"larger than {MAX_OUT_FILE // 1024**2} MB"})
        elif total + size > MAX_OUT_TOTAL:
            skipped.append({"name": name, "bytes": size, "reason": f"all outputs together over {MAX_OUT_TOTAL // 1024**2} MB"})
        else:
            files.append({"name": name, "bytes": size, "b64": base64.b64encode(p.read_bytes()).decode()})
            total += size
    return files, skipped


def collect_views(view: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Pictures the code left in $VIEW_DIR, by name, within the caps. Subfolders, links and other kinds of file are ignored."""
    views, skipped, total = [], [], 0
    if not view.is_dir():
        return views, skipped
    cands = sorted((p for p in view.iterdir() if not p.is_symlink() and p.is_file() and p.suffix.lower() in VIEW_SUFFIXES),
                   key=lambda p: p.name)
    for p in cands:
        size = p.stat().st_size
        name = safe_name(p.name)
        if len(views) >= MAX_VIEWS:
            skipped.append({"name": name, "bytes": size, "reason": f"more than {MAX_VIEWS} pictures"})
        elif size > MAX_VIEW_BYTES:
            skipped.append({"name": name, "bytes": size, "reason": f"larger than {MAX_VIEW_BYTES // 1024**2} MB"})
        elif total + size > MAX_VIEW_TOTAL:
            skipped.append({"name": name, "bytes": size, "reason": f"all pictures together over {MAX_VIEW_TOTAL // 1024**2} MB"})
        else:
            views.append({"name": name, "bytes": size, "b64": base64.b64encode(p.read_bytes()).decode()})
            total += size
    return views, skipped


def do_run(body: dict[str, Any]) -> dict[str, Any]:
    lang = str(body.get("language", ""))
    if lang not in LANGS:
        return {"error": f"language must be one of {', '.join(LANGS)}"}
    try:
        raw = body.get("timeout_s")
        timeout = max(1, int(raw)) if raw not in (None, "") else None
    except (TypeError, ValueError):
        timeout = None
    sweep()
    empty_dir(WORK)
    job = WORK / "job"
    for d in ("in", "out", "view", "home", "tmp"):
        (job / d).mkdir(parents=True, exist_ok=True)
    for f in body.get("files") or []:
        (job / "in" / safe_name(f.get("name", ""))).write_bytes(base64.b64decode(f.get("b64", "")))
    script, argv = LANGS[lang]
    (job / script).write_text(str(body.get("code", "")), encoding="utf-8")
    try:
        result = run_process(argv, job, job_env(job), timeout, watch=WORK, stop=JOB_STOP)
    finally:
        sweep()
    result["files"], result["skipped"] = collect_outputs(job / "out")
    result["views"], result["skipped_views"] = collect_views(job / "view")
    empty_dir(WORK)
    return result


# ---------------------------------------------------------------------------------------------- installing
class Forwarder:
    """127.0.0.1:<port> -> the server's install proxy socket. Lives only for one install."""

    def __init__(self, target: LocalChannel):
        self.target = target
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(32)
        self.port = self.sock.getsockname()[1]
        self.stopped = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while not self.stopped:
            try:
                client, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._pipe_pair, args=(client,), daemon=True).start()

    def _pipe_pair(self, client: socket.socket) -> None:
        try:
            upstream = self.target.connect()
        except OSError:
            client.close()
            return

        def pump(a: Any, b: Any) -> None:
            try:
                while True:
                    data = a.recv(65536)
                    if not data:
                        break
                    b.sendall(data)
            except OSError:
                pass
            finally:
                for s in (a, b):
                    try:
                        s.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

        t = threading.Thread(target=pump, args=(upstream, client), daemon=True)
        t.start()
        pump(client, upstream)
        t.join(timeout=60)
        client.close()
        upstream.close()

    def stop(self) -> None:
        self.stopped = True
        self.sock.close()


def installed(kind: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    if kind == "pip":
        site = TOOLS / "py" / PY_SITE
        if site.is_dir():
            for d in sorted(site.glob("*.dist-info")):
                meta = d / "METADATA"
                name = version = ""
                try:
                    for line in meta.read_text(encoding="utf-8", errors="replace").splitlines():
                        if line.startswith("Name: "):
                            name = line[6:].strip()
                        elif line.startswith("Version: "):
                            version = line[9:].strip()
                        elif not line.strip():
                            break
                except OSError:
                    continue
                if name:
                    out.append({"name": name, "version": version})
    elif kind == "npm":
        mods = TOOLS / "npm" / "node_modules"
        if mods.is_dir():
            dirs = [p for p in mods.iterdir() if p.is_dir() and not p.name.startswith(".")]
            for p in sorted(dirs):
                for d in (sorted(p.iterdir()) if p.name.startswith("@") else [p]):
                    try:
                        pkg = json.loads((d / "package.json").read_text(encoding="utf-8"))
                        out.append({"name": str(pkg.get("name") or d.name), "version": str(pkg.get("version") or "")})
                    except (OSError, ValueError):
                        continue
    return out


def _top_level(kind: str) -> list[str]:
    if kind == "npm":
        try:
            return list(json.loads((TOOLS / "npm" / "package.json").read_text(encoding="utf-8")).get("dependencies", {}))
        except (OSError, ValueError):
            return []
    return []


def check_specs(kind: str, packages: Any) -> list[str] | str:
    if kind not in ("pip", "npm"):
        return "kind must be pip or npm"
    if not isinstance(packages, list) or not packages or len(packages) > 10:
        return "packages: 1 to 10 names"
    rx = PIP_SPEC if kind == "pip" else NPM_SPEC
    bad = [p for p in packages if not isinstance(p, str) or not rx.match(p)]
    return f"not a package name: {bad[0]!r}" if bad else [str(p) for p in packages]


def mark_unfinished(kind: str) -> None:
    """Note in /tools that pip or npm is about to change it; ended_by_itself() removes the note."""
    TOOLS.mkdir(parents=True, exist_ok=True)
    (TOOLS / UNFINISHED).write_text(kind, encoding="utf-8")


def repair_tools() -> str:
    """Undo what a cut-off install or removal left half done (stopped, past its time, or the agent died during it), so the next one
    does the whole job again. pip writes a package's RECORD last: a dist-info without one is a package pip did not finish, and a "~"
    entry is pip's own stash of files it could not put back; both go (pip installs the package in full next time, and an uninstall no
    longer trips on it). npm writes its lock files last and then trusts them over the folders: they go, so the next npm install looks
    at the folders themselves and fetches again what it cannot vouch for. Returns the kind repaired, "" when nothing was unfinished."""
    marker = TOOLS / UNFINISHED
    try:
        kind = marker.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if kind == "pip":
        site = TOOLS / "py" / PY_SITE
        for p in sorted(site.iterdir()) if site.is_dir() else []:
            if p.name.startswith("~") or (p.name.endswith(".dist-info") and p.is_dir() and not (p / "RECORD").exists()):
                if p.is_dir() and not p.is_symlink():
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    p.unlink(missing_ok=True)
    elif kind == "npm":
        for p in (TOOLS / "npm" / "node_modules" / ".package-lock.json", TOOLS / "npm" / "package-lock.json"):
            p.unlink(missing_ok=True)
    marker.unlink(missing_ok=True)
    return kind


def settle_tools(r: dict[str, Any]) -> None:
    """After pip or npm: a run that ended by itself (any exit code it chose) leaves /tools as pip / npm meant; a run that was ended
    (stopped, past its time, killed by a signal) is repaired now."""
    if not r.get("killed_for") and (r.get("exit_code") or 0) >= 0:
        (TOOLS / UNFINISHED).unlink(missing_ok=True)
    else:
        repair_tools()


def do_install(body: dict[str, Any]) -> dict[str, Any]:
    kind = str(body.get("kind", ""))
    specs = check_specs(kind, body.get("packages"))
    if isinstance(specs, str):
        return {"error": specs}
    password = str(body.get("proxy_password", ""))
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", password):
        return {"error": "missing install pass"}
    timeout = max(30, min(int(body.get("timeout_s") or INSTALL_TIMEOUT), INSTALL_TIMEOUT))
    sweep()
    empty_dir(WORK)                       # no user files anywhere while the network is on
    repair_tools()                        # an earlier install or removal the agent did not live through
    job = WORK / "install"
    for d in ("home", "tmp"):
        (job / d).mkdir(parents=True, exist_ok=True)
    fwd = Forwarder(workroom_proxy_channel(SOCK_DIR))
    proxy = f"http://kelo:{password}@127.0.0.1:{fwd.port}"
    env = job_env(job, {"HTTPS_PROXY": proxy, "HTTP_PROXY": proxy, "https_proxy": proxy, "http_proxy": proxy, "NO_PROXY": "", "no_proxy": ""})
    env.pop("PYTHONPATH", None)
    try:
        if kind == "pip":
            (TOOLS / "py").mkdir(parents=True, exist_ok=True)
            # -I: nothing from /tools (or the environment) is loaded into pip itself
            argv = ["python3", "-I", "-m", "pip", "install", "--prefix", str(TOOLS / "py"), "--no-cache-dir", "--disable-pip-version-check",
                    "--no-input", "--progress-bar", "off", "--prefer-binary", "--no-warn-script-location", *specs]
        else:
            (TOOLS / "npm").mkdir(parents=True, exist_ok=True)
            (TOOLS / "npm" / ".npmrc").unlink(missing_ok=True)   # no settings left in /tools by earlier code
            env.update({"npm_config_proxy": proxy, "npm_config_https_proxy": proxy, "npm_config_cache": str(job / "npm-cache"),
                        "npm_config_update_notifier": "false"})
            argv = ["npm", "install", "--prefix", str(TOOLS / "npm"), "--ignore-scripts", "--no-audit", "--no-fund", "--userconfig", "/dev/null",
                    "--globalconfig", "/dev/null", "--registry", "https://registry.npmjs.org/", *specs]
        mark_unfinished(kind)
        r = run_process(argv, job, env, timeout, watch=None, stop=JOB_STOP, keep_free=TOOLS)   # packages land in /tools
    finally:
        fwd.stop()
        sweep()
        empty_dir(WORK)
    settle_tools(r)
    tools_bytes = tree_bytes(TOOLS)
    note = f"\n[warning: installed programs now take {tools_bytes // 1024**2} MB, over the work room's {DISK_LIMIT // 1024**2} MB]" \
        if DISK_LIMIT is not None and tools_bytes > DISK_LIMIT else ""
    return {"exit_code": r["exit_code"], "output": clip((r["stdout"] + "\n" + r["stderr"]).strip()) + note, "timed_out": r["timed_out"],
            "killed_for": r["killed_for"], "installed": installed(kind), "tools_bytes": tools_bytes}


def do_uninstall(body: dict[str, Any]) -> dict[str, Any]:
    kind = str(body.get("kind", ""))
    specs = check_specs(kind, body.get("packages"))
    if isinstance(specs, str):
        return {"error": specs}
    sweep()
    empty_dir(WORK)
    job = WORK / "uninstall"
    for d in ("home", "tmp"):
        (job / d).mkdir(parents=True, exist_ok=True)
    repair_tools()
    names = [re.split(r"[=<>!~\[]", s)[0] if kind == "pip" else re.sub(r"(?<=.)@.*$", "", s) for s in specs]
    if kind == "pip":
        argv = ["python3", "-m", "pip", "uninstall", "-y", "--disable-pip-version-check", *names]
    else:
        argv = ["npm", "uninstall", "--prefix", str(TOOLS / "npm"), "--ignore-scripts", "--offline", "--no-audit", "--no-fund",
                "--userconfig", "/dev/null", "--globalconfig", "/dev/null", *names]
    try:
        mark_unfinished(kind)
        r = run_process(argv, job, job_env(job), 120, stop=JOB_STOP)
    finally:
        sweep()
        empty_dir(WORK)
    settle_tools(r)
    return {"exit_code": r["exit_code"], "output": clip((r["stdout"] + "\n" + r["stderr"]).strip()), "installed": installed(kind)}


def do_reset(_: dict[str, Any]) -> dict[str, Any]:
    sweep()
    for d in ("py", "npm"):
        shutil.rmtree(TOOLS / d, ignore_errors=True)
    (TOOLS / UNFINISHED).unlink(missing_ok=True)
    return {"ok": True}


# ---------------------------------------------------------------------------------------------- HTTP on a Unix socket
ROUTES = {"/run": do_run, "/install": do_install, "/uninstall": do_uninstall, "/reset": do_reset,
          "/list": lambda b: {"pip": installed("pip"), "npm": installed("npm"), "top_npm": _top_level("npm")}}


class Handler(BaseHTTPRequestHandler):
    server_version = "workroom"
    sys_version = ""

    def address_string(self) -> str:   # Unix sockets have no client address
        return "server"

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write("workroom: " + (fmt % args) + "\n")

    def _send(self, code: int, obj: dict[str, Any]) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        if self.path != "/health":
            return self._send(404, {"error": "not found"})
        self._send(200, {"ok": True, "build": BUILD, "busy": JOB_STOP.busy(), "disk_limit": DISK_LIMIT})

    def do_POST(self) -> None:  # noqa: N802
        size = int(self.headers.get("Content-Length") or 0)
        if size > MAX_REQUEST:
            return self._send(413, {"error": "request too large"})
        try:
            body = json.loads(self.rfile.read(size) or b"{}")
        except ValueError:
            return self._send(400, {"error": "bad JSON"})
        b = body if isinstance(body, dict) else {}
        if self.path == "/stop":            # never waits for the job lock to ask: it is how a running job is ended
            JOB_STOP.ask(str(b.get("job") or ""))
            if b.get("wait"):
                JOB_STOP.wait_free()        # answered once the stopped job has cleaned up, so the next request finds the room free
            return self._send(200, {"ok": True})
        fn = ROUTES.get(self.path)
        if fn is None:
            return self._send(404, {"error": "not found"})
        if not JOB_STOP.begin(str(b.get("job") or ""), self.connection, timeout=5):
            return self._send(409, {"error": "the work room is busy with another job"})
        try:
            result = fn(b)
        except Exception as e:  # noqa: BLE001 - reported to the server, never crash the agent
            result = {"error": f"{type(e).__name__}: {str(e)[:300]}"}
        finally:
            JOB_STOP.end()
        self._send(200 if "error" not in result else 422, result)


def health_check() -> int:
    """For the container health check: 0 when the agent answers."""
    try:
        s = workroom_agent_channel(SOCK_DIR).connect(timeout_seconds=5)
    except OSError:
        return 1
    try:
        s.sendall(b"GET /health HTTP/1.0\r\n\r\n")
        return 0 if b" 200 " in s.recv(200) else 1
    except OSError:
        return 1
    finally:
        s.close()


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "health":
        sys.exit(health_check())
    try:   # not dumpable: code running as the same user cannot attach to this process or read its memory
        ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)
    except (OSError, AttributeError):
        pass
    srv = workroom_agent_channel(SOCK_DIR).make_server(Handler)   # the server reaches it through the shared group; nobody else mounts this folder
    empty_dir(WORK)
    repair_tools()                        # an install or removal this agent's last run did not live through
    sys.stderr.write(f"workroom: ready (build {BUILD})\n")
    srv.serve_forever()


if __name__ == "__main__":
    main()

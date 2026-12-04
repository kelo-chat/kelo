"""Safe update with automatic rollback (updates.py). Docker is a fake world that keeps images, containers and each copy's data volume
in memory; the in-container helper is simulated there and tested for real (on a temporary folder) at the end."""

import json
import os
import sqlite3
import stat
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from assistant.cli import read_env, write_env
from assistant.instances import IMAGE_VARS, Instances
from assistant.setup_files import layout
from assistant.store import Store, schema_fingerprint
from assistant import updates
from assistant.updates import HELPER, Updater, run_command

VAR_OF = {svc: var for var, (_, svcs) in IMAGE_VARS.items() for svc in svcs}
OLD = {"KELO_IMAGE": "sha256:old-server", "KELO_WORKROOM_IMAGE": "sha256:old-workroom",
       "KELO_CLI_CLAUDE_IMAGE": "sha256:old-claude", "KELO_CLI_AGY_IMAGE": "sha256:old-agy"}


def profile_of(cmd):
    """The --profile an compose command runs with (a sidecar service starts only with its own profile here), or None."""
    return cmd[cmd.index("--profile") + 1] if "--profile" in cmd else None


class World:
    """Fake docker. `bad` image ids never become healthy; `migrates` ids change the schema of a volume when they start."""

    def __init__(self, root):
        self.root = root
        self.images = {IMAGE_VARS[v][0]: i for v, i in OLD.items()}
        self.ids = set(OLD.values())
        self.containers = {}                    # (project, service) -> {"image": id, "running": bool}
        self.volumes = {}                       # project -> {"schema", "data", "backups": [..], "free", "state"}
        self.ports = {}                         # port -> project
        self.log = []
        self.bad, self.migrates = set(), set()
        self.site_only = set()                   # projects that answer 404 on the assistant's routes (site_only.py)
        self.fail_build = None                  # "server" | "workroom" | "claude-cli"
        self.fail_backup = self.fail_up = False
        self.builds = 0
        self.suffix = ""                        # appended to built image ids, so successive builds differ: sha256:new-server-1
        self.image_size = 5 * 2**30             # bytes freed on the disk when an image's last tag goes and nothing uses it
        self.freed = 0
        self.sizes = {}                         # image id -> bytes (`docker image inspect -f {{.Size}}`); others are image_size
        self.used = 0                           # bytes on the disk used by builds and their leftovers (lowers every copy's free)
        self.build_uses = 0                     # bytes each successful compose build command adds to `used`
        self.build_cmds = []                    # each compose build's arguments after the profiles: ["build", "--pull", ..., "claude-cli"]
        self.build_profiles = []                # the profiles each compose build turned on, in the same order
        self.others = {}                        # containers outside the copies (build leftovers, the owner's own): id -> {"status", "labels", "bytes"?}
        self.leftovers = {}                     # what a failing build leaves (Docker's classic builder): moved into `others` when it fails
        self.fail_ls = False                    # `docker container ls` fails
        self.installer_calls = []                 # (project, args) of INSTALLERS_HELPER runs (downloads.py)
        self.work = {}                          # project -> the items its server lists at /api/server-update/work (update_work.py)
        self.work_code = {}                     # project -> HTTP code of that route (default 200)
        self.work_urls = []                     # every work URL asked, in order
        self.after_build = None                 # called once after a successful compose build (work that starts during a build)
        self.server_token = {}                  # project -> whether its running server has CLI_RUNNER_TOKEN (default True; `up` of server sets it)
        self.stuck = set()                      # services that do not start (their container runs nothing)
        self.missing_volumes = set()            # `docker volume inspect` answers "no such volume" for these names

    # -------------------------------------------------------------- helpers
    def resolve(self, ref):
        self.ids |= set(self.images.values())  # an image stays on the computer when its tag goes (until pruned)
        return self.images.get(ref) or (ref if ref in self.ids else None)

    def ok(self, out="", rc=0):
        return subprocess.CompletedProcess([], rc, stdout=out, stderr="" if rc == 0 else "boom")

    def project_of(self, cmd):
        return cmd[cmd.index("-p") + 1] if "-p" in cmd else "main"

    def volume(self, project):
        return self.volumes.setdefault(project, {"schema": "s1", "data": "v1", "backups": [], "free": 50 * 2**30, "state": 2**30})

    def add_copy(self, m, name, *, browser=True, clis=()):
        inst = m.create(name, browser=browser) if name != "main" else m.load("main")
        if clis:
            write_env(inst.env, {"COMPOSE_PROFILES": ",".join(clis)})
        project = inst.project or "main"
        self.ports[inst.server_port] = project
        u = Updater(m)
        for svc in u.services(m.load(name)):
            self.containers[(project, svc)] = {"image": OLD[VAR_OF[svc]], "running": True}
        self.volume(project)
        return m.load(name)

    # -------------------------------------------------------------- docker
    def __call__(self, cmd, cwd=None, capture_output=False, text=False, env=None, check=False, **kw):
        env = env or {}
        if cmd[:2] == ["docker", "inspect"] and any("CLI_RUNNER_TOKEN" in c for c in cmd):
            project = cmd[-1].partition("|")[0]
            r = self.ok("set\n" if self.server_token.get(project, True) else "")
        elif cmd[:2] == ["docker", "compose"]:
            r = self.compose(cmd, env)
        elif cmd[:3] == ["docker", "image", "inspect"] and "{{.Size}}" in cmd:
            iid = self.resolve(cmd[-1])
            r = self.ok(str(self.sizes.get(iid, self.image_size)) if iid else "", 0 if iid else 1)
        elif cmd[:3] == ["docker", "container", "ls"]:
            r = self.container_ls(cmd)
        elif cmd[:3] == ["docker", "container", "rm"]:
            assert "-f" not in cmd and "--force" not in cmd                 # never forced
            for cid in cmd[3:]:
                c = self.others.pop(cid)
                assert c["status"] != "running"
                self.used -= c.get("bytes", 0)
                self.log.append(("rm-container", cid))
            r = self.ok()
        elif cmd[:3] == ["docker", "image", "inspect"]:
            iid = self.resolve(cmd[-1])
            r = self.ok(iid or "", 0 if iid else 1)
        elif cmd[:2] == ["docker", "tag"]:
            iid = self.resolve(cmd[2])
            if iid:
                self.images[cmd[3]] = iid
                self.log.append(("tag", cmd[3]))
            r = self.ok(rc=0 if iid else 1)
        elif cmd[:3] == ["docker", "image", "ls"]:
            pattern = cmd[-1].split("=", 1)[1].rstrip("*")
            r = self.ok("\n".join(t for t in self.images if t.startswith(pattern)))
        elif cmd[:3] == ["docker", "image", "rm"]:
            rc = 0
            for tag in cmd[3:]:
                iid = self.images.get(tag)
                others = [t for t, i in self.images.items() if i == iid and t != tag]
                if iid and not others and any(c["image"] == iid for c in self.containers.values()):
                    rc = 1                      # "conflict: unable to remove repository reference ... container ... is using its referenced image"
                    continue
                self.images.pop(tag, None)
                if iid and not others:
                    self.ids.discard(iid)
                    self.freed += self.image_size
                self.log.append(("rm", tag))
            r = self.ok(rc=rc)
        elif cmd[:3] == ["docker", "image", "prune"]:
            assert "label=chat.kelo.image" in cmd and "dangling=true" in cmd   # only Kelo's own unused images, never the owner's others
            self.log.append(("prune",))
            r = self.ok()
        elif cmd[:2] == ["docker", "inspect"] and len(cmd) > 3 and "Destination" in cmd[3]:
            cid = cmd[-1]
            if "|" in cid:
                proj, svc = cid.split("|")
                cli = svc.split("-")[0]
                return self.ok(f"{proj}_{cli}-home\n")
            return self.ok("")
        elif cmd[:3] == ["docker", "volume", "rm"]:
            assert "-f" not in cmd and "--force" not in cmd
            self.volumes_removed = getattr(self, "volumes_removed", []) + cmd[3:]
            return self.ok()
        elif cmd[:3] == ["docker", "volume", "ls"]:
            filters = [cmd[i + 1] for i, x in enumerate(cmd) if x == "--filter"]
            vol = next((f.split("=", 2)[2] for f in filters if f.startswith("label=com.docker.compose.volume=")), None)
            proj = next((f.split("=", 2)[2] for f in filters if f.startswith("label=com.docker.compose.project=")), None)
            if vol and proj:
                return self.ok(f"{proj}_{vol}\n")
            return self.ok("")
        elif cmd[:2] == ["docker", "inspect"]:
            c = self.containers.get(tuple(cmd[-1].split("|")))
            r = self.ok(c["image"] if c else "", 0 if c else 1)
        elif cmd[:3] == ["docker", "volume", "inspect"]:
            r = self.ok(rc=1 if cmd[-1] in self.missing_volumes else 0)
        elif cmd[:3] == ["docker", "system", "df"]:
            r = self.ok("Images\t40GB\t12GB (30%)\nBuild Cache\t18GB\t18GB\nLocal Volumes\t9GB\t0B (0%)")
        else:
            raise AssertionError(f"unexpected command {cmd}")
        if check and r.returncode:
            raise subprocess.CalledProcessError(r.returncode, cmd)
        return r

    def container_ls(self, cmd):
        """`docker container ls -a` with -q, or with --filter label=/status= and the ID + compose project format."""
        if self.fail_ls:
            return self.ok(rc=1)
        rows = [(f"{p}|{s}", "running" if c["running"] else "exited", {"chat.kelo.image": "1", "com.docker.compose.project": p})
                for (p, s), c in self.containers.items()]
        rows += [(cid, c["status"], c["labels"]) for cid, c in self.others.items()]
        if "-q" in cmd:
            return self.ok("\n".join(cid for cid, _, _ in rows))
        assert '{{.Label "com.docker.compose.project"}}' in cmd[-1]
        flt = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--filter"]
        statuses = {f.split("=", 1)[1] for f in flt if f.startswith("status=")}   # the same key twice is OR in Docker
        labels = [f.split("=", 1)[1] for f in flt if f.startswith("label=")]
        return self.ok("\n".join(f"{cid}\t{lab.get('com.docker.compose.project', '')}" for cid, st, lab in rows
                                 if (not statuses or st in statuses) and all(k in lab for k in labels)))

    def compose(self, cmd, env):
        project = self.project_of(cmd)
        rest = cmd[cmd.index("--env-file") + 2:] if "--env-file" in cmd else cmd[4:]
        profiles = []
        while rest and rest[0] == "--profile":
            profiles.append(rest[1])
            rest = rest[2:]
        verb = rest[0]
        mine = {s: c for (p, s), c in self.containers.items() if p == project}
        if verb == "ps" and "--status" in rest:
            return self.ok("\n".join(s for s, c in mine.items() if c["running"]))
        if verb == "ps":
            if "-q" in rest and "-a" not in rest:            # running containers only (compose ps -q)
                running = rest[-1] in mine and mine[rest[-1]]["running"]
                return self.ok(f"{project}|{rest[-1]}\n" if running else "")
            return self.ok(f"{project}|{rest[-1]}" if rest[-1] in mine else "")
        if verb in ("exec", "run"):
            image = mine["server"]["image"] if verb == "exec" else self.resolve(env["KELO_IMAGE"])
            return self.helper(project, rest[rest.index("-c") + 2:], image)
        if verb == "build":
            self.build_cmds.append(rest)
            self.build_profiles.append(profiles)
            if self.fail_build and self.fail_build in rest:
                for cid, c in self.leftovers.items():   # the classic builder leaves its step containers when a step fails
                    self.others[cid] = c
                    self.used += c.get("bytes", 0)
                return self.ok(rc=1)
            self.builds += 1
            self.used += self.build_uses
            for svc in rest[1:]:
                if svc.startswith("--"):
                    continue
                var = VAR_OF[svc]
                self.images[env[var]] = f"sha256:new-{svc}{self.suffix}"
                self.log.append(("build", svc))
            if self.after_build is not None:
                self.after_build()
            return self.ok()
        if verb == "config":                    # the project's name, as `docker compose config --format json` gives it
            return self.ok(json.dumps({"name": project}))
        if verb == "up":
            self.log.append(("up", project))
            if self.fail_up:
                return self.ok(rc=1)
            only = [s for s in rest[2:] if not s.startswith("-")]
            if "server" in only:                             # a recreated server reads the copy's env file now
                self.server_token[project] = True
            defined = layout((self.root / "compose.yml").read_text()).services if (self.root / "compose.yml").is_file() else {}
            if "--remove-orphans" in rest:      # containers of services the file no longer defines go (their volumes stay)
                self.log.append(("remove-orphans", project))
                for svc in [s for s in mine if s not in defined]:
                    del self.containers[(project, svc)]
                mine = {s: c for (p, s), c in self.containers.items() if p == project}
            for svc, profiled in defined.items():   # a service the file defines (and runs without a profile) and has no container is created
                if profiled or svc in mine or (only and svc not in only) or svc not in VAR_OF:
                    continue
                self.containers[(project, svc)] = {"image": self.resolve(env[VAR_OF[svc]]), "running": False}
            mine = {s: c for (p, s), c in self.containers.items() if p == project}
            for svc in (only or [s for s in mine]):
                if svc not in mine:
                    if svc in ("claude-cli", "agy-cli") and profile_of(cmd) == svc.split("-")[0]:   # a sidecar starts with its profile
                        var = VAR_OF.get(svc)
                        iid = self.resolve(env.get(var, "")) if var else None
                        self.containers[(project, svc)] = {"image": iid or "sha256:cli", "running": True}
                    continue
                iid = self.resolve(env[VAR_OF[svc]])
                assert iid, f"missing image {env[VAR_OF[svc]]}"
                mine[svc].update(image=iid, running=svc not in self.stuck)
                if svc == "server" and iid in self.migrates:
                    self.volume(project)["schema"] = "s2"
                    self.volume(project)["data"] = "v2"
            return self.ok()
        if verb == "down":
            for svc in list(mine):
                del self.containers[(project, svc)]
            self.volumes.pop(project, None)
            return self.ok()
        if verb == "stop":
            for svc in rest[1:] or list(mine):
                mine[svc]["running"] = False
            return self.ok()
        if verb == "rm":
            for svc in rest[1:]:
                if not svc.startswith("-"):
                    self.containers.pop((project, svc), None)
            return self.ok()
        if verb == "config" and "--format" in rest:           # `compose config --format json`: the project's name
            return self.ok(json.dumps({"name": project, "services": {}}))
        raise AssertionError(f"unexpected compose {rest}")

    def helper(self, project, args, image):
        vol = self.volume(project)
        cmd = args[0]
        if args[0] in ("installers", "remove-installers"):   # downloads.INSTALLERS_HELPER: the volume's "files" and "named"
            vol = self.volume(project)
            self.installer_calls.append((project, list(args)))
            if args[0] == "installers":
                return self.ok(json.dumps({"files": vol.get("files", []), "named": vol.get("named")}))
            gone = [n for n in args[2:] if n not in (vol.get("named") or [])]
            vol["files"] = [f for f in vol.get("files", []) if f["name"] not in gone]
            return self.ok(json.dumps({"removed": gone, "failed": []}))
        self.log.append((cmd, project, image))
        if cmd == "info":
            return self.ok(json.dumps({"schema": vol["schema"], "free": vol["free"] + self.freed - self.used, "state": vol["state"], "backups": 0}))
        if cmd == "free":
            return self.ok(json.dumps({"free": vol["free"] + self.freed - self.used}))
        if cmd == "backup":
            if self.fail_backup is True or self.fail_backup == project:
                return self.ok(rc=1)
            bid, label, meta, protect = args[1], args[2], json.loads(args[3]), args[4:]
            b = {**meta, "id": bid, "label": label, "created": 1.0, "schema": vol["schema"], "data": vol["data"], "bytes": 1000}
            vol["backups"] = [x for x in vol["backups"] if x["id"] != bid] + [b]
            keep = {x["id"] for x in vol["backups"][-3:]} | set(protect) | {bid}
            vol["backups"] = [x for x in vol["backups"] if x["id"] in keep]
            return self.ok(json.dumps(b))
        if cmd == "list":
            return self.ok(json.dumps(vol["backups"]))
        if cmd == "restore":
            b = next(x for x in vol["backups"] if x["id"] == args[1])
            vol["schema"], vol["data"] = b["schema"], b["data"]
            self.log.append(("restored", project, b["id"]))
            return self.ok(json.dumps({"id": b["id"], "schema": b["schema"]}))
        raise AssertionError(cmd)

    # -------------------------------------------------------------- http
    def http(self, url, headers=None, timeout=5.0):
        port = int(url.split(":")[2].split("/")[0])
        project = self.ports[port]
        c = self.containers.get((project, "server"))
        if not c or not c["running"] or c["image"] in self.bad:
            return 0, None
        if url.endswith("/api/about"):
            assert headers and headers["Authorization"].startswith("Bearer ") and len(headers["Authorization"]) > 20
            return 200, {"version": "0.1.0", "db": {"ok": True, "schema": self.volume(project)["schema"], "migrations": "done"}}
        if url.endswith("/api/profile") and project in self.site_only:
            return 404, {"error": "site_only"}   # a site copy refuses the assistant's routes (site_only.py)
        if "/api/server-update/work" in url:
            assert headers and headers["Authorization"].startswith("Bearer ")
            self.work_urls.append(url)
            code = self.work_code.get(project, 200)
            return code, ({"items": list(self.work.get(project, [])), "within": 0} if code == 200 else {})
        return 200, {}


class SetupSource:
    """A release source whose incoming updater image holds `new_text` as its compose.yml: what RegistrySource.prepare plans
    (updater_service.py). No image is pulled here, so the copies' images stay the ones the test sets up."""

    builds = False

    def __init__(self, new_text):
        self.new_text, self.setup_plan = new_text, None

    def needed(self, u, insts):
        return []

    def prepare(self, u, insts, clis):
        from assistant import setup_files
        known = setup_files.known_fingerprints(Path(__file__).resolve().parents[2] / "releases" / "compose-hashes.json")
        self.setup_plan = setup_files.plan((u.m.root / "compose.yml").read_text(), self.new_text, known)

    def finish(self, u):
        return None


def setup_fixture(name):
    return (Path(__file__).parent / "fixtures" / "compose" / name).read_text(encoding="utf-8")


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        self.t += 1
        return self.t


def make(tmp_path, **kw):
    (tmp_path / "compose.yml").write_text("services: {}\n")
    (tmp_path / ".env").write_text("BROWSER=chromium\nASSISTANT_TOKEN=owner-token-owner-token-1234\n")
    msgs = []
    w = World(tmp_path)
    m = Instances(tmp_path, run=w, port_free=lambda p: True, out=msgs.append)
    clock = Clock()
    mono = [0.0]

    def sleep(s):
        mono[0] += s
    u = Updater(m, http=w.http, sleep=sleep, clock=lambda: clock() * 60, monotonic=lambda: mono[0], health_timeout=10, **kw)
    return m, u, w, msgs


@pytest.fixture(autouse=True)
def no_shell_images(monkeypatch):
    for var in IMAGE_VARS:
        monkeypatch.delenv(var, raising=False)


def steps(w):
    return [e[0] for e in w.log]


def gate(u, answers=None, yes=False):
    """Puts a WorkGate on the updater. `answers` None: no terminal. An exception class in `answers` is raised at that question.
    Returns the list of questions asked."""
    from assistant.update_gate import UpdateTimes, WorkGate

    def ask(q):
        asked.append(q)
        got = answers.pop(0)
        if isinstance(got, type) and issubclass(got, BaseException):
            raise got()
        return got
    asked = []
    ask = ask if answers is not None else None
    u.gate = WorkGate(u, yes=yes, ask=ask, times=UpdateTimes(u.m.dir))
    return asked


def item(kind, name, state="running", ref=None, of=""):
    return {"kind": kind, "name": name, "state": state, "at": 1_800_000_000.0, "ref": ref or f"{kind}:1", "of": of}


def test_a_good_update_checks_records_backs_up_then_builds_and_swaps_in_that_order(tmp_path):
    m, u, w, msgs = make(tmp_path)
    inst = w.add_copy(m, "alice", clis=("claude",))
    assert u.update(["alice"]) == 0
    order = steps(w)
    assert order.index("info") < order.index("tag") < order.index("backup") < order.index("build") < order.index("up")
    point = u.point(inst)
    assert point["images"]["KELO_IMAGE"]["id"] == "sha256:old-server" and point["images"]["KELO_CLI_CLAUDE_IMAGE"]["id"] == "sha256:old-claude"
    assert "KELO_CLI_AGY_IMAGE" not in point["images"] and point["backup"] == point["id"] and point["schema"] == "s1"
    assert point["version"] == "0.1.0"
    assert w.images[point["images"]["KELO_IMAGE"]["tag"]] == "sha256:old-server"            # the old image cannot be pruned
    assert point["images"]["KELO_IMAGE"]["tag"].startswith("assistant:rollback-alice-")
    assert {w.containers[("assistant-u-alice", s)]["image"] for s in ("server", "browser", "egress")} == {"sha256:new-server"}
    assert w.containers[("assistant-u-alice", "claude-cli")]["image"] == "sha256:new-claude-cli"
    assert not read_env(inst.env, "KELO_IMAGE") and any("updated and healthy" in x for x in msgs) and ("prune",) in w.log
    assert stat.S_IMODE((tmp_path / "instances" / "alice" / "rollback.json").stat().st_mode) == 0o600
    assert "owner-token" not in "\n".join(msgs) and read_env(inst.env, "ASSISTANT_TOKEN") not in "\n".join(msgs)


def test_too_little_disk_stops_before_anything_changes(tmp_path):
    m, u, w, msgs = make(tmp_path)
    inst = w.add_copy(m, "alice")
    w.volume("assistant-u-alice")["free"] = 2 * 2**30
    assert u.update(["alice"]) == 1
    assert "tag" not in steps(w) and "backup" not in steps(w) and u.point(inst) is None and w.builds == 0
    assert "before changing anything" in msgs[-1] and "not enough free disk" in msgs[-1]
    assert "docker system df" in msgs[-1] and "build cache 18GB (18GB reclaimable)" in msgs[-1] and "docker builder prune" in msgs[-1]


def test_a_failed_backup_stops_before_the_build_and_leaves_no_rollback_tags(tmp_path):
    m, u, w, msgs = make(tmp_path)
    w.add_copy(m, "alice")
    w.fail_backup = True
    assert u.update(["alice"]) == 1
    assert "build" not in steps(w) and "up" not in steps(w)
    assert not [t for t in w.images if "rollback" in t] and "before changing anything" in msgs[-1]


def test_a_failed_build_changes_nothing_and_puts_the_shared_tags_back(tmp_path):
    m, u, w, msgs = make(tmp_path)
    inst = w.add_copy(m, "alice")
    w.fail_build = "workroom"                  # the server image was already rebuilt when this fails
    assert u.update(["alice"]) == 1
    assert w.images["assistant:local"] == "sha256:old-server" and "up" not in steps(w)
    assert w.containers[("assistant-u-alice", "server")]["image"] == "sha256:old-server" and not read_env(inst.env, "KELO_IMAGE")
    assert "Nothing was changed" in msgs[-1]
    assert u.point(inst) is None and not [t for t in w.images if "rollback" in t] and ("prune",) in w.log


def test_a_failed_build_leaves_no_new_rollback_set_and_keeps_the_recorded_point(tmp_path):
    """2026-11-20: a deploy tagged a new rollback set, then its build failed on a full disk and nothing was cleaned up."""
    m, u, w, msgs = make(tmp_path)
    inst = w.add_copy(m, "alice")
    assert u.update(["alice"]) == 0
    before, tags = u.point(inst), sorted(t for t in w.images if "rollback-alice-" in t)
    w.fail_build, w.suffix = "workroom", "-x"       # the server image was rebuilt before the work room failed
    n = len(w.log)
    assert u.update(["alice"]) == 1
    assert u.point(inst) == before and sorted(t for t in w.images if "rollback-alice-" in t) == tags
    assert ("prune",) in w.log[n:] and "Nothing was changed" in msgs[-1]


def test_a_stopped_update_puts_every_copys_rollback_point_back(tmp_path):
    m, u, w, msgs = make(tmp_path)
    w.add_copy(m, "alice")
    w.add_copy(m, "bob")
    assert u.update(["alice", "bob"]) == 0
    before = {n: u.point(m.load(n)) for n in ("alice", "bob")}
    w.fail_backup = "assistant-u-bob"           # alice is already tagged and backed up when bob's backup fails
    assert u.update(["alice", "bob"]) == 1
    assert {n: u.point(m.load(n)) for n in ("alice", "bob")} == before
    assert "before changing anything" in msgs[-1]


def test_low_disk_removes_old_rollback_sets_first_and_says_so(tmp_path):
    m, u, w, msgs = make(tmp_path)
    inst = w.add_copy(m, "alice")
    w.images["assistant:rollback-alice-20200101-000000"] = "sha256:ancient-server"        # left by an older version or a crashed run
    w.images["assistant-workroom:rollback-alice-20200101-000000"] = "sha256:ancient-workroom"
    vol = w.volume("assistant-u-alice")
    vol["free"] = vol["state"] + u.build_need([inst], None)[0] - 2**30                     # 1 GiB short
    assert u.update(["alice"]) == 0
    assert not [t for t in w.images if "20200101-000000" in t]
    text = "\n".join(msgs)
    assert "removing old rollback sets" in text and "20200101-000000" in text and "Docker disk free" in text


def test_an_update_of_several_copies_needs_room_for_all_their_backups(tmp_path):
    m, u, w, msgs = make(tmp_path)
    for n in ("alice", "bob", "carol"):
        w.add_copy(m, n)
    need = u.build_need([m.load(n) for n in ("alice", "bob", "carol")], None)[0]
    for n in ("alice", "bob", "carol"):
        w.volume(f"assistant-u-{n}")["free"] = need + 2 * 2**30   # room for one 1 GiB backup, not three
    assert u.update(m.names()) == 1
    assert w.builds == 0 and "not enough free disk" in msgs[-1]


def test_cleanup_never_touches_another_copys_rollback_tags_even_with_a_longer_name(tmp_path):
    m, u, w, msgs = make(tmp_path)
    w.add_copy(m, "rev")
    w.add_copy(m, "rev-1")
    assert u.update(["rev-1"]) == 0
    theirs = sorted(t for t in w.images if "rollback-rev-1-" in t)
    assert theirs
    for _ in range(3):
        assert u.update(["rev"], build=False) == 0
    assert sorted(t for t in w.images if "rollback-rev-1-" in t) == theirs
    m.delete("rev")
    assert sorted(t for t in w.images if "rollback-rev-1-" in t) == theirs


def test_a_rollback_tag_whose_image_a_container_still_uses_is_kept(tmp_path):
    m, u, w, msgs = make(tmp_path)
    w.add_copy(m, "alice")
    w.images["assistant:rollback-alice-20200101-000000"] = "sha256:still-used"
    w.containers[("someone-else", "server")] = {"image": "sha256:still-used", "running": False}   # a stopped container
    assert u.update(["alice"]) == 0
    assert "assistant:rollback-alice-20200101-000000" in w.images


def test_a_failing_cleanup_never_fails_the_update(tmp_path):
    m, u, w, msgs = make(tmp_path)
    w.add_copy(m, "alice")

    def boom():
        raise RuntimeError("docker went away")
    u.prune_untagged = boom
    assert u.update(["alice"]) == 0 and u.result["outcome"] == "done"
    assert any("Cleanup after the update was skipped (RuntimeError)" in x for x in msgs)


def test_a_new_image_that_never_gets_healthy_is_rolled_back_with_its_migrated_data(tmp_path):
    m, u, w, msgs = make(tmp_path)
    inst = w.add_copy(m, "alice")
    w.bad.add("sha256:new-server")
    w.migrates.add("sha256:new-server")        # it changed the database before it hung
    assert u.update(["alice"]) == 1
    vol = w.volume("assistant-u-alice")
    assert vol["schema"] == "s1" and vol["data"] == "v1" and "restored" in steps(w)
    restore = next(e for e in w.log if e[0] == "restore")
    assert restore[2] == "sha256:old-server"                                # restored with the old image, the server stopped
    assert w.containers[("assistant-u-alice", "server")]["image"] == "sha256:old-server"
    point = u.point(inst)
    assert read_env(inst.env, "KELO_IMAGE") == point["images"]["KELO_IMAGE"]["tag"]       # held at the old images
    assert w.images["assistant:local"] == "sha256:old-server"               # nobody else picks up the broken build
    text = "\n".join(msgs)
    assert "ROLLED BACK" in text and "restored from the backup" in text and "/healthz" in text
    assert point["images"]["KELO_IMAGE"]["tag"] in w.images and ("prune",) in w.log     # the held tags stay, the broken build's leftovers go


def test_a_failure_without_a_schema_change_keeps_the_data(tmp_path):
    m, u, w, msgs = make(tmp_path)
    w.add_copy(m, "alice")
    w.bad.add("sha256:new-server")
    assert u.update(["alice"]) == 1
    assert "restored" not in steps(w) and "its data was kept" in msgs[-1]


def test_a_failing_restart_command_rolls_back_too(tmp_path):
    m, u, w, msgs = make(tmp_path)
    w.add_copy(m, "alice")
    w.fail_up = True
    assert u.update(["alice"]) == 1
    assert "restarting the containers failed (exit 1)" in "\n".join(msgs)
    assert "ROLLBACK INCOMPLETE" in msgs[-1]                # the fake's `up` keeps failing, so the copy cannot come back either


def test_each_copy_keeps_its_newest_two_rollback_sets_and_older_ones_go(tmp_path):
    """Owner 2026-11-20: rollback sets (~10 GB each) piled up until the Docker disk was full. Keep the newest two per copy."""
    m, u, w, msgs = make(tmp_path)
    inst = w.add_copy(m, "alice")
    for i in range(5):
        w.suffix = f"-{i}"
        assert u.update(["alice"]) == 0
    pts = u.points(inst)
    assert [p["images"]["KELO_IMAGE"]["id"] for p in pts] == ["sha256:new-server-3", "sha256:new-server-2"]
    assert sorted(t for t in w.images if "rollback-alice-" in t) == sorted(i["tag"] for p in pts for i in p["images"].values())
    assert "sha256:new-server-1" not in w.images.values() and "sha256:old-server" not in w.images.values()
    assert {p["backup"] for p in pts} <= {b["id"] for b in w.volume("assistant-u-alice")["backups"]}
    assert any("removed 1 old rollback set" in x for x in msgs)


def test_the_earlier_points_backup_stays_while_it_is_a_rollback_point(tmp_path):
    m, u, w, msgs = make(tmp_path)
    inst = w.add_copy(m, "alice")
    w.suffix = "-0"
    assert u.update(["alice"]) == 0
    w.suffix = "-1"
    assert u.update(["alice"]) == 0
    earlier = u.points(inst)[1]
    for _ in range(3):                         # each rollback makes a "before rollback" backup
        assert u.rollback("alice", yes=True, ask=None, keep_data=True) == 0
    assert earlier["backup"] in [b["id"] for b in w.volume("assistant-u-alice")["backups"]]


def test_rollback_can_go_to_the_earlier_point_and_backups_lists_both(tmp_path):
    m, u, w, msgs = make(tmp_path)
    inst = w.add_copy(m, "alice")
    w.suffix = "-0"
    assert u.update(["alice"]) == 0
    w.suffix = "-1"
    assert u.update(["alice"]) == 0
    newest, earlier = u.points(inst)
    with pytest.raises(Exception, match="no rollback point 20000101-000000"):
        u.rollback("alice", yes=True, ask=None, to="20000101-000000")
    assert u.rollback("alice", yes=True, ask=None, to=earlier["id"]) == 0
    assert w.containers[("assistant-u-alice", "server")]["image"] == "sha256:old-server"
    tag = earlier["images"]["KELO_IMAGE"]["tag"]
    assert read_env(inst.env, "KELO_IMAGE") == tag and tag in w.images      # held there, and the cleanup kept it
    msgs.clear()
    assert u.list_backups("alice") == 0
    text = "\n".join(msgs)
    # held at the earlier point: that point, in use, is the offer; the newer one stays reachable with --to (follow-up 1)
    assert f"assistant rollback alice --to {newest['id']}" in text and "<- newer rollback point" in text
    assert "Newer rollback point:" in text and msgs[-1].startswith("Rollback point:")
    assert [p["id"] for p in u.targets(inst)] == [earlier["id"]]


def test_rollback_to_is_on_the_command_line(monkeypatch):
    from assistant import cli
    seen = []
    monkeypatch.setattr("assistant.updates.run_command", lambda args: seen.append(args) or 0)
    assert cli.main(["rollback", "alice", "--yes", "--to", "20261120-031500"]) == 0
    assert seen[0].name == "alice" and seen[0].to == "20261120-031500"


def test_a_copy_set_to_one_rollback_set_keeps_only_its_newest_point(tmp_path):
    """Owner 2026-11-20: the number of rollback sets is a setting per copy; this Mac's copies keep one."""
    m, u, w, msgs = make(tmp_path)
    inst = w.add_copy(m, "alice")
    write_env(inst.env, {"KELO_ROLLBACK_SETS": "1"})
    for i in range(3):
        w.suffix = f"-{i}"
        assert u.update(["alice"]) == 0
    pts = u.points(inst)
    assert [p["images"]["KELO_IMAGE"]["id"] for p in pts] == ["sha256:new-server-1"]
    assert u.point(inst)["earlier"] == []
    assert sorted(t for t in w.images if "rollback-alice-" in t) == sorted(i["tag"] for i in pts[0]["images"].values())
    assert any("the newest 1 is kept" in x for x in msgs)


def test_one_set_refuses_rollback_to_an_older_point_and_backups_says_so(tmp_path):
    m, u, w, msgs = make(tmp_path)
    inst = w.add_copy(m, "alice")
    w.suffix = "-0"
    assert u.update(["alice"]) == 0
    w.suffix = "-1"
    assert u.update(["alice"]) == 0
    earlier = u.points(inst)[1]
    write_env(inst.env, {"KELO_ROLLBACK_SETS": "1"})
    with pytest.raises(Exception, match="keeps only its newest rollback set"):
        u.rollback("alice", yes=True, ask=None, to=earlier["id"])
    msgs.clear()
    assert u.list_backups("alice") == 0
    text = "\n".join(msgs)
    assert "--to" not in text.replace("--rollback-sets", "") and "Rollback sets kept: 1" in text
    assert msgs[-1].startswith("Rollback point:")
    assert u.rollback("alice", yes=True, ask=None) == 0          # the newest point still works


def test_backups_rollback_sets_saves_the_setting_and_frees_the_older_set_at_once(tmp_path):
    m, u, w, msgs = make(tmp_path)
    inst = w.add_copy(m, "alice")
    w.suffix = "-0"
    assert u.update(["alice"]) == 0
    w.suffix = "-1"
    assert u.update(["alice"]) == 0
    newest, earlier = u.points(inst)
    assert run_command(NS(cmd="backups", name="alice", rollback_sets=1), manager=m, updater=u) == 0
    assert read_env(inst.env, "KELO_ROLLBACK_SETS") == "1"
    assert not any(i["tag"] in w.images for i in earlier["images"].values())
    assert all(w.images.get(i["tag"]) == i["id"] for i in newest["images"].values())
    assert any("removed 1 old rollback set" in x for x in msgs)
    assert run_command(NS(cmd="backups", name="alice", rollback_sets=0), manager=m, updater=u) == 1
    assert "1 or more" in msgs[-1] and read_env(inst.env, "KELO_ROLLBACK_SETS") == "1"


def test_a_missing_or_bad_rollback_setting_keeps_two(tmp_path):
    m, u, w, msgs = make(tmp_path)
    inst = w.add_copy(m, "alice")
    assert u.keep_sets(inst) == 2
    for bad in ("0", "-1", "two", " ", "1.5"):
        write_env(inst.env, {"KELO_ROLLBACK_SETS": bad})
        assert u.keep_sets(inst) == 2, bad
    write_env(inst.env, {"KELO_ROLLBACK_SETS": "3"})
    assert u.keep_sets(inst) == 3


def test_each_copy_keeps_its_own_number_of_rollback_sets(tmp_path):
    m, u, w, msgs = make(tmp_path)
    alice, bob = w.add_copy(m, "alice"), w.add_copy(m, "bob")
    write_env(alice.env, {"KELO_ROLLBACK_SETS": "1"})
    for i in range(3):
        w.suffix = f"-{i}"
        assert u.update(["alice", "bob"]) == 0
    assert len(u.points(alice)) == 1 and len(u.points(bob)) == 2
    assert len({t for t in w.images if "rollback-bob-" in t}) == 2 * len(u.points(bob)[0]["images"])


def test_backups_rollback_sets_is_on_the_command_line(monkeypatch):
    from assistant import cli
    seen = []
    monkeypatch.setattr("assistant.updates.run_command", lambda args: seen.append(args) or 0)
    assert cli.main(["backups", "operator", "--rollback-sets", "1"]) == 0
    assert cli.main(["backups"]) == 0
    assert seen[0].name == "operator" and seen[0].rollback_sets == 1 and seen[1].rollback_sets is None


def test_deleting_a_copy_drops_its_rollback_tags_but_not_another_copys(tmp_path):
    m, u, w, msgs = make(tmp_path)
    w.add_copy(m, "alice")
    w.add_copy(m, "bob")
    assert u.update(["alice"]) == 0 and u.update(["bob"], build=False) == 0
    assert [t for t in w.images if "rollback-alice-" in t] and [t for t in w.images if "rollback-bob-" in t]
    m.delete("alice")
    assert not [t for t in w.images if "rollback-alice-" in t] and len([t for t in w.images if "rollback-bob-" in t]) == 2
    assert "sha256:old-server" in w.ids and ("assistant-u-alice", "server") not in w.containers


def test_rollback_on_purpose_restores_images_and_migrated_data_and_the_next_update_clears_the_hold(tmp_path):
    m, u, w, msgs = make(tmp_path)
    inst = w.add_copy(m, "alice")
    w.migrates.add("sha256:new-server")
    assert u.update(["alice"]) == 0 and w.volume("assistant-u-alice")["data"] == "v2"
    with pytest.raises(Exception, match="needs a terminal"):
        u.rollback("alice", yes=False, ask=None)
    assert u.rollback("alice", yes=False, ask=lambda q: "n") == 1 and w.volume("assistant-u-alice")["data"] == "v2"
    assert u.rollback("alice", yes=True, ask=None) == 0
    vol = w.volume("assistant-u-alice")
    assert vol["data"] == "v1" and vol["backups"][-1]["label"] == "before rollback" and vol["backups"][-1]["data"] == "v2"
    assert w.containers[("assistant-u-alice", "server")]["image"] == "sha256:old-server" and read_env(inst.env, "KELO_IMAGE")
    assert "Rolled back" in msgs[-1] and "with the data from that backup" in msgs[-1]
    w.migrates.clear()
    assert u.update(["alice"], build=False) == 0                    # the shared tag still has the newer build
    assert not read_env(inst.env, "KELO_IMAGE") and w.containers[("assistant-u-alice", "server")]["image"] == "sha256:new-server"


def test_rollback_keep_data_and_a_copy_without_a_point(tmp_path):
    m, u, w, msgs = make(tmp_path)
    w.add_copy(m, "alice")
    with pytest.raises(Exception, match="no rollback point"):
        u.rollback("alice", yes=True, ask=None)
    w.migrates.add("sha256:new-server")
    assert u.update(["alice"]) == 0
    assert u.rollback("alice", yes=True, ask=None, keep_data=True) == 0
    assert w.volume("assistant-u-alice")["data"] == "v2" and "with its current data" in msgs[-1]


def test_a_rollback_tag_that_went_away_is_made_again_from_the_image_id(tmp_path):
    m, u, w, msgs = make(tmp_path)
    inst = w.add_copy(m, "alice")
    assert u.update(["alice"]) == 0
    del w.images[u.point(inst)["images"]["KELO_IMAGE"]["tag"]]
    assert u.rollback("alice", yes=True, ask=None) == 0
    assert w.containers[("assistant-u-alice", "server")]["image"] == "sha256:old-server"


def test_every_extra_copy_shares_one_build_and_a_later_failure_keeps_the_good_ones(tmp_path):
    m, u, w, msgs = make(tmp_path)
    a, b, c = (w.add_copy(m, n) for n in ("alice", "bob", "carol"))
    w.volume("assistant-u-bob")
    orig = w.compose

    def compose(cmd, env):                    # bob's database makes the new server hang
        if w.project_of(cmd) == "assistant-u-bob" and "up" in cmd and w.resolve(env["KELO_IMAGE"]) == "sha256:new-server":
            w.bad.add("sha256:new-server")
        elif "up" in cmd:
            w.bad.discard("sha256:new-server")
        return orig(cmd, env)
    w.compose = compose
    assert u.update(m.names()) == 1
    assert w.builds == 2                                                     # server + workroom, once
    assert w.containers[("assistant-u-alice", "server")]["image"] == "sha256:new-server" and not read_env(a.env, "KELO_IMAGE")
    assert w.containers[("assistant-u-bob", "server")]["image"] == "sha256:old-server" and read_env(b.env, "KELO_IMAGE")
    assert w.containers[("assistant-u-carol", "server")]["image"] == "sha256:old-server" and not read_env(c.env, "KELO_IMAGE")
    assert w.images["assistant:local"] == "sha256:new-server"               # alice runs it, so the shared tag stays
    assert "Not updated" in msgs[-1] and "carol" in msgs[-1]


def test_cli_only_update_rebuilds_just_that_sidecar_and_refuses_one_that_is_off(tmp_path):
    m, u, w, msgs = make(tmp_path)
    w.add_copy(m, "main", clis=("claude",))
    with pytest.raises(Exception, match="has no agy container yet: download it in the app"):
        u.update(["main"], clis=["agy"])
    assert u.update(["main"], clis=["claude"]) == 0
    assert [e[1] for e in w.log if e[0] == "build"] == ["claude-cli"]
    assert w.containers[("main", "claude-cli")]["image"] == "sha256:new-claude-cli"
    assert w.containers[("main", "server")]["image"] == "sha256:old-server"


def test_a_shell_image_variable_is_used_for_builds_but_a_hold_wins_for_its_copy(tmp_path, monkeypatch):
    monkeypatch.setenv("KELO_IMAGE", "assistant:trial")
    m, u, w, msgs = make(tmp_path)
    w.images["assistant:trial"] = "sha256:old-server"
    inst = w.add_copy(m, "alice")
    assert u.update(["alice"]) == 0
    assert w.images["assistant:trial"] == "sha256:new-server" and w.images["assistant:local"] == "sha256:old-server"
    write_env(inst.env, {"KELO_IMAGE": "assistant:rollback-alice-x"})
    assert m.image_env(m.load("alice"))["KELO_IMAGE"] == "assistant:rollback-alice-x"


def test_backups_lists_them_with_the_rollback_point(tmp_path):
    m, u, w, msgs = make(tmp_path)
    inst = w.add_copy(m, "alice")
    assert u.list_backups("alice") == 0 and "no backups yet" in msgs[-1]
    u.update(["alice"])
    msgs.clear()
    assert u.list_backups("alice") == 0
    assert "<- rollback point" in msgs[1] and u.point(inst)["backup"] in msgs[1] and msgs[-1].startswith("Rollback point:")


def test_the_command_line_routes_and_a_second_run_is_locked_out(tmp_path, monkeypatch):
    m, u, w, msgs = make(tmp_path)
    w.add_copy(m, "alice")
    (tmp_path / "instances" / ".update.lock").write_text(str(os.getpid()))
    assert run_command(NS(cmd="update", name="alice", clis=None, no_build=False), manager=m, updater=u) == 1
    assert "another update" in msgs[-1]
    (tmp_path / "instances" / ".update.lock").write_text("999999")             # a lock left by a process that is gone
    assert run_command(NS(cmd="update", name="alice", clis=None, no_build=False), manager=m, updater=u) == 0
    assert not (tmp_path / "instances" / ".update.lock").exists()
    assert run_command(NS(cmd="backups", name="alice"), manager=m, updater=u) == 0
    assert run_command(NS(cmd="rollback", name="nobody", yes=True, keep_data=False), manager=m, updater=u) == 1
    assert "no such instance" in msgs[-1]
    from assistant import cli
    seen = []
    monkeypatch.setattr("assistant.updates.run_command", lambda args: seen.append(args) or 0)
    for argv in (["update"], ["update", "alice", "--cli", "claude", "--timeout", "30"], ["rollback", "alice", "--yes"],
                 ["backups"], ["instance", "update", "--no-build"]):
        assert cli.main(argv) == 0
    assert [a.cmd for a in seen] == ["update", "update", "rollback", "backups", "instance"]
    assert seen[1].name == "alice" and seen[1].clis == ["claude"] and seen[1].timeout == 30 and seen[4].no_build


# ---------------------------------------------------------------------------------------------- the helper, run for real
def helper(state, *args):
    r = subprocess.run([sys.executable, "-c", HELPER, *args], env={**os.environ, "KELO_STATE": str(state)},
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_the_helper_backs_up_consistently_privately_keeps_three_and_restores(tmp_path):
    state = tmp_path / "state"
    store = Store(state / "assistant.db", secret_key=None)
    store.set_profile(user_name="Ann")
    (state / "home" / "uploads").mkdir(parents=True)
    (state / "home" / "uploads" / "a.txt").write_text("first")
    (state / "home" / "uploads" / "a.txt").chmod(0o644)
    info = helper(state, "info")
    assert info["schema"] == schema_fingerprint(store._db) == store.schema_info()["schema"] and info["free"] > 0
    assert helper(state, "free")["free"] > 0

    first = helper(state, "backup", "20260101-000001", "before update", json.dumps({"version": "0.1.0"}))
    d = state / ".backups" / first["id"]
    assert first["schema"] == info["schema"] and first["version"] == "0.1.0"
    assert stat.S_IMODE((state / ".backups").stat().st_mode) == 0o700 and stat.S_IMODE(d.stat().st_mode) == 0o700
    for f in d.iterdir():
        assert stat.S_IMODE(f.stat().st_mode) & 0o077 == 0, f                  # nothing readable by others
    con = sqlite3.connect(d / "assistant.db")
    assert con.execute("SELECT value FROM profile WHERE key='user_name'").fetchone()[0] == "Ann"
    con.close()
    with tarfile.open(d / "state.tar.gz") as t:
        names = t.getnames()
    assert "home/uploads/a.txt" in names and "master.key" in names and not any(n.startswith((".backups", "assistant.db")) for n in names)

    # the newer server migrates and changes things; then the backup is put back
    store.set_profile(user_name="Bob")
    store._db.execute("ALTER TABLE goals ADD COLUMN newer TEXT NOT NULL DEFAULT ''")
    store._db.commit()
    store._db.close()
    (state / "home" / "uploads" / "a.txt").write_text("second")
    (state / "home" / "new.txt").write_text("made later")
    assert helper(state, "info")["schema"] != first["schema"]
    back = helper(state, "restore", first["id"])
    assert back["schema"] == first["schema"]
    assert (state / "home" / "uploads" / "a.txt").read_text() == "first" and not (state / "home" / "new.txt").exists()
    assert stat.S_IMODE((state / "home" / "uploads" / "a.txt").stat().st_mode) == 0o644      # modes come back as they were
    con = sqlite3.connect(state / "assistant.db")
    assert con.execute("SELECT value FROM profile WHERE key='user_name'").fetchone()[0] == "Ann"
    con.close()
    assert sorted(p.name for p in (state / ".backups").iterdir()) == [first["id"]]          # no work folders left behind

    for i in range(2, 7):
        helper(state, "backup", f"20260101-00000{i}", "before update", "{}", first["id"])     # the rollback point's backup is protected
    kept = [b["id"] for b in helper(state, "list")]
    assert kept == [first["id"], "20260101-000004", "20260101-000005", "20260101-000006"]


async def test_about_reports_that_the_database_opened_with_its_schema(tmp_path):
    import httpx

    from assistant.server import Settings, create_app
    from test_server import AUTH, TOKEN, Running, scripted

    app = create_app(Settings(token=TOKEN, cdp_host=None, db_path=str(tmp_path / "s" / "assistant.db"), home_dir=str(tmp_path / "s" / "home")),
                     tools=None, stream_fn=scripted())
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url) as c:
        assert (await c.get("/api/about")).status_code == 401
        db = (await c.get("/api/about", headers=AUTH)).json()["db"]
    con = sqlite3.connect(tmp_path / "s" / "assistant.db")
    assert db["ok"] is True and db["migrations"] == "done" and db["tables"] > 10 and db["schema"] == schema_fingerprint(con)
    con.close()


def test_the_helper_leaves_out_installers_and_caches_and_a_restore_keeps_the_live_ones(tmp_path):
    """Owner 2026-11-20: the published installers (downloads/), step pictures (browser-history/) and previews (.thumbs/) are not in
    the pre-update backup; a restore leaves the live folders exactly as they are."""
    state = tmp_path / "state"
    store = Store(state / "assistant.db", secret_key=None)
    store._db.close()
    for rel, body in (("uploads/a.txt", "first"), ("downloads/kelo-1.0.apk", "A" * 5000), ("downloads/manifest.json", "{}"),
                      ("browser-history/tab1/1.png", "P" * 3000), (".thumbs/x.jpg", "T" * 2000)):
        (state / rel).parent.mkdir(parents=True, exist_ok=True)
        (state / rel).write_text(body)
    helper(state, "info")                                                         # first look (SQLite may leave a -shm file)
    small = helper(state, "info")["state"]
    (state / "downloads" / "kelo-0.9.apk").write_text("B" * 100_000)
    assert helper(state, "info")["state"] == small                               # the disk check does not count them either
    first = helper(state, "backup", "20260101-000001", "before update", "{}")
    with tarfile.open(state / ".backups" / first["id"] / "state.tar.gz") as t:
        names = t.getnames()
    assert "uploads/a.txt" in names
    assert not any(n.split("/")[0] in ("downloads", "browser-history", ".thumbs") for n in names)
    (state / "uploads" / "a.txt").write_text("second")
    (state / "downloads" / "kelo-1.1.apk").write_text("C" * 10)                  # published after the backup
    helper(state, "restore", first["id"])
    assert (state / "uploads" / "a.txt").read_text() == "first"
    assert sorted(p.name for p in (state / "downloads").iterdir()) == ["kelo-0.9.apk", "kelo-1.0.apk", "kelo-1.1.apk", "manifest.json"]
    assert (state / "browser-history" / "tab1" / "1.png").exists() and (state / ".thumbs" / "x.jpg").exists()
    assert sorted(p.name for p in (state / ".backups").iterdir()) == [first["id"]]


def test_a_restore_of_an_older_backup_that_still_holds_installers_keeps_the_live_folder(tmp_path):
    state = tmp_path / "state"
    (state / "downloads").mkdir(parents=True)
    (state / "downloads" / "kelo-2.0.apk").write_text("new")
    (state / "notes").mkdir()
    (state / "notes" / "n.md").write_text("now")
    old = tmp_path / "old"                                                         # a backup made before this change
    (old / "downloads").mkdir(parents=True)
    (old / "downloads" / "kelo-1.0.apk").write_text("old")
    (old / "notes").mkdir()
    (old / "notes" / "n.md").write_text("then")
    d = state / ".backups" / "20260101-000001"
    d.mkdir(parents=True)
    with tarfile.open(d / "state.tar.gz", "w:gz") as t:
        for n in ("downloads", "notes"):
            t.add(old / n, arcname=n)
    (d / "meta.json").write_text(json.dumps({"id": "20260101-000001", "schema": None, "created": 1.0}))
    helper(state, "restore", "20260101-000001")
    assert (state / "notes" / "n.md").read_text() == "then"
    assert sorted(p.name for p in (state / "downloads").iterdir()) == ["kelo-2.0.apk"]


def test_a_restore_without_a_live_downloads_folder_makes_none(tmp_path):
    state = tmp_path / "state"
    (state / "notes").mkdir(parents=True)
    (state / "notes" / "n.md").write_text("x")
    b = helper(state, "backup", "20260101-000001", "before update", "{}")
    helper(state, "restore", b["id"])
    assert not (state / "downloads").exists() and (state / "notes" / "n.md").read_text() == "x"


def test_a_good_update_removes_older_installers_and_a_failed_one_does_not(tmp_path):
    m, u, w, msgs = make(tmp_path)
    w.add_copy(m, "alice")
    vol = w.volume("assistant-u-alice")
    vol["files"] = [{"name": n, "mtime": t} for n, t in (("kelo-1.0.apk", 1), ("kelo-1.1.apk", 2), ("kelo-1.2.apk", 3), ("manifest.json", 4))]
    vol["named"] = ["kelo-1.2.apk"]
    w.fail_build = "server"
    assert u.update(["alice"]) == 1 and not w.installer_calls
    w.fail_build = None
    assert u.update(["alice"]) == 0
    assert [f["name"] for f in vol["files"]] == ["kelo-1.2.apk", "manifest.json"]
    assert any("removed 2 older app installers" in x for x in msgs)
    assert any(a[0] == "remove-installers" for _, a in w.installer_calls)


def test_an_opt_in_service_built_here_is_built_with_the_update_when_a_copy_has_its_profile_on(tmp_path):
    # 2026-11-14: the android bridge was not built, the restart found no image and the update rolled back
    m, u, w, msgs = make(tmp_path)
    on = w.add_copy(m, "alice", clis=("claude", "android"))
    off = w.add_copy(m, "bob", clis=("claude",))
    seen: list[list[str]] = []
    real = u.m.run

    def run(cmd, *a, **kw):
        if "android" in cmd and "build" in cmd:
            seen.append(cmd)
            return w.ok()
        return real(cmd, *a, **kw)
    u.m.run = run
    u.build([on], None)
    assert [c[c.index("--profile"):] for c in seen] == [["--profile", "android", "build", "android"]]
    seen.clear()
    u.build([off], None)
    assert seen == []
    u.build([on], ["claude"])                 # a CLI-only update builds just that sidecar
    assert seen == []


def test_every_kelo_image_carries_the_cleanup_label_on_a_line_of_its_own():
    """prune_untagged only removes images labelled chat.kelo.image. Docker has no end-of-line comments: a `#` after LABEL becomes
    part of the instruction and breaks the build, so the label line must be exactly the instruction."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2] / "docker"
    for name in ("server.Dockerfile", "workroom.Dockerfile", "updater.Dockerfile", "cli.Dockerfile", "android/Dockerfile"):
        lines = [ln.strip() for ln in (root / name).read_text().splitlines()]
        labels = [ln for ln in lines if ln.startswith("LABEL chat.kelo.image")]
        assert labels, name
        assert all(ln == 'LABEL chat.kelo.image="1"' for ln in labels), (name, labels)


def test_an_update_that_raises_the_setup_level_upgrades_compose_with_the_images(tmp_path):
    m, u, w, msgs = make(tmp_path)
    old = setup_fixture("kelo-server-0.10.2.yml")
    (tmp_path / "compose.yml").write_text(old)
    inst = w.add_copy(m, "main")
    u.source = SetupSource(setup_fixture("kelo-server-0.10.8.yml"))
    assert u.update(["main"]) == 0 and u.result["outcome"] == "done"
    point = u.point(inst)
    assert point["setup"]["fingerprint"] == "a12b2b135aed17057121e6fda3317966802a27cd290f3d5927af5490b7710279"
    assert (tmp_path / "compose.yml").read_text() == setup_fixture("kelo-server-0.10.8.yml")
    assert ("main", "voice") in [(p, s) for (p, s), c in w.containers.items() if c["running"]]
    assert ("main", "work-browser") in [(p, s) for (p, s), c in w.containers.items() if c["running"]]
    import json as _json
    assert _json.loads((tmp_path / "instances" / ".setup" / "setup.json").read_text())["state"] == "done"
    assert point["setup"]["file"].startswith("compose-") and (tmp_path / "instances" / ".setup" / point["setup"]["file"]).is_file()


def test_a_failed_setup_upgrade_rolls_back_compose_and_images_of_every_copy(tmp_path):
    m, u, w, msgs = make(tmp_path)
    old = setup_fixture("kelo-server-0.10.2.yml")
    (tmp_path / "compose.yml").write_text(old)
    w.add_copy(m, "main")
    w.add_copy(m, "rev")
    before = {k: dict(v) for k, v in w.containers.items()}
    w.stuck.add("voice")                                      # the new voice container never runs
    u.source = SetupSource(setup_fixture("kelo-server-0.10.8.yml"))
    assert u.update(["main", "rev"]) == 1
    assert u.result["outcome"] == "rolled_back"
    assert (tmp_path / "compose.yml").read_bytes() == old.encode()
    assert ("remove-orphans", "main") in w.log
    for key, c in before.items():
        assert w.containers[key]["image"] == c["image"], key   # both copies run the images they ran before
    import json as _json
    assert _json.loads((tmp_path / "instances" / ".setup" / "setup.json").read_text())["state"] == "rolled_back"


def test_an_unknown_compose_refuses_before_anything_changes(tmp_path):
    m, u, w, msgs = make(tmp_path)
    old = setup_fixture("kelo-server-0.10.2.yml") + "x-kelotest: 1\n"     # someone edited the file by hand
    (tmp_path / "compose.yml").write_text(old)
    w.add_copy(m, "main")
    u.source = SetupSource(setup_fixture("kelo-server-0.10.8.yml"))
    assert u.update(["main"]) == 1 and u.result["outcome"] == "failed"
    assert "changed by hand" in u.result["problem"]
    assert "up" not in steps(w)                               # no copy was restarted
    assert (tmp_path / "compose.yml").read_text() == old


def test_services_are_only_those_the_setup_defines(tmp_path):
    m, u, w, msgs = make(tmp_path)
    base = "services:\n" + "".join(f"  {s}:\n    image: x\n" for s in ("server", "workroom", "vpn", "browser", "egress"))
    (tmp_path / "compose.yml").write_text(base)
    main = m.load("main")
    assert u.services(main) == ["server", "workroom", "vpn", "browser", "egress"]
    (tmp_path / "compose.yml").write_text(base + "  voice:\n    image: x\n")
    assert "voice" in u.services(main)


def test_an_update_on_a_level_2_setup_does_not_wait_for_voice(tmp_path):
    from pathlib import Path
    m, u, w, msgs = make(tmp_path)
    fixture = Path(__file__).parent / "fixtures" / "compose" / "kelo-server-0.10.2.yml"
    (tmp_path / "compose.yml").write_text(fixture.read_text(encoding="utf-8"))
    w.add_copy(m, "main")
    w.containers.pop(("main", "voice"), None)                # a level-2 setup has no voice container
    assert u.update(["main"]) == 0 and u.result["outcome"] == "done"
    assert not any("voice" in line for line in msgs if "not running" in line)


def test_a_site_only_copy_is_healthy_with_only_the_server(tmp_path):
    """A site-only copy has no browser, work room or CLI containers to wait for: its health needs the server only, and the image
    it is held to is the server's (the browser and the rest are not started, so an update does not wait for them)."""
    m, u, w, _ = make(tmp_path)
    inst = w.add_copy(m, "operator", browser=False)
    write_env(inst.env, {"ASSISTANT_SITE_ONLY": "1"})
    inst = m.load("operator")
    assert u.services(inst) == ["server"]
    assert u.used_vars(inst) == ["KELO_IMAGE"]


def test_a_site_only_copy_passes_the_health_check_although_it_refuses_the_profile(tmp_path):
    """The update's health check asked GET /api/profile, which a site copy answers 404 by design: the real update of the kelo.chat
    copy rolled back on 2026-11-18 for that alone. A site copy is healthy without it; any other copy still needs it."""
    m, u, w, msgs = make(tmp_path)
    w.add_copy(m, "operator", browser=False)
    w.site_only.add("assistant-u-operator")
    plain = m.load("operator")
    assert u.healthy(plain, need_db=False) is not None and "/api/profile" in u.healthy(plain, need_db=False)
    write_env(plain.env, {"ASSISTANT_SITE_ONLY": "1"})
    assert u.healthy(m.load("operator"), need_db=False) is None


GiB = 2**30


def test_a_the_build_needs_the_size_of_the_images_it_rebuilds_plus_headroom(tmp_path):
    """2026-11-20: 13 GB free passed the fixed 8 GiB margin, then the build used ~16 GB and filled the disk."""
    m, u, w, msgs = make(tmp_path)
    w.add_copy(m, "alice", clis=("claude",))
    w.sizes = {"sha256:old-server": 4 * GiB, "sha256:old-workroom": 3 * GiB, "sha256:old-claude": 2 * GiB}
    vol = w.volume("assistant-u-alice")
    vol["free"] = vol["state"] + 9 * GiB + updates.BUILD_HEADROOM - 1
    assert u.update(["alice"]) == 1 and w.builds == 0
    assert "not enough free disk" in msgs[-1]
    assert "room to build assistant, assistant-workroom, assistant-cli-claude (their images take 9.0 GB now)" in msgs[-1]
    vol["free"] += 1
    assert u.update(["alice"]) == 0


def test_b_a_cli_only_update_needs_room_for_that_image_only(tmp_path):
    m, u, w, msgs = make(tmp_path)
    w.add_copy(m, "main", clis=("claude",))
    w.sizes = {"sha256:old-server": 20 * GiB, "sha256:old-claude": 2 * GiB}
    vol = w.volume("main")
    vol["free"] = vol["state"] + 2 * GiB + updates.BUILD_HEADROOM
    assert u.update(["main"], clis=["claude"]) == 0
    assert u.update(["main"]) == 1 and "not enough free disk" in msgs[-1]      # a full update would rebuild the 20 GiB server too


def test_c_an_image_not_built_yet_counts_as_big_as_the_largest_one(tmp_path):
    m, u, w, _msgs = make(tmp_path)
    inst = w.add_copy(m, "alice", clis=("claude", "agy"))
    del w.images["assistant-cli-agy:local"]
    w.sizes = {"sha256:old-server": 4 * GiB, "sha256:old-workroom": GiB, "sha256:old-claude": GiB}
    need, why = u.build_need([inst], None)
    assert need == (4 + 1 + 1 + 4) * GiB + updates.BUILD_HEADROOM
    assert "assistant-cli-agy" in why


def test_d_a_build_remembers_the_disk_it_used_and_the_next_check_needs_at_least_that(tmp_path):
    m, u, w, _msgs = make(tmp_path)
    inst = w.add_copy(m, "alice")
    w.image_size = GiB
    w.build_uses = 7 * 2**29                    # 3.5 GiB per build command, 7 GiB for server + work room: more than the images' sizes
    assert u.update(["alice"]) == 0
    path = tmp_path / "instances" / "build-peak.json"
    assert json.loads(path.read_text())["assistant-workroom:local,assistant:local"]["used"] == [7 * GiB]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    need, why = u.build_need([inst], None)
    assert need == 7 * GiB + updates.BUILD_HEADROOM and "the last such builds used up to 7.0 GB" in why


def test_e_the_margin_uses_the_largest_of_the_last_five_measured_builds(tmp_path):
    m, u, w, _msgs = make(tmp_path)
    w.add_copy(m, "alice")
    w.image_size = GiB
    tags = ["assistant:local", "assistant-workroom:local"]
    for used in (9, 1, 1, 1, 1):
        u._save_peak(tags, used * GiB)
    assert u.last_peak(tags) == 9 * GiB
    u._save_peak(tags, GiB)                      # the 9 GiB one is now the sixth newest: it goes
    assert u.last_peak(tags) == GiB
    u._save_peak(tags, None)                     # nothing measured: nothing changes
    assert u.last_peak(tags) == GiB and u.last_peak(["assistant-cli-claude:local"]) is None


def test_f_a_full_update_builds_the_cli_images_with_the_cache_and_only_cli_rebuilds_them_from_scratch(tmp_path):
    """2026-11-20: every update rebuilt claude-cli and agy-cli --pull --no-cache: ~11 GB of the build's ~16 GB peak."""
    m, u, w, _msgs = make(tmp_path)
    w.add_copy(m, "main", clis=("claude", "agy"))
    assert u.update(["main"]) == 0
    assert [c for c in w.build_cmds if c[-1].endswith("-cli")] == [["build", "claude-cli"], ["build", "agy-cli"]]   # one build per sidecar, in order
    assert [p for c, p in zip(w.build_cmds, w.build_profiles) if c[-1].endswith("-cli")] == [["claude"], ["agy"]]   # each with its own profile on
    w.build_cmds.clear()
    assert u.update(["main"], clis=["claude"]) == 0
    assert w.build_cmds == [["build", "--pull", "--no-cache", "claude-cli"]]


def test_g_a_failed_build_removes_the_stopped_containers_it_left_and_nothing_else(tmp_path):
    """2026-11-20: a build that failed on a full disk left 8 exited build containers (~3 GB) that no cleanup removed."""
    m, u, w, msgs = make(tmp_path)
    w.add_copy(m, "alice")
    kelo = {"chat.kelo.image": "1"}
    w.others = {"before-run": {"status": "exited", "labels": dict(kelo)}}                 # was there before this run: never
    w.leftovers = {
        "step-1": {"status": "exited", "labels": dict(kelo), "bytes": GiB},
        "step-2": {"status": "created", "labels": dict(kelo), "bytes": GiB},
        "owner-running": {"status": "running", "labels": dict(kelo)},                     # running: never
        "owner-other": {"status": "exited", "labels": {}},                                # not from a Kelo image: never
        "copy-oneoff": {"status": "exited", "labels": {**kelo, "com.docker.compose.project": "assistant-u-alice"}},  # a copy's own: never
    }
    w.fail_build = "workroom"
    n = len(w.log)
    assert u.update(["alice"]) == 1
    assert set(w.others) == {"before-run", "owner-running", "owner-other", "copy-oneoff"}
    log = w.log[n:]
    assert log.index(("rm-container", "step-1")) < log.index(("prune",))   # first: they hold the layers the prune frees
    assert any("Removed 2 stopped build containers" in x for x in msgs) and "Nothing was changed" in msgs[-1]


def test_h_no_build_container_is_removed_when_docker_could_not_list_them_before_the_build(tmp_path):
    m, u, w, _msgs = make(tmp_path)
    w.add_copy(m, "alice")
    w.leftovers = {"step-1": {"status": "exited", "labels": {"chat.kelo.image": "1"}}}
    w.fail_build, w.fail_ls = "workroom", True
    assert u.update(["alice"]) == 1
    assert "step-1" in w.others and not [e for e in w.log if e[0] == "rm-container"]


def test_i_the_free_watch_keeps_the_first_and_lowest_answer_and_survives_a_failing_probe():
    answers = iter([10, None, 7, RuntimeError, 9])

    def probe():
        v = next(answers, 9)
        if v is RuntimeError:
            raise RuntimeError("docker went away")
        return v
    with updates.FreeWatch(probe, every=0.001) as watch:
        deadline = time.monotonic() + 5
        while watch.low != 7 and time.monotonic() < deadline:
            time.sleep(0.005)
    assert watch.first == 10 and watch.low == 7 and watch.used == 3
    with updates.FreeWatch(lambda: None, every=60) as nothing:
        pass
    assert nothing.used is None


def test_j_the_build_context_leaves_out_the_app_sources():
    """2026-11-20: every build sent 1.62 GB of context, mostly apps/, which the classic builder unpacks on the Docker disk."""
    from pathlib import Path

    from public_tree import left_out

    root = Path(__file__).resolve().parents[2]
    assert "apps" in [ln.strip() for ln in (root / ".dockerignore").read_text().splitlines()]
    wsl = root / "packaging" / "wsl" / "Dockerfile.distro"   # not in the public tree (public_snapshot.sh)
    for f in [*(root / "docker").glob("*.Dockerfile"), root / "docker" / "android" / "Dockerfile", *([] if left_out(wsl) else [wsl])]:
        for ln in f.read_text().splitlines():
            if ln.strip().startswith(("COPY", "ADD")) and "--from=" not in ln:
                assert " apps/" not in ln and " apps " not in ln, (f.name, ln)


def test_an_update_lifts_the_old_work_room_caps_only_where_the_owner_set_none(tmp_path):
    MB, GB = 1024**2, 1024**3
    m, u, w, msgs = make(tmp_path)
    a = w.add_copy(m, "alice")
    b = w.add_copy(m, "bob")
    write_env(b.env, {"WORKROOM_MEMORY": str(372 * MB), "WORKROOM_DISK": str(GB)})
    assert u.update(["alice", "bob"]) == 0
    assert read_env(a.env, "WORKROOM_MEMORY") == "0"
    assert read_env(a.env, "WORKROOM_DISK") == "0"
    assert read_env(b.env, "WORKROOM_MEMORY") == str(372 * MB)
    assert read_env(b.env, "WORKROOM_DISK") == str(GB)


# ---------------------------------------------------------------------------------- the work check (update_gate.py, owner decisions)


def test_a_running_automatic_run_makes_the_update_ask_and_no_leaves_everything_running(tmp_path):
    from assistant.update_gate import RESTART_NOTE
    m, u, w, msgs = make(tmp_path)
    inst = w.add_copy(m, "main")
    w.work["main"] = [item("schedule", "Weekly purchase", ref="task:770")]
    asked = gate(u, ["n"])
    assert u.update(["main"]) == 1
    assert asked == ["Update anyway? [y/N]: "] and w.work_urls and "/api/server-update/work?within=0" in w.work_urls[0]
    text = "\n".join(msgs)
    assert "automatic run" in text and "Weekly purchase" in text and RESTART_NOTE in text and "Nothing was changed" in text
    assert not {"tag", "backup", "build", "up"} & set(steps(w)) and u.point(inst) is None
    assert {c["image"] for (p, s), c in w.containers.items() if p == "main"} <= set(OLD.values())
    assert "owner-token" not in text


@pytest.mark.parametrize("work", [
    item("job", "Buy tickets", ref="job:w1"),
    item("approval", "Click · example.com", "waiting_owner", "approval:a1", of="Buy tickets"),
])
def test_an_unfinished_job_or_an_open_approval_makes_the_update_ask_too(tmp_path, work):
    m, u, w, msgs = make(tmp_path)
    w.add_copy(m, "main")
    w.work["main"] = [work]
    gate(u, ["n"])
    assert u.update(["main"]) == 1 and "Nothing was changed" in msgs[-1] and "tag" not in steps(w)
    assert {c["image"] for (p, s), c in w.containers.items() if p == "main"} <= set(OLD.values())
    text = "\n".join(msgs)
    assert "owner-token" not in text
    if work["kind"] == "approval":
        assert "the restart cancels it" in text

    (tmp_path / "again").mkdir()
    m, u, w, msgs = make(tmp_path / "again")
    w.add_copy(m, "main")
    w.work["main"] = [work]
    asked = gate(u, ["y"])
    assert u.update(["main"]) == 0 and asked == ["Update anyway? [y/N]: "]
    assert w.containers[("main", "server")]["image"] == "sha256:new-server"


def test_nothing_running_updates_exactly_as_before(tmp_path):
    outputs = []
    for name, with_gate in (("gate", True), ("plain", False)):
        root = tmp_path / name
        root.mkdir()
        m, u, w, msgs = make(root)
        w.add_copy(m, "alice", clis=("claude",))
        if with_gate:
            gate(u, [])                 # any question would pop from an empty list and fail the test
        assert u.update(["alice"]) == 0
        outputs.append((steps(w), [x.replace(str(root), "ROOT") for x in msgs], w.containers[("assistant-u-alice", "server")]["image"]))
    assert outputs[0] == outputs[1]


def test_without_a_terminal_busy_work_is_printed_and_the_update_goes_on(tmp_path):
    m, u, w, msgs = make(tmp_path)
    w.add_copy(m, "main")
    w.work["main"] = [item("schedule", "Weekly purchase", ref="task:1")]
    assert gate(u, None) == []
    assert u.update(["main"]) == 0
    text = "\n".join(msgs)
    assert "Weekly purchase" in text and "No terminal to ask on, so the update goes on." in text
    assert "needs a terminal" not in text and "Add --yes" not in text
    assert w.containers[("main", "server")]["image"] == "sha256:new-server" and "updated and healthy" in text

    (tmp_path / "yes").mkdir()
    m, u, w, msgs = make(tmp_path / "yes")
    w.add_copy(m, "main")
    w.work["main"] = [item("schedule", "Weekly purchase", ref="task:1")]
    assert gate(u, None, yes=True) == []
    assert u.update(["main"]) == 0
    assert "Going on (--yes)." in "\n".join(msgs) and "No terminal" not in "\n".join(msgs)


def test_work_that_started_during_the_build_is_asked_about_before_the_restart(tmp_path):
    m, u, w, msgs = make(tmp_path)
    inst = w.add_copy(m, "main")
    w.after_build = lambda: w.work.update({"main": [item("schedule", "Daily check", ref="task:9")]})
    asked = gate(u, ["n"])
    assert u.update(["main"]) == 1 and len(asked) == 1
    assert "Since the update began" in "\n".join(msgs) and "Daily check" in "\n".join(msgs)
    assert "up" not in steps(w) and u.point(inst) is None
    assert w.images["assistant:local"] == "sha256:old-server" and not [t for t in w.images if "rollback" in t]
    assert "Nothing was restarted" in msgs[-1] and "owner-token" not in "\n".join(msgs)

    (tmp_path / "yes").mkdir()
    m, u, w, msgs = make(tmp_path / "yes")
    w.add_copy(m, "main")
    w.after_build = lambda: w.work.update({"main": [item("schedule", "Daily check", ref="task:9")]})
    asked = gate(u, ["y"])
    assert u.update(["main"]) == 0 and len(asked) == 1


@pytest.mark.parametrize("error", [KeyboardInterrupt, EOFError])
def test_an_interrupt_at_the_question_after_the_build_puts_everything_back(tmp_path, error):
    """Owner review 11-24: an interrupt or a closed input at the second question is a "no": the shared tags go back, nothing restarts."""
    m, u, w, msgs = make(tmp_path)
    inst = w.add_copy(m, "main")
    w.work["main"] = [item("job", "Buy tickets", ref="job:w1")]                  # so the first question is asked too
    w.after_build = lambda: w.work.update({"main": [item("job", "Buy tickets", ref="job:w1"), item("schedule", "Daily check", ref="task:9")]})
    asked = gate(u, ["y", error])
    assert u.update(["main"]) == 1 and len(asked) == 2
    assert w.images["assistant:local"] == "sha256:old-server" and "up" not in steps(w)
    assert w.containers[("main", "server")]["image"] == "sha256:old-server" and not read_env(inst.env, "KELO_IMAGE")
    assert u.point(inst) is None and not [t for t in w.images if "rollback" in t] and ("prune",) in w.log
    assert "Nothing was restarted" in "\n".join(msgs) and "owner-token" not in "\n".join(msgs)


def test_an_interrupt_at_the_first_question_changes_nothing(tmp_path):
    m, u, w, msgs = make(tmp_path)
    inst = w.add_copy(m, "main")
    w.work["main"] = [item("job", "Buy tickets", ref="job:w1")]
    asked = gate(u, [KeyboardInterrupt])
    assert u.update(["main"]) == 1 and len(asked) == 1
    assert not {"tag", "backup", "build"} & set(steps(w)) and u.point(inst) is None
    assert "Nothing was changed" in "\n".join(msgs)


def test_an_item_shown_in_the_first_look_is_not_asked_again_before_the_restart(tmp_path):
    m, u, w, msgs = make(tmp_path)
    w.add_copy(m, "main")
    w.work["main"] = [item("job", "Buy tickets", ref="job:w1")]
    asked = gate(u, ["y"])
    assert u.update(["main"]) == 0 and len(asked) == 1
    assert w.work_urls[-1].endswith("within=0")


def test_a_server_that_cannot_list_its_work_is_asked_about(tmp_path):
    """R4: a failed read is said plainly, under its own line, never under the work's header."""
    from assistant.update_gate import RESTART_NOTE
    m, u, w, msgs = make(tmp_path)
    w.add_copy(m, "main")
    w.work_code["main"] = 404
    asked = gate(u, ["n"])
    assert u.update(["main"]) == 1 and len(asked) == 1
    text = "\n".join(msgs)
    assert "Could not read what runs on the main copy: the running server is older than this command" in text
    assert "has work that the update's restart would cut" not in text and RESTART_NOTE not in text
    assert "owner-token" not in text


def test_a_failed_read_without_a_terminal_is_printed_and_the_update_goes_on(tmp_path):
    m, u, w, msgs = make(tmp_path)
    w.add_copy(m, "main")
    w.work_code["main"] = 404
    assert gate(u, None) == []
    assert u.update(["main"]) == 0
    text = "\n".join(msgs)
    assert "Could not read what runs on the main copy: the running server is older than this command" in text
    assert "No terminal to ask on, so the update goes on." in text and "updated and healthy" in text


def test_a_stopped_or_site_only_copy_is_not_checked(tmp_path):
    m, u, w, msgs = make(tmp_path)
    stopped = w.add_copy(m, "alice")
    w.containers[("assistant-u-alice", "server")]["running"] = False
    site = w.add_copy(m, "operator", browser=False)
    write_env(site.env, {"ASSISTANT_SITE_ONLY": "1"})
    asked = gate(u, [])
    assert u.gate.read(m.load("alice"), 0) == ([], None) and u.gate.read(m.load("operator"), 0) == ([], None)
    assert u.update(["alice"]) == 0 and asked == []
    assert not [x for x in w.work_urls if f":{stopped.server_port}/" in x or f":{site.server_port}/" in x]


def test_update_and_instance_update_take_yes_and_the_command_line_sets_the_gate(tmp_path, monkeypatch):
    m, u, w, msgs = make(tmp_path)
    w.add_copy(m, "main")
    w.work["main"] = [item("job", "Buy tickets", ref="job:w1")]
    from assistant import cli
    seen = []
    monkeypatch.setattr("assistant.updates.run_command", lambda args: seen.append(args) or 0)
    assert cli.main(["update", "--yes"]) == 0 and cli.main(["instance", "update", "--yes"]) == 0
    assert [a.yes for a in seen] == [True, True]
    assert run_command(NS(cmd="update", name=None, clis=None, no_build=False, yes=False), manager=m, updater=u,
                       ask=lambda q: "n") == 1
    assert u.point(w_inst := m.load("main")) is None and "tag" not in steps(w) and w_inst is not None


def test_the_update_remembers_how_long_it_took_until_the_restart(tmp_path):
    """The measure leaves out both questions and both looks at the work: only preflight, backup and build count (R2)."""
    from assistant.update_gate import TOOK_FILE, UpdateTimes, WorkGate
    m, u, w, msgs = make(tmp_path)
    w.add_copy(m, "main")
    mono = [0.0]
    u = Updater(m, http=w.http, sleep=lambda s: None, clock=Clock(), monotonic=lambda: mono[0], health_timeout=10)
    built = []

    def after_build():                         # called after each compose build command: the build takes 120 s in all
        if not built:
            built.append(1)
            mono[0] += 120
        w.work.update({"main": [item("job", "Buy tickets", ref="job:w1"), item("schedule", "Daily", ref="task:9")]})
    w.after_build = after_build
    w.work["main"] = [item("job", "Buy tickets", ref="job:w1")]

    def ask(q):
        mono[0] += 3600                        # the operator sits at the question
        return "y"
    u.gate = WorkGate(u, yes=False, ask=ask, times=UpdateTimes(m.dir))
    assert u.update(["main"]) == 0
    path = tmp_path / "instances" / TOOK_FILE
    assert json.loads(path.read_text())["build"] == [120.0] and stat.S_IMODE(path.stat().st_mode) == 0o600
    w.after_build = None
    w.work["main"] = [item("job", "Buy tickets", ref="job:w1")]
    w.work_urls.clear()
    assert u.update(["main"]) == 0
    assert w.work_urls[0].endswith("within=120")
    path.write_text("not json")
    assert UpdateTimes(tmp_path / "instances").expected("build") == 0.0


def test_a_failed_or_declined_update_saves_no_time(tmp_path):
    from assistant.update_gate import TOOK_FILE
    m, u, w, msgs = make(tmp_path)
    w.add_copy(m, "alice")
    w.bad.add("sha256:new-server")             # the new image never gets healthy: rolled back
    assert u.update(["alice"]) == 1
    assert not (tmp_path / "instances" / TOOK_FILE).exists()

    (tmp_path / "declined").mkdir()
    m, u, w, msgs = make(tmp_path / "declined")
    w.add_copy(m, "main")
    w.work["main"] = [item("job", "Buy tickets", ref="job:w1")]
    w.after_build = lambda: w.work.update({"main": [item("schedule", "Daily", ref="task:9")]})
    asked = gate(u, ["y", "n"])
    assert u.update(["main"]) == 1 and len(asked) == 2
    assert not (tmp_path / "declined" / "instances" / TOOK_FILE).exists()


def test_other_peoples_copies_show_kinds_and_times_but_not_names(tmp_path):
    """Owner decision O5 = a: job and schedule names on another person's copy are their own words; only kind, state and time show."""
    m, u, w, msgs = make(tmp_path)
    w.add_copy(m, "alice")
    w.work["assistant-u-alice"] = [item("job", "Alice private plan", ref="job:w2")]
    asked = gate(u, ["n"])
    assert u.update(["alice"]) == 1 and len(asked) == 1
    text = "\n".join(msgs)
    assert "background job" in text and "running since" in text
    assert "Alice private plan" not in text
    assert "owner-token" not in text


def test_the_updater_image_has_the_buildx_plugin():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    docker = (root / "docker" / "updater.Dockerfile").read_text()
    assert "COPY --from=dockercli /usr/local/libexec/docker/cli-plugins/docker-buildx" in docker
    assert "docker buildx version" in docker


def test_a_source_update_rebuilds_the_updater_when_its_profile_is_on(tmp_path):
    m, u, w, msgs = make(tmp_path)
    on = w.add_copy(m, "alice", clis=("updater",))
    off = w.add_copy(m, "bob", clis=())
    steps_on = u.build_steps([on], None)
    assert any("--profile" in cmd and "updater" in cmd and "build" in cmd for cmd, _ in steps_on)
    steps_off = u.build_steps([off], None)
    assert not any("--profile" in cmd and "updater" in cmd and "build" in cmd for cmd, _ in steps_off)



class _WorldPopen:
    """Stands in for subprocess.Popen: runs the command in the fake world and hands back its output as a finished process."""

    def __init__(self, cmd, rc, out):
        self.cmd, self.returncode, self.stdout = cmd, rc, iter(out.splitlines(keepends=True) or ["Step 1\n"])

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def terminate(self):
        self.returncode = -15

    def kill(self):
        self.returncode = -9


def world_popen(w):
    """The docker steps the updater runs as processes (build, compose up) go through the fake world."""
    def popen(cmd, **kw):
        r = w(cmd, cwd=kw.get("cwd"), env=kw.get("env"), text=True, capture_output=True)
        return _WorldPopen(cmd, r.returncode, r.stdout or "")
    return popen
def test_setup_backups_that_no_kept_rollback_point_names_are_removed_and_the_others_stay(tmp_path):
    """Point 6: instances/.setup/compose-<stamp>.yml follows the keep rule of the rollback points: a backup goes when no kept point of
    any copy names it, and the backup of an upgrade still in progress (setup.json record) stays."""
    from assistant.setup_files import SetupFiles
    m, u, w, msgs = make(tmp_path)
    inst = w.add_copy(m, "alice")
    d = tmp_path / "instances" / ".setup"
    d.mkdir(parents=True)
    (d / "compose-20261101-000000.yml").write_text("old\n")
    (d / "compose-20261120-000000.yml").write_text("kept\n")
    (d / "compose-20261125-000000.yml").write_text("in progress\n")
    SetupFiles(tmp_path).save_state(state="writing", record={"file": "compose-20261125-000000.yml"})
    u._save_point(inst, {"id": "x", "instance": "alice", "created": 1.0, "version": "0.10.8", "schema": "s1", "backup": None,
                         "images": {"KELO_IMAGE": {"tag": "assistant:rollback-alice-x", "id": "sha256:old-server"}},
                         "setup": {"file": "compose-20261120-000000.yml"}, "earlier": []})
    u.tidy([inst], why="test")
    assert (d / "compose-20261120-000000.yml").is_file() and (d / "compose-20261125-000000.yml").is_file()
    assert not (d / "compose-20261101-000000.yml").exists()


# ------------------------------------------------------------------------- review 2 of 4cf6924d (points E, G, I)
def test_a_failed_update_whose_rollback_fails_is_saved_as_rollback_failed(tmp_path):
    """Point E on the update path: the setup state keeps the outcome (rollback_failed), not rolled_back."""
    m, u, w, msgs = make(tmp_path)
    old = setup_fixture("kelo-server-0.10.2.yml")
    (tmp_path / "compose.yml").write_text(old)
    w.add_copy(m, "main")
    w.stuck.add("server")                                     # never healthy, before or after the rollback
    u.source = SetupSource(setup_fixture("kelo-server-0.10.8.yml"))
    assert u.update(["main"]) == 1
    assert u.result["outcome"] == "rollback_failed"
    st = json.loads((tmp_path / "instances" / ".setup" / "setup.json").read_text())
    assert st["state"] == "rollback_failed" and st["reason"]


def test_a_rollback_whose_setup_backup_is_missing_stops_with_an_error_line(tmp_path):
    """Point G: a setup backup that is gone is an error line (UpdateError), not a traceback."""
    from assistant.updates import UpdateError
    m, u, w, msgs = make(tmp_path)
    inst = w.add_copy(m, "main")
    point = {"id": "x", "created": 1.0, "schema": None, "backup": None, "images": {},
             "setup": {"stamp": "20260101-000000", "file": "compose-20260101-000000.yml", "fingerprint": "0" * 64, "level": 2}}
    with pytest.raises(UpdateError, match="setup file backup"):
        u._go_back(inst, point, restore_data=False)


def _point(schema, backup="bk"):
    return {"id": "x", "created": 1.0, "schema": schema, "backup": backup, "images": {}}


def test_data_is_put_back_only_when_the_schema_moved_after_the_backup(tmp_path):
    """Point I: the backup helper records the schema of the copy's database at backup time (None when the copy has no database: then
    the backup holds no data to put back). Cases: schema moved after the backup -> put back; same schema -> kept; no schema in the
    backup -> kept (never restored over data that came after it)."""
    m, u, w, msgs = make(tmp_path)
    inst = w.add_copy(m, "main")
    w.volume("main")["schema"], w.volume("main")["data"] = "s2", "v2"
    w.volume("main")["backups"].append({"id": "bk", "schema": "s1", "data": "v1", "created": 1.0, "label": "before", "bytes": 1})
    assert u._go_back(inst, _point("s1"), restore_data=True) is True            # s2 now, backup of s1: moved -> put back
    assert w.volume("main")["data"] == "v1" and ("restored", "main", "bk") in w.log

    w.log.clear()
    w.volume("main")["schema"], w.volume("main")["data"] = "s2", "v2"
    assert u._go_back(inst, _point("s2"), restore_data=True) is False           # same schema: nothing put back
    assert w.volume("main")["data"] == "v2" and not any(e[0] == "restored" for e in w.log)

    w.log.clear()
    assert u._go_back(inst, _point(None), restore_data=True) is False           # backup without a schema: kept
    assert w.volume("main")["data"] == "v2" and not any(e[0] == "restored" for e in w.log)


# ------------------------------------------------------------------------- rollback after a setup upgrade (owner item 19, 2026-11-25)
def test_rollback_to_a_point_older_than_a_setup_update_puts_that_setup_file_back_too(tmp_path):
    m, u, w, msgs = make(tmp_path)
    old, new = setup_fixture("kelo-server-0.10.2.yml"), setup_fixture("kelo-server-0.10.8.yml")
    (tmp_path / "compose.yml").write_text(old)
    inst = w.add_copy(m, "main")
    assert u.update(["main"]) == 0                          # a release without a setup change (built here: new images)
    first = u.point(inst)
    u.source = SetupSource(new)
    assert u.update(["main"]) == 0 and (tmp_path / "compose.yml").read_text() == new
    assert u.rollback("main", yes=True, ask=None, to=first["id"]) == 0
    assert w.containers[("main", "server")]["image"] == first["images"]["KELO_IMAGE"]["id"]
    assert (tmp_path / "compose.yml").read_text() == old


def test_a_later_update_keeps_the_setup_file_of_the_point_it_drops(tmp_path):
    m, u, w, msgs = make(tmp_path)
    old, new = setup_fixture("kelo-server-0.10.2.yml"), setup_fixture("kelo-server-0.10.8.yml")
    (tmp_path / "compose.yml").write_text(old)
    inst = w.add_copy(m, "main")
    assert u.update(["main"]) == 0
    first = u.point(inst)
    u.source = SetupSource(new)
    assert u.update(["main"]) == 0                          # the setup file goes up; the images stay
    u.source, w.suffix = None, "-2"
    assert u.update(["main"]) == 0                          # a later release: its point has the same images as the setup update's
    pts = u.points(inst)
    assert [p["id"] for p in pts][1:] == [first["id"]]      # the setup update's point is the same set, so it went
    assert u.rollback("main", yes=True, ask=None, to=first["id"]) == 0
    assert (tmp_path / "compose.yml").read_text() == old    # its setup record moved to the older point


def test_a_rollback_that_cannot_hold_the_images_leaves_the_setup_file_alone(tmp_path):
    m, u, w, msgs = make(tmp_path)
    old, new = setup_fixture("kelo-server-0.10.2.yml"), setup_fixture("kelo-server-0.10.8.yml")
    (tmp_path / "compose.yml").write_text(old)
    inst = w.add_copy(m, "main")
    u.source = SetupSource(new)
    assert u.update(["main"]) == 0
    u._save_point(inst, {**u.point(inst), "images": {"KELO_IMAGE": {"tag": "assistant:rollback-main-gone", "id": "sha256:gone"}}})
    assert u.rollback("main", yes=True, ask=None) == 1
    assert "no longer on this computer" in u.result["problem"]
    assert (tmp_path / "compose.yml").read_text() == new    # not half done: the images could not be held, so the file stays


# ------------------------------------------------------------------------- review of 266ecf09 (Coordinator review 2026-11-25 21:00)
class ReleaseWithSetup(SetupSource):
    """A release that brings new images AND needs the newer setup file (path A as a real release does it)."""

    def __init__(self, new_text, w, image):
        super().__init__(new_text)
        self.w, self.image = w, image

    def prepare(self, u, insts, clis):
        super().prepare(u, insts, clis)
        self.w.ids.add(self.image)
        self.w.images["assistant:local"] = self.image


def test_after_a_rollback_from_a_setup_update_the_offer_stays_on_that_point(tmp_path):
    """Point 1, history (a)."""
    m, u, w, msgs = make(tmp_path)
    old, new = setup_fixture("kelo-server-0.10.2.yml"), setup_fixture("kelo-server-0.10.8.yml")
    (tmp_path / "compose.yml").write_text(old)
    inst = w.add_copy(m, "main")
    assert u.update(["main"]) == 0
    u.source = ReleaseWithSetup(new, w, "sha256:rel-server-2")
    assert u.update(["main"]) == 0
    second = u.point(inst)
    assert u.rollback("main", yes=True, ask=None) == 0
    assert u.targets(inst)[0]["id"] == second["id"]
    image = w.containers[("main", "server")]["image"]
    assert u.rollback("main", yes=True, ask=None) == 0                    # a second press goes nowhere new
    assert w.containers[("main", "server")]["image"] == image and (tmp_path / "compose.yml").read_text() == old


def test_an_update_whose_setup_step_rolled_back_offers_its_own_point(tmp_path):
    """Point 1: an update that raised the setup and went back by itself leaves its point in use (held), which stays the offer."""
    m, u, w, msgs = make(tmp_path)
    old, new = setup_fixture("kelo-server-0.10.2.yml"), setup_fixture("kelo-server-0.10.8.yml")
    (tmp_path / "compose.yml").write_text(old)
    inst = w.add_copy(m, "main")
    assert u.update(["main"]) == 0
    w.stuck.add("voice")
    u.source = SetupSource(new)
    assert u.update(["main"]) == 1 and u.result["outcome"] == "rolled_back"
    assert u.targets(inst)[0]["id"] == u.point(inst)["id"]


def test_a_rollback_whose_setup_file_cannot_be_put_back_leaves_no_pin(tmp_path):
    """Point 4: the setup backup file is gone; the rollback stops with nothing pinned and the file as it was."""
    m, u, w, msgs = make(tmp_path)
    old, new = setup_fixture("kelo-server-0.10.2.yml"), setup_fixture("kelo-server-0.10.8.yml")
    (tmp_path / "compose.yml").write_text(old)
    inst = w.add_copy(m, "main")
    assert u.update(["main"]) == 0
    u.source = SetupSource(new)
    assert u.update(["main"]) == 0
    (tmp_path / "instances" / ".setup" / u.point(inst)["setup"]["file"]).unlink()
    assert u.rollback("main", yes=True, ask=None) == 1
    assert "setup file backup" in u.result["problem"]
    assert read_env(inst.env, "KELO_IMAGE") == "" and (tmp_path / "compose.yml").read_text() == new


def level_4(text):
    """The level-3 file raised to a made-up level 4 (only the level line changes)."""
    import re
    return re.sub(r"^x-kelo-compose-level:[ \t]*3", "x-kelo-compose-level: 4", text, count=1, flags=re.M)


def test_two_setup_raises_in_a_row_each_point_puts_back_the_file_it_ran_with(tmp_path):
    """Point 7: L2 -> L3 with one update, a release without a setup change, then L3 -> L4."""
    m, u, w, msgs = make(tmp_path)
    l2, l3 = setup_fixture("kelo-server-0.10.2.yml"), setup_fixture("kelo-server-0.10.8.yml")
    l4 = level_4(l3)
    assert l4 != l3
    (tmp_path / "compose.yml").write_text(l2)
    inst = w.add_copy(m, "main")
    write_env(inst.env, {"KELO_ROLLBACK_SETS": "3"})
    assert u.update(["main"]) == 0                          # A: images I0 -> I1
    a = u.point(inst)
    u.source = SetupSource(l3)
    assert u.update(["main"]) == 0                          # B: L2 -> L3 on I1
    u.source, w.suffix = None, "-2"
    assert u.update(["main"]) == 0                          # C: I1 -> I2, no setup change
    c = u.point(inst)
    u.source = SetupSource(l4)
    assert u.update(["main"]) == 0                          # D: L3 -> L4 on I2
    d = u.point(inst)
    files = {p["id"]: (tmp_path / "instances" / ".setup" / p["setup"]["file"]).read_text() for p in u.points(inst)}
    assert files == {d["id"]: l3, c["id"]: l3, a["id"]: l2}
    assert u.rollback("main", yes=True, ask=None, to=a["id"]) == 0 and (tmp_path / "compose.yml").read_text() == l2


def test_after_a_catch_up_the_next_update_keeps_its_setup_record_on_the_release_before(tmp_path):
    """Point 7: records move down at the next update."""
    from assistant import setup_files
    m, u, w, msgs = make(tmp_path)
    l2, l3 = setup_fixture("kelo-server-0.10.2.yml"), setup_fixture("kelo-server-0.10.8.yml")
    (tmp_path / "compose.yml").write_text(l2)
    inst = w.add_copy(m, "main")
    assert u.update(["main"]) == 0
    first = u.point(inst)
    known = setup_files.known_fingerprints(Path(__file__).resolve().parents[2] / "releases" / "compose-hashes.json")
    change = setup_files.plan(l2, l3, known)
    assert u.setup_upgrade([inst], change, release_version="x", stamp="20270101-000000") == 0
    assert u.point(inst)["id"] == first["id"] and u.point(inst)["setup"]
    w.suffix = "-2"
    assert u.update(["main"]) == 0
    pts = u.points(inst)
    assert "setup" not in pts[0] and pts[1]["id"] == first["id"] and pts[1]["setup"]
    assert u.rollback("main", yes=True, ask=None, to=first["id"]) == 0 and (tmp_path / "compose.yml").read_text() == l2


# ------------------------------------------------------------------------- rollback follow-ups (card p-rollback-followups)
def test_a_fresh_install_after_its_catch_up_gets_a_normal_point_from_the_next_update(tmp_path):
    """Follow-up 4: no release before -> the catch-up keeps no point; the next update makes an ordinary point (its images, no setup
    record), which is offered and goes back to those images on the file that runs now."""
    from assistant import setup_files
    m, u, w, msgs = make(tmp_path)
    l2, l3 = setup_fixture("kelo-server-0.10.2.yml"), setup_fixture("kelo-server-0.10.8.yml")
    (tmp_path / "compose.yml").write_text(l2)
    inst = w.add_copy(m, "main")
    known = setup_files.known_fingerprints(Path(__file__).resolve().parents[2] / "releases" / "compose-hashes.json")
    assert u.setup_upgrade([inst], setup_files.plan(l2, l3, known), release_version="x", stamp="20270101-000000") == 0
    assert u.point(inst) is None and u.targets(inst) == []
    before = w.containers[("main", "server")]["image"]
    assert u.update(["main"]) == 0
    p = u.point(inst)
    assert p["images"]["KELO_IMAGE"]["id"] == before and "setup" not in p and "setup_run" not in p and p["earlier"] == []
    assert [x["id"] for x in u.targets(inst)] == [p["id"]]
    assert u.rollback("main", yes=True, ask=None) == 0
    assert w.containers[("main", "server")]["image"] == before and (tmp_path / "compose.yml").read_text() == l3


def test_the_offer_after_a_setup_update_needs_no_look_at_the_running_images_when_the_caller_knows_the_server_image(tmp_path, monkeypatch):
    """Follow-up 2 on path A: status() passes the server image it already read, so targets() asks Docker for nothing."""
    m, u, w, msgs = make(tmp_path)
    old, new = setup_fixture("kelo-server-0.10.2.yml"), setup_fixture("kelo-server-0.10.8.yml")
    (tmp_path / "compose.yml").write_text(old)
    inst = w.add_copy(m, "main")
    u.source = ReleaseWithSetup(new, w, "sha256:rel-server-2")
    assert u.update(["main"]) == 0
    running = w.containers[("main", "server")]["image"]
    calls = []
    for name in ("container_image", "image_id"):
        real = getattr(Updater, name)
        monkeypatch.setattr(Updater, name, lambda self, *a, _r=real, _n=name, **kw: calls.append(_n) or _r(self, *a, **kw))
    assert [p["id"] for p in u.targets(inst, server=running)] == [u.point(inst)["id"]]
    assert calls == []


# ---------------------------------------------------------------------------------------------- output order in a file or a pipe
# `assistant update > update.log`: the updater's own lines (Instances.out) and the docker commands it runs (their output goes
# straight to the same stdout) must land in the order they happened. A child process, so its stdout really is a file or a pipe.
ORDER_CHILD = """
import sys
from assistant.instances import Instances
from assistant.updates import Updater
u = Updater(Instances(sys.argv[1]))
u.out("kelo: before the build")
u.m.run([sys.executable, "-c", "print('docker: building')"], cwd=u.m.root)
u.out("kelo: after the build")
"""


@pytest.mark.parametrize("to", ["file", "pipe"])
def test_the_updaters_own_lines_stay_in_order_with_the_docker_output_in_a_file_or_a_pipe(tmp_path, to):
    env = {k: v for k, v in os.environ.items() if k != "PYTHONUNBUFFERED"}   # buffered like a real terminal command
    cmd = [sys.executable, "-c", ORDER_CHILD, str(tmp_path)]
    if to == "file":
        with open(tmp_path / "update.log", "w") as f:
            subprocess.run(cmd, stdout=f, stderr=subprocess.STDOUT, cwd=tmp_path, env=env, timeout=60, check=True)
        text = (tmp_path / "update.log").read_text()
    else:
        text = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=tmp_path, env=env, text=True, timeout=60,
                              check=True).stdout
    assert text.splitlines() == ["kelo: before the build", "docker: building", "kelo: after the build"]

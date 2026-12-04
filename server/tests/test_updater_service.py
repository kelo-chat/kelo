"""The updater container (updater_service.py): fixed commands, its token, release images checked before use, the same safe flow as
`assistant update` (updates.py), rollback, and the updater moving itself last. Docker is test_updates.World plus a fake registry."""

import ast
import builtins
import contextlib
import io
import json
import os
import signal
import shutil
import subprocess
import tarfile
import sys
import threading
import time
import types
from pathlib import Path

import httpx
import pytest

from assistant import release as rel
from assistant import updater_service as us
from assistant.cli import read_env, write_env
from assistant import setup_files as sf
from assistant.instances import IMAGE_VARS, InstanceError, Instances
from assistant.updates import UpdateLock, Updater, run_command
from test_updates import Clock, VAR_OF, World, item, profile_of, steps, world_popen
from assistant.setup_files import layout

TOKEN = "u" * 40
DIG = {c: "sha256:" + f"{i:x}" * 64 for i, c in enumerate(rel.COMPONENTS, start=1)}
NEW_ID = {c: f"sha256:rel-{c}" for c in rel.COMPONENTS}
OLD_UPDATER = "sha256:" + "a" * 64
NEW_UPDATER = "sha256:" + "b" * 64
NEW_ID["updater"] = NEW_UPDATER


class RegWorld(World):
    """World + a registry of signed release images + labels + the updater's own container."""

    def __init__(self, root):
        super().__init__(root)
        self.registry = {f"ghcr.io/kelo-chat/{c}@{DIG[c]}": NEW_ID[c] for c in rel.COMPONENTS}
        self.labels = {"sha256:old-server": {rel.RELEASE_LABEL: "0.4.0", rel.VERSION_LABEL: "0.4.0"}}
        for c, iid in NEW_ID.items():
            self.labels[iid] = {rel.RELEASE_LABEL: "0.5.0", rel.VERSION_LABEL: "0.5.0"}
        self.unsigned, self.wrong_digest = set(), set()
        self.pulled, self.runs = [], []
        self.image_files = {}                 # (image ref, path) -> the bytes of that file inside the image
        self.updater_image = OLD_UPDATER
        self.images["assistant-updater:local"] = OLD_UPDATER
        self.ids.add(OLD_UPDATER)

    def compose(self, cmd, env):
        project = self.project_of(cmd)
        rest = cmd[cmd.index("--env-file") + 2:] if "--env-file" in cmd else cmd[4:]
        while rest and rest[0] == "--profile":
            rest = rest[2:]
        if rest and rest[0] == "rm":
            for svc in rest[1:]:
                if not svc.startswith("-"):
                    self.containers.pop((project, svc), None)
            return self.ok()
        if rest and rest[0] == "up":
            for svc in [s for s in rest[1:] if not s.startswith("-")]:
                if svc in ("claude-cli", "agy-cli") and (project, svc) not in self.containers and profile_of(cmd) == svc.split("-")[0]:
                    var = VAR_OF.get(svc)
                    iid = self.resolve(env.get(var, "")) if var else None
                    self.containers[(project, svc)] = {"image": iid or "sha256:cli", "running": True}
        if rest and rest[0] == "ps" and "-q" in rest:
            svc = rest[-1]
            c = self.containers.get((project, svc))
            if c and (c["running"] or "-a" in rest):
                return self.ok(f"{project}|{svc}\n")
            return self.ok("")
        if rest and rest[0] == "exec" and any(c in rest for c in ("claude-cli", "agy-cli")):
            self.exec_calls = getattr(self, "exec_calls", [])
            self.exec_calls.append(rest)
            return self.ok()
        upd = self.containers.get((project, "updater"))
        if "up" in cmd and cmd[-1] == "updater":               # the updater recreated on its shared tag
            self.log.append(("recreate-updater", project))
            upd["image"] = self.resolve("assistant-updater:local")
            return self.ok()
        if upd is None or "up" not in cmd:
            return super().compose(cmd, env)
        if upd is not None:                                    # never part of a copy's own restart in this fake
            del self.containers[(project, "updater")]
        try:
            return super().compose(cmd, env)
        finally:
            if upd is not None and (project, "updater") not in self.containers:
                self.containers[(project, "updater")] = upd

    def http(self, url, headers=None, timeout=5.0):
        code, body = super().http(url, headers, timeout)
        if code == 200 and url.endswith("/api/about"):              # the package version, as the release workflow sets it
            image = self.containers[(self.ports[int(url.split(":")[2].split("/")[0])], "server")]["image"]
            body = {**body, "version": self.labels.get(image, {}).get(rel.VERSION_LABEL, "dev")}
        return code, body

    def __call__(self, cmd, cwd=None, capture_output=False, text=False, env=None, check=False, **kw):
        if cmd[:2] == ["docker", "create"]:             # a container of an image, never started: its files can be copied out
            cid = f"cid{len(getattr(self, 'created', {}))}"
            self.created = {**getattr(self, "created", {}), cid: cmd[-2]}
            return self.ok(cid + "\n")
        if cmd[:2] == ["docker", "cp"]:
            cid, _, path = cmd[2].partition(":")
            data = self.image_files.get((self.created.get(cid), path))
            if data is None:
                return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"no such file")
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w") as tf:
                info = tarfile.TarInfo(os.path.basename(path))
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            return subprocess.CompletedProcess(cmd, 0, stdout=buf.getvalue(), stderr=b"")
        if cmd[:2] == ["docker", "rm"]:
            return self.ok()
        if cmd[:2] == ["docker", "pull"]:
            ref = cmd[-1]
            if ref not in self.registry:
                return self.ok(rc=1)
            self.images[ref] = self.registry[ref]
            self.pulled.append(ref)
            self.log.append(("pull", ref))
            return self.ok()
        if cmd[:3] == ["docker", "image", "inspect"] and "{{json .RepoDigests}}" in cmd:
            ref = cmd[-1]
            self.log.append(("verify", ref))
            return self.ok(json.dumps([] if ref in self.wrong_digest else [ref]) if ref in self.images else "", 0 if ref in self.images else 1)
        if cmd[:3] == ["docker", "image", "inspect"] and "{{json .Config.Labels}}" in cmd:
            iid = self.resolve(cmd[-1])
            return self.ok(json.dumps(self.labels.get(iid)) if iid else "", 0 if iid else 1)
        if cmd[0] == "cosign" or cmd[:2] == ["docker", "run"] and "verify" in cmd:
            ref = cmd[-1]
            if ref in self.unsigned:
                return self.ok(rc=1)
            return self.ok(json.dumps([{"critical": {"image": {"docker-manifest-digest": ref.split("@")[1]}}}]))
        if cmd[:3] == ["docker", "image", "ls"] and "--no-trunc" in cmd:
            lines = []
            for tag, iid in self.images.items():
                repo, _, t = tag.rpartition(":")
                lines.append(f"{iid}\t{repo}\t{t}\t<none>")
            return self.ok("\n".join(lines))
        if cmd[:3] == ["docker", "container", "ls"]:
            return self.ok("\n".join(f"{p}|{s}" for (p, s) in self.containers))
        if cmd[:2] == ["docker", "inspect"] and "{{.Image}}" in cmd and cmd[-1] != "updater-host":
            return self.ok("\n".join(self.containers[tuple(c.split("|"))]["image"] for c in cmd[4:]))
        if cmd[:2] == ["docker", "inspect"] and len(cmd) > 3 and "Destination" in cmd[3]:
            cid = cmd[-1]
            if getattr(self, "fail_inspect_mounts", False):
                return self.ok("", rc=1)
            if "|" in cid:
                proj, svc = cid.split("|")
                cli = svc.split("-")[0]
                return self.ok(f"{proj}_{cli}-home\n")
            if cid.startswith("cid-"):
                parts = cid.split("-")
                proj, svc = parts[1], parts[2]
                cli = svc.split("-")[0]
                return self.ok(f"{proj}_{cli}-home\n")
            return self.ok("")
        if cmd[:3] == ["docker", "volume", "rm"]:
            assert "-f" not in cmd and "--force" not in cmd
            self.volumes_removed = getattr(self, "volumes_removed", []) + cmd[3:]
            return self.ok()
        if cmd[:3] == ["docker", "volume", "ls"]:
            filters = [cmd[i + 1] for i, x in enumerate(cmd) if x == "--filter"]
            vol = next((f.split("=", 2)[2] for f in filters if f.startswith("label=com.docker.compose.volume=")), None)
            proj = next((f.split("=", 2)[2] for f in filters if f.startswith("label=com.docker.compose.project=")), None)
            if getattr(self, "fail_volume_ls", False):
                return self.ok("")
            if getattr(self, "ambiguous_volume_ls", False):
                return self.ok(f"{proj}_{vol}_1\n{proj}_{vol}_2\n")
            if vol and proj:
                return self.ok(f"{proj}_{vol}\n")
            return self.ok("")
        if cmd[:2] == ["docker", "image"] and cmd[2] == "rm":
            self.removed = getattr(self, "removed", []) + cmd[3:]
        if cmd[:2] == ["docker", "inspect"] and cmd[-1] == "updater-host":
            return self.ok(self.updater_image)
        if cmd[:2] == ["docker", "run"]:
            self.runs.append(cmd)
            return self.ok("swapcontainer")
        if cmd[:2] == ["docker", "compose"] and "config" in cmd and "--services" in cmd:
            project = self.project_of(cmd)
            defined = layout((self.root / "compose.yml").read_text()).services if (self.root / "compose.yml").is_file() else {}
            names = [*defined, *[s for (p, s) in self.containers if p == project]]     # what compose.yml defines (and what runs)
            return self.ok("\n".join(dict.fromkeys(names)) + "\nupdater")
        return super().__call__(cmd, cwd=cwd, capture_output=capture_output, text=text, env=env, check=check, **kw)


def release(**kw):
    m = rel.build_manifest("0.5.0", DIG, date="2026-11-09T00:00:00Z", notes={"en": "New", "ko": "새 기능"})
    m.update(kw)
    return rel.parse(m)


@pytest.fixture(autouse=True)
def no_shell_images(monkeypatch):
    for var in (*IMAGE_VARS, us.UPDATER_VAR):
        monkeypatch.delenv(var, raising=False)


def make(tmp_path, *, rel_=None, threaded=False, popen=None, compose=None, **svc_kw):
    (tmp_path / "compose.yml").write_text(compose or "x-kelo-compose-level: 1\nservices: {}\n")
    (tmp_path / ".env").write_text("BROWSER=chromium\nASSISTANT_TOKEN=owner-token-owner-token-1234\n")
    w = RegWorld(tmp_path)
    clock = Clock()
    mono = [0.0]

    def sleep(s):
        mono[0] += s

    def factory(m, http=None, clock=None, health_timeout=None, **kw):
        return Updater(m, http=w.http, sleep=sleep, clock=lambda: clock_() * 60, monotonic=lambda: mono[0], health_timeout=10, **kw)
    clock_ = clock
    swaps = []
    current = {"release": rel_ or release()}
    svc_kw = {"popen": popen or world_popen(w), **svc_kw}
    svc = us.Service(tmp_path, token=TOKEN, run=w, fetch=lambda url, reg: current["release"], clock=clock, host="updater-host",
                     swap=swaps.append, updater_factory=factory, threaded=threaded, **svc_kw)
    m = Instances(tmp_path, run=w, port_free=lambda p: True, out=lambda s: None)
    w.add_copy(m, "main")
    return svc, w, m, swaps, current


def job(svc):
    return svc.load()["job"]


# ------------------------------------------------------------------------- how long an update takes until its restart (R3.1)
def test_status_says_how_long_an_update_takes_until_its_restart(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path)
    assert svc.status()["restart_after"] == 0.0                      # nothing measured yet
    (tmp_path / "instances").mkdir(exist_ok=True)
    (tmp_path / "instances" / "update-took.json").write_text(json.dumps({"release": [300, 900], "build": [5000]}))
    assert svc.status()["restart_after"] == 900                      # the longest of the release times; builds are not counted
    (tmp_path / "instances" / "update-took.json").unlink()


def test_a_good_update_from_the_updater_remembers_its_release_time(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path)
    w.add_copy(m, "alice")
    mono = iter(range(0, 10 ** 6, 60))                               # every reading of the clock is a minute later
    inner = svc.updater_factory

    def factory(m_, **kw):
        u = inner(m_, **kw)
        u.monotonic = lambda: next(mono)
        return u
    svc.updater_factory = factory
    svc.check()
    svc.start("update")
    assert job(svc)["step"] in ("self_update", "done") and job(svc)["state"] in ("running", "done")   # the updater may swap itself last
    saved = json.loads((tmp_path / "instances" / "update-took.json").read_text())
    assert saved["release"] and saved["release"][-1] > 0 and svc.status()["restart_after"] == saved["release"][-1]


# ---------------------------------------------------------------------------------------------------------------- the flow
def test_an_update_pulls_and_checks_every_image_before_any_tag_moves_then_runs_the_safe_flow_in_order(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path)
    w.add_copy(m, "alice")
    st = svc.status()
    assert st["mode"] == "registry" and st["current"] == "0.4.0" and st["update_available"] is False   # nothing checked yet
    assert svc.check()["update_available"] is True and svc.status()["latest"]["version"] == "0.5.0"
    svc.start("update")
    order = steps(w)
    first_pull, last_verify = order.index("pull"), max(i for i, s in enumerate(order) if s == "verify")
    assert order.index("info") < order.index("tag") < order.index("backup") < first_pull < last_verify < order.index("up")
    shared_tags = [i for i, e in enumerate(w.log) if e[0] == "tag" and e[1] in ("assistant:local", "assistant-workroom:local")]
    assert shared_tags and min(shared_tags) > last_verify                    # nothing is tagged before every check passed
    assert w.images["assistant:local"] == NEW_ID["server"] and w.images["assistant-updater:incoming"] == NEW_UPDATER
    assert w.images["assistant-updater:local"] == OLD_UPDATER                # the running updater's tag waits for the swap
    for svc_ in ("server", "browser", "egress"):
        assert w.containers[("main", svc_)]["image"] == NEW_ID["server"]
        assert w.containers[("assistant-u-alice", svc_)]["image"] == NEW_ID["server"]
    ups = [e for e in w.log if e[0] == "up"]
    assert ups[0][1] == "main"                                               # the main copy first
    j = job(svc)
    assert j["step"] == "self_update" and j["self_update"] == {"state": "pending", "from": OLD_UPDATER, "to": NEW_UPDATER}
    assert swaps and swaps[0]["self_update"]["to"] == NEW_UPDATER
    assert svc.load()["release"]["version"] == "0.5.0"
    assert not (tmp_path / "instances" / ".update.lock").exists()


def test_the_cli_sidecars_are_never_pulled_or_rebuilt_and_keep_running_their_local_images(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path)
    w.add_copy(m, "main", clis=("claude", "agy"))
    svc.start("update")
    assert job(svc)["step"] == "self_update"
    assert not [r for r in w.pulled if "cli" in r] and "build" not in steps(w)
    assert {r.split("@")[0].rsplit("/", 1)[1] for r in w.pulled} == {"server", "workroom", "updater"}
    assert w.containers[("main", "claude-cli")]["image"] == "sha256:old-claude"
    assert w.containers[("main", "agy-cli")]["image"] == "sha256:old-agy"
    assert w.containers[("main", "server")]["image"] == NEW_ID["server"]


def test_the_running_updater_is_never_restarted_by_its_own_update(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path)
    seen = []
    orig = w.compose

    def compose(cmd, env):
        if "up" in cmd:
            seen.append(cmd)
        return orig(cmd, env)
    w.compose = compose
    svc.start("update")
    assert seen and all("updater" not in c[c.index("up"):] for c in seen)
    assert all("server" in c[c.index("up"):] for c in seen)                  # services are named, so the updater is left alone


@pytest.mark.parametrize("break_it, why", [
    (lambda w: w.unsigned.add(f"ghcr.io/kelo-chat/workroom@{DIG['workroom']}"), "signature"),
    (lambda w: w.wrong_digest.add(f"ghcr.io/kelo-chat/server@{DIG['server']}"), "digest"),
    (lambda w: w.labels.update({NEW_ID["server"]: {rel.RELEASE_LABEL: "0.3.0", rel.VERSION_LABEL: "0.3.0"}}), "another version"),
    (lambda w: w.registry.pop(f"ghcr.io/kelo-chat/updater@{DIG['updater']}"), "downloading"),
])
def test_an_image_that_fails_a_check_stops_the_update_before_anything_changes(tmp_path, break_it, why):
    svc, w, m, swaps, _ = make(tmp_path)
    break_it(w)
    svc.start("update")
    j = job(svc)
    assert j["state"] == "failed" and why in j["error"] and not swaps
    assert "up" not in steps(w) and w.images["assistant:local"] == "sha256:old-server"
    assert w.containers[("main", "server")]["image"] == "sha256:old-server"
    assert not read_env(m.load("main").env, "KELO_IMAGE")


def test_a_release_that_does_not_come_up_is_rolled_back_with_its_data(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path)
    w.bad.add(NEW_ID["server"])
    w.migrates.add(NEW_ID["server"])
    svc.start("update")
    j = job(svc)
    assert j["state"] == "rolled_back" and j["data_restored"] is True and "/healthz" in j["error"] and not swaps
    assert w.containers[("main", "server")]["image"] == "sha256:old-server" and w.volume("main")["data"] == "v1"
    assert w.images["assistant:local"] == "sha256:old-server" and j["from"] == "0.4.0" and j["to"] == "0.5.0"


def test_rollback_goes_back_for_every_copy_of_that_update(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path)
    w.add_copy(m, "alice")
    svc.start("update")
    svc._patch_job(state="done")                                             # the swap finished
    st = svc.status()
    assert st["rollback"]["available"] is True and st["rollback"]["version"] == "0.4.0"
    svc.start("rollback")
    j = job(svc)
    assert j["action"] == "rollback" and j["state"] == "done" and j["to"] == "0.4.0"
    assert w.containers[("main", "server")]["image"] == "sha256:old-server"
    assert w.containers[("assistant-u-alice", "server")]["image"] == "sha256:old-server"


def test_refusals(tmp_path):
    svc, w, m, swaps, current = make(tmp_path)
    current["release"] = release(version="0.4.0")
    with pytest.raises(us.Refused) as e:
        svc.start("update")
    assert e.value.code == "up_to_date"
    with pytest.raises(us.Refused) as e:
        svc.start("rollback")
    assert e.value.code == "no_rollback"
    with pytest.raises(us.Refused) as e:
        svc.start("run")
    assert e.value.status == 404
    current["release"] = release()
    lock = UpdateLock(m, host="the-terminal")                                # `kelo update` running in a terminal right now
    lock.path.parent.mkdir(exist_ok=True)
    lock.path.write_text(f"{os.getpid()}@the-terminal")
    with pytest.raises(us.Refused) as e:
        svc.start("update")
    assert e.value.code == "busy" and "server machine" in e.value.detail
    os.utime(lock.path, (time.time() - 3600, time.time() - 3600))            # left behind long ago
    svc.start("update")
    assert job(svc)["state"] != "failed"


def test_a_copy_built_from_source_is_reported_and_never_updated_from_a_release(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path)
    w.labels.pop("sha256:old-server")
    st = svc.check()
    assert st["mode"] == "local" and st["reason"] == "local_build" and st["update_available"] is False
    with pytest.raises(us.Refused) as e:
        svc.start("update")
    assert e.value.code == "local" and "kelo update" in e.value.detail
    write_env(m.load("main").env, {"BROWSER": "chrome"})
    assert svc.status()["reason"] == "chrome"


def test_a_release_that_needs_newer_setup_files_or_a_chrome_copy_is_refused_before_changing_anything(tmp_path):
    svc, w, m, swaps, current = make(tmp_path)
    w.image_files[(f"ghcr.io/kelo-chat/updater@{DIG['updater']}", "/opt/kelo/compose.yml")] = b"x-kelo-compose-level: 2\nservices: {}\n"
    current["release"] = release(compose_level=2)                       # the local file is not one Kelo shipped: refused, not replaced
    svc.start("update")
    assert job(svc)["state"] == "failed" and "installer" in job(svc)["error"] and "up" not in steps(w)


def test_a_level_3_compose_file_with_a_trailing_comment_lets_a_level_3_release_through(tmp_path):
    svc, w, m, swaps, current = make(tmp_path)
    (tmp_path / "compose.yml").write_text("x-kelo-compose-level: 3   # raised when a release needs a newer compose.yml\nservices: {}\n")
    current["release"] = release(compose_level=3)
    svc.start("update")
    assert job(svc)["state"] != "failed" and "up" in steps(w)


def test_an_unreadable_compose_level_on_the_server_machine_is_refused_before_changing_anything(tmp_path):
    svc, w, m, swaps, current = make(tmp_path)
    (tmp_path / "compose.yml").write_text("x-kelo-compose-level: three\nservices: {}\n")
    svc.start("update")
    assert job(svc)["state"] == "failed" and "installer" in job(svc)["error"] and "up" not in steps(w)


def test_new_code_compares_setup_level_not_compose_level(tmp_path):
    (tmp_path / "releases").mkdir()                                    # the copies run 0.4.0 (make's default): an update is due
    shutil.copy(REPO / "releases" / "compose-hashes.json", tmp_path / "releases" / "compose-hashes.json")
    svc, w, m, swaps, current = make(tmp_path, compose=TEXT_2)         # the local setup is level 2; the images need 3
    w.image_files[(f"ghcr.io/kelo-chat/updater@{DIG['updater']}", "/opt/kelo/compose.yml")] = TEXT_3.encode()
    current["release"] = release(compose_level=1, setup_level=3)      # the gate is 1 for old updaters; the images need 3
    svc.start("update")
    assert job(svc)["state"] != "failed", job(svc)
    assert (tmp_path / "compose.yml").read_text() == TEXT_3              # the release's setup file came with its updater image


def test_a_row_without_setup_level_uses_compose_level(tmp_path):
    svc, w, m, swaps, current = make(tmp_path)
    (tmp_path / "compose.yml").write_text("x-kelo-compose-level: 3\nservices: {}\n")
    current["release"] = release(compose_level=3)
    svc.start("update")
    assert job(svc)["state"] != "failed" and "up" in steps(w)


def test_one_extra_copy_failing_leaves_the_main_copy_updated(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path)
    w.add_copy(m, "bob")
    orig = w.compose

    def compose(cmd, env):
        if w.project_of(cmd) == "assistant-u-bob" and "up" in cmd and w.resolve(env["KELO_IMAGE"]) == NEW_ID["server"]:
            w.bad.add(NEW_ID["server"])
        elif "up" in cmd:
            w.bad.discard(NEW_ID["server"])
        return orig(cmd, env)
    w.compose = compose
    svc.start("update")
    j = job(svc)
    assert "bob" in j["warning"] and j["state"] in ("running", "done") and j["step"] == "self_update"
    assert w.containers[("main", "server")]["image"] == NEW_ID["server"]
    assert w.containers[("assistant-u-bob", "server")]["image"] == "sha256:old-server"


def test_no_swap_when_the_updater_image_is_unchanged(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path)
    w.updater_image = NEW_UPDATER
    svc.start("update")
    assert job(svc)["state"] == "done" and not swaps


def test_a_job_whose_updater_vanished_is_reported_as_failed(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path)
    svc.save({"job": {"id": "x", "action": "update", "state": "running", "step": "restart", "heartbeat": svc.clock() - 3600,
                      "started_at": svc.clock() - 3600}})
    assert svc.status()["job"]["state"] == "failed"


# ---------------------------------------------------------------------------------------------------------------- the swap
def test_the_swap_is_launched_as_a_one_shot_container_with_no_network(tmp_path, monkeypatch):
    svc, w, m, _, _ = make(tmp_path)
    svc.swap_fn = svc._launch_swap
    svc.start("update")
    cmd = w.runs[-1]
    assert cmd[cmd.index("--network") + 1] == "none" and "--rm" in cmd and "--read-only" in cmd and "ALL" in cmd
    assert f"{tmp_path.resolve()}:{tmp_path.resolve()}" in cmd and cmd[cmd.index("--entrypoint") + 1] == "python"
    assert cmd[-6:] == ["swap", "--root", str(tmp_path.resolve()), "--new", NEW_UPDATER, "--old", OLD_UPDATER][-6:]
    assert NEW_UPDATER in cmd and TOKEN not in " ".join(cmd)


class SwapDocker:
    def __init__(self, healthy):
        self.healthy, self.calls, self.image = healthy, [], OLD_UPDATER

    def __call__(self, cmd, cwd=None, capture_output=False, text=False, env=None, **kw):
        self.calls.append(cmd)
        ok = lambda out="", rc=0: subprocess.CompletedProcess(cmd, rc, stdout=out, stderr="")  # noqa: E731
        if cmd[:2] == ["docker", "tag"]:
            self.image = cmd[2]
            return ok()
        if "up" in cmd:
            return ok()
        if "ps" in cmd:
            return ok("cid1")
        if cmd[:2] == ["docker", "inspect"]:
            good = self.image == OLD_UPDATER or self.healthy
            return ok(f"{self.image} {'healthy' if good else 'starting'}")
        raise AssertionError(cmd)


@pytest.mark.parametrize("healthy", [True, False])
def test_the_swap_moves_the_updater_or_puts_the_old_one_back(tmp_path, healthy):
    (tmp_path / "compose.yml").write_text("services: {}\n")
    (tmp_path / ".env").write_text("ASSISTANT_TOKEN=owner-token-owner-token-1234\n")
    svc = us.Service(tmp_path, token=TOKEN, threaded=False)
    svc.save({"job": {"id": "j", "state": "running", "step": "self_update", "self_update": {"state": "pending"}}})
    d = SwapDocker(healthy)
    t = [0.0]

    def clock():
        return t[0]

    def sleep(s):
        t[0] += s
    rc = us.swap(tmp_path, NEW_UPDATER, OLD_UPDATER, run=d, clock=clock, sleep=sleep, timeout=10)
    j = svc.load()["job"]
    ups = [c for c in d.calls if "up" in c]
    assert all(c[-3:] == ["--no-deps", "--force-recreate", "updater"] for c in ups)
    assert j["state"] == "done" and j["progress"] == 100
    if healthy:
        assert rc == 0 and j["self_update"]["state"] == "done" and len(ups) == 1
    else:
        assert rc == 1 and j["self_update"]["state"] == "failed" and j["self_update"]["restored"] is True and len(ups) == 2
        assert d.image == OLD_UPDATER


# ---------------------------------------------------------------------------------------------------------------- HTTP and token
@pytest.fixture
def http(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path)
    srv = us.make_server(svc, host="127.0.0.1", port=0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", svc, w
    srv.shutdown()
    srv.server_close()


def test_the_commands_are_fixed_and_need_the_token(http):
    url, svc, w = http
    good = {"Authorization": f"Bearer {TOKEN}"}
    with httpx.Client(base_url=url, timeout=10) as c:
        assert c.get("/healthz").json() == {"ok": True}
        assert c.get("/status").status_code == 401
        assert c.get("/status", headers={"Authorization": "Bearer " + "x" * 40}).status_code == 401
        assert c.get("/status", headers={"Authorization": f"Basic {TOKEN}"}).status_code == 401
        assert c.post("/update").status_code == 401
        st = c.get("/status", headers=good)
        assert st.status_code == 200 and st.json()["mode"] == "registry" and TOKEN not in st.text
        for path in ("/run", "/exec", "/update/../exec", "/images", "/compose"):
            assert c.post(path, headers=good).status_code == 404
        assert c.put("/update", headers=good).status_code == 405 and c.delete("/status", headers=good).status_code == 405
        for body in ({"image": "evil/image:latest"}, {"tag": "x"}, {"version": "0.0.1"}, [1], "rm -rf /"):
            assert c.post("/update", headers=good, json=body).status_code == 422
        assert c.post("/update?image=evil", headers=good).status_code == 422
        assert c.post("/check", headers=good, content=b"x" * 100).status_code == 422
        assert c.post("/check", headers=good, json={}).status_code == 200
        r = c.post("/update", headers=good)
        assert r.status_code == 202 and r.json()["job"]["action"] == "update"
        r = c.post("/rollback", headers=good)
        assert r.status_code in (202, 409)


def test_the_service_needs_a_real_token(tmp_path):
    with pytest.raises(RuntimeError, match="UPDATER_TOKEN"):
        us.Service(tmp_path, token="short")


# ---------------------------------------------------------------------------------------------------------------- health over exec
def test_health_requests_run_inside_the_copys_server_container_with_its_own_token(tmp_path):
    (tmp_path / ".env").write_text("SERVER_PORT=8080\nASSISTANT_TOKEN=secret-secret-secret-123\n")
    seen = []

    def run(cmd, **kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"code": 200, "body": json.dumps({"db": {"ok": True}})}), stderr="")
    m = Instances(tmp_path, run=run, port_free=lambda p: True, out=lambda s: None)
    h = us.ExecHttp(m)
    code, body = h("http://127.0.0.1:8080/api/about", {"Authorization": "Bearer secret-secret-secret-123"})
    assert code == 200 and body == {"db": {"ok": True}}
    cmd = seen[-1]
    assert cmd[cmd.index("exec") + 1:cmd.index("exec") + 4] == ["-T", "server", "python"] and cmd[-2:] == ["/api/about", "1"]
    assert "secret-secret-secret-123" not in " ".join(cmd)
    assert h("http://127.0.0.1:9999/healthz") == (0, None)                   # not a copy of ours
    assert h("http://127.0.0.1:8080/x;rm -rf") == (0, None)


# ---------------------------------------------------------------------------------------------------------------- the terminal
def test_kelo_update_in_a_terminal_uses_the_release_on_a_release_copy_and_builds_on_a_source_copy(tmp_path, monkeypatch):
    (tmp_path / "compose.yml").write_text("x-kelo-compose-level: 1\nservices: {}\n")
    (tmp_path / ".env").write_text("BROWSER=chromium\nASSISTANT_TOKEN=owner-token-owner-token-1234\n")
    w = RegWorld(tmp_path)
    msgs = []
    m = Instances(tmp_path, run=w, port_free=lambda p: True, out=msgs.append)
    w.add_copy(m, "main")
    monkeypatch.setattr(rel, "fetch", lambda url, registry: release())
    monkeypatch.setattr("shutil.which", lambda name: None)                    # no cosign here: the updater image's is used
    src = us.terminal_source(m)
    assert isinstance(src, us.RegistrySource) and src.terminal and src.verifier.cosign == ["docker", "run", "--rm", rel.COSIGN_IMAGE]
    assert us.terminal_source(m, "source") is None
    w.labels.pop("sha256:old-server")
    assert us.terminal_source(m) is None                                      # built from source: build again
    assert isinstance(us.terminal_source(m, "release"), us.RegistrySource)

    w.labels["sha256:old-server"] = {rel.RELEASE_LABEL: "0.4.0", rel.VERSION_LABEL: "0.4.0"}
    w.containers[("main", "updater")] = {"image": OLD_UPDATER, "running": True}
    mono = [0.0]
    u = Updater(m, http=w.http, sleep=lambda s: mono.__setitem__(0, mono[0] + s), monotonic=lambda: mono[0], health_timeout=10,
                source=us.terminal_source(m))
    assert u.update(["main"]) == 0
    assert w.containers[("main", "server")]["image"] == NEW_ID["server"] and w.images["assistant-updater:local"] == NEW_UPDATER
    assert w.containers[("main", "updater")]["image"] == NEW_UPDATER and ("recreate-updater", "main") in w.log
    assert "every image is the official one" in "\n".join(msgs)
    from types import SimpleNamespace as NS
    seen = []
    monkeypatch.setattr(us, "terminal_source", lambda m_, choice: seen.append(choice) or None)
    monkeypatch.setattr(Updater, "update", lambda self, names, **kw: 0)    # only the routing is checked here
    run_command(NS(cmd="update", name=None, clis=None, no_build=False, source="source"), manager=m)
    assert seen == ["source"]


# ---------------------------------------------------------------------------------------------------------------- the lock
def test_the_lock_tells_a_live_holder_in_the_container_from_one_left_behind(tmp_path):
    m = Instances(tmp_path, run=lambda *a, **k: None, out=lambda s: None)
    a = UpdateLock(m, host="container-1")
    a.acquire()
    b = UpdateLock(m, host="laptop")
    assert b.holder() == f"process {os.getpid()} on container-1"
    with pytest.raises(Exception, match="another update"):
        b.acquire()
    a.touch()
    old = time.time() - 3600
    os.utime(a.path, (old, old))
    assert b.holder() is None
    b.acquire()
    assert a.path.read_text().endswith("@laptop")
    b.release()
    assert not a.path.exists()


# ---------------------------------------------------------------------------------------------------------------- updater-net
def test_only_the_main_copys_server_is_attached_to_the_updaters_network_and_again_after_a_recreate(tmp_path):
    (tmp_path / "compose.yml").write_text("services: {}\n")
    (tmp_path / ".env").write_text("ASSISTANT_TOKEN=owner-token-owner-token-1234\n")
    nets = {"updater-host": {"kelo_updater-net": {}, "kelo_updater-out": {}}, "srv1": {"kelo_agent": {}}}
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        ok = lambda out="", rc=0: subprocess.CompletedProcess(cmd, rc, stdout=out, stderr="")  # noqa: E731
        if cmd[:2] == ["docker", "inspect"]:
            return ok(json.dumps(nets.get(cmd[-1], {})))
        if cmd[:2] == ["docker", "compose"] and "ps" in cmd:
            assert "-p" not in cmd                                           # the main copy, never another project
            return ok("srv1\n")
        if cmd[:3] == ["docker", "network", "connect"]:
            nets[cmd[4]][cmd[3]] = {}
            return ok()
        raise AssertionError(cmd)
    svc = us.Service(tmp_path, token=TOKEN, run=run, host="updater-host", threaded=False)
    assert svc.attach_server() is True and calls[-1] == ["docker", "network", "connect", "kelo_updater-net", "srv1"]
    assert svc.attach_server() is False                                      # already there
    nets["srv1"] = {"kelo_agent": {}}                                        # the server was recreated by compose
    assert svc.attach_server() is True
    nets["updater-host"] = {"x_other": {}}
    assert svc.attach_server() is False                                      # no updater-net: nothing to do


# ---------------------------------------------------------------------------------------------------------------- 2026-11-16 fixes
def test_a_release_update_needs_no_build_margin_on_the_disk_but_a_source_that_builds_still_does(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path)
    vol = w.volume("main")
    vol["free"] = 2 * 2**30                                   # 2 GiB: enough to pull finished images, too little to build
    svc.check()
    svc.start("update")
    assert job(svc)["state"] != "failed" and "not enough free disk" not in str(job(svc).get("error"))
    assert job(svc)["step"] == "self_update"
    # the same disk stops a run that builds here (no source), and a source that says it builds
    u = Updater(m, http=w.http)
    assert u.builds_locally(True) is True and u.builds_locally(False) is False

    class Builder:
        builds = True
    u.source = Builder()
    assert u.builds_locally(False) is True
    u.source = us.RegistrySource(release(), rel.Verifier(w))
    assert u.builds_locally(True) is False


def test_the_updater_image_runs_its_kelo_name_refresh_with_only_the_files_its_dockerfile_copies(tmp_path):
    """docker/updater.Dockerfile has no third-party packages: import the service with ONLY those files and httpx/segno blocked, then run
    the first round of kelo_loop with fakes (found by the 2026-11-16 in-app update test: `from . import connect` raised ImportError)."""
    import sys
    import textwrap
    from pathlib import Path

    repo = Path(__file__).resolve().parents[2]
    files = updater_image_files()
    assert "updater_service.py" in files and "kelo_address.py" in files and "update_gate.py" in files and "cli_images.py" in files
    pkg = tmp_path / "opt" / "assistant"
    pkg.mkdir(parents=True)
    for f in files:
        (pkg / f).write_text((repo / "server" / "src" / "assistant" / f).read_text())
    script = tmp_path / "probe.py"
    script.write_text(textwrap.dedent("""
        import builtins, sys
        real = builtins.__import__
        def guard(name, *a, **k):
            if name.split(".")[0] in ("httpx", "segno", "fastapi", "pydantic", "starlette", "cryptography"):
                raise ImportError("third-party package blocked: " + name)
            return real(name, *a, **k)
        builtins.__import__ = guard
        sys.path.insert(0, sys.argv[1])
        from assistant import updater_service as us
        asked = []
        class M:
            def names(self): return ["alice"]
            def load(self, n): return n
        class Svc:
            def manager(self): return M()
        us.kelo_loop(Svc(), refresh=lambda m, inst: asked.append(inst) or "ok", sleep=lambda s: None, rounds=1)
        assert asked == ["main", "alice"], asked
        # the default refresh is the stdlib one, and it works against a fake broker answer
        from assistant import kelo_address
        assert kelo_address.kelo_refresh.__module__ == "assistant.kelo_address"
        assert not any(m.split(".")[0] in ("httpx", "segno") for m in sys.modules)
        # and Service status() and cli_status() work with only the copied files
        s = us.Service(sys.argv[2], token="u" * 40, run=lambda *a, **k: None, threaded=False)
        assert isinstance(s.status(), dict)
        assert isinstance(s.cli_status(), dict)
        print("ok")
    """))
    (tmp_path / "root").mkdir()
    r = subprocess.run([sys.executable, "-I", str(script), str(tmp_path / "opt"), str(tmp_path / "root")], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and r.stdout.strip().splitlines()[-1] == "ok", r.stderr[-800:]


def test_the_stdlib_kelo_refresh_reads_the_brokers_answer_and_keeps_the_token_on_errors(tmp_path):
    from assistant import kelo_address as ka

    class R:
        def __init__(self, code, body):
            self.status_code, self._b, self.headers = code, body, {}

        def json(self):
            return self._b
    svc, w, m, swaps, _ = make(tmp_path)
    inst = m.load("main")
    assert ka.kelo_refresh(m, inst, post=lambda *a, **k: R(200, {})) is None           # not on a Kelo address
    inst.connect_mode = "kelo"
    write_env(inst.env, {"KELO_NAME": "bob", "KELO_INSTALL_ID": "i" * 40})
    err = ka.kelo_refresh(m, inst, post=lambda *a, **k: (_ for _ in ()).throw(OSError("offline")))
    assert "not answering" in err
    assert "no Kelo addresses" in ka.kelo_refresh(m, inst, post=lambda *a, **k: R(503, {"code": "full"}))


def test_after_a_good_update_old_release_images_go_but_the_rollback_point_and_other_images_stay(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path)
    mine = {rel.RELEASE_LABEL: "0.3.0", rel.VERSION_LABEL: "0.3.0"}
    w.images["ghcr.io/kelo-chat/server:0.3.0"] = "sha256:ancient-server"          # two releases back, pulled by tag: nothing runs it
    w.images["ghcr.io/kelo-chat/workroom:0.3.0"] = "sha256:ancient-workroom"
    w.images["ghcr.io/kelo-chat/server:0.4.0"] = "sha256:old-server"               # the release the copy ran: its rollback point
    w.images["ghcr.io/kelo-chat/server:mine"] = "sha256:own-build"                 # no release label: not ours to remove
    w.images["docker.io/library/nginx:1"] = "sha256:nginx"                         # another repository
    w.labels.update({"sha256:ancient-server": mine, "sha256:ancient-workroom": mine, "sha256:own-build": {}, "sha256:nginx": {}})
    svc.check()
    svc.start("update")
    assert job(svc)["state"] != "failed"
    gone = set(getattr(w, "removed", []))
    assert {"ghcr.io/kelo-chat/server:0.3.0", "ghcr.io/kelo-chat/workroom:0.3.0"} <= gone
    assert "ghcr.io/kelo-chat/server:0.4.0" not in gone and "ghcr.io/kelo-chat/server:mine" not in gone
    assert "docker.io/library/nginx:1" not in gone
    assert "ghcr.io/kelo-chat/server:0.4.0" in w.images and "ghcr.io/kelo-chat/server:0.3.0" not in w.images
    assert w.images["assistant:local"] == NEW_ID["server"]
    assert not any("-a" in c for c in [e for e in w.runs if e[:3] == ["docker", "image", "prune"]])


GROUPS = {}          # pid -> FakePopen: the fake process groups that the autouse fixture below signals (never a real killpg)


class FakePopen:
    _pids = [900_000_000]

    def __init__(self, cmd, lines=("Building...\n", "Step 1\n"), rc=0, on_wait=None, block=None):
        self.cmd = cmd
        self.lines = list(lines)
        self.rc = rc
        self.returncode = None
        self.stdout = self
        self.killed = False
        self.on_wait = on_wait
        self.block = block                  # an Event: the step runs until the test sets it (or the step is killed)
        FakePopen._pids[0] += 1
        self.pid = FakePopen._pids[0]
        GROUPS[self.pid] = self

    def __iter__(self):
        for line in self.lines:
            if self.block is not None:
                self.block.wait()
            yield line

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.on_wait:
            self.on_wait()
        if self.block is not None:
            self.block.wait()
        if self.returncode is None:
            self.returncode = -9 if self.killed else self.rc
        return self.returncode

    def kill(self):
        self.killed = True
        if self.block is not None:
            self.block.set()


@pytest.fixture(autouse=True)
def process_groups(monkeypatch):
    """os.killpg in this module: records each call and kills the fake step with that pid; no real process is ever signalled."""
    kills = []

    def killpg(pid, sig):
        kills.append((pid, sig))
        proc = GROUPS.get(pid)
        if proc is None:
            raise ProcessLookupError(pid)
        proc.kill()
    monkeypatch.setattr(os, "killpg", killpg)
    return kills


@pytest.fixture
def docker_rules(monkeypatch):
    """Every command the fake world gets (calls); rules are functions (world, cmd) -> CompletedProcess or None to answer differently."""
    rules, calls = [], []
    orig = RegWorld.__call__

    def hooked(self, cmd, **kw):
        calls.append(list(cmd))
        for rule in rules:
            answer = rule(self, cmd)
            if answer is not None:
                return answer
        return orig(self, cmd, **kw)
    monkeypatch.setattr(RegWorld, "__call__", hooked)
    return types.SimpleNamespace(rules=rules, calls=calls)


@contextlib.contextmanager
def served(svc):
    """The updater's real HTTP handler for this service; yields a client with the token (every cancel in these tests goes here)."""
    srv = us.make_server(svc, host="127.0.0.1", port=0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{srv.server_address[1]}", timeout=10,
                          headers={"Authorization": f"Bearer {TOKEN}"}) as c:
            yield c
    finally:
        srv.shutdown()
        srv.server_close()


def wait_for(pred, timeout=10.0):
    deadline = time.time() + timeout
    while not pred() and time.time() < deadline:
        time.sleep(0.02)
    assert pred()


# ---------------------------------------------------------------------------------------------------------------- CLI sidecars
def test_the_cli_commands_are_fixed_and_need_the_token(http):
    url, svc, w = http
    good = {"Authorization": f"Bearer {TOKEN}"}
    with httpx.Client(base_url=url, timeout=10) as c:
        assert c.get("/cli").status_code == 401
        st = c.get("/cli", headers=good)
        assert st.status_code == 200 and "claude" in st.json() and "agy" in st.json()
        assert c.post("/cli/claude/download", headers=good, json={"x": 1}).status_code == 422
        assert c.post("/cli/claude/download?a=b", headers=good).status_code == 422
        assert c.post("/cli/claude/remove", headers=good, json={"login": True}).status_code == 422
        assert c.post("/cli/codex/download", headers=good).status_code == 404
        assert c.post("/cli/claude/exec", headers=good).status_code == 404
        assert c.delete("/cli/claude", headers=good).status_code == 405
        assert c.put("/cli/claude/download", headers=good).status_code == 405
        r_rm = c.post("/cli/claude/remove-with-login", headers=good)
        assert r_rm.status_code == 202 and "claude" in r_rm.json()


def test_a_cli_download_builds_only_that_sidecar_then_turns_its_profile_on_and_starts_it(tmp_path):
    popens = []
    w_holder = []
    def fake_popen(cmd, **kw):
        if "build" not in cmd:                                   # compose up goes to the fake world
            return world_popen(w_holder[0])(cmd, **kw)
        p = FakePopen(cmd)
        popens.append(p)
        w_holder[0].images["assistant-cli-claude:local"] = "sha256:cli-claude"
        return p
    svc, w, m, swaps, _ = make(tmp_path, threaded=False, popen=fake_popen)
    w_holder.append(w)
    w.images.pop("assistant-cli-claude:local", None)
    w.sizes["sha256:cli-claude"] = 2390000000
    assert svc.cli_status()["claude"]["state"] == "absent"
    code, st = svc.cli_start("claude", "download")
    assert code in (200, 202)
    assert len(popens) == 1                                                   # the build; compose up went to the fake world
    assert popens[0].cmd[popens[0].cmd.index("--profile"):] == ["--profile", "claude", "build", "claude-cli"]
    assert "--no-cache" not in popens[0].cmd
    inst = m.load("main")
    assert "claude" in read_env(inst.env, "COMPOSE_PROFILES").split(",")
    assert ("main", "claude-cli") in w.containers
    cur = svc.cli_status()["claude"]
    assert cur["state"] == "ready"
    assert cur["measured"]["bytes"] == 2390000000
    assert cur["measured"]["seconds"] is not None and cur["measured"]["seconds"] >= 0


def test_a_cli_download_reuses_the_image_this_computer_has_and_measures_nothing(tmp_path):
    popens = []
    holder = []
    def fake_popen(cmd, **kw):
        if "build" not in cmd:                                   # compose up goes to the fake world
            return world_popen(holder[0])(cmd, **kw)
        p = FakePopen(cmd)
        popens.append(p)
        return p
    svc, w, m, swaps, _ = make(tmp_path, threaded=False, popen=fake_popen)
    holder.append(w)
    w.images["assistant-cli-claude:local"] = "sha256:existing-claude"
    code, st = svc.cli_start("claude", "download")
    assert code in (200, 202)
    assert len(popens) == 0                                  # no build
    cur = svc.cli_status()["claude"]
    assert cur["state"] == "ready"
    assert cur["measured"]["bytes"] is None
    assert cur["measured"]["seconds"] is None


def test_a_cli_download_on_a_full_disk_is_refused_before_anything_changes(tmp_path):
    popens = []
    svc, w, m, swaps, _ = make(tmp_path, threaded=False, popen=lambda cmd, **kw: popens.append(cmd) or FakePopen(cmd))
    w.images.pop("assistant-cli-claude:local", None)
    vol = w.volume("main")
    vol["free"] = 100 * 1024 * 1024
    with pytest.raises(us.Refused) as exc:
        svc.cli_start("claude", "download")
    assert exc.value.code == "disk"
    assert "not enough free disk" in exc.value.detail
    assert exc.value.extra.get("need", 0) > exc.value.extra.get("free", 0)
    assert popens == []
    inst = m.load("main")
    assert "claude" not in read_env(inst.env, "COMPOSE_PROFILES").split(",")


def test_a_cli_job_and_an_update_never_run_together(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    lock = UpdateLock(m, host="updater-host")
    lock.acquire()
    try:
        with pytest.raises(us.Refused) as exc:
            svc.cli_start("claude", "download")
        assert exc.value.code == "busy"
    finally:
        lock.release()


def test_removing_during_a_download_cancels_it_and_leaves_the_copy_as_it_was(tmp_path):
    block = threading.Event()
    popens = []
    def fake_popen(cmd, **kw):
        p = FakePopen(cmd, block=block)
        popens.append(p)
        return p
    svc, w, m, swaps, _ = make(tmp_path, threaded=True, popen=fake_popen)
    w.images.pop("assistant-cli-claude:local", None)
    with served(svc) as c:
        assert c.post("/cli/claude/download").status_code == 202
        wait_for(lambda: len(popens) == 1)
        assert c.post("/cli/claude/cancel").status_code == 202          # the app's cancel, through the route
        assert popens[0].killed is True
        svc.cli_threads["claude"].join(timeout=5)
    cur = svc.cli_status()["claude"]
    assert cur["state"] == "absent"
    inst = m.load("main")
    assert "claude" not in read_env(inst.env, "COMPOSE_PROFILES").split(",")


def test_a_failed_build_says_failed_and_keeps_the_profile_off(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path, threaded=False, popen=lambda cmd, **kw: FakePopen(cmd, rc=1))
    w.images.pop("assistant-cli-claude:local", None)
    code, _ = svc.cli_start("claude", "download")
    cur = svc.cli_status()["claude"]
    assert cur["state"] == "failed"
    assert "building the claude container failed" in (cur["error"] or "")
    inst = m.load("main")
    assert "claude" not in read_env(inst.env, "COMPOSE_PROFILES").split(",")


def test_remove_stops_the_sidecar_turns_the_profile_off_and_untags_only_when_no_copy_uses_it(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    w.add_copy(m, "alice", clis=("claude",))
    inst_main = m.load("main")
    write_env(inst_main.env, {"COMPOSE_PROFILES": "claude"})
    w.images["assistant-cli-claude:local"] = "sha256:cli-claude"
    w.containers[("main", "claude-cli")] = {"image": "sha256:cli-claude", "running": True}
    w.containers[("assistant-u-alice", "claude-cli")] = {"image": "sha256:cli-claude", "running": True}
    code, _ = svc.cli_start("claude", "remove")
    assert code == 202
    assert ("main", "claude-cli") not in w.containers
    assert "claude" not in read_env(inst_main.env, "COMPOSE_PROFILES").split(",")
    assert "assistant-cli-claude:local" in w.images


def test_remove_never_deletes_the_login_volume_or_rollback_tags(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    inst = m.load("main")
    write_env(inst.env, {"COMPOSE_PROFILES": "claude"})
    w.images["assistant-cli-claude:local"] = "sha256:cli-claude"
    w.images["assistant-cli-claude:rollback-main-1234"] = "sha256:rollback-claude"
    svc.cli_start("claude", "remove")
    assert "assistant-cli-claude:rollback-main-1234" in w.images
    assert not any("volume" in c and "rm" in c for c in getattr(w, "runs", []))


def test_review_and_site_copies_refuse_cli_downloads(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    write_env(m.env_path("main"), {"ASSISTANT_REVIEW_MODE": "1"})
    with pytest.raises(us.Refused) as exc:
        svc.cli_start("claude", "download")
    assert exc.value.code == "review"
    assert exc.value.status == 403


def test_a_cli_job_whose_updater_vanished_is_reported_as_failed(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    st = svc.load()
    st["cli_jobs"] = {
        "main": {
            "claude": {
                "state": "downloading",
                "step": "building",
                "heartbeat": time.time() - 3600,
                "started_at": time.time() - 3600,
                "finished_at": None,
                "error": None,
            }
        }
    }
    svc.save(st)
    cur = svc.cli_status()["claude"]
    assert cur["state"] == "failed"
    assert "updater stopped" in (cur["error"] or "")


def test_remove_with_login_deletes_only_that_copys_home_volume(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    w.add_copy(m, "alice", clis=("claude",))
    w.containers[("assistant-u-alice", "claude-cli")] = {"image": "sha256:cli-claude", "running": True}

    inst = m.load("main")
    write_env(inst.env, {"COMPOSE_PROFILES": "claude"})
    w.containers[("main", "claude-cli")] = {"image": "sha256:cli-claude", "running": True}

    code, res = svc.cli_start("claude", "remove-with-login")
    assert code == 202
    assert getattr(w, "volumes_removed", []) == ["main_claude-home"]
    assert ("assistant-u-alice", "claude-cli") in w.containers
    last_rm = svc.load().get("cli_last_remove", {}).get("claude", {})
    assert last_rm.get("login_removed") is True


def test_remove_without_login_keeps_the_volume_and_clears_the_in_app_cli_copies(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    inst = m.load("main")
    write_env(inst.env, {"COMPOSE_PROFILES": "claude"})
    w.containers[("main", "claude-cli")] = {"image": "sha256:cli-claude", "running": True}

    code, res = svc.cli_start("claude", "remove")
    assert code == 202
    assert any("rm" in cmd and "/home/cli/.kelo-cli" in cmd for cmd in getattr(w, "exec_calls", []))
    assert getattr(w, "volumes_removed", []) == []
    last_rm = svc.load().get("cli_last_remove", {}).get("claude", {})
    assert last_rm.get("login_removed") is False


def test_remove_with_login_when_the_volume_name_is_unclear_removes_nothing_and_says_why(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    inst = m.load("main")
    write_env(inst.env, {"COMPOSE_PROFILES": "claude"})
    w.ambiguous_volume_ls = True
    w.fail_inspect_mounts = True

    code, res = svc.cli_start("claude", "remove-with-login")
    assert code == 202
    assert getattr(w, "volumes_removed", []) == []
    last_rm = svc.load().get("cli_last_remove", {}).get("claude", {})
    assert last_rm.get("login_removed") is False
    assert "multiple volumes found" in (last_rm.get("warning") or "")


def test_a_source_built_copy_with_the_updater_on_never_updates_from_the_app(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path)
    w.labels.pop("sha256:old-server", None)
    # a rollback point is there (the copy was updated from a release once): the app still must not roll it back
    (tmp_path / "instances" / "main").mkdir(parents=True, exist_ok=True)
    (tmp_path / "instances" / "main" / "rollback.json").write_text(json.dumps({"id": "rb-1", "version": "0.4.0", "images": {"server": "sha256:old-server"}}))
    srv = us.make_server(svc, host="127.0.0.1", port=0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        good = {"Authorization": f"Bearer {TOKEN}"}
        with httpx.Client(base_url=url, timeout=10) as c:
            r_up = c.post("/update", headers=good)
            assert r_up.status_code == 409
            assert r_up.json().get("code") == "local"
            r_rb = c.post("/rollback", headers=good)
            assert r_rb.status_code == 409
            assert r_rb.json().get("code") == "local"
            disallowed = {"pull", "tag", "backup", "build", "up", "down", "stop", "rm", "restore"}
            assert not any(entry[0] in disallowed for entry in w.log)

            st = c.get("/status", headers=good).json()
            assert st["mode"] == "local"
            assert st["update_available"] is False

            cli_st = c.get("/cli", headers=good)
            assert cli_st.status_code == 200
            assert "claude" in cli_st.json() and "agy" in cli_st.json()

            r_dl = c.post("/cli/claude/download", headers=good)
            assert r_dl.status_code in (200, 202)
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------------------------------------------- the image's own files
# docker/updater.Dockerfile copies a fixed list of files and no third-party package. A lazily imported module that is not on that list
# passes the build and fails only when the code runs: on 2026-11-25 the 0.10.8 updater answered no /status
# (`from .update_gate import UpdateTimes`), and an update stopped at `from . import limits` (httpx).
REPO = Path(__file__).resolve().parents[2]
DOCKERFILE = REPO / "docker" / "updater.Dockerfile"
SRC = REPO / "server" / "src" / "assistant"

# Imports inside the copied files that the updater container never runs: (file, function, module). Each needs its reason.
UPDATER_NEVER_RUNS = {
    ("cli.py", "ensure_secret_key", "cryptography.fernet"),   # Instances.create (a new copy): the updater never creates copies
    ("cli.py", "_choose_resources", "assistant.limits"),       # `assistant setup` on the server machine
    ("cli.py", "setup", "assistant.host_locale"),              # `assistant setup` on the server machine: the updater never runs setup
    ("instances.py", "create", "assistant.host_locale"),       # Instances.create (a new copy): the updater never creates copies
    ("cli.py", "_create_ui", "assistant.wizard"),              # the setup wizard
    *(("cli.py", "main", f"assistant.{m}") for m in (          # the terminal CLI's commands (the updater's entrypoint is updater_service)
        "wizard", "nest_cli", "review_cli", "eval_cli", "version", "app_releases", "downloads", "notices", "updater_setup", "manage",
        "setup_web")),
    ("updates.py", "_http_get", "httpx"),                      # Updater's default http: the updater passes ExecHttp (Service.updater)
    ("updates.py", "run_command", "assistant.limits"),         # `assistant instance update` in a terminal
}


def updater_image_files() -> list[str]:
    """The file names docker/updater.Dockerfile copies from server/src/assistant/ (its one COPY of them, continuation lines joined)."""
    text = DOCKERFILE.read_text().replace("\\\n", " ")
    line = next(ln for ln in text.splitlines() if ln.startswith("COPY server/src/assistant/"))
    return [Path(p).name for p in line.split()[1:-1]]


def _imports(tree: ast.AST) -> list[tuple[str, str]]:
    """(enclosing class/function chain, absolute module) of every import in a module of the `assistant` package, nested ones too."""
    out: list[tuple[str, str]] = []

    def walk(node: ast.AST, chain: list[str]) -> None:
        for ch in ast.iter_child_nodes(node):
            here = chain + [ch.name] if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else chain
            if isinstance(ch, ast.Import):
                out.extend((".".join(here), a.name) for a in ch.names)
            elif isinstance(ch, ast.ImportFrom):
                if ch.level == 0:
                    out.append((".".join(here), ch.module or ""))
                elif ch.module:
                    out.append((".".join(here), f"assistant.{ch.module}"))
                else:                                          # from . import x, y
                    out.extend((".".join(here), f"assistant.{a.name}") for a in ch.names)
            walk(ch, here)
    walk(tree, [])
    return out


def test_every_module_the_updater_image_runs_is_copied_into_it():
    files = updater_image_files()
    stems = {Path(f).stem for f in files}
    assert {"updater_service", "updates", "update_gate", "installers"} <= stems, files
    found = set()
    for f in files:
        for where, mod in _imports(ast.parse((SRC / f).read_text())):
            parts = mod.split(".")
            if parts[0] == "assistant":
                if len(parts) > 1 and parts[1] not in stems:
                    found.add((f, where.split(".")[-1] if where else "<module>", mod))
            elif parts[0] not in sys.stdlib_module_names:
                found.add((f, where.split(".")[-1] if where else "<module>", mod))
    missing, stale = found - UPDATER_NEVER_RUNS, UPDATER_NEVER_RUNS - found
    assert not missing, ("not in the updater image: copy each file in docker/updater.Dockerfile, or move the code the updater runs into a "
                         f"copied stdlib-only module: {sorted(missing)}")
    assert not stale, f"no longer imported there: remove from UPDATER_NEVER_RUNS: {sorted(stale)}"


@contextlib.contextmanager
def only_the_updater_images_files():
    """While it is active, an import made by code of a copied file may reach only the other copied files and the standard library,
    exactly as in the updater image (where nothing else exists). Checked at the import statement, so a module already loaded by
    another test does not hide a missing file."""
    copied = {Path(f).stem for f in updater_image_files()}
    real = builtins.__import__

    def guard(name, globals=None, locals=None, fromlist=(), level=0):
        caller = (globals or {}).get("__name__") or ""
        if caller == "assistant" or (caller.startswith("assistant.") and caller.split(".")[1] in copied):
            if level:
                base = ((globals or {}).get("__package__") or "").rsplit(".", level - 1)[0]
                full = f"{base}.{name}" if name else base
            else:
                full = name
            for target in ([f"{full}.{f}" for f in fromlist or ()] if full == "assistant" else [full]):
                parts = target.split(".")
                if parts[0] == "assistant":
                    if len(parts) > 1 and parts[1] not in copied:
                        raise ModuleNotFoundError(f"No module named {target!r} (docker/updater.Dockerfile does not copy it)")
                elif parts[0] not in sys.stdlib_module_names:
                    raise ModuleNotFoundError(f"No module named {parts[0]!r} (the updater image has no third-party packages)")
        return real(name, globals, locals, fromlist, level)
    builtins.__import__ = guard
    try:
        yield
    finally:
        builtins.__import__ = real


def test_status_and_check_answer_with_only_the_files_the_updater_image_copies(http):
    url, svc, w = http
    with only_the_updater_images_files():
        assert svc.status()["restart_after"] == 0.0
        assert svc.check()["latest"]["version"] == "0.5.0"
        r = httpx.get(url + "/status", headers={"Authorization": f"Bearer {TOKEN}"}, timeout=10)
    assert r.status_code == 200 and r.json()["restart_after"] == 0.0


def test_a_good_update_and_its_rollback_finish_with_only_the_files_the_updater_image_copies(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path)
    alice = w.add_copy(m, "alice")
    mono = iter(range(0, 10 ** 6, 60))                               # every reading of the clock is a minute later: a time to save
    inner = svc.updater_factory

    def factory(m_, **kw):
        u = inner(m_, **kw)
        u.monotonic = lambda: next(mono)
        return u
    svc.updater_factory = factory
    vol = w.volume("main")
    vol["files"] = [{"name": "kelo-1.0.apk", "mtime": 1}, {"name": "kelo-1.1.apk", "mtime": 2}]
    vol["named"] = ["kelo-1.1.apk"]
    with only_the_updater_images_files():
        svc.check()
        svc.start("update")
    j = job(svc)
    assert j["error"] is None and j["state"] == "running" and j["step"] == "self_update", j      # never "failed" after a good update
    assert len(swaps) == 1                                                                         # the updater moves itself last
    assert svc.load()["release"]["version"] == "0.5.0"
    assert w.containers[("main", "server")]["image"] == NEW_ID["server"]
    assert w.containers[("assistant-u-alice", "server")]["image"] == NEW_ID["server"]
    assert [f["name"] for f in vol["files"]] == ["kelo-1.1.apk"]                                   # installers tidied (installers.py)
    assert json.loads((tmp_path / "instances" / "update-took.json").read_text())["release"]        # restart time saved (update_gate.py)
    assert read_env(alice.env, "WORKROOM_MEMORY") == "0"                                           # old work room caps lifted
    svc._patch_job(state="done")                                                                   # the swap finished
    with only_the_updater_images_files():
        svc.start("rollback")
    j = job(svc)
    assert j["action"] == "rollback" and j["state"] == "done", j
    assert w.containers[("main", "server")]["image"] == "sha256:old-server"


def test_the_cli_routes_answer_with_only_the_files_the_updater_image_copies(http):
    """The subscription-CLI commands (GET /cli, POST /cli/<name>/download|remove|remove-with-login) run in the image with only its files."""
    url, svc, w = http
    good = {"Authorization": f"Bearer {TOKEN}"}
    with only_the_updater_images_files(), httpx.Client(base_url=url, timeout=10) as c:
        st = c.get("/cli", headers=good)
        assert st.status_code == 200, st.text
        assert c.post("/cli/codex/download", headers=good).status_code == 404
        assert c.post("/cli/claude/remove", headers=good, json={"login": True}).status_code == 422


def test_the_updater_image_build_check_runs_status_and_fails_when_a_file_is_missing(tmp_path):
    """The Dockerfile's build-time check (its `RUN python -c ...`) runs here with ONLY the copied files and no site-packages (-I -S),
    as in the image. It must pass with them all, and fail when a lazily imported one (update_gate.py) is left out."""
    import shlex

    text = DOCKERFILE.read_text().replace("\\\n", " ")
    run = next(ln for ln in text.splitlines() if ln.startswith("RUN python -c "))
    code = shlex.split(run[len("RUN "):].split("&&")[0])[2]
    assert ".status()" in code
    files = updater_image_files()

    def build_check(leave_out: str | None) -> subprocess.CompletedProcess:
        opt = tmp_path / (leave_out or "all") / "opt"
        (opt / "assistant").mkdir(parents=True)
        for f in files:
            if f != leave_out:
                (opt / "assistant" / f).write_text((SRC / f).read_text())
        return subprocess.run([sys.executable, "-I", "-S", "-c", f"import sys; sys.path.insert(0, {str(opt)!r}); {code}"],
                              capture_output=True, text=True, timeout=60, cwd=tmp_path)
    ok = build_check(None)
    assert ok.returncode == 0, ok.stderr[-800:]
    broken = build_check("update_gate.py")
    assert broken.returncode != 0 and "update_gate" in broken.stderr, broken.stderr[-800:]



def test_an_update_refused_by_a_cli_job_says_how_to_end_it(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path, threaded=True)
    gate = threading.Event()
    svc.cli_threads["claude"] = threading.Thread(target=gate.wait, daemon=True)
    svc.cli_threads["claude"].start()
    try:
        with pytest.raises(us.Refused) as e:
            svc.start("update")
        assert e.value.code == "busy"
        assert "Claude download is running" in e.value.detail
        assert "cancel it in the app" in e.value.detail and "kelo updater off" in e.value.detail
        with pytest.raises(us.Refused) as e2:
            svc.start("rollback")
        assert e2.value.code == "busy" and "kelo updater off" in e2.value.detail
    finally:
        gate.set()


def test_updater_status_shows_a_running_cli_job(tmp_path, capsys):
    from assistant import updater_setup as su
    (tmp_path / "compose.yml").write_text("services: {}\n")
    (tmp_path / ".env").write_text("BROWSER=chromium\nASSISTANT_TOKEN=owner-token-owner-token-1234\nCOMPOSE_PROFILES=updater\n")
    (tmp_path / "instances" / "main").mkdir(parents=True, exist_ok=True)
    (tmp_path / "instances" / ".updater").mkdir(parents=True, exist_ok=True)
    (tmp_path / "instances" / ".updater" / "state.json").write_text(json.dumps({"cli_jobs": {"main": {
        "agy": {"state": "downloading", "step": "building", "started_at": 1700000000.0, "heartbeat": 1700000000.0}}}}))
    out = []
    m = Instances(tmp_path, run=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""), out=out.append)
    assert su.status(m) == 0
    line = next(x for x in out if x.startswith("CLI job: agy downloading"))
    assert "step building" in line and "kelo updater off" in line


def test_remove_runs_as_a_job_and_answers_202(tmp_path, monkeypatch):
    svc, w, m, swaps, _ = make(tmp_path, threaded=True)
    inst = m.load("main")
    write_env(inst.env, {"COMPOSE_PROFILES": "claude"})
    w.containers[("main", "claude-cli")] = {"image": "sha256:cli-claude", "running": True}
    held, real_remove = threading.Event(), us.CliImages.remove

    def remove_when_let_go(self, *a, **kw):   # the job is still running when the answer is built (the 202 says what is true then)
        held.wait()
        return real_remove(self, *a, **kw)

    monkeypatch.setattr(us.CliImages, "remove", remove_when_let_go)
    try:
        code, body = svc.cli_start("claude", "remove")
        assert code == 202 and body["claude"]["state"] == "removing"
    finally:
        held.set()
    svc.cli_threads["claude"].join(timeout=10)
    assert svc.load().get("cli_last_remove", {}).get("claude", {}).get("ok") is True
    assert svc.cli_status()["claude"]["remove_error"] is None
    assert "claude" not in read_env(inst.env, "COMPOSE_PROFILES").split(",")


def test_a_failed_remove_is_reported_and_the_lock_is_free_afterwards(tmp_path, monkeypatch):
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    inst = m.load("main")
    write_env(inst.env, {"COMPOSE_PROFILES": "claude"})
    w.containers[("main", "claude-cli")] = {"image": "sha256:cli-claude", "running": True}
    real_acquire = UpdateLock.acquire
    calls = []

    def acquire_busy_once(self):                           # an update takes the lock between the check and the job's start
        calls.append(1)
        if len(calls) == 1:
            raise InstanceError("an update is running on this computer")
        return real_acquire(self)

    monkeypatch.setattr(UpdateLock, "acquire", acquire_busy_once)
    code, _ = svc.cli_start("claude", "remove")
    assert code == 202
    st = svc.cli_status()["claude"]
    assert st["remove_error"] and "an update is running" in st["remove_error"]
    assert svc.load().get("cli_jobs", {}).get("main", {}).get("claude") is None
    assert "claude" in read_env(inst.env, "COMPOSE_PROFILES").split(",")     # nothing was removed
    # the lock is free again: a download is not refused as busy by a leftover lock
    code2, _ = svc.cli_start("claude", "download")
    assert code2 in (200, 202)


# ------------------------------------------------------------------ review 2 (card 1, steps 1.15-1.22; R2-1..R2-8)
def sidecar_popen(holder, *, up_rc=0, up_block=None, build_rc=0, made=None):
    """Fake docker processes: the build makes the image (or fails); `compose up` starts the sidecar's container in the fake world
    and then ends with up_rc, or hangs on up_block. Every FakePopen made is appended to `made`."""
    def fake(cmd, **kw):
        w = holder[0]
        if "build" in cmd:
            if build_rc == 0:
                w.images["assistant-cli-claude:local"] = "sha256:cli-claude"
            proc = FakePopen(cmd, rc=build_rc)
        elif "up" in cmd:
            world_popen(w)(cmd, **kw)           # the container appears, as compose would start it
            proc = FakePopen(cmd, rc=up_rc, block=up_block)
        elif "rm" in cmd:                       # the undo of a start: the fake world removes it
            r = w(cmd, cwd=kw.get("cwd"), env=kw.get("env"), text=True, capture_output=True)
            proc = FakePopen(cmd, rc=r.returncode)
        else:
            raise AssertionError(f"unexpected process: {cmd}")
        if made is not None:
            made.append(proc)
        return proc
    return fake


def is_remove_of_sidecar(cmd):
    return "rm" in cmd and "-s" in cmd and "claude-cli" in cmd


def test_a_start_that_fails_leaves_the_profile_off_and_no_container(tmp_path, docker_rules):
    holder = []
    svc, w, m, swaps, _ = make(tmp_path, threaded=False, popen=sidecar_popen(holder, up_rc=1))
    holder.append(w)
    w.images.pop("assistant-cli-claude:local", None)
    svc.cli_start("claude", "download")
    cur = svc.cli_status()["claude"]
    assert cur["state"] == "failed"
    assert "starting the claude container failed (exit 1)" in (cur["error"] or "")
    inst = m.load("main")
    assert "claude" not in read_env(inst.env, "COMPOSE_PROFILES").split(",")
    assert ("main", "claude-cli") not in w.containers
    assert any(is_remove_of_sidecar(c) for c in docker_rules.calls)
    code, _ = svc.cli_start("claude", "download")          # not "ready": a new download starts (202), not 200
    assert code == 202


def test_a_cancel_during_the_start_leaves_the_profile_off_and_no_container(tmp_path, docker_rules):
    hang = threading.Event()
    holder = []
    svc, w, m, swaps, _ = make(tmp_path, threaded=True, popen=sidecar_popen(holder, up_block=hang))
    holder.append(w)
    w.images.pop("assistant-cli-claude:local", None)
    try:
        with served(svc) as client:
            assert client.post("/cli/claude/download").status_code == 202
            wait_for(lambda: any("up" in c for c in docker_rules.calls))
            assert ("main", "claude-cli") in w.containers
            assert client.post("/cli/claude/cancel").status_code == 202     # the app's cancel, through the route
        svc.cli_threads["claude"].join(timeout=10)
        assert not svc.cli_threads["claude"].is_alive()
        inst = m.load("main")
        assert "claude" not in read_env(inst.env, "COMPOSE_PROFILES").split(",")
        assert ("main", "claude-cli") not in w.containers
        assert svc.cli_status()["claude"]["state"] == "absent"
    finally:
        hang.set()


def test_a_cancel_after_the_build_ended_keeps_the_image_and_does_not_start(tmp_path, docker_rules, monkeypatch):
    from assistant.cli_images import CliImages
    holder = []
    svc, w, m, swaps, _ = make(tmp_path, threaded=True, popen=sidecar_popen(holder))
    holder.append(w)
    w.images.pop("assistant-cli-claude:local", None)
    real_build = CliImages.build
    client = []

    def build_then_cancel(self, *args, **kw):              # the build's process ended; the app's cancel lands before the start
        real_build(self, *args, **kw)
        assert client[0].post("/cli/claude/cancel").status_code == 202
    monkeypatch.setattr(CliImages, "build", build_then_cancel)
    with served(svc) as c:
        client.append(c)
        assert c.post("/cli/claude/download").status_code == 202
        svc.cli_threads["claude"].join(timeout=10)
    assert "assistant-cli-claude:local" in w.images          # the built image stays
    assert not any("up" in c for c in docker_rules.calls)      # nothing starts
    assert svc.cli_status()["claude"]["state"] == "absent"
    assert svc.cli_status()["claude"]["cancel_late"] is False
    assert "claude" not in read_env(m.load("main").env, "COMPOSE_PROFILES").split(",")
    assert read_env(m.load("main").env, "CLI_RUNNER_TOKEN") == ""        # no token is made before the start


def test_a_cancel_after_the_start_ended_reports_ready_and_cancel_late(tmp_path, monkeypatch):
    from assistant.cli_images import CliImages
    holder = []
    svc, w, m, swaps, _ = make(tmp_path, threaded=True, popen=sidecar_popen(holder))
    holder.append(w)
    w.images.pop("assistant-cli-claude:local", None)
    real_turn_on = CliImages.turn_on
    client = []

    def turn_on_then_cancel(self, *args, **kw):            # the start finished; the app's cancel is too late and is recorded
        real_turn_on(self, *args, **kw)
        assert client[0].post("/cli/claude/cancel").status_code == 202
    monkeypatch.setattr(CliImages, "turn_on", turn_on_then_cancel)
    with served(svc) as c:
        client.append(c)
        assert c.post("/cli/claude/download").status_code == 202
        svc.cli_threads["claude"].join(timeout=10)
    svc.threaded = False
    cur = svc.cli_status()["claude"]
    assert cur["state"] == "ready" and cur["cancel_late"] is True
    assert "claude" in read_env(m.load("main").env, "COMPOSE_PROFILES").split(",")
    assert ("main", "claude-cli") in w.containers
    # the next job clears the note
    svc.cli_start("claude", "remove")
    assert svc.cli_status()["claude"]["cancel_late"] is False


def test_a_step_that_exits_0_is_never_reported_cancelled():
    from assistant.cli_images import CliImages
    cancelled = threading.Event()
    p = FakePopen(["docker", "compose", "build"], rc=0, on_wait=cancelled.set)     # the cancel arrives while the step runs
    images = CliImages(None, None, popen=lambda cmd, **kw: p)
    assert images._run(["docker", "compose", "build"], cwd=None, env=None, cancelled=cancelled, what="build of claude") == 0


def test_cancel_kills_the_whole_step_and_waits_for_it(process_groups):
    from assistant.cli_images import CliImages, CliCancelled
    release = threading.Event()
    p = FakePopen(["docker", "compose", "up"], block=release)
    procs, cancelled, out = {}, threading.Event(), []
    images = CliImages(None, None, popen=lambda cmd, **kw: p)

    def run():
        try:
            images._run(["docker", "compose", "up"], cwd=None, env=None, cancelled=cancelled, what="start of claude",
                        procs=procs, key="claude")
        except CliCancelled as e:
            out.append(e)
    th = threading.Thread(target=run, daemon=True)
    th.start()
    deadline = time.time() + 10
    while "claude" not in procs and time.time() < deadline:
        time.sleep(0.01)
    cancelled.set()
    from assistant.cli_images import stop_step
    stop_step(procs["claude"])                               # what the app's cancel does
    th.join(timeout=10)
    assert not th.is_alive() and len(out) == 1
    assert process_groups == [(p.pid, signal.SIGKILL)]       # the whole group, once
    assert p.killed is True and p.returncode == -9           # and the step was waited for


def test_ctrl_c_in_the_terminal_ends_the_build_before_the_lock_is_released(process_groups):
    from assistant.cli_images import CliImages
    events = []

    class Interrupted(FakePopen):
        def __init__(self):
            super().__init__(["docker", "compose", "build"])
            self.waits = 0

        def wait(self, timeout=None):
            events.append("wait")
            self.waits += 1
            if self.waits == 1:
                raise KeyboardInterrupt
            events.append("waited")
            return -9

        def kill(self):
            events.append("killed")
            super().kill()

    images = CliImages(None, None, popen=lambda cmd, **kw: Interrupted())
    with pytest.raises(KeyboardInterrupt):
        try:
            images._run(["docker", "compose", "build"], cwd=None, env=None, cancelled=threading.Event(), what="build of claude")
        finally:
            events.append("lock released")                  # _instance_cli's finally
    assert events == ["wait", "killed", "wait", "waited", "lock released"]
    assert len(process_groups) == 1


def test_remove_with_login_on_the_main_copy_finds_its_volume_through_compose(tmp_path, docker_rules):
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    write_env(m.load("main").env, {"COMPOSE_PROFILES": "claude"})

    def compose_project(world, cmd):
        if "config" in cmd and "--format" in cmd:
            return world.ok(json.dumps({"name": "kelo-home", "services": {}}))
        return None
    docker_rules.rules.append(compose_project)
    code, _ = svc.cli_start("claude", "remove-with-login")
    assert code == 202
    assert getattr(w, "volumes_removed", []) == ["kelo-home_claude-home"]
    assert svc.load()["cli_last_remove"]["claude"]["login_removed"] is True


def test_no_volume_lookup_uses_a_guessed_name(tmp_path, docker_rules):
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    write_env(m.load("main").env, {"COMPOSE_PROFILES": "claude"})
    docker_rules.rules.append(lambda world, cmd: world.ok(json.dumps({"name": "kelo-home"})) if "config" in cmd else None)
    svc.cli_start("claude", "remove-with-login")
    for cmd in docker_rules.calls:
        assert "assistant-server" not in cmd
        assert "label=com.docker.compose.project=main" not in cmd


def test_compose_config_output_is_never_logged(tmp_path, docker_rules):
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    write_env(m.load("main").env, {"COMPOSE_PROFILES": "claude"})
    secret = "fake-env-value-7731"
    docker_rules.rules.append(lambda world, cmd: world.ok(json.dumps({
        "name": "kelo-home", "services": {"server": {"environment": {"FAKE_SETTING": secret}}}})) if "config" in cmd else None)
    svc.cli_start("claude", "remove-with-login")
    assert secret not in json.dumps(svc.load()) and secret not in json.dumps(svc.cli_status())


def test_an_unreadable_compose_project_stops_the_remove_before_anything_changes(tmp_path, docker_rules):
    # review 4: an unreadable lookup is unknown: nothing is removed (not the container, not the profile, not a volume)
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    write_env(m.load("main").env, {"COMPOSE_PROFILES": "claude"})
    docker_rules.rules.append(lambda world, cmd: world.ok("not json", rc=0) if "config" in cmd else None)
    svc.cli_start("claude", "remove-with-login")
    assert getattr(w, "volumes_removed", []) == []
    last = svc.load()["cli_last_remove"]["claude"]
    assert last["ok"] is False and "could not read the compose project of main" in (last["error"] or "")
    assert "claude" in read_env(m.load("main").env, "COMPOSE_PROFILES").split(",")
    assert not any(is_remove_of_sidecar(c) for c in docker_rules.calls)


def test_a_container_that_does_not_go_keeps_the_profile_and_reports_the_error(tmp_path, docker_rules):
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    inst = m.load("main")
    write_env(inst.env, {"COMPOSE_PROFILES": "claude"})
    w.containers[("main", "claude-cli")] = {"image": "sha256:cli-claude", "running": True}
    docker_rules.rules.append(lambda world, cmd: world.ok(rc=1) if is_remove_of_sidecar(cmd) else None)
    assert svc.cli_start("claude", "remove")[0] == 202
    cur = svc.cli_status()["claude"]
    assert "removing the claude container failed" in (cur["remove_error"] or "")
    assert "claude" in read_env(inst.env, "COMPOSE_PROFILES").split(",")
    assert ("main", "claude-cli") in w.containers
    assert svc.load()["cli_last_remove"]["claude"]["ok"] is False


def test_a_failed_rmi_is_a_warning_not_a_failure(tmp_path, docker_rules):
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    inst = m.load("main")
    write_env(inst.env, {"COMPOSE_PROFILES": "claude"})
    w.containers[("main", "claude-cli")] = {"image": "sha256:cli-claude", "running": True}
    docker_rules.rules.append(lambda world, cmd: world.ok(rc=1) if cmd[:2] == ["docker", "rmi"] else None)
    svc.cli_start("claude", "remove")
    last = svc.load()["cli_last_remove"]["claude"]
    assert last["ok"] is True and "the image stays" in (last["warning"] or "")
    assert svc.cli_status()["claude"]["remove_error"] is None
    assert "claude" not in read_env(inst.env, "COMPOSE_PROFILES").split(",")


def test_a_failed_remove_then_a_good_remove_clears_remove_error(tmp_path, docker_rules):
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    inst = m.load("main")
    write_env(inst.env, {"COMPOSE_PROFILES": "claude"})
    w.containers[("main", "claude-cli")] = {"image": "sha256:cli-claude", "running": True}
    rule = lambda world, cmd: world.ok(rc=1) if is_remove_of_sidecar(cmd) else None    # noqa: E731
    docker_rules.rules.append(rule)
    svc.cli_start("claude", "remove")
    assert svc.cli_status()["claude"]["remove_error"]
    docker_rules.rules.clear()
    svc.cli_start("claude", "remove")
    cur = svc.cli_status()["claude"]
    assert cur["remove_error"] is None
    assert svc.load()["cli_last_remove"]["claude"]["ok"] is True


def test_a_job_that_fails_before_the_lock_is_failed_at_once(tmp_path, monkeypatch):
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)

    def acquire_breaks(self):
        raise RuntimeError("the lock file is unreadable")
    monkeypatch.setattr(UpdateLock, "acquire", acquire_breaks)
    assert svc.cli_start("claude", "download")[0] == 202
    cur = svc.cli_status()["claude"]
    assert cur["state"] == "failed" and "unreadable" in (cur["error"] or "")
    assert "claude" in svc.load()["cli_jobs"]["main"] and svc.load()["cli_jobs"]["main"]["claude"]["state"] == "failed"


def test_a_remove_that_fails_before_the_lock_has_remove_error(tmp_path, monkeypatch):
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    write_env(m.load("main").env, {"COMPOSE_PROFILES": "claude"})

    def acquire_breaks(self):
        raise RuntimeError("the lock file is unreadable")
    monkeypatch.setattr(UpdateLock, "acquire", acquire_breaks)
    assert svc.cli_start("claude", "remove")[0] == 202
    cur = svc.cli_status()["claude"]
    assert "unreadable" in (cur["remove_error"] or "")
    assert "claude" not in svc.load().get("cli_jobs", {}).get("main", {})


def test_the_heartbeat_never_brings_back_a_finished_job(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    svc._touch_cli_job("claude")
    svc._cli_log("claude", "a late line")
    assert "claude" not in svc.load().get("cli_jobs", {}).get("main", {})


def test_a_failed_build_prunes_only_kelos_dangling_images(tmp_path, docker_rules):
    # F1-5 / R2-8: after a failed build the one safe prune runs, with exactly these filters, and no other prune
    svc, w, m, swaps, _ = make(tmp_path, threaded=False, popen=lambda cmd, **kw: FakePopen(cmd, rc=1))
    w.images.pop("assistant-cli-claude:local", None)
    svc.cli_start("claude", "download")
    assert svc.cli_status()["claude"]["state"] == "failed"
    prunes = [c for c in docker_rules.calls if c[:3] == ["docker", "image", "prune"]]
    assert prunes == [["docker", "image", "prune", "-f", "--filter", "dangling=true", "--filter", "label=chat.kelo.image"]]


def test_cancel_also_ends_a_hanging_compose_up(tmp_path, docker_rules, process_groups):
    # F1-3 / R2-8: the app's cancel ends a hanging `compose up` (its group), the profile stays off, the container is removed
    hang = threading.Event()
    holder, made = [], []
    svc, w, m, swaps, _ = make(tmp_path, threaded=True, popen=sidecar_popen(holder, up_block=hang, made=made))
    holder.append(w)
    w.images.pop("assistant-cli-claude:local", None)
    try:
        assert svc.cli_start("claude", "download")[0] == 202
        deadline = time.time() + 10
        while not any("up" in c for c in docker_rules.calls) and time.time() < deadline:
            time.sleep(0.02)
        up = next(p for p in made if "up" in p.cmd)
        with served(svc) as c:
            assert c.post("/cli/claude/cancel").status_code == 202
        svc.cli_threads["claude"].join(timeout=10)
        assert not svc.cli_threads["claude"].is_alive()
        assert (up.pid, signal.SIGKILL) in process_groups and up.killed is True
        assert "claude" not in read_env(m.load("main").env, "COMPOSE_PROFILES").split(",")
        assert ("main", "claude-cli") not in w.containers
        assert any(is_remove_of_sidecar(c) for c in docker_rules.calls)
        assert "claude" not in svc.load().get("cli_jobs", {}).get("main", {})
    finally:
        hang.set()


# ------------------------------------------------- owner: first-download restart notice (card 1 part N-1)
# ------------------------------------------- review 3 (card 1): the token follows the running server; restart never cut (R3-1, R3-2)
def test_restart_follows_the_running_server_not_the_env_file(tmp_path, docker_rules):
    # the file has a token but the running server does not have it: the server is recreated; the opposite: no server step
    holder = []
    svc, w, m, swaps, _ = make(tmp_path, threaded=False, popen=sidecar_popen(holder))
    holder.append(w)
    inst = m.load("main")
    write_env(inst.env, {"CLI_RUNNER_TOKEN": "x" * 40})
    w.images.pop("assistant-cli-claude:local", None)
    w.server_token["main"] = False
    assert svc.cli_status()["claude"]["restart"] is True
    svc.cli_start("claude", "download")
    ups = [c for c in docker_rules.calls if "up" in c]
    assert any("server" in c for c in ups)                              # the server step ran
    assert w.server_token["main"] is True
    assert svc.cli_status()["claude"]["state"] == "ready"

    docker_rules.calls.clear()
    svc.cli_start("claude", "remove")
    w.images.pop("assistant-cli-claude:local", None)
    assert svc.cli_status()["claude"]["restart"] is False               # the server has it now
    svc.cli_start("claude", "download")
    ups = [c for c in docker_rules.calls if "up" in c]
    assert ups and not any("server" in c for c in ups)                  # and no server step after that


def test_a_cancel_before_the_server_step_writes_no_token(tmp_path, docker_rules, monkeypatch):
    from assistant.cli_images import CliImages
    holder = []
    svc, w, m, swaps, _ = make(tmp_path, threaded=True, popen=sidecar_popen(holder))
    holder.append(w)
    w.images.pop("assistant-cli-claude:local", None)
    w.server_token["main"] = False
    real_build = CliImages.build
    client = []

    def build_then_cancel(self, *args, **kw):
        real_build(self, *args, **kw)
        assert client[0].post("/cli/claude/cancel").status_code == 202
    monkeypatch.setattr(CliImages, "build", build_then_cancel)
    with served(svc) as c:
        client.append(c)
        assert c.post("/cli/claude/download").status_code == 202
        svc.cli_threads["claude"].join(timeout=10)
    assert read_env(m.load("main").env, "CLI_RUNNER_TOKEN") == ""
    assert w.server_token["main"] is False and not any("server" in c for c in docker_rules.calls if "up" in c)


def test_an_undone_sidecar_start_after_the_server_step_leaves_token_server_and_flag_consistent(tmp_path, docker_rules):
    holder = []
    svc, w, m, swaps, _ = make(tmp_path, threaded=False, popen=sidecar_popen(holder, up_rc=1))
    holder.append(w)
    w.images.pop("assistant-cli-claude:local", None)
    w.server_token["main"] = False
    svc.cli_start("claude", "download")
    cur = svc.cli_status()["claude"]
    assert cur["state"] == "failed"
    assert read_env(m.load("main").env, "CLI_RUNNER_TOKEN") != ""       # the token stays: the server has it
    assert w.server_token["main"] is True
    assert cur["restart"] is False                                     # GET /cli agrees with the running server
    docker_rules.calls.clear()
    svc.cli_start("claude", "download")
    ups = [c for c in docker_rules.calls if "up" in c]
    assert ups and not any("server" in c for c in ups)                 # the next download has no server step


def test_a_cancel_during_the_server_restart_lets_it_finish_then_stops_before_the_sidecar(tmp_path, docker_rules, process_groups):
    release = threading.Event()
    holder, seen, holder_svc = [], [], []

    def fake_popen(cmd, **kw):
        w = holder[0]
        if "up" in cmd and "server" in cmd:                             # the server step: it hangs until the test lets it go
            world_popen(w)(cmd, **kw)
            step_seen = lambda: seen.append(holder_svc[0].load()["cli_jobs"]["main"]["claude"]["step"])
            return FakePopen(cmd, rc=0, block=release, on_wait=step_seen)
        return sidecar_popen(holder)(cmd, **kw)
    svc, w, m, swaps, _ = make(tmp_path, threaded=True, popen=fake_popen)
    holder.append(w)
    holder_svc.append(svc)
    w.images.pop("assistant-cli-claude:local", None)
    w.server_token["main"] = False
    assert svc.cli_start("claude", "download")[0] == 202
    deadline = time.time() + 10
    while not seen and time.time() < deadline:
        time.sleep(0.02)
    assert seen == ["restarting"]
    assert svc.cli_status()["claude"]["step"] == "restarting"
    with served(svc) as c:
        r = c.post("/cli/claude/cancel")                                # the app's cancel during the restart: taken, done after it
        assert r.status_code == 202 and r.json()["claude"]["state"] == "downloading"
    release.set()
    svc.cli_threads["claude"].join(timeout=10)
    assert not svc.cli_threads["claude"].is_alive()
    assert process_groups == []                                         # the server step was never stopped
    assert not any("claude-cli" in c for c in docker_rules.calls if "up" in c)   # the sidecar never started
    assert svc.cli_status()["claude"]["state"] == "absent"
    assert w.server_token["main"] is True                               # the server came back with its token


def test_ctrl_c_during_the_server_restart_waits_for_it(process_groups):
    from assistant.cli_images import CliImages
    events = []

    class Interrupted(FakePopen):
        def __init__(self):
            super().__init__(["docker", "compose", "up", "server"])
            self.waits = 0

        def wait(self, timeout=None):
            events.append("wait")
            self.waits += 1
            if self.waits == 1:
                raise KeyboardInterrupt
            events.append("waited")
            return 0

    images = CliImages(None, None, popen=lambda cmd, **kw: Interrupted())
    with pytest.raises(KeyboardInterrupt):
        images._run_to_end(["docker", "compose", "up", "server"], cwd=None, env=None, what="restart of the server")
    assert events == ["wait", "wait", "waited"]
    assert process_groups == []                                          # nothing was signalled


# ------------------------------------------- review 3 (card 1): real state wins; the undo removes only what this run made (R3-3)
def test_a_terminal_success_after_an_app_failure_shows_ready(tmp_path, docker_rules):
    from assistant.manage import run_command
    import argparse
    holder = []
    svc, w, m, swaps, _ = make(tmp_path, threaded=False, popen=sidecar_popen(holder, up_rc=1))
    holder.append(w)
    w.images.pop("assistant-cli-claude:local", None)
    svc.cli_start("claude", "download")
    assert svc.cli_status()["claude"]["state"] == "failed"
    # the terminal download works now (the same updater state file, the same fake docker)
    m.popen = world_popen(w)
    parser = argparse.ArgumentParser(prog="assistant")
    sub = parser.add_subparsers(dest="cmd")
    isub = sub.add_parser("instance").add_subparsers(dest="icmd")
    ci = isub.add_parser("cli")
    ci.add_argument("name")
    ci.add_argument("action")
    ci.add_argument("cli")
    ci.add_argument("--yes", action="store_true")
    w.images.pop("assistant-cli-claude:local", None)
    run_command(parser.parse_args(["instance", "cli", "main", "download", "claude", "--yes"]), manager=m)
    cur = svc.cli_status()["claude"]
    assert cur["state"] == "ready" and cur["error"] is None
    assert "claude" not in svc.load().get("cli_jobs", {}).get("main", {})


def test_ready_wins_over_a_stale_failed_record(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    write_env(m.load("main").env, {"COMPOSE_PROFILES": "claude"})
    w.images["assistant-cli-claude:local"] = "sha256:cli-claude"
    w.containers[("main", "claude-cli")] = {"image": "sha256:cli-claude", "running": True}
    svc._patch_cli_job("claude", state="failed", error="boom", finished_at=0.0)
    cur = svc.cli_status()["claude"]
    assert cur["state"] == "ready" and cur["error"] is None


def test_a_failed_start_never_removes_a_container_that_existed_before(tmp_path, docker_rules):
    holder = []
    svc, w, m, swaps, _ = make(tmp_path, threaded=False, popen=sidecar_popen(holder, up_rc=1))
    holder.append(w)
    w.images["assistant-cli-claude:local"] = "sha256:cli-claude"
    w.containers[("main", "claude-cli")] = {"image": "sha256:cli-claude", "running": True}
    svc.cli_start("claude", "download")
    cur = svc.cli_status()["claude"]
    assert cur["state"] == "failed" and "already there before this download, so it was not removed" in (cur["error"] or "")
    assert "left as it was" not in (cur["error"] or "")                  # review 4 point 3: the start may have changed it
    assert ("main", "claude-cli") in w.containers                        # the container that was there is still there
    assert not any(is_remove_of_sidecar(c) for c in docker_rules.calls)
    assert "claude" not in read_env(m.load("main").env, "COMPOSE_PROFILES").split(",")


def test_the_terminal_clears_the_record_of_a_failed_job(tmp_path):
    from assistant.cli_images import clear_cli_record
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    svc._patch_cli_job("claude", state="failed", error="boom", finished_at=0.0)
    st = svc.load()
    st["cli_last_remove"] = {"claude": {"ok": False, "error": "x"}}
    st["cli_late_cancel"] = {"claude": True}
    svc.save(st)
    clear_cli_record(m.dir, "claude")
    st = svc.load()
    assert "claude" not in st["cli_jobs"]["main"] and "claude" not in st["cli_last_remove"] and "claude" not in st["cli_late_cancel"]


# ------------------------------------------- review 3 (card 1): no endless waits; the first outcome stays (R3-4)
def test_an_undo_that_fails_keeps_the_cancel_as_the_outcome(tmp_path, monkeypatch):
    hang = threading.Event()
    holder, logs = [], []
    base = sidecar_popen(holder, up_block=hang)

    def fake_popen(cmd, **kw):
        if "rm" in cmd and "claude-cli" in cmd:
            raise OSError("docker does not answer")                     # the undo itself fails
        return base(cmd, **kw)
    svc, w, m, swaps, _ = make(tmp_path, threaded=True, popen=fake_popen)
    holder.append(w)
    w.images.pop("assistant-cli-claude:local", None)
    real_log = svc._cli_log
    monkeypatch.setattr(svc, "_cli_log", lambda cli, line: (logs.append(line), real_log(cli, line)))
    try:
        assert svc.cli_start("claude", "download")[0] == 202
        deadline = time.time() + 10
        while ("main", "claude-cli") not in w.containers and time.time() < deadline:   # the start is running
            time.sleep(0.02)
        with served(svc) as c:
            assert c.post("/cli/claude/cancel").status_code == 202
        svc.cli_threads["claude"].join(timeout=10)
        assert not svc.cli_threads["claude"].is_alive()
        cur = svc.cli_status()["claude"]
        assert cur["state"] == "absent" and cur["error"] is None         # the cancel stays the outcome
        assert any("warning: undo failed" in line for line in logs)
    finally:
        hang.set()


def test_a_grandchild_holding_the_output_does_not_hold_the_job():
    from assistant.cli_images import CliImages
    never = threading.Event()

    class Lines:
        def __iter__(self):
            never.wait()                                                 # a grandchild keeps the pipe open
            return iter(())

    class Proc(FakePopen):
        def __init__(self):
            super().__init__(["docker", "compose", "up"], lines=())
            self.stdout = Lines()

        def wait(self, timeout=None):
            return 0

    images = CliImages(None, None, popen=lambda cmd, **kw: Proc(), wait_limit=0.2)
    out = []
    th = threading.Thread(target=lambda: out.append(images._run(["docker", "compose", "up"], cwd=None, env=None,
                                                                 cancelled=threading.Event(), what="start of claude")), daemon=True)
    th.start()
    th.join(timeout=5)
    try:
        assert not th.is_alive() and out == [0]
    finally:
        never.set()


def test_stop_step_ignores_a_process_that_is_already_gone(monkeypatch):
    from assistant.cli_images import stop_step

    def gone(pid, sig):
        raise ProcessLookupError(pid)

    def denied(pid, sig):
        raise PermissionError(pid)
    p = FakePopen(["docker"])
    monkeypatch.setattr(os, "killpg", gone)
    stop_step(p)
    monkeypatch.setattr(os, "killpg", denied)
    stop_step(p)


# ------------------------------------------- review 3 (card 1): cancel is its own command (R3-5)
def test_a_cancel_with_nothing_running_changes_nothing_and_claims_no_late_cancel(tmp_path):
    # review 4 point 6: an idle ready sidecar was not "cancelled too late"; the answer says what is true (200, ready, no cancel_late)
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    write_env(m.load("main").env, {"COMPOSE_PROFILES": "claude"})
    w.images["assistant-cli-claude:local"] = "sha256:cli-claude"
    w.containers[("main", "claude-cli")] = {"image": "sha256:cli-claude", "running": True}
    with served(svc) as c:
        r = c.post("/cli/claude/cancel")
    body = r.json()
    assert r.status_code == 200 and body["claude"]["cancel_late"] is False
    assert body["claude"]["state"] == "ready"
    assert "claude" in read_env(m.load("main").env, "COMPOSE_PROFILES").split(",")
    assert ("main", "claude-cli") in w.containers


def test_a_cancel_while_the_job_record_is_gone_but_the_thread_runs_says_cancel_late(tmp_path):
    hang = threading.Event()
    holder = []
    svc, w, m, swaps, _ = make(tmp_path, threaded=True, popen=sidecar_popen(holder, up_block=hang))
    holder.append(w)
    w.images.pop("assistant-cli-claude:local", None)
    try:
        assert svc.cli_start("claude", "download")[0] == 202
        deadline = time.time() + 10
        while ("main", "claude-cli") not in w.containers and time.time() < deadline:
            time.sleep(0.02)
        st = svc.load()
        st["cli_jobs"]["main"].pop("claude", None)                     # the record is gone; the thread still runs
        svc.save(st)
        with served(svc) as c:
            r = c.post("/cli/claude/cancel")
            assert r.status_code == 202 and r.json()["claude"]["cancel_late"] is True
        assert svc.cli_status()["claude"]["cancel_late"] is True
        svc.cli_threads["claude"].join(timeout=10)
        assert not svc.cli_threads["claude"].is_alive()
    finally:
        hang.set()


def test_remove_during_a_download_is_busy(tmp_path):
    hang = threading.Event()
    holder = []
    svc, w, m, swaps, _ = make(tmp_path, threaded=True, popen=sidecar_popen(holder, up_block=hang))
    holder.append(w)
    w.images.pop("assistant-cli-claude:local", None)
    try:
        assert svc.cli_start("claude", "download")[0] == 202
        deadline = time.time() + 10
        while not w.containers.get(("main", "claude-cli")) and time.time() < deadline:
            time.sleep(0.02)
        with pytest.raises(us.Refused) as err:
            svc.cli_start("claude", "remove")
        assert err.value.code == "busy" and err.value.status == 409
        assert "claude" not in read_env(m.load("main").env, "COMPOSE_PROFILES").split(",")
    finally:
        hang.set()
        svc.cli_threads["claude"].join(timeout=10)


# ------------------------------------------- review 3 (card 1): the restart flag follows the running server (N-1, R3-1)
def test_get_cli_says_restart_only_when_the_running_server_lacks_the_token(tmp_path):
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    inst = m.load("main")
    w.server_token["main"] = False
    assert svc.cli_status()["claude"]["restart"] is True             # the running server has no token
    write_env(inst.env, {"CLI_RUNNER_TOKEN": "x" * 40})
    assert svc.cli_status()["claude"]["restart"] is True             # a file token alone does not count
    w.server_token["main"] = True
    assert svc.cli_status()["claude"]["restart"] is False
    svc._patch_cli_job("claude", state="failed", error="boom", finished_at=0.0)
    assert svc.cli_status()["claude"]["restart"] is False
    w.containers[("main", "server")]["running"] = False              # a stopped server is not restarted by a download
    assert svc.cli_status()["claude"]["restart"] is False
# ------------------------------------------------------------------------- the setup catch-up (Part C, 2.2 A and 5.4)
SETUP_FIX = Path(__file__).resolve().parent / "fixtures" / "compose"
REPO = Path(__file__).resolve().parents[2]
TEXT_2 = (SETUP_FIX / "kelo-server-0.10.2.yml").read_text(encoding="utf-8")
TEXT_3 = (SETUP_FIX / "kelo-server-0.10.8.yml").read_text(encoding="utf-8")


def make_setup(tmp_path, *, compose=TEXT_2, **kw):
    """A copy on the 0.5.0 images with the setup of `compose`; the release's own compose.yml (level 3) stands in for the one in the
    updater image; the known list is the repository's."""
    (tmp_path / "releases").mkdir()
    shutil.copy(REPO / "releases" / "compose-hashes.json", tmp_path / "releases" / "compose-hashes.json")
    own = tmp_path / "own-image"
    own.mkdir()
    (own / "compose.yml").write_text(TEXT_3, encoding="utf-8")
    svc, w, m, swaps, current = make(tmp_path, compose=compose, own_compose=own / "compose.yml",
                                     own_known=REPO / "releases" / "compose-hashes.json", **kw)
    w.updater_image = NEW_UPDATER                       # the running updater runs the release's own version (0.5.0)
    w.ids |= set(NEW_ID.values()) | {NEW_UPDATER}
    w.images.update({"assistant:local": NEW_ID["server"], "assistant-workroom:local": NEW_ID["workroom"],
                     "assistant-updater:local": NEW_UPDATER})           # the shared tags name the release, as after an update
    for (project, name), c in w.containers.items():     # the copies run the release (0.5.0), as after an update
        if project == "main":
            c["image"] = NEW_ID["workroom"] if name == "workroom" else NEW_ID["server"]
    return svc, w, m, swaps, current


def test_catch_up_after_an_old_updater_did_the_images(tmp_path):
    svc, w, m, swaps, current = make_setup(tmp_path)
    svc.setup_tick()
    assert (tmp_path / "compose.yml").read_text() == TEXT_3 and svc.setup_finished
    j = job(svc)
    assert j["action"] == "update" and j["from"] == j["to"] == "0.5.0" and j["state"] == "done"
    assert "up" in steps(w)
    assert sf.SetupFiles(tmp_path).state()["state"] == "done"


def test_catch_up_waits_while_work_runs(tmp_path):
    svc, w, m, swaps, current = make_setup(tmp_path)
    t = {"now": 1_800_000_000.0}
    svc.clock = lambda: t["now"]
    w.work["main"] = [item("browser", "tab")]
    svc.setup_tick()
    assert svc.setup_next == t["now"] + us.SETUP_RETRY_SECONDS
    assert (tmp_path / "compose.yml").read_text() == TEXT_2 and svc.load().get("job") is None
    w.work["main"] = []
    t["now"] += us.SETUP_RETRY_SECONDS - 1
    svc.setup_tick()
    assert (tmp_path / "compose.yml").read_text() == TEXT_2                 # nothing before the 2 minutes are over
    t["now"] += 1
    svc.setup_tick()
    assert (tmp_path / "compose.yml").read_text() == TEXT_3


def test_first_setup_check_waits_for_the_swap_and_a_healthy_server(tmp_path):
    svc, w, m, swaps, current = make_setup(tmp_path)
    t = {"now": 1_800_000_000.0}
    svc.clock = lambda: t["now"]
    svc.save({"job": {"id": "x", "action": "update", "state": "running", "step": "self_update", "heartbeat": t["now"],
                      "started_at": t["now"], "self_update": {"state": "pending"}}})
    lock = UpdateLock(svc.manager(), host=svc.host)
    lock.acquire()
    svc.setup_tick()                                                       # (a) the swap holds the lock: nothing starts
    assert (tmp_path / "compose.yml").read_text() == TEXT_2 and svc.setup_next == 0.0
    lock.release()
    st = svc.load()
    st["job"]["state"] = "done"
    svc.save(st)
    orig = w.http

    def migrating(url, headers=None, timeout=5.0):                          # (b) the server is up but its migrations run
        code, body = orig(url, headers, timeout)
        if url.endswith("/api/about") and code == 200:
            body = {**body, "db": {"ok": True, "migrations": "running"}}
        return code, body
    w.http = migrating
    svc.setup_tick()
    assert (tmp_path / "compose.yml").read_text() == TEXT_2 and svc.setup_next == t["now"] + us.SETUP_RETRY_SECONDS
    w.http = orig                                                           # (c) healthy after the wait: the same tick upgrades
    t["now"] += us.SETUP_RETRY_SECONDS
    svc.setup_tick()
    assert (tmp_path / "compose.yml").read_text() == TEXT_3 and svc.setup_finished


def test_setup_retry_is_the_owner_value():
    assert us.SETUP_RETRY_SECONDS == 120
    lines = Path(us.__file__).read_text(encoding="utf-8").splitlines()
    i = next(n for n, ln in enumerate(lines) if ln.startswith("SETUP_RETRY_SECONDS = 120"))
    assert "Owner 2026-11-25 (Q4)" in "\n".join(lines[max(0, i - 4):i])


def test_no_first_look_delay_constant():
    assert not hasattr(us, "SETUP_FIRST_LOOK_SECONDS")


def test_catch_up_does_nothing_when_the_copies_run_another_release(tmp_path):
    svc, w, m, swaps, current = make_setup(tmp_path)
    w.labels["sha256:own-2"] = {rel.RELEASE_LABEL: "0.10.2", rel.VERSION_LABEL: "0.10.2"}
    w.ids.add("sha256:own-2")
    w.updater_image = "sha256:own-2"
    assert svc.catch_up_setup() == "not_needed"
    assert (tmp_path / "compose.yml").read_text() == TEXT_2


def test_catch_up_keeps_the_new_images_when_the_setup_fails(tmp_path):
    svc, w, m, swaps, current = make_setup(tmp_path)
    inst = m.load("main")
    u = svc.updater(m)
    u._save_point(inst, {"id": "old1", "instance": "main", "created": 1.0, "version": "0.5.0", "schema": "s1", "backup": None,
                         "images": {"KELO_IMAGE": {"tag": "assistant:rollback-main-old1", "id": NEW_ID["server"]}}, "earlier": []})
    w.stuck.add("voice")                                                    # the new voice container never runs
    before = {k: c["image"] for k, c in w.containers.items() if k[0] == "main"}
    assert svc.run_setup_round() == "rolled_back"
    assert (tmp_path / "compose.yml").read_text() == TEXT_2                 # the old file is back
    assert {k: c["image"] for k, c in w.containers.items() if k[0] == "main"} == before   # the copies run the images they ran
    assert u.point(inst)["id"] == "old1"                                    # the rollback point is the one it was before
    assert job(svc)["state"] == "rolled_back" and sf.SetupFiles(tmp_path).state()["state"] == "rolled_back"   # both, not either


def test_catch_up_finishes_an_interrupted_upgrade(tmp_path):
    svc, w, m, swaps, current = make_setup(tmp_path)
    files = sf.SetupFiles(tmp_path)
    rec = files.backup("20261125-120000")                                  # the old file, kept before the write
    files.write(TEXT_3)                                                    # the new file is in place; the restart was cut
    files.save_state(state="restarting", stamp="20261125-120000", record=rec)
    assert svc.run_setup_round() == "done"
    assert (tmp_path / "compose.yml").read_text() == TEXT_3 and files.state()["state"] == "done"


def test_the_updater_image_copies_setup_files_and_the_known_list(tmp_path):
    assert "setup_files.py" in updater_image_files()
    text = DOCKERFILE.read_text()
    assert "COPY releases/compose-hashes.json /opt/kelo/compose-hashes.json" in text
    assert "assistant.setup_files" in text                                  # the build check imports it
    svc, w, m, swaps, current = make(tmp_path)
    with only_the_updater_images_files():
        assert svc.catch_up_setup() == "not_needed"                         # no release file in this test: nothing to do


# ------------------------------------------------------------------------- review of 01ecb689 (Coordinator review, points 1-4)
def test_a_failed_setup_upgrade_goes_back_to_the_point_it_saved_not_to_an_older_one(tmp_path):
    """Point 1: the rollback of a failed catch-up uses the point this run saved (the images that ran just before, this run's backup),
    never the copy's previous point (an older release and the data backup taken before that update)."""
    svc, w, m, swaps, current = make_setup(tmp_path)
    inst = m.load("main")
    u = svc.updater(m)
    u._save_point(inst, {"id": "old1", "instance": "main", "created": 1.0, "version": "0.4.0", "schema": "s0", "backup": "bk-old",
                         "images": {"KELO_IMAGE": {"tag": "assistant:rollback-main-old1", "id": "sha256:old-server"}}, "earlier": []})
    w.volume("main")["backups"].append({"id": "bk-old", "schema": "s0", "data": "v0", "created": 1.0, "label": "before", "bytes": 1})
    w.stuck.add("server")                          # the copy never gets healthy, on the new setup or on the old one
    schema_before = w.volume("main")["schema"]
    assert svc.run_setup_round() == "rollback_failed"
    assert read_env(inst.env, "KELO_IMAGE") != "assistant:rollback-main-old1"          # not held at the older release
    assert ("restored", "main", "bk-old") not in w.log                                  # the older backup is not put back
    assert w.volume("main")["schema"] == schema_before


def test_an_interrupted_setup_upgrade_without_a_readable_record_is_finished_or_reported(tmp_path):
    """Point 2a: cut before compose.yml was written (no record, the old file): nothing to undo, so the upgrade runs again."""
    svc, w, m, swaps, current = make_setup(tmp_path)
    sf.SetupFiles(tmp_path).save_state(state="writing", stamp="20261125-120000")
    assert svc.run_setup_round() == "done"
    assert (tmp_path / "compose.yml").read_text() == TEXT_3 and sf.SetupFiles(tmp_path).state()["state"] == "done"


def test_the_status_says_that_the_setup_upgrade_waits_and_why(tmp_path):
    """Point 3: while work runs, and while the server is not healthy, the update status says the setup upgrade waits and why."""
    svc, w, m, swaps, current = make_setup(tmp_path)
    t = {"now": 1_800_000_000.0}
    svc.clock = lambda: t["now"]
    w.work["main"] = [item("browser", "tab")]
    svc.setup_tick()
    note = svc.status()["setup_upgrade"]
    assert note["state"] == "waiting" and "work is running" in note["reason"] and "2 minutes" in note["reason"]
    w.work["main"] = []
    orig = w.http

    def migrating(url, headers=None, timeout=5.0):
        code, body = orig(url, headers, timeout)
        if url.endswith("/api/about") and code == 200:
            body = {**body, "db": {"ok": True, "migrations": "running"}}
        return code, body
    w.http = migrating
    t["now"] += us.SETUP_RETRY_SECONDS
    svc.setup_tick()
    note = svc.status()["setup_upgrade"]
    assert note["state"] == "waiting" and "not healthy" in note["reason"]
    w.http = orig
    t["now"] += us.SETUP_RETRY_SECONDS
    svc.setup_tick()
    assert svc.status()["setup_upgrade"] is None and (tmp_path / "compose.yml").read_text() == TEXT_3


def test_a_rolled_back_setup_upgrade_waits_for_the_nightly_ask_and_no_clock_retries_it(tmp_path):
    """Decision D (owner, 2026-11-25, option b): the server's nightly check asks the updater to try a rolled-back setup upgrade again.
    The updater picks no time of its own, so no clock makes a retry."""
    svc, w, m, swaps, current = make_setup(tmp_path)
    t = {"now": 1_800_000_000.0}
    svc.clock = lambda: t["now"]
    w.stuck.add("voice")
    assert svc.run_setup_round() == "rolled_back"
    assert svc.setup_finished is False and svc.setup_retry_asked is False
    assert (tmp_path / "compose.yml").read_text() == TEXT_2
    w.stuck.discard("voice")
    t["now"] += 3 * 24 * 3600
    svc.setup_tick()
    assert (tmp_path / "compose.yml").read_text() == TEXT_2                 # no retry by the clock
    assert svc.setup_retry() is True
    svc.setup_tick()
    assert (tmp_path / "compose.yml").read_text() == TEXT_3 and job(svc)["state"] == "done"

def _record_cut(files, stamp="20261125-120000", *, state="writing", record=True):
    """The state a run leaves when it is cut after its backup record and before compose.yml is written (point A)."""
    rec = files.backup(stamp) if record else None
    files.save_state(state=state, stamp=stamp, record=rec, from_fingerprint=rec["fingerprint"] if rec else None,
                     to_fingerprint=sf.fingerprint(TEXT_3))
    return rec


def test_an_upgrade_cut_before_the_write_writes_compose_and_saves_its_points(tmp_path):
    """Point A: cut after the record, before compose.yml was written. The resume checks the file on disk: it is still the old one, so
    the write and the points that are missing are done before any copy restarts."""
    svc, w, m, swaps, current = make_setup(tmp_path)
    files = sf.SetupFiles(tmp_path)
    _record_cut(files)
    assert (tmp_path / "compose.yml").read_text() == TEXT_2
    assert svc.run_setup_round() == "done"
    assert (tmp_path / "compose.yml").read_text() == TEXT_3 and files.state()["state"] == "done"
    assert svc.updater(m).point(m.load("main")) is None         # no release before: no rollback point (review 2, point 2)


def test_a_new_upgrade_does_not_reuse_the_record_of_an_earlier_one(tmp_path, monkeypatch):
    """Point A2: save_state merges, so the record of an earlier, finished run must not be the record of a new run that is cut before
    its own record is saved (the stale one would be resumed)."""
    svc, w, m, swaps, current = make_setup(tmp_path)
    files = sf.SetupFiles(tmp_path)
    files.save_state(state="done", stamp="20260101-000000", record={"stamp": "20260101-000000", "file": "compose-20260101-000000.yml",
                                                                   "fingerprint": sf.fingerprint(TEXT_2), "level": 2})

    def cut(self, stamp):
        raise OSError("cut after the writing state was saved")
    monkeypatch.setattr(sf.SetupFiles, "backup", cut)
    assert svc.run_setup_round() == "failed"
    assert files.state()["state"] == "writing" and files.state().get("record") is None


def test_resume_uses_only_the_points_of_this_run_never_an_older_one(tmp_path):
    """Point B: after a resume the rollback point is the one this run saved (its stamp), never the copy's older point. Here the copy
    never gets healthy: the data is not put back from the older backup."""
    svc, w, m, swaps, current = make_setup(tmp_path)
    inst = m.load("main")
    u = svc.updater(m)
    u._save_point(inst, {"id": "old1", "instance": "main", "created": 1.0, "version": "0.4.0", "schema": "s0", "backup": "bk-old",
                         "images": {"KELO_IMAGE": {"tag": "assistant:rollback-main-old1", "id": "sha256:old-server"}}, "earlier": []})
    w.volume("main")["backups"].append({"id": "bk-old", "schema": "s0", "data": "v0", "created": 1.0, "label": "before", "bytes": 1})
    files = sf.SetupFiles(tmp_path)
    _record_cut(files)
    w.stuck.add("server")
    assert svc.run_setup_round() == "rollback_failed"
    assert read_env(inst.env, "KELO_IMAGE") != "assistant:rollback-main-old1"
    assert ("restored", "main", "bk-old") not in w.log
    assert w.volume("main")["data"] == "v1"


def test_the_waiting_note_names_only_the_main_copys_work(tmp_path):
    """Point C (owner decision O5): on another person's copy the note shows the kind, state and time, never the job or schedule name."""
    svc, w, m, swaps, current = make_setup(tmp_path)
    w.add_copy(m, "alice")
    w.work["assistant-u-alice"] = [item("schedule", "secret-report")]
    assert svc.run_setup_round() == "waiting_for_work"
    reason = svc.status()["setup_upgrade"]["reason"]
    assert "automatic run" in reason.lower() and "secret-report" not in reason
    w.work["main"] = [item("browser", "my-tab")]
    assert svc.run_setup_round() == "waiting_for_work"
    assert '"my-tab"' in svc.status()["setup_upgrade"]["reason"]      # the main copy's own name is shown


def test_an_updater_restart_never_retries_a_rolled_back_setup_upgrade(tmp_path):
    """Decision D point 3: a restart alone never retries; the status says that a retry waits for the nightly ask."""
    svc, w, m, swaps, current = make_setup(tmp_path)
    t = {"now": 1_800_000_000.0}
    svc.clock = lambda: t["now"]
    w.stuck.add("voice")
    assert svc.run_setup_round() == "rolled_back"
    w.stuck.discard("voice")
    svc.setup_next, svc.setup_finished, svc.setup_retry_asked = 0.0, False, False   # a new updater process: nothing in memory
    t["now"] += 7 * 24 * 3600
    svc.setup_tick()
    assert (tmp_path / "compose.yml").read_text() == TEXT_2
    assert svc.status()["setup_retry_pending"] is True

def test_a_rollback_that_does_not_work_is_saved_as_rollback_failed(tmp_path):
    """Point E: the setup state says what happened (rollback_failed), not rolled_back."""
    svc, w, m, swaps, current = make_setup(tmp_path)
    w.stuck.add("server")
    assert svc.run_setup_round() == "rollback_failed"
    st = sf.SetupFiles(tmp_path).state()
    assert st["state"] == "rollback_failed" and st["reason"]


def test_an_error_while_one_copy_rolls_back_does_not_stop_the_others(tmp_path, monkeypatch):
    """Point F: an exception in the rollback of one copy is reported, and the other copies are still rolled back."""
    from assistant.instances import InstanceError
    svc, w, m, swaps, current = make_setup(tmp_path)
    w.add_copy(m, "alice")
    real = Instances.start

    def flaky(self, name, *a, **kw):
        if name == "main" and kw.get("remove_orphans") and not flaky.raised:
            flaky.raised = True
            raise InstanceError("boom-rollback")
        return real(self, name, *a, **kw)
    flaky.raised = False
    monkeypatch.setattr(Instances, "start", flaky)
    w.stuck.add("voice")                                                   # the new setup fails on every copy
    assert svc.run_setup_round() == "rollback_failed"
    st = sf.SetupFiles(tmp_path).state()
    assert st["state"] == "rollback_failed" and "boom-rollback" in st["reason"]
    assert (tmp_path / "compose.yml").read_text() == TEXT_2
    assert ("up", "assistant-u-alice") in w.log                             # the other copy was started back
    assert "boom-rollback" in job(svc)["error"] and svc.setup_finished


def test_the_setup_backup_is_put_back_only_when_the_schema_moved_after_this_runs_backup(tmp_path):
    """Point I: a failed upgrade with no schema change keeps the data; the data comes back only when the schema moved after the
    backup of this run."""
    svc, w, m, swaps, current = make_setup(tmp_path)
    w.stuck.add("voice")
    assert svc.run_setup_round() == "rolled_back"
    assert not any(e[0] == "restored" for e in w.log)                      # the schema did not move: nothing is put back
    assert job(svc)["data_restored"] is False
    assert sf.SetupFiles(tmp_path).state()["state"] == "rolled_back" and job(svc)["state"] == "rolled_back"
    (tmp_path / "moved").mkdir()                                           # the other side: the schema moved after this run's backup
    svc2, w2, m2, _, _ = make_setup(tmp_path / "moved")
    w2.migrates.add(NEW_ID["server"])
    w2.stuck.add("server")                                                 # the copy is not healthy after rolling back either
    assert svc2.run_setup_round() == "rollback_failed"
    assert any(e[0] == "restored" and e[1] == "main" for e in w2.log)       # this run's backup is put back
    assert job(svc2)["data_restored"] is True


def test_an_interrupted_upgrade_with_the_new_file_and_no_record_ends_done_or_rollback_failed_with_a_reason(tmp_path):
    """Point I (strict): the state is never left restarting; a healthy copy ends done with the reason, a copy that is not healthy
    ends rollback_failed with the reason and a failed job."""
    svc, w, m, swaps, current = make_setup(tmp_path)
    files = sf.SetupFiles(tmp_path)
    (tmp_path / "compose.yml").write_text(TEXT_3)
    files.save_state(state="restarting", stamp="20261125-120000", to_fingerprint=sf.fingerprint(TEXT_3))
    for svc_name in ("voice", "work-browser", "keyring"):                  # the new file's services ran before the cut
        w.containers[("main", svc_name)] = {"image": NEW_ID["server"], "running": True}
    assert svc.run_setup_round() == "done"
    st = files.state()
    assert st["state"] == "done" and "backup record was missing" in st["reason"]

    (tmp_path / "b").mkdir()
    svc2, w2, m2, _, _ = make_setup(tmp_path / "b")
    files2 = sf.SetupFiles(tmp_path / "b")
    (tmp_path / "b" / "compose.yml").write_text(TEXT_3)
    files2.save_state(state="restarting", stamp="20261125-120000", to_fingerprint=sf.fingerprint(TEXT_3))
    w2.stuck.add("server")                                                 # the copy is not healthy: it cannot be undone
    assert svc2.run_setup_round() == "rollback_failed"
    st2 = files2.state()
    assert st2["state"] == "rollback_failed" and "cannot be undone" in st2["reason"] and job(svc2)["state"] == "rollback_failed"


def test_a_cut_upgrade_whose_file_is_neither_old_nor_new_is_refused_and_reported(tmp_path):
    """A hand-changed compose.yml during a cut-off upgrade: Kelo does not touch it, and says so (refused, a failed job)."""
    svc, w, m, swaps, current = make_setup(tmp_path)
    files = sf.SetupFiles(tmp_path)
    _record_cut(files)
    (tmp_path / "compose.yml").write_text(TEXT_2 + "# hand edit\n  extra-service:\n    image: x\n")
    assert svc.run_setup_round() == "refused"
    assert files.state()["state"] == "refused" and job(svc)["state"] == "failed"


def test_an_unchanged_setup_with_a_stuck_state_is_cleared(tmp_path):
    """Point H: a state left writing/restarting is cleared when there is nothing to change any more (not left for good)."""
    svc, w, m, swaps, current = make_setup(tmp_path)
    files = sf.SetupFiles(tmp_path)
    (tmp_path / "compose.yml").write_text(TEXT_3)
    files.save_state(state="restarting", stamp="20261125-120000")          # no record, no to_fingerprint
    assert svc.run_setup_round() == "not_needed"
    assert files.state()["state"] == "done"


def test_no_retry_time_is_kept_in_setup_json_or_as_a_constant(tmp_path):
    """Decision D point 1: setup.json keeps only the state; no interim 24 h constant."""
    svc, w, m, swaps, current = make_setup(tmp_path)
    w.stuck.add("voice")
    assert svc.run_setup_round() == "rolled_back"
    st = sf.SetupFiles(tmp_path).state()
    assert st["state"] == "rolled_back" and "retry_after" not in st
    assert not hasattr(sf, "NIGHTLY_RETRY_SECONDS") and not hasattr(us.Service, "_mark_setup_retry")


def test_the_setup_retry_call_needs_the_token_takes_no_input_and_acts_only_on_a_rolled_back_upgrade(http, tmp_path):
    url, svc, w = http
    good = {"Authorization": f"Bearer {TOKEN}"}
    with httpx.Client(base_url=url, timeout=10) as c:
        assert c.post("/setup-retry").status_code == 401
        assert c.post("/setup-retry", headers={"Authorization": "Bearer " + "x" * 40}).status_code == 401
        assert c.get("/setup-retry", headers=good).status_code == 404
        assert c.post("/setup-retry?x=1", headers=good, json={}).status_code == 422
        assert c.post("/setup-retry", headers=good, json={"when": "now"}).status_code == 422
        r = c.post("/setup-retry", headers=good, json={})
        assert r.status_code == 200 and r.json() == {"asked": False}           # nothing rolled back: nothing to ask
        sf.SetupFiles(tmp_path).save_state(state="rolled_back", reason="test")
        with only_the_updater_images_files():
            r = c.post("/setup-retry", headers=good, json={})
        assert r.status_code == 202 and r.json() == {"asked": True}
        assert svc.setup_retry_asked is True and svc.status()["setup_retry_pending"] is False


def test_a_rollback_that_did_not_work_waits_for_the_nightly_ask_after_a_restart(tmp_path):
    """Review 3, point 1: rollback_failed is held like rolled_back (Decision D, condition 3): a restart of the updater never starts the
    setup upgrade again; only the server's nightly ask does."""
    svc, w, m, swaps, current = make_setup(tmp_path)
    t = {"now": 1_800_000_000.0}
    svc.clock = lambda: t["now"]
    w.stuck.add("server")
    assert svc.run_setup_round() == "rollback_failed"
    w.stuck.discard("server")
    for c in w.containers.values():                                       # the copies run again (the health gate passes)
        c["running"] = True
    svc.setup_next, svc.setup_finished, svc.setup_retry_asked = 0.0, False, False   # a new updater process: nothing in memory
    t["now"] += 7 * 24 * 3600
    log_before = len(w.log)
    svc.setup_tick()
    assert len(w.log) == log_before and (tmp_path / "compose.yml").read_text() == TEXT_2
    assert sf.SetupFiles(tmp_path).state()["state"] == "rollback_failed"
    assert svc.status()["setup_retry_pending"] is True
    assert svc.setup_retry() is True
    svc.setup_tick()
    assert len(w.log) > log_before and (tmp_path / "compose.yml").read_text() == TEXT_3


def test_a_held_setup_is_released_when_nothing_is_left_to_change(tmp_path):
    """Review 3, point 2: when the owner fixed compose.yml by hand (or a newer release made the level equal), nothing is left to change:
    the hold is cleared, and the server is not asked for it again."""
    svc, w, m, swaps, current = make_setup(tmp_path)
    w.stuck.add("voice")
    assert svc.run_setup_round() == "rolled_back"
    w.stuck.discard("voice")
    for c in w.containers.values():                                       # the copies run again (the health gate passes)
        c["running"] = True
    for svc_name in ("voice", "work-browser", "keyring"):                 # the services of the release's file run as well
        w.containers[("main", svc_name)] = {"image": NEW_ID["server"], "running": True}
    (tmp_path / "compose.yml").write_text(TEXT_3, encoding="utf-8")         # the owner made the file the release's own
    assert svc.setup_retry() is True
    svc.setup_tick()
    assert sf.SetupFiles(tmp_path).state()["state"] == "done"
    assert svc.status()["setup_retry_pending"] is False
    assert svc.setup_retry() is False


def test_a_copy_that_is_not_the_main_one_is_not_named_in_the_setup_error(tmp_path):
    """Review 3, point 3: as for O5, another person's copy is not named in the job error (the main copy may be)."""
    svc, w, m, swaps, current = make_setup(tmp_path)
    w.add_copy(m, "alice")
    w.stuck.add("server")                                                  # every copy stays unhealthy, so both roll back and fail
    assert svc.run_setup_round() == "rollback_failed"
    error = job(svc)["error"]
    assert "another copy" in error and "alice" not in error
    assert "alice" not in sf.SetupFiles(tmp_path).state()["reason"]


def test_a_refused_resume_is_reported_as_refused_not_saved_as_done(tmp_path, monkeypatch):
    """Review 3, point 4: a cut-off upgrade whose setup file cannot be checked is refused and reported; it is not saved as done."""
    svc, w, m, swaps, current = make_setup(tmp_path)
    files = sf.SetupFiles(tmp_path)
    _record_cut(files)                                                     # compose.yml is still the old file: the resume runs

    def refuse(old, new, known):
        raise sf.SetupRefused("the known list cannot be read")
    monkeypatch.setattr(sf, "plan", refuse)
    assert svc.run_setup_round() == "refused"
    st = files.state()
    assert st["state"] == "refused" and "known list" in st["reason"]
    assert job(svc)["state"] == "failed" and "known list" in job(svc)["error"]


# ------------------------------------------------------------------------- rollback after a setup upgrade (owner item 19, 2026-11-25)
def make_after_old_updater(tmp_path, *, copies=(), sets=None):
    """An install whose copies ran 0.4.0 on the level-2 setup. An updater older than 0.10.9 updated the images to 0.5.0 without a
    setup change (its rollback point holds the 0.4.0 images and no setup record); then the updater moved itself to 0.5.0 (the swap)."""
    (tmp_path / "releases").mkdir()
    shutil.copy(REPO / "releases" / "compose-hashes.json", tmp_path / "releases" / "compose-hashes.json")
    own = tmp_path / "own-image"
    own.mkdir()
    (own / "compose.yml").write_text(TEXT_3, encoding="utf-8")
    svc, w, m, swaps, current = make(tmp_path, compose=TEXT_2, own_compose=own / "compose.yml",
                                     own_known=REPO / "releases" / "compose-hashes.json")
    for name in copies:
        w.add_copy(m, name)
    if sets is not None:
        for name in ["main", *copies]:
            write_env(m.load(name).env, {"KELO_ROLLBACK_SETS": str(sets)})
    svc.start("update")                                 # release 0.5.0 asks for level 1: the images only, as the older updater did
    assert (tmp_path / "compose.yml").read_text() == TEXT_2 and job(svc)["state"] in ("running", "done")
    svc._patch_job(state="done")                        # the swap finished
    w.updater_image = NEW_UPDATER
    return svc, w, m


def test_rollback_after_a_setup_catch_up_goes_back_to_the_release_before_with_its_setup_file(tmp_path):
    svc, w, m = make_after_old_updater(tmp_path)
    assert svc.run_setup_round() == "done" and (tmp_path / "compose.yml").read_text() == TEXT_3
    st = svc.status()
    assert st["rollback"]["available"] is True and st["rollback"]["version"] == "0.4.0"    # the app offers "Go back to 0.4.0"
    svc.start("rollback")
    j = job(svc)
    assert j["action"] == "rollback" and j["state"] == "done" and j["to"] == "0.4.0"
    assert w.containers[("main", "server")]["image"] == "sha256:old-server"
    assert (tmp_path / "compose.yml").read_text() == TEXT_2                                  # the setup file went back with the images
    assert ("remove-orphans", "main") in w.log
    assert read_env(m.load("main").env, "KELO_IMAGE").startswith("assistant:rollback-main-")          # held at that point
    svc.setup_finished = False
    assert svc.run_setup_round() == "not_needed" and (tmp_path / "compose.yml").read_text() == TEXT_2   # and it stays back


def test_one_rollback_set_keeps_the_release_before_through_a_setup_catch_up(tmp_path):
    svc, w, m = make_after_old_updater(tmp_path, sets=1)
    main = m.load("main")
    u = svc.updater(m)
    old_tag = u.point(main)["images"]["KELO_IMAGE"]["tag"]
    assert svc.run_setup_round() == "done"
    pts = u.points(main)
    assert [p["version"] for p in pts] == ["0.4.0"] and pts[0]["setup"]["file"]
    assert old_tag in w.images                                              # the release before keeps its images
    assert (tmp_path / "instances" / ".setup" / pts[0]["setup"]["file"]).is_file()
    assert u.rollback("main", yes=True, ask=None) == 0
    assert w.containers[("main", "server")]["image"] == "sha256:old-server" and (tmp_path / "compose.yml").read_text() == TEXT_2


def test_a_failed_setup_catch_up_leaves_the_rollback_point_as_it_was(tmp_path):
    svc, w, m = make_after_old_updater(tmp_path)
    main = m.load("main")
    u = svc.updater(m)
    before = u.point(main)
    raw = (tmp_path / "instances" / "main" / "rollback.json").read_bytes()
    w.stuck.add("voice")                                                    # the new voice container never runs
    assert svc.run_setup_round() == "rolled_back"
    assert u.point(main) == before and (tmp_path / "instances" / "main" / "rollback.json").read_bytes() == raw
    assert (tmp_path / "compose.yml").read_text() == TEXT_2 and svc.status()["rollback"]["version"] == "0.4.0"
    svc.start("rollback")
    assert job(svc)["state"] == "done" and w.containers[("main", "server")]["image"] == "sha256:old-server"


class Cut(BaseException):
    """The updater container stops here (power loss, killed): nothing after this line runs."""


def test_an_interrupted_setup_catch_up_keeps_the_way_back_and_finishes_without_a_second_backup(tmp_path, monkeypatch):
    svc, w, m = make_after_old_updater(tmp_path)
    main = m.load("main")
    u = svc.updater(m)
    real = Updater.healthy

    def cut(self, inst, *, need_db=True, need=(), volumes=()):
        if need:                                                            # the health check on the new setup
            raise Cut()
        return real(self, inst, need_db=need_db, need=need, volumes=volumes)
    monkeypatch.setattr(Updater, "healthy", cut)
    with pytest.raises(Cut):
        svc.run_setup_round()
    assert sf.SetupFiles(tmp_path).state()["state"] == "restarting"
    pts = u.points(main)
    assert [p["version"] for p in pts] == ["0.4.0"] and pts[0]["setup"]["file"]   # the way back is right while it is cut
    backups = len(w.volume("main")["backups"])
    monkeypatch.setattr(Updater, "healthy", real)
    svc._patch_job(state="failed")                                          # what status() says after the updater restarts
    assert svc.run_setup_round() == "done"
    assert len(w.volume("main")["backups"]) == backups                      # the resume takes no second backup
    assert u.point(main)["version"] == "0.4.0" and "setup_run" not in u.point(main)


def test_points_written_by_the_first_setup_catch_up_code_roll_back_to_the_release_before(tmp_path):
    """The catch-up code merged before this fix saved a point with the images that run and the setup record, and the release before
    in `earlier`. The default rollback and the app's version skip that point: they go to the release before, with the setup file."""
    svc, w, m = make_after_old_updater(tmp_path)
    main = m.load("main")
    u = svc.updater(m)
    p1 = u.point(main)
    files = sf.SetupFiles(tmp_path)
    rec = files.backup("20261125-120000")                                  # the level-2 file
    files.write(TEXT_3)
    files.save_state(state="done", stamp="20261125-120000", record=rec)
    u._save_point(main, {"id": "20261125-120000", "instance": "main", "created": 2.0, "version": "0.5.0", "schema": p1["schema"],
                         "backup": None, "images": u.record(main, "20261125-120000"), "setup": rec,
                         "earlier": [{k: v for k, v in p1.items() if k != "earlier"}]})
    assert svc.status()["rollback"]["version"] == "0.4.0"
    svc.start("rollback")
    assert job(svc)["state"] == "done" and job(svc)["to"] == "0.4.0"
    assert w.containers[("main", "server")]["image"] == "sha256:old-server" and (tmp_path / "compose.yml").read_text() == TEXT_2


def test_the_setup_catch_up_leaves_a_copy_held_at_a_rollback_point_alone(tmp_path):
    svc, w, m, swaps, current = make_setup(tmp_path)
    main = m.load("main")
    images = svc.updater(m).record(main, "20261125-120000")
    write_env(main.env, {"KELO_IMAGE": images["KELO_IMAGE"]["tag"]})       # held: a rollback put it there (or was cut after the hold)
    assert svc.run_setup_round() == "not_needed"
    assert (tmp_path / "compose.yml").read_text() == TEXT_2


def test_the_app_rollback_takes_every_copy_whose_way_back_puts_back_the_same_setup_file(tmp_path):
    svc, w, m = make_after_old_updater(tmp_path, copies=("alice",))
    u = svc.updater(m)
    alice = m.load("alice")
    u._save_point(alice, {**u.point(alice), "id": "20261124-000000"})      # alice was updated in a run of its own
    assert svc.run_setup_round() == "done"
    svc.start("rollback")
    assert job(svc)["state"] == "done"
    assert w.containers[("main", "server")]["image"] == "sha256:old-server"
    assert w.containers[("assistant-u-alice", "server")]["image"] == "sha256:old-server"


def test_backups_after_a_setup_catch_up_mark_the_release_before_as_the_rollback_point(tmp_path):
    svc, w, m = make_after_old_updater(tmp_path)
    p1 = svc.updater(m).point(m.load("main"))
    assert svc.run_setup_round() == "done"
    lines = []
    u = svc.updater(svc.manager(out=lines.append))
    assert u.list_backups(None) == 0
    row = next(ln for ln in lines if ln.strip().startswith(p1["backup"]))
    assert row.endswith("<- rollback point")
    point_line = next(ln for ln in lines if ln.startswith("Rollback point:"))
    assert "with the setup file (compose.yml) it ran with" in point_line
# ------------------------------------------- review 4 (card 1): a lookup that failed is not an answer; a second cancel never ends the undo
def fails(world, cmd, *parts):
    """A failing docker answer (exit 1, docker's own words) when every part is in the command."""
    if all(p in cmd for p in parts):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Cannot connect to the Docker daemon")
    return None


def is_server_ps(cmd):
    return "ps" in cmd and "-q" in cmd and "-a" not in cmd and cmd[-1] == "server"


def is_token_inspect(cmd):
    return cmd[:2] == ["docker", "inspect"] and any("CLI_RUNNER_TOKEN" in c for c in cmd)


def is_image_lookup(cmd):
    return cmd[:3] == ["docker", "image", "ls"] and "reference=assistant-cli-claude:local" in cmd or \
        cmd[:3] == ["docker", "image", "inspect"] and "{{.Id}}" in cmd and cmd[-1] == "assistant-cli-claude:local"


def is_services_ps(cmd):
    return "ps" in cmd and "--status" in cmd and "--services" in cmd


def test_a_second_cancel_never_ends_the_undo_of_a_start(tmp_path, docker_rules, process_groups, monkeypatch):
    # point 1: the first cancel ends the hanging start; a second cancel (retry, double tap) while the undo runs answers 202 and
    # stops nothing: the undo runs to its end, the container goes, the job ends absent with no "undo failed" warning
    hang, undo_go = threading.Event(), threading.Event()
    holder, made, undos, logs = [], [], [], []
    base = sidecar_popen(holder, up_block=hang, made=made)

    class Undo(FakePopen):
        def wait(self, timeout=None):
            rc = super().wait(timeout)
            if rc == 0:                                                   # the container goes when the undo ends by itself
                holder[0](self.cmd, env={}, text=True, capture_output=True)
            return rc

    def fake(cmd, **kw):
        if is_remove_of_sidecar(cmd):
            p = Undo(cmd, block=undo_go)
            undos.append(p)
            return p
        return base(cmd, **kw)
    svc, w, m, swaps, _ = make(tmp_path, threaded=True, popen=fake)
    holder.append(w)
    w.images.pop("assistant-cli-claude:local", None)
    real_log = svc._cli_log
    monkeypatch.setattr(svc, "_cli_log", lambda cli, line: (logs.append(line), real_log(cli, line)))
    try:
        with served(svc) as c:
            assert c.post("/cli/claude/download").status_code == 202
            wait_for(lambda: any("up" in p.cmd for p in made))
            assert c.post("/cli/claude/cancel").status_code == 202       # the first cancel ends the start
            wait_for(lambda: undos)                                        # the undo runs
            r = c.post("/cli/claude/cancel")                               # the second cancel
            assert r.status_code == 202 and r.json()["claude"]["state"] == "downloading"
            assert undos[0].killed is False and (undos[0].pid, signal.SIGKILL) not in process_groups
            undo_go.set()
            svc.cli_threads["claude"].join(timeout=10)
            assert not svc.cli_threads["claude"].is_alive()
            assert c.get("/cli").json()["claude"]["state"] == "absent"
        assert ("main", "claude-cli") not in w.containers
        assert "claude" not in read_env(m.load("main").env, "COMPOSE_PROFILES").split(",")
        assert not any("undo failed" in line for line in logs)
    finally:
        hang.set()
        undo_go.set()


@pytest.mark.parametrize("broken", ["ps", "inspect", "unreadable"])
def test_a_server_lookup_that_fails_stops_the_download_before_anything_changes(tmp_path, docker_rules, broken):
    # point 2: the server runs WITHOUT the token, and whether it does cannot be read: no token, no sidecar, the job says why
    holder = []
    svc, w, m, swaps, _ = make(tmp_path, threaded=False, popen=sidecar_popen(holder))
    holder.append(w)
    w.server_token["main"] = False

    def rule(world, cmd):
        if broken == "ps" and is_server_ps(cmd):
            return fails(world, cmd)
        if broken == "inspect" and is_token_inspect(cmd):
            return fails(world, cmd)
        if broken == "unreadable" and is_token_inspect(cmd):
            return world.ok("<no value>\n")
        return None
    docker_rules.rules.append(rule)
    assert svc.cli_status()["claude"]["restart"] is True             # unknown is never "no restart"
    svc.cli_start("claude", "download")
    cur = svc.cli_status()["claude"]
    assert cur["state"] == "failed" and "could not read whether the Kelo server of main" in (cur["error"] or "")
    assert read_env(m.load("main").env, "CLI_RUNNER_TOKEN") == ""
    assert "claude" not in read_env(m.load("main").env, "COMPOSE_PROFILES").split(",")
    assert ("main", "claude-cli") not in w.containers
    assert not any("up" in c for c in docker_rules.calls)


def test_a_server_restart_that_fails_stays_visible_and_no_download_starts_the_sidecar_alone(tmp_path, docker_rules):
    # point 2 / 5: step A ends non-zero and leaves the server stopped; the error says how to bring it back; the next download from
    # the updater does not start the sidecar alone; the terminal treats the copy as stopped (the sidecar starts with the copy)
    from assistant.manage import run_command
    holder = []
    base = sidecar_popen(holder)

    def fake(cmd, **kw):
        if "up" in cmd and "server" in cmd:
            holder[0].containers[("main", "server")]["running"] = False   # the old server stopped, the new one did not come up
            return FakePopen(cmd, rc=1)
        return base(cmd, **kw)
    svc, w, m, swaps, _ = make(tmp_path, threaded=False, popen=fake)
    holder.append(w)
    w.server_token["main"] = False
    svc.cli_start("claude", "download")
    cur = svc.cli_status()["claude"]
    assert cur["state"] == "failed" and "did not come back" in cur["error"] and "kelo instance start main" in cur["error"]

    svc.cli_start("claude", "download")                                   # the updater again
    cur = svc.cli_status()["claude"]
    assert cur["state"] == "failed" and "the Kelo server of main is not running" in (cur["error"] or "")
    assert ("main", "claude-cli") not in w.containers
    assert "claude" not in read_env(m.load("main").env, "COMPOSE_PROFILES").split(",")

    msgs = []
    tm = Instances(tmp_path, run=w, port_free=lambda p: True, out=msgs.append)
    tm.popen = world_popen(w)
    assert run_command(_cli_args("main", "download", "--yes"), manager=tm) == 0
    assert ("main", "claude-cli") not in w.containers                    # not started alone
    assert any("It starts with the copy" in x and "instance start main" in x for x in msgs)
    assert "claude" in read_env(m.load("main").env, "COMPOSE_PROFILES").split(",")


def _cli_args(name, action, *extra, cli="claude"):
    import argparse
    parser = argparse.ArgumentParser(prog="assistant")
    sub = parser.add_subparsers(dest="cmd")
    isub = sub.add_parser("instance").add_subparsers(dest="icmd")
    ci = isub.add_parser("cli")
    ci.add_argument("name")
    ci.add_argument("action")
    ci.add_argument("cli")
    ci.add_argument("--with-login", action="store_true")
    ci.add_argument("--yes", action="store_true")
    return parser.parse_args(["instance", "cli", name, action, cli, *extra])


def test_a_failed_container_lookup_stops_the_start_and_never_removes_a_healthy_sidecar(tmp_path, docker_rules):
    # point 3: the sidecar runs (its profile is off, e.g. after a killed terminal run); `ps -a -q` fails; the start fails: before,
    # the container counted as "not there" and the undo removed it
    holder = []
    svc, w, m, swaps, _ = make(tmp_path, threaded=False, popen=sidecar_popen(holder, up_rc=1))
    holder.append(w)
    w.images["assistant-cli-claude:local"] = "sha256:cli-claude"
    w.containers[("main", "claude-cli")] = {"image": "sha256:cli-claude", "running": True}
    docker_rules.rules.append(lambda world, cmd: fails(world, cmd, "ps", "-a", "-q", "claude-cli"))
    svc.cli_start("claude", "download")
    cur = svc.cli_status()["claude"]
    assert cur["state"] == "failed" and "could not read whether the claude container of main is there" in (cur["error"] or "")
    assert ("main", "claude-cli") in w.containers
    assert not any(is_remove_of_sidecar(c) for c in docker_rules.calls)
    assert not any("up" in c for c in docker_rules.calls)


def test_a_stopped_container_that_was_there_is_not_called_left_as_it_was(tmp_path, docker_rules):
    # point 3: `up` may start or replace a stopped container; the text says what is true
    holder = []
    svc, w, m, swaps, _ = make(tmp_path, threaded=False, popen=sidecar_popen(holder, up_rc=1))
    holder.append(w)
    w.images["assistant-cli-claude:local"] = "sha256:cli-claude"
    w.containers[("main", "claude-cli")] = {"image": "sha256:cli-claude", "running": False}
    svc.cli_start("claude", "download")
    err = svc.cli_status()["claude"]["error"] or ""
    assert "already there before this download, so it was not removed" in err and "may have started or replaced it" in err
    assert ("main", "claude-cli") in w.containers


@pytest.mark.parametrize("broken", ["services", "image"])
def test_get_cli_shows_a_failed_lookup_as_failed_with_the_reason_never_ready(tmp_path, docker_rules, broken):
    # point 4: profile on, image there, sidecar running; one lookup fails: not "ready", not "absent", but failed with the reason,
    # and the fact that could not be read is null
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    write_env(m.load("main").env, {"COMPOSE_PROFILES": "claude"})
    w.images["assistant-cli-claude:local"] = "sha256:cli-claude"
    w.containers[("main", "claude-cli")] = {"image": "sha256:cli-claude", "running": True}
    assert svc.cli_status()["claude"]["state"] == "ready"
    docker_rules.rules.append(lambda world, cmd: fails(world, cmd) if (is_services_ps(cmd) if broken == "services"
                                                                        else is_image_lookup(cmd)) else None)
    cur = svc.cli_status()["claude"]
    assert cur["state"] == "failed" and "could not read" in (cur["error"] or "")
    assert cur["running" if broken == "services" else "image"] is None
    assert cur["profile"] is True


def test_get_cli_with_the_profile_off_stays_absent_when_docker_cannot_be_read(tmp_path, docker_rules):
    # the profile (the env file) already says "not downloaded": no docker answer is needed for that
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    docker_rules.rules.append(lambda world, cmd: fails(world, cmd) if is_services_ps(cmd) or is_image_lookup(cmd) else None)
    cur = svc.cli_status()["claude"]
    assert cur["state"] == "absent" and cur["error"] is None


def test_a_download_whose_image_lookup_fails_is_refused_before_anything_changes(tmp_path, docker_rules):
    # the image lookup in POST /cli/<cli>/download: 409 code error, no job, no build, no profile
    popens = []
    svc, w, m, swaps, _ = make(tmp_path, threaded=False, popen=lambda cmd, **kw: popens.append(cmd) or FakePopen(cmd))
    w.images.pop("assistant-cli-claude:local", None)
    docker_rules.rules.append(lambda world, cmd: fails(world, cmd) if is_image_lookup(cmd) else None)
    with served(svc) as c:
        r = c.post("/cli/claude/download")
    assert r.status_code == 409 and r.json()["code"] == "error" and "could not read" in r.json()["detail"]
    assert popens == [] and "claude" not in svc.load().get("cli_jobs", {}).get("main", {})
    assert "claude" not in read_env(m.load("main").env, "COMPOSE_PROFILES").split(",")


def test_the_jobs_own_image_lookup_failing_builds_nothing_and_prunes_nothing(tmp_path, docker_rules):
    # the same lookup inside the job (after the start was accepted): the job fails with the reason, nothing is built or pruned
    popens = []
    svc, w, m, swaps, _ = make(tmp_path, threaded=False, popen=lambda cmd, **kw: popens.append(cmd) or FakePopen(cmd))
    w.images.pop("assistant-cli-claude:local", None)
    svc._patch_cli_job("claude", state="downloading", step="preparing", started_at=0.0, heartbeat=0.0, log=[])
    docker_rules.rules.append(lambda world, cmd: fails(world, cmd) if is_image_lookup(cmd) else None)
    svc._cli_job("claude", "download")
    cur = svc.load()["cli_jobs"]["main"]["claude"]
    assert cur["state"] == "failed" and "could not read whether this computer has the image" in cur["error"]
    assert popens == [] and not any(c[:3] == ["docker", "image", "prune"] for c in docker_rules.calls)


def test_a_download_whose_free_space_cannot_be_read_is_refused(tmp_path, docker_rules):
    # the disk check: an unknown free space is not room (the update's own disk check reads it as 0, updates.py)
    popens = []
    svc, w, m, swaps, _ = make(tmp_path, threaded=False, popen=lambda cmd, **kw: popens.append(cmd) or FakePopen(cmd))
    w.images.pop("assistant-cli-claude:local", None)
    docker_rules.rules.append(lambda world, cmd: fails(world, cmd) if cmd[-1] == "free" else None)
    with served(svc) as c:
        r = c.post("/cli/claude/download")
    assert r.status_code == 409 and r.json()["code"] == "error" and "free space" in r.json()["detail"]
    assert popens == []


def test_a_remove_whose_running_lookup_fails_changes_nothing(tmp_path, docker_rules):
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    write_env(m.load("main").env, {"COMPOSE_PROFILES": "claude"})
    w.containers[("main", "claude-cli")] = {"image": "sha256:cli-claude", "running": True}
    docker_rules.rules.append(lambda world, cmd: fails(world, cmd) if is_services_ps(cmd) else None)
    svc.cli_start("claude", "remove")
    st = svc.cli_status()["claude"]
    assert "could not read which containers of main run" in (st["remove_error"] or "")
    assert ("main", "claude-cli") in w.containers
    assert "claude" in read_env(m.load("main").env, "COMPOSE_PROFILES").split(",")
    assert not any(is_remove_of_sidecar(c) for c in docker_rules.calls)


@pytest.mark.parametrize("broken", ["ps", "mounts", "volumes"])
def test_a_sign_in_volume_lookup_that_fails_stops_the_remove_with_login(tmp_path, docker_rules, broken):
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    write_env(m.load("main").env, {"COMPOSE_PROFILES": "claude"})
    w.containers[("main", "claude-cli")] = {"image": "sha256:cli-claude", "running": True}

    def rule(world, cmd):
        if broken == "ps" and "ps" in cmd and "-a" in cmd and "claude-cli" in cmd:
            return fails(world, cmd)
        if broken == "mounts" and cmd[:2] == ["docker", "inspect"] and "Destination" in " ".join(cmd):
            return fails(world, cmd)
        if broken == "volumes" and cmd[:3] == ["docker", "volume", "ls"]:
            return fails(world, cmd)
        return None
    if broken == "volumes":
        w.fail_inspect_mounts = False
        docker_rules.rules.append(lambda world, cmd: world.ok("") if cmd[:2] == ["docker", "inspect"] and "Destination" in " ".join(cmd) else None)
    docker_rules.rules.append(rule)
    svc.cli_start("claude", "remove-with-login")
    last = svc.load()["cli_last_remove"]["claude"]
    assert last["ok"] is False and "could not" in (last["error"] or "")
    assert getattr(w, "volumes_removed", []) == []
    assert ("main", "claude-cli") in w.containers
    assert "claude" in read_env(m.load("main").env, "COMPOSE_PROFILES").split(",")


def test_a_remove_that_cannot_check_the_container_is_gone_says_so_and_keeps_the_profile(tmp_path, docker_rules):
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    write_env(m.load("main").env, {"COMPOSE_PROFILES": "claude"})
    w.containers[("main", "claude-cli")] = {"image": "sha256:cli-claude", "running": True}
    seen_rm = []

    def rule(world, cmd):
        if is_remove_of_sidecar(cmd):
            seen_rm.append(1)
        elif seen_rm and "ps" in cmd and "-a" in cmd and "claude-cli" in cmd:
            return fails(world, cmd)
        return None
    docker_rules.rules.append(rule)
    svc.cli_start("claude", "remove")
    err = svc.cli_status()["claude"]["remove_error"] or ""
    assert "could not check that the claude container is gone" in err and "still there" not in err
    assert "claude" in read_env(m.load("main").env, "COMPOSE_PROFILES").split(",")


def test_an_unreadable_copy_keeps_the_shared_image(tmp_path, docker_rules, monkeypatch):
    # the untag rule: a copy whose settings cannot be read may use the image, so it stays (a warning says why). Another person's
    # copy is not named (owner rule O5 of the update's work list): "another copy" / "other copies"
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    w.add_copy(m, "alice")
    w.add_copy(m, "bob")
    write_env(m.load("main").env, {"COMPOSE_PROFILES": "claude"})
    w.containers[("main", "claude-cli")] = {"image": "sha256:cli-claude", "running": True}
    real_load = Instances.load
    unreadable = {"alice"}

    def load(self, name=None):
        if name in unreadable:
            raise InstanceError(f"{name}'s settings cannot be read")
        return real_load(self, name)
    monkeypatch.setattr(Instances, "load", load)
    svc.cli_start("claude", "remove")
    last = svc.load()["cli_last_remove"]["claude"]
    assert last["ok"] is True and last["warning"] == "the image stays: could not read the settings of another copy"
    assert not any(c[:2] == ["docker", "rmi"] for c in docker_rules.calls)

    unreadable.add("bob")
    write_env(m.load("main").env, {"COMPOSE_PROFILES": "claude"})
    w.containers[("main", "claude-cli")] = {"image": "sha256:cli-claude", "running": True}
    svc.cli_start("claude", "remove")
    warning = svc.load()["cli_last_remove"]["claude"]["warning"]
    assert warning == "the image stays: could not read the settings of other copies"
    assert "alice" not in warning and "bob" not in warning
    assert not any(c[:2] == ["docker", "rmi"] for c in docker_rules.calls)


def test_the_cancel_command_needs_the_token_takes_no_input_and_refuses_a_removal(tmp_path):
    # point 5: /cancel over HTTP: 401 without the token, 422 with a body or a query, 409 while a removal runs
    hang = threading.Event()
    svc, w, m, swaps, _ = make(tmp_path, threaded=True)
    write_env(m.load("main").env, {"COMPOSE_PROFILES": "claude"})
    w.containers[("main", "claude-cli")] = {"image": "sha256:cli-claude", "running": True}
    with served(svc) as c:
        assert c.post("/cli/claude/cancel", headers={"Authorization": ""}).status_code == 401
        assert c.post("/cli/claude/cancel", headers={"Authorization": "Bearer " + "x" * 40}).status_code == 401
        assert c.post("/cli/claude/cancel", json={"x": 1}).status_code == 422
        assert c.post("/cli/claude/cancel?now=1").status_code == 422
        assert c.post("/cli/codex/cancel").status_code == 404
        assert c.get("/cli/claude/cancel").status_code == 404
        assert c.delete("/cli/claude/cancel").status_code == 405
        real_remove = us.CliImages.remove

        def slow_remove(self, *a, **kw):
            hang.wait(10)
            return real_remove(self, *a, **kw)
        us.CliImages.remove = slow_remove
        try:
            assert c.post("/cli/claude/remove").status_code == 202
            r = c.post("/cli/claude/cancel")
            assert r.status_code == 409 and r.json()["code"] == "busy"
        finally:
            hang.set()
            us.CliImages.remove = real_remove
            svc.cli_threads["claude"].join(timeout=10)


def test_the_module_text_names_every_cli_command_and_no_cancel_by_remove():
    # point 6: the docstring lists each fixed command; /remove no longer cancels
    doc = us.__doc__
    for action in ("download", "remove", "remove-with-login", "cancel"):
        assert f"POST /cli/<cli>/{action} " in doc
    assert "if cancelling" not in doc and "The login volumes are never removed" not in doc


# ------------------------------------------------------------------------- card 2/4 resume: the four review points on card 1's code
def test_a_cancel_during_the_start_lookups_writes_no_token_and_restarts_nothing(tmp_path, docker_rules, monkeypatch):
    """Point 1: a cancel pressed while turn_on still reads the server and the container is honoured before step A."""
    from assistant.cli_images import CliImages
    holder = []
    svc, w, m, swaps, _ = make(tmp_path, threaded=True, popen=sidecar_popen(holder))
    holder.append(w)
    w.server_token["main"] = False                                        # a start would restart the server
    real_ids = CliImages._container_ids
    client = []

    def ids_then_cancel(self, inst, cli):
        out = real_ids(self, inst, cli)
        assert client[0].post("/cli/claude/cancel").status_code == 202  # pressed during the lookups
        return out
    monkeypatch.setattr(CliImages, "_container_ids", ids_then_cancel)
    with served(svc) as c:
        client.append(c)
        assert c.post("/cli/claude/download").status_code == 202
        svc.cli_threads["claude"].join(timeout=10)
    assert read_env(m.load("main").env, "CLI_RUNNER_TOKEN") == ""         # no token written
    assert w.server_token["main"] is False
    assert not any("up" in c for c in docker_rules.calls)                 # neither the server nor the sidecar was started
    cur = svc.cli_status()["claude"]
    assert cur["state"] == "absent" and cur["cancel_late"] is False
    assert "claude" not in read_env(m.load("main").env, "COMPOSE_PROFILES").split(",")


def test_a_remove_whose_copy_list_cannot_be_read_after_the_container_went_reports_the_removal(tmp_path, docker_rules,
                                                                                              monkeypatch):
    """Point 3: after the container is gone the removal has happened; a later filesystem error is a warning next to it."""
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    write_env(m.load("main").env, {"COMPOSE_PROFILES": "claude"})
    w.containers[("main", "claude-cli")] = {"image": "sha256:cli-claude", "running": True}

    def names(self):
        raise OSError("instances folder cannot be listed")
    monkeypatch.setattr(Instances, "names", names)
    svc.cli_start("claude", "remove")
    last = svc.load()["cli_last_remove"]["claude"]
    assert last["ok"] is True
    assert "the image stays: could not read the list of copies" in (last["warning"] or "")
    assert svc.cli_status()["claude"]["remove_error"] is None
    assert ("main", "claude-cli") not in w.containers
    assert "claude" not in read_env(m.load("main").env, "COMPOSE_PROFILES").split(",")
    assert not any(c[:2] == ["docker", "rmi"] for c in docker_rules.calls)


def test_a_remove_whose_profile_cannot_be_written_after_the_container_went_says_so(tmp_path, docker_rules, monkeypatch):
    """Point 3: the container is gone but its profile stays on: said as a warning (it starts again with the copy), no untag."""
    import assistant.cli_images as ci
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    write_env(m.load("main").env, {"COMPOSE_PROFILES": "claude"})
    w.containers[("main", "claude-cli")] = {"image": "sha256:cli-claude", "running": True}

    def no_write(path, values):
        raise OSError("read-only file system")
    monkeypatch.setattr(ci, "write_env", no_write)
    svc.cli_start("claude", "remove")
    last = svc.load()["cli_last_remove"]["claude"]
    assert last["ok"] is True
    assert ("the claude container was removed, but its profile could not be turned off (OSError: read-only file system): "
            "it starts again with the copy") in (last["warning"] or "")
    assert svc.cli_status()["claude"]["remove_error"] is None
    assert ("main", "claude-cli") not in w.containers
    assert not any(c[:2] == ["docker", "rmi"] for c in docker_rules.calls)


def _finishing_thread(svc, cli):
    """A job thread that has done its work and only finishes (the window point 4 is about)."""
    gate = threading.Event()
    th = threading.Thread(target=gate.wait, daemon=True)
    th.start()
    svc.cli_threads[cli] = th
    return gate


def test_a_cancel_after_a_download_failed_is_not_called_a_removal(tmp_path):
    """Point 4: the job is recorded failed while its thread still finishes: nothing runs, nothing changes (200), no late cancel."""
    svc, w, m, swaps, _ = make(tmp_path, threaded=True)
    svc._patch_cli_job("claude", state="failed", step="building", error="building the claude container failed (exit 1)",
                       started_at=svc.clock(), heartbeat=svc.clock(), finished_at=svc.clock(), log=[])
    ev = svc.cli_cancel["claude"] = threading.Event()
    gate = _finishing_thread(svc, "claude")
    try:
        with served(svc) as c:
            r = c.post("/cli/claude/cancel")
        assert r.status_code == 200
        assert r.json()["claude"]["state"] == "failed" and r.json()["claude"]["cancel_late"] is False
        assert not ev.is_set()
        assert "cli_late_cancel" not in svc.load() or not svc.load()["cli_late_cancel"].get("claude")
    finally:
        gate.set()


def test_a_cancel_after_a_download_ended_cancelled_claims_no_late_cancel(tmp_path):
    """Point 4: the job ended as cancelled (its record is gone, its cancel was set) and its thread still finishes: 200, no late."""
    svc, w, m, swaps, _ = make(tmp_path, threaded=True)
    ev = svc.cli_cancel["claude"] = threading.Event()
    ev.set()
    gate = _finishing_thread(svc, "claude")
    try:
        with served(svc) as c:
            r = c.post("/cli/claude/cancel")
        assert r.status_code == 200 and r.json()["claude"]["cancel_late"] is False
        assert svc.cli_status()["claude"]["cancel_late"] is False
    finally:
        gate.set()


def test_a_cancel_after_a_removal_ended_claims_no_late_cancel(tmp_path):
    """Point 4: a removal's thread still finishes; the event an earlier download left behind is not this job's cancel."""
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    write_env(m.load("main").env, {"COMPOSE_PROFILES": "claude"})
    w.containers[("main", "claude-cli")] = {"image": "sha256:cli-claude", "running": True}
    svc.cli_cancel["claude"] = threading.Event()                          # left by an earlier download, never set
    assert svc.cli_start("claude", "remove")[0] == 202                    # runs inline (threaded=False) and ends
    gate = _finishing_thread(svc, "claude")
    try:
        with served(svc) as c:
            r = c.post("/cli/claude/cancel")
        assert r.status_code == 200 and r.json()["claude"]["cancel_late"] is False
    finally:
        gate.set()
# ------------------------------------------------------------------------- review of 266ecf09 (Coordinator review 2026-11-25 21:00, points 1-7)
def add_older_point(w, u, inst):
    """Puts a 0.3.0 point under the copy's newest point (keep 2): the release before the release before, with its own backup."""
    w.ids.add("sha256:older-server")
    w.labels["sha256:older-server"] = {rel.RELEASE_LABEL: "0.3.0", rel.VERSION_LABEL: "0.3.0"}
    w.volume("main")["backups"].insert(0, {"id": "bk-older", "schema": "s0", "data": "v0", "created": 0.5, "label": "before",
                                           "bytes": 1})
    p = u.point(inst)
    older = {"id": "20260101-000000", "instance": inst.name, "created": 0.5, "version": "0.3.0", "schema": "s0",
             "backup": "bk-older", "images": {"KELO_IMAGE": {"tag": "assistant:rollback-main-20260101-000000",
                                                              "id": "sha256:older-server"}}}
    u._save_point(inst, {**p, "earlier": [older]})


def test_after_a_rollback_the_offer_stays_on_the_point_in_use_and_a_second_press_changes_nothing(tmp_path):
    """Point 1, history (d): the copy runs the images of the point it went back to and is held there; the offer does not move on to
    an older release by itself, and pressing again restores no older backup."""
    svc, w, m = make_after_old_updater(tmp_path)
    main = m.load("main")
    u = svc.updater(m)
    add_older_point(w, u, main)
    assert svc.run_setup_round() == "done"
    svc.start("rollback")
    assert job(svc)["state"] == "done" and w.containers[("main", "server")]["image"] == "sha256:old-server"
    assert svc.status()["rollback"]["version"] == "0.4.0"                   # the point in use, not 0.3.0
    assert u.targets(main)[0]["version"] == "0.4.0"
    svc.start("rollback")                                                   # a second press
    assert job(svc)["state"] == "done" and job(svc)["to"] == "0.4.0"
    assert w.containers[("main", "server")]["image"] == "sha256:old-server"
    assert ("restored", "main", "bk-older") not in w.log
    assert (tmp_path / "compose.yml").read_text() == TEXT_2


def test_a_catch_up_without_an_earlier_point_offers_no_rollback(tmp_path):
    """Point 2, history (e): with no release before, the catch-up keeps no rollback point, so no rollback is offered."""
    svc, w, m, swaps, current = make_setup(tmp_path)
    assert svc.run_setup_round() == "done" and (tmp_path / "compose.yml").read_text() == TEXT_3
    assert not (tmp_path / "instances" / "main" / "rollback.json").exists()
    assert svc.status()["rollback"] == {"available": False, "version": None, "created_at": None}
    with pytest.raises(us.Refused) as e:
        svc.start("rollback")
    assert e.value.code == "no_rollback"


def test_a_cut_catch_up_without_an_earlier_point_offers_no_rollback_and_still_finishes(tmp_path, monkeypatch):
    svc, w, m, swaps, current = make_setup(tmp_path)
    real = Updater.healthy

    def cut(self, inst, *, need_db=True, need=(), volumes=()):
        if need:
            raise Cut()
        return real(self, inst, need_db=need_db, need=need, volumes=volumes)
    monkeypatch.setattr(Updater, "healthy", cut)
    with pytest.raises(Cut):
        svc.run_setup_round()
    assert svc.status()["rollback"]["available"] is False                  # this run's own point is never offered
    monkeypatch.setattr(Updater, "healthy", real)
    svc._patch_job(state="failed")
    assert svc.run_setup_round() == "done"
    assert not (tmp_path / "instances" / "main" / "rollback.json").exists()


def test_a_failed_catch_up_without_an_earlier_point_leaves_no_rollback_point(tmp_path):
    svc, w, m, swaps, current = make_setup(tmp_path)
    w.stuck.add("voice")
    assert svc.run_setup_round() == "rolled_back" and (tmp_path / "compose.yml").read_text() == TEXT_2
    assert not (tmp_path / "instances" / "main" / "rollback.json").exists()
    assert svc.status()["rollback"]["available"] is False


def test_a_lone_point_of_the_first_catch_up_code_offers_no_rollback(tmp_path):
    """Point 2 on points written by the catch-up code merged before 0.10.9: a lone point with the running images and a setup record
    is not a previous version."""
    svc, w, m, swaps, current = make_setup(tmp_path)
    main = m.load("main")
    u = svc.updater(m)
    files = sf.SetupFiles(tmp_path)
    rec = files.backup("20261125-120000")
    files.write(TEXT_3)
    files.save_state(state="done", stamp="20261125-120000", record=rec)
    u._save_point(main, {"id": "20261125-120000", "instance": "main", "created": 2.0, "version": "0.5.0", "schema": "s1",
                         "backup": None, "images": u.record(main, "20261125-120000"), "setup": rec, "earlier": []})
    assert svc.status()["rollback"]["available"] is False
    with pytest.raises(us.Refused):
        svc.start("rollback")


def test_the_catch_up_leaves_every_copy_alone_while_any_copy_is_held(tmp_path):
    """Point 3: a copy held at a rollback point (here an extra copy, `assistant rollback alice`) is never raised."""
    svc, w, m, swaps, current = make_setup(tmp_path)
    w.add_copy(m, "alice")
    alice = m.load("alice")
    images = svc.updater(m).record(alice, "20261125-120000")
    write_env(alice.env, {"KELO_IMAGE": images["KELO_IMAGE"]["tag"]})
    ups = len([e for e in w.log if e[0] == "up"])
    assert svc.run_setup_round() == "not_needed"
    assert (tmp_path / "compose.yml").read_text() == TEXT_2 and len([e for e in w.log if e[0] == "up"]) == ups


def test_a_cut_catch_up_does_not_go_on_while_a_copy_is_held(tmp_path):
    svc, w, m, swaps, current = make_setup(tmp_path)
    main = m.load("main")
    files = sf.SetupFiles(tmp_path)
    rec = files.backup("20261125-120000")
    files.write(TEXT_3)
    files.save_state(state="restarting", stamp="20261125-120000", record=rec)
    images = svc.updater(m).record(main, "20261125-110000")
    write_env(main.env, {"KELO_IMAGE": images["KELO_IMAGE"]["tag"]})       # the owner went back while the catch-up was cut
    ups = len([e for e in w.log if e[0] == "up"])
    assert svc.run_setup_round() == "not_needed"
    assert len([e for e in w.log if e[0] == "up"]) == ups and files.state()["state"] == "restarting"


def test_a_failed_catch_up_leaves_no_pin_of_its_own(tmp_path):
    svc, w, m, swaps, current = make_setup(tmp_path)
    w.stuck.add("server")
    assert svc.run_setup_round() == "rollback_failed"
    assert read_env(m.load("main").env, "KELO_IMAGE") == ""


def test_the_nightly_retry_leaves_a_copy_held_by_the_owner_alone(tmp_path):
    svc, w, m, swaps, current = make_setup(tmp_path)
    w.stuck.add("voice")
    assert svc.run_setup_round() == "rolled_back"
    w.stuck.discard("voice")
    main = m.load("main")
    images = svc.updater(m).record(main, "20261125-130000")
    write_env(main.env, {"KELO_IMAGE": images["KELO_IMAGE"]["tag"]})       # then the owner went back
    assert svc.setup_retry() is True
    assert svc.run_setup_round() == "not_needed" and (tmp_path / "compose.yml").read_text() == TEXT_2


def test_a_copy_updated_on_its_own_after_the_catch_up_is_left_as_it_is_by_the_app_rollback(tmp_path):
    """Point 5 (intended, see the owner question): only copies whose way back is from the same update or puts back the same setup
    file go back with the main copy; another copy is not taken further back than its own newest point."""
    svc, w, m = make_after_old_updater(tmp_path, copies=("alice",))
    u = svc.updater(m)
    alice = m.load("alice")
    assert svc.run_setup_round() == "done"
    newer = {"id": "20261126-000000", "instance": "alice", "created": 3.0, "version": "0.4.5", "schema": "s1", "backup": None,
             "images": {"KELO_IMAGE": {"tag": "assistant:rollback-alice-20261126-000000", "id": "sha256:old-server"}},
             "earlier": [{k: v for k, v in u.point(alice).items() if k != "earlier"}]}
    u._save_point(alice, newer)                                             # alice was updated in a run of her own afterwards
    alice_image = w.containers[("assistant-u-alice", "server")]["image"]
    svc.start("rollback")
    assert job(svc)["state"] == "done" and w.containers[("main", "server")]["image"] == "sha256:old-server"
    assert w.containers[("assistant-u-alice", "server")]["image"] == alice_image and u.point(alice) == newer


def test_a_cut_catch_up_saved_by_the_first_catch_up_code_is_finished_with_the_release_before_as_the_way_back(tmp_path):
    """Point 7: the branch that converts a run point written by the code merged before 0.10.9 (id == stamp, no setup_run)."""
    svc, w, m = make_after_old_updater(tmp_path)
    main = m.load("main")
    u = svc.updater(m)
    p1 = u.point(main)
    files = sf.SetupFiles(tmp_path)
    rec = files.backup("20261125-120000")
    files.write(TEXT_3)
    files.save_state(state="restarting", stamp="20261125-120000", record=rec, from_level=2, to_level=3)
    u._save_point(main, {"id": "20261125-120000", "instance": "main", "created": 2.0, "version": "0.5.0", "schema": p1["schema"],
                         "backup": "bk-run", "images": u.record(main, "20261125-120000"), "setup": rec,
                         "earlier": [{k: v for k, v in p1.items() if k != "earlier"}]})
    backups = len(w.volume("main")["backups"])
    assert svc.run_setup_round() == "done"
    p = u.point(main)
    assert p["id"] == p1["id"] and p["version"] == "0.4.0" and p["setup"]["file"] == rec["file"] and "setup_run" not in p
    assert len(w.volume("main")["backups"]) == backups


def test_the_rollback_help_and_the_disk_doc_say_the_setup_file_goes_back_too():
    """Point 6."""
    cli = (SRC / "cli.py").read_text(encoding="utf-8")
    line = next(ln for ln in cli.splitlines() if 'add_parser("rollback"' in ln)
    assert "setup file" in line and "previous version" in line
    doc = " ".join((REPO / "docs" / "disk-growth.md").read_text(encoding="utf-8").split())
    assert "setup file (compose.yml)" in doc and "goes to the newest point, as before" not in doc


# ------------------------------------------------------------------------- card 2 review 2: points 4 and 7 on the updater side
@pytest.mark.parametrize("how", ["exit", "raise", "no stderr"])
def test_a_sign_in_volume_that_does_not_go_is_a_warning_next_to_the_removal(tmp_path, docker_rules, how):
    svc, w, m, swaps, _ = make(tmp_path, threaded=False)
    write_env(m.load("main").env, {"COMPOSE_PROFILES": "claude"})
    w.containers[("main", "claude-cli")] = {"image": "sha256:cli-claude", "running": True}

    def volume_rm(world, cmd):
        if cmd[:3] == ["docker", "volume", "rm"]:
            if how == "raise":
                raise OSError("docker went away")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=None if how == "no stderr" else "volume is in use")
        return None
    docker_rules.rules.append(volume_rm)
    svc.cli_start("claude", "remove-with-login")
    last = svc.load()["cli_last_remove"]["claude"]
    assert last["ok"] is True and last["login_removed"] is False
    assert (last["warning"] or "").startswith("could not remove volume main_claude-home")
    assert ("main", "claude-cli") not in w.containers


def test_the_copies_text_names_only_the_main_copy():
    from assistant.cli_images import _copies_text
    assert _copies_text(["main"]) == "the main copy"
    assert _copies_text(["alice"]) == "another copy"
    assert _copies_text(["main", "alice"]) == "the main copy and another copy"
    assert _copies_text(["main", "alice", "bob"]) == "the main copy and other copies"


def test_a_failed_download_says_its_reason_without_the_exception_name(tmp_path):
    holder = []
    svc, w, m, swaps, _ = make(tmp_path, threaded=False, popen=sidecar_popen(holder, build_rc=1))
    holder.append(w)
    w.images.pop("assistant-cli-claude:local", None)
    svc.cli_start("claude", "download")
    cur = svc.cli_status()["claude"]
    assert cur["state"] == "failed"
    assert cur["error"] == "building the claude container failed (exit 1)"      # no "UpdateError: " in front
# ------------------------------------------------------------------------- rollback follow-ups (card p-rollback-followups)
def old_main_chain(svc, w, m):
    """The chain the never-released first catch-up code wrote: P2 (the running images + the setup record, id == the record's stamp)
    over P1 (the release before, no record). compose.yml is the level-3 file; the level-2 file is the record's backup."""
    main = m.load("main")
    u = svc.updater(m)
    p1 = u.point(main)
    files = sf.SetupFiles(tmp_root(m))
    rec = files.backup("20261125-120000")
    files.write(TEXT_3)
    files.save_state(state="done", stamp="20261125-120000", record=rec)
    p2 = {"id": "20261125-120000", "instance": "main", "created": 2.0, "version": "0.5.0", "schema": p1["schema"], "backup": None,
          "images": u.record(main, "20261125-120000"), "setup": rec, "earlier": [{k: v for k, v in p1.items() if k != "earlier"}]}
    u._save_point(main, p2)
    return u, main, p1, p2


def tmp_root(m):
    return m.root


def test_after_a_rollback_on_an_old_main_chain_the_offer_is_the_point_in_use_not_the_version_just_left(tmp_path):
    """Follow-up 1: held at P1 after the rollback, the offer is P1 (in use), never P2 (the newer version the copy just left)."""
    svc, w, m = make_after_old_updater(tmp_path)
    u, main, p1, p2 = old_main_chain(svc, w, m)
    svc.start("rollback")
    assert job(svc)["state"] == "done" and w.containers[("main", "server")]["image"] == "sha256:old-server"
    assert [p["id"] for p in u.targets(main)] == [p1["id"]]
    assert svc.status()["rollback"]["version"] == "0.4.0"
    svc.start("rollback")                                                   # a second press stays where it is
    assert job(svc)["to"] == "0.4.0" and w.containers[("main", "server")]["image"] == "sha256:old-server"
    assert (tmp_path / "compose.yml").read_text() == TEXT_2


def count_image_lookups(monkeypatch):
    calls = []
    for name in ("container_image", "image_id"):
        real = getattr(Updater, name)

        def wrapped(self, *a, _real=real, _name=name, **kw):
            calls.append(_name)
            return _real(self, *a, **kw)
        monkeypatch.setattr(Updater, name, wrapped)
    return calls


def test_the_status_after_a_catch_up_makes_no_extra_docker_calls_for_the_rollback_offer(tmp_path, monkeypatch):
    """Follow-up 2: the point a catch-up keeps is the release before; telling the offer needs no look at the running images."""
    svc, w, m = make_after_old_updater(tmp_path)
    calls = count_image_lookups(monkeypatch)
    svc.status()
    before = len(calls)
    assert svc.run_setup_round() == "done"
    calls.clear()
    assert svc.status()["rollback"]["version"] == "0.4.0"
    assert len(calls) == before


def test_a_catch_up_cut_inside_its_own_failure_rollback_resumes(tmp_path, monkeypatch):
    """Follow-up 3: the run's own pin (its own point's images) left by a cut is not an owner's hold: the resume goes on."""
    import assistant.updates as upd
    svc, w, m, swaps, current = make_setup(tmp_path)
    w.stuck.add("server")                                                   # never healthy: the run goes back to its own point
    real = upd.remove_env

    def cut(env, names):
        if list(names) == list(IMAGE_VARS):
            raise Cut()
        return real(env, names)
    monkeypatch.setattr(upd, "remove_env", cut)
    with pytest.raises(Cut):
        svc.run_setup_round()
    main = m.load("main")
    assert read_env(main.env, "KELO_IMAGE") and sf.SetupFiles(tmp_path).state()["state"] == "restarting"
    monkeypatch.setattr(upd, "remove_env", real)
    w.stuck.discard("server")
    for c in w.containers.values():
        c["running"] = True
    svc._patch_job(state="failed")                                         # what status() says after the updater restarts
    assert svc.run_setup_round() == "done"
    assert sf.SetupFiles(tmp_path).state()["state"] == "done" and read_env(m.load("main").env, "KELO_IMAGE") == ""


def test_a_pin_of_the_owner_still_stops_a_cut_catch_up(tmp_path):
    """Follow-up 3, the other side: a pin to any other point (the owner went back) keeps the cut run waiting."""
    svc, w, m = make_after_old_updater(tmp_path)
    main = m.load("main")
    u = svc.updater(m)
    p1 = u.point(main)
    files = sf.SetupFiles(tmp_path)
    rec = files.backup("20261125-120000")
    files.write(TEXT_3)
    files.save_state(state="restarting", stamp="20261125-120000", record=rec)
    write_env(main.env, {"KELO_IMAGE": p1["images"]["KELO_IMAGE"]["tag"]})
    assert svc.run_setup_round() == "not_needed" and files.state()["state"] == "restarting"

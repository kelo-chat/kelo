"""Build/start/stop one copy's Claude or agy sidecar. Used inside the updater and from `kelo instance cli`."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .cli import ensure_runner_token, read_env, write_env
from .instances import IMAGE_VARS, MAIN, Instance, Instances
from .updates import CLI_VAR, FreeWatch, UpdateError, Updater


class CliCancelled(Exception):
    """Raised when a CLI step is stopped by a cancel while it runs."""


class LookupFailed(UpdateError):
    """A docker lookup that did not answer: docker failed, or its answer could not be read. It means "unknown", never "no": a step
    that needs the answer stops before it changes anything; after a change, the safe side is kept (see the revision of review 4)."""


def _tail(r: Any) -> str:
    return Updater._tail(r)


def stop_step(proc: Any) -> None:
    """Ends a docker step and everything it started: its whole process group (`_run` starts each step in its own session).
    The updater image cannot import hosting/processes.py (stop_group), so this is its POSIX part, kept here on purpose.
    A process that is already gone is not an error."""
    try:
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (ProcessLookupError, PermissionError):
        pass


TOKEN_TEMPLATE = ('{{range .Config.Env}}{{if and (eq (index (split . "=") 0) "CLI_RUNNER_TOKEN") (ne . "CLI_RUNNER_TOKEN=")}}set{{end}}{{end}}')


def clear_cli_record(folder: Path, cli: str) -> None:
    """A successful terminal download or remove of the main copy's CLI: the updater's record of that CLI (its job, its late cancel,
    its last removal) is dropped, so an old failed job never hides a copy that is ready. instances/.updater/state.json, written
    atomically with mode 0600. Called while the terminal holds UpdateLock, which every updater CLI job also holds."""
    path = folder / ".updater" / "state.json"
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    jobs = (data.get("cli_jobs") or {}).get(MAIN)
    if isinstance(jobs, dict):
        jobs.pop(cli, None)
    for key in ("cli_late_cancel", "cli_last_remove"):
        if isinstance(data.get(key), dict):
            data[key].pop(cli, None)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".state-")
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _reader_thread(proc: Any, log: Callable[[str], None] | None) -> threading.Thread:
    """Reads a step's output line by line into `log` (a daemon thread; the step's exit code does not wait for it)."""
    def reader() -> None:
        try:
            for line in proc.stdout:
                if line and log is not None:
                    log(line.rstrip("\r\n"))
        except Exception:
            pass
    th = threading.Thread(target=reader, daemon=True)
    th.start()
    return th


def _join_output(th: threading.Thread, limit: float | None) -> None:
    """A grandchild that keeps the output open must not hold the job: the step's exit code is already known."""
    th.join(timeout=limit)


def _wait_out(proc: Any) -> None:
    """Waits until the step has ended, whatever is raised meanwhile (a Ctrl-C waits for the child, as the brief says)."""
    while True:
        try:
            proc.wait()
            return
        except BaseException:
            continue


class CliImages:
    """Build/start/stop one copy's Claude or agy sidecar. Used only inside the updater (the only container with the Docker socket)."""

    def __init__(self, m: Instances, u: Updater, *, popen: Any = None, wait_limit: float | None = None):
        self.m = m
        self.u = u
        self.popen = popen or getattr(m, "popen", None) or subprocess.Popen
        self.wait_limit = wait_limit          # how long a step's output may stay open after it ended (callers: HEARTBEAT)

    def state(self, inst: Instance, cli: str) -> dict[str, bool]:
        """{"profile": bool, "image": bool, "running": bool}"""
        return {
            "profile": self.profile_on(inst, cli),
            "image": self.image_present(self.tag(inst, cli)),
            "running": f"{cli}-cli" in self.services_running(inst),
        }

    def profile_on(self, inst: Instance, cli: str) -> bool:
        return cli in [p.strip() for p in read_env(inst.env, "COMPOSE_PROFILES").split(",") if p.strip()]

    def tag(self, inst: Instance, cli: str) -> str:
        var_name = CLI_VAR[cli]
        return self.m.image_env(inst).get(var_name) or self.m.shared_image(var_name)

    def image_present(self, tag: str) -> bool:
        """Whether this computer has the image. `docker image ls` answers an empty list (exit 0) for a missing image and fails only
        when docker does: that failure raises LookupFailed (never read as "missing")."""
        r = self.u._run(["docker", "image", "ls", "-q", "--filter", f"reference={tag}"])
        if r.returncode != 0:
            raise LookupFailed(f"could not read whether this computer has the image {tag}: {_tail(r)}")
        return bool((r.stdout or "").strip())

    def services_running(self, inst: Instance) -> list[str]:
        """The services of this copy that run now (the same call as Instances.running). A failed call raises LookupFailed (never read
        as "nothing runs")."""
        r = self.m.run(self.m.compose(inst, "ps", "--status", "running", "--services"), cwd=self.m.root, capture_output=True, text=True)
        if r.returncode != 0:
            raise LookupFailed(f"could not read which containers of {inst.name} run: {_tail(r)}")
        return [s for s in (r.stdout or "").split() if s]

    def server_has_token(self, inst: Instance) -> bool | None:
        """Whether the RUNNING server of this copy has CLI_RUNNER_TOKEN (its env, not the env file); None only when compose answered
        that no server container runs. A failed or unreadable lookup raises LookupFailed. The template prints only `set` or nothing."""
        r = self.m.run(self.m.compose(inst, "ps", "-q", "server"), cwd=self.m.root, capture_output=True, text=True,
                       env=self.m.compose_env(inst))
        if r.returncode != 0:
            raise LookupFailed(f"could not read whether the Kelo server of {inst.name} runs: {_tail(r)}")
        cid = next(iter((r.stdout or "").split()), "")
        if not cid:
            return None
        r = self.u._run(["docker", "inspect", "-f", TOKEN_TEMPLATE, cid])
        out = (r.stdout or "").strip()
        if r.returncode != 0 or out not in ("", "set"):
            raise LookupFailed(f"could not read whether the Kelo server of {inst.name} has its runner token: {_tail(r)}")
        return out == "set"

    def restart_needed(self, inst: Instance) -> bool:
        """True when a start of a sidecar restarts this copy's running server, which has no CLI_RUNNER_TOKEN. A stopped server is
        not restarted: it reads the env file when it starts. GET /cli, the terminal's question and turn_on all use this rule.
        Raises LookupFailed when it cannot be read (GET /cli then says restart: true, the terminal stops)."""
        return self.server_has_token(inst) is False

    def refuse(self, inst: Instance) -> str | None:
        """'review' | 'site_only' | None (env ASSISTANT_REVIEW_MODE / inst.site_only)"""
        if read_env(inst.env, "ASSISTANT_REVIEW_MODE") == "1":
            return "review"
        if inst.site_only or read_env(inst.env, "ASSISTANT_SITE_ONLY") == "1":
            return "site_only"
        return None

    def need(self, inst: Instance, cli: str) -> tuple[int, int | None]:
        """(u.build_need([inst], [cli])[0], u._free([inst]))"""
        need_bytes = self.u.build_need([inst], [cli])[0]
        free_bytes = self.u._free([inst])
        if free_bytes is None:            # unknown free space is not room: the update's disk check reads it as 0 too (updates.py)
            raise LookupFailed(f"could not read the free space on the Docker disk of {inst.name}")
        return (need_bytes, free_bytes)

    def _run(
        self,
        cmd: list[str],
        *,
        cwd: Any,
        env: Any,
        cancelled: threading.Event,
        what: str,
        log: Callable[[str], None] | None = None,
        procs: dict[str, Any] | None = None,
        key: str | None = None,
    ) -> int:
        """Runs one docker step in its own process group, its output given line by line to `log`, and returns its exit code.
        `procs[key]` holds the running process so the app's cancel can stop it (stop_step). A step that ended by a signal while
        a cancel was set raises CliCancelled; a step that ended by itself returns its code whatever the cancel flag says.
        Ctrl-C while waiting ends the step before the error goes on, so the caller releases its lock only after that."""
        if cancelled.is_set():
            raise CliCancelled(f"{what} was cancelled")
        proc = self.popen(
            cmd,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        try:
            if procs is not None and key is not None:
                procs[key] = proc
            if cancelled.is_set():                 # a cancel that came before the step was registered
                stop_step(proc)

            th = _reader_thread(proc, log)
            try:
                rc = proc.wait()
            except BaseException:                  # Ctrl-C in the terminal: the child ends before anything is released
                stop_step(proc)
                proc.wait()
                raise
            _join_output(th, self.wait_limit)
        finally:
            if procs is not None and key is not None:
                procs.pop(key, None)
        if rc < 0 and cancelled.is_set():         # ended by the signal that stop_step sends: that was the cancel
            raise CliCancelled(f"{what} was cancelled")
        return rc

    def _run_to_end(self, cmd: list[str], *, cwd: Any, env: Any, what: str, log: Callable[[str], None] | None = None) -> int:
        """Runs a step that is never cut: no cancel reaches it (it is not registered for the app's cancel, and it has its own
        session, so Ctrl-C does not reach it either). Ctrl-C in the terminal still waits for it to end before the error goes on."""
        proc = self.popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
        th = _reader_thread(proc, log)
        try:
            rc = proc.wait()
        except BaseException:
            _wait_out(proc)
            raise
        _join_output(th, self.wait_limit)
        return rc

    def build(
        self,
        cli: str,
        log: Callable[[str], None],
        cancelled: threading.Event,
        inst: Instance | None = None,
        procs: dict[str, Any] | None = None,
    ) -> None:
        inst = inst or self.m.load(MAIN)
        tag = self.m.shared_image(CLI_VAR[cli])
        watch = FreeWatch(lambda: self.u._free_live(inst), self.u.free_every)
        cmd = ["docker", "compose", "-f", str(self.m.root / "compose.yml"), "--profile", cli, "build", f"{cli}-cli"]
        env = {**os.environ, **{v: self.m.shared_image(v) for v in IMAGE_VARS}}
        try:
            with watch:
                rc = self._run(
                    cmd, cwd=self.m.root, env=env, cancelled=cancelled, what=f"build of {cli}", log=log, procs=procs, key=cli
                )
                if rc != 0:
                    raise UpdateError(f"building the {cli} container failed (exit {rc})")
        finally:
            self.u._save_peak([tag], watch.used)

    def turn_on(
        self,
        inst: Instance,
        cli: str,
        *,
        cancelled: threading.Event | None = None,
        procs: dict[str, Any] | None = None,
        log: Callable[[str], None] | None = None,
        step: Callable[[str], None] | None = None,
    ) -> None:
        """Starts the sidecar in two steps. Step A (only when the running server has no CLI_RUNNER_TOKEN): the token is made if the
        env file has none, and the server is recreated; it is never cut, and a cancel during it is honoured after it. Step B: the
        sidecar, `compose up --wait` (its healthcheck), cancellable. The profile is written only when B ends well; a B that fails
        or is cancelled is undone (its container removed) unless a container was already there, which is then left as it was."""
        cancelled = cancelled or threading.Event()
        # every lookup first, then the changes: a lookup that fails (LookupFailed) stops the start before anything is changed
        has = self.server_has_token(inst)
        if has is None:
            raise UpdateError(f"the Kelo server of {inst.name} is not running: start the copy (kelo instance start {inst.name}), "
                              "then download again; nothing was changed")
        existed = bool(self._container_ids(inst, cli))
        if cancelled.is_set():                 # a cancel pressed during the lookups: nothing was written or restarted yet
            raise CliCancelled(f"start of {cli} was cancelled")
        if has is False:
            if step is not None:
                step("restarting")
            ensure_runner_token(inst.env)
            rc_server = self._run_to_end(
                self.m.compose(inst, "up", "-d", "--no-deps", "--no-build", "--wait", "server"),
                cwd=self.m.root, env=self.m.compose_env(inst), what="restart of the server", log=log,
            )
            if rc_server != 0:
                raise UpdateError(f"the Kelo server did not come back after its restart (exit {rc_server}); start it on the server "
                                  f"computer: kelo instance start {inst.name}")
        if cancelled.is_set():
            raise CliCancelled(f"start of {cli} was cancelled")

        if step is not None:
            step("starting")
        cmd = self.m.compose(inst, "--profile", cli, "up", "-d", "--no-deps", "--no-build", "--wait", f"{cli}-cli")
        try:
            rc = self._run(
                cmd, cwd=self.m.root, env=self.m.compose_env(inst), cancelled=cancelled, what=f"start of {cli}", log=log,
                procs=procs, key=cli,
            )
        except BaseException:                  # cancelled, or Ctrl-C in the terminal: the start is undone before the error goes on
            if not existed:
                self._undo_quietly(inst, cli, log=log)
            raise
        if rc != 0:
            if not existed:
                self._undo_quietly(inst, cli, log=log)
            left = (f"; the {cli} container was already there before this download, so it was not removed (this start may have "
                    "started or replaced it)") if existed else ""
            raise UpdateError(f"starting the {cli} container failed (exit {rc}){left}")
        profiles = [p.strip() for p in read_env(inst.env, "COMPOSE_PROFILES").split(",") if p.strip()]
        if cli not in profiles:
            profiles.append(cli)
        write_env(inst.env, {"COMPOSE_PROFILES": ",".join(profiles)})

    def _container_ids(self, inst: Instance, cli: str) -> list[str]:
        """The ids of this copy's sidecar containers, stopped ones included (the same call the remove uses). A failed call raises
        LookupFailed: an unknown is never read as "no container"."""
        r = self.m.run(self.m.compose(inst, "--profile", cli, "ps", "-a", "-q", f"{cli}-cli"), cwd=self.m.root,
                       env=self.m.compose_env(inst), capture_output=True, text=True, check=False)
        if r.returncode != 0:
            raise LookupFailed(f"could not read whether the {cli} container of {inst.name} is there: {_tail(r)}")
        return [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]

    def _undo_quietly(self, inst: Instance, cli: str, *, log: Callable[[str], None] | None) -> None:
        """The undo of a start never replaces the start's own outcome: a failing undo is a warning on the job's log."""
        try:
            self._undo_start(inst, cli, log=log)
        except Exception as e:
            if log is not None:
                log(f"warning: undo failed: {type(e).__name__}: {e}")

    def _undo_start(self, inst: Instance, cli: str, *, log: Callable[[str], None] | None = None) -> None:
        """Removes the sidecar's container after a start that did not end well (the profile is not written). It is never registered
        for the app's cancel (a second cancel must not end the undo); Ctrl-C in the terminal and `kelo updater off` still end it."""
        rc = self._run(
            self.m.compose(inst, "--profile", cli, "rm", "-s", "-f", f"{cli}-cli"), cwd=self.m.root, env=self.m.compose_env(inst),
            cancelled=threading.Event(), what=f"removal of the {cli} start", log=log,
        )
        if rc != 0:
            raise UpdateError(f"removing the {cli} container after the failed start failed (exit {rc})")

    def _find_home_volume(self, inst: Instance, cli: str) -> tuple[str | None, str | None]:
        """Returns (volume_name, warning_if_any). The sidecar's own /home/cli mount when its container exists; otherwise the
        volume of this copy's compose project, which compose itself names (for the main copy too). Exactly one match required."""
        cid = ""
        r_ps = self.m.run(
            self.m.compose(inst, "ps", "-a", "-q", f"{cli}-cli"),
            cwd=self.m.root,
            capture_output=True,
            text=True,
            env=self.m.compose_env(inst),
        )
        if r_ps.returncode != 0:
            raise LookupFailed(f"could not read whether the {cli} container of {inst.name} is there: {_tail(r_ps)}")
        lines = [ln.strip() for ln in (r_ps.stdout or "").splitlines() if ln.strip()]
        if lines:
            cid = lines[0]

        if cid:
            r_insp = self.u._run(
                ["docker", "inspect", "-f", '{{range .Mounts}}{{if eq .Destination "/home/cli"}}{{.Name}}{{end}}{{end}}', cid]
            )
            if r_insp.returncode != 0:
                raise LookupFailed(f"could not read the sign-in volume of the {cli} container of {inst.name}: {_tail(r_insp)}")
            vol_name = (r_insp.stdout or "").strip()
            if vol_name:
                return vol_name, None

        # compose names the project; its output has the copy's env values, so only the name is read and nothing is printed
        r_cfg = self.m.run(
            self.m.compose(inst, "config", "--format", "json"),
            cwd=self.m.root,
            capture_output=True,
            text=True,
            env=self.m.compose_env(inst),
        )
        project = ""
        if r_cfg.returncode == 0:
            try:
                name = json.loads(r_cfg.stdout or "").get("name")
                project = name if isinstance(name, str) else ""
            except (ValueError, AttributeError):
                project = ""
        if not project:                   # only the name may be shown: the output holds the copy's env values
            raise LookupFailed(f"could not read the compose project of {inst.name}")

        r_vols = self.u._run(
            [
                "docker",
                "volume",
                "ls",
                "-q",
                "--filter",
                f"label=com.docker.compose.volume={cli}-home",
                "--filter",
                f"label=com.docker.compose.project={project}",
            ]
        )
        if r_vols.returncode != 0:
            raise LookupFailed(f"could not list the sign-in volumes of project {project}: {_tail(r_vols)}")
        vols = [v.strip() for v in (r_vols.stdout or "").splitlines() if v.strip()]
        if len(vols) == 1:
            return vols[0], None
        if len(vols) == 0:
            return None, f"no volume found for {cli}-home on project {project}"
        return None, f"multiple volumes found for {cli}-home on project {project}"

    def remove(self, inst: Instance, cli: str, *, login: bool = False) -> dict[str, Any]:
        """Removes the sidecar. Each step's result is checked: a container that does not go keeps the profile and the volume, and
        raises. Then the login volume (login=True), the profile off, and the image untagged when no copy uses it. A failed untag is a
        warning, not a failure."""
        vol_name: str | None = None
        warnings: list[str] = []
        login_removed = False

        # every lookup before the first change: one that fails (LookupFailed) stops the remove with nothing changed
        if login:
            vol_name, warning = self._find_home_volume(inst, cli)
            if warning:
                warnings.append(warning)
        elif f"{cli}-cli" in self.services_running(inst):
            try:
                r_ex = self.m.run(
                    self.m.compose(inst, "exec", "-T", f"{cli}-cli", "rm", "-rf", "/home/cli/.kelo-cli"),
                    cwd=self.m.root,
                    env=self.m.compose_env(inst),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if r_ex.returncode != 0:
                    warnings.append(f"the in-app {cli} updates were not cleared: {_tail(r_ex)}")
            except Exception as e:
                warnings.append(f"the in-app {cli} updates were not cleared: {type(e).__name__}: {e}")

        rm = self.m.run(
            self.m.compose(inst, "--profile", cli, "rm", "-s", "-f", f"{cli}-cli"),
            cwd=self.m.root,
            env=self.m.compose_env(inst),
            capture_output=True,
            text=True,
            check=False,
        )
        if rm.returncode != 0:
            raise UpdateError(f"removing the {cli} container failed (exit {rm.returncode})")
        left = self.m.run(
            self.m.compose(inst, "--profile", cli, "ps", "-a", "-q", f"{cli}-cli"),
            cwd=self.m.root,
            env=self.m.compose_env(inst),
            capture_output=True,
            text=True,
            check=False,
        )
        if left.returncode != 0:
            raise LookupFailed(f"could not check that the {cli} container is gone: {_tail(left)}")
        if (left.stdout or "").strip():
            raise UpdateError(f"removing the {cli} container failed: it is still there")

        # the container is gone: from here on the removal has happened. A later step that fails is a warning next to it (never
        # remove_error, which says the removal did not happen), and the warning says what stays.
        if login and vol_name:
            try:
                r_rm = self.u._run(["docker", "volume", "rm", vol_name])
                if r_rm.returncode == 0:
                    login_removed = True
                else:
                    warnings.append(f"could not remove volume {vol_name}: {_tail(r_rm)}")
            except Exception as e:
                warnings.append(f"could not remove volume {vol_name}: {type(e).__name__}: {e}")

        try:
            profiles = [p.strip() for p in read_env(inst.env, "COMPOSE_PROFILES").split(",") if p.strip()]
            write_env(inst.env, {"COMPOSE_PROFILES": ",".join(p for p in profiles if p != cli)})
        except Exception as e:
            warnings.append(f"the {cli} container was removed, but its profile could not be turned off ({type(e).__name__}: "
                            f"{e}): it starts again with the copy")
            return {"login_removed": login_removed, "warning": "; ".join(warnings)}   # this copy still uses the image

        self._untag_unused(cli, warnings)
        return {"login_removed": login_removed, "warning": "; ".join(warnings) or None}

    def _untag_unused(self, cli: str, warnings: list[str]) -> None:
        """Untags the shared image when no copy has the CLI's profile. A copy (or the list of copies) that cannot be read may use it,
        so the image stays and a warning says so. Other people's copies are not named (owner rule O5 of the update's work list)."""
        try:
            copies = [MAIN, *self.m.names()]
        except Exception as e:
            warnings.append(f"the image stays: could not read the list of copies: {type(e).__name__}: {e}")
            return
        unread: list[str] = []
        for name in copies:
            try:
                copy_inst = self.m.load(name)
                if cli in [p.strip() for p in read_env(copy_inst.env, "COMPOSE_PROFILES").split(",") if p.strip()]:
                    return                                    # a copy uses it: it stays, nothing to say
            except Exception:
                unread.append(name)                           # unknown is not "does not use it": the image is kept
        if unread:
            warnings.append(f"the image stays: could not read the settings of {_copies_text(unread)}")
            return
        tag = self.m.shared_image(CLI_VAR[cli])
        try:
            r_rmi = self.u._run(["docker", "rmi", tag])
            if r_rmi.returncode != 0:
                warnings.append(f"the image stays: {Updater._tail(r_rmi)}")
        except Exception as e:
            warnings.append(f"the image stays: {type(e).__name__}: {e}")
        try:
            self.u.prune_untagged()
        except Exception:
            pass


def _copies_text(names: list[str]) -> str:
    """'the main copy', 'another copy', 'other copies', or 'the main copy and another copy' / '... and other copies':
    other people's copies are never named (owner rule O5)."""
    others = [n for n in names if n != MAIN]
    parts = (["the main copy"] if MAIN in names else []) + (["another copy"] if len(others) == 1 else ["other copies"] if others else [])
    return " and ".join(parts)

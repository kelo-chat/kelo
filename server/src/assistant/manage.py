"""`assistant instance|connect|phone ...`: run copies, open them to the outside, sign phones in. Run from the folder with compose.yml."""

from __future__ import annotations

import socket
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import connect, limits
from .cli import CLIS, ensure_runner_token, read_env, remove_env, write_env
from .instances import MAIN, Instance, InstanceError, Instances


def kelo_cmd() -> str:
    """The installer's `kelo` launcher, else `assistant`."""
    from .wizard import kelo_cmd as cmd
    return cmd()


def _who(inst: Any) -> str:
    return "the main copy" if inst.is_main else inst.name


def _closing(m: Instances, inst: Any, *, running: bool, paired: bool = False) -> None:
    """The last lines of `instance create`, in the system language, one command per indented line."""
    from .wizard import closing_lines, detect_lang
    m.out("")
    for line in closing_lines(detect_lang(), inst, running=running, paired=paired):
        m.out(line)


def _wanted(args: Any, base: dict[str, str | None] | None = None) -> dict[str, str | None]:
    """Limit options from --profile (if given) with any single options on the command line laid over it."""
    wanted = dict(base or {})
    for opt, v in limits.parse_options(args).items():
        if v is not None:
            wanted[opt] = v
    return wanted


def run_command(args: Any, manager: Instances | None = None, ask: Callable[[str], str] | None = None, ui: Any = None) -> int:
    """`ui` (the setup wizard's terminal look) is given only in a terminal: `instance create` then goes on to the phone step."""
    m = manager or Instances(Path.cwd())
    if manager is None:   # a copy that starts makes its Kelo address tunnel again when it was parked or lost (connect.kelo_refresh)
        m.on_start = lambda inst: connect.kelo_refresh(m, inst)
    interactive = ask is not None or sys.stdin.isatty()
    ask = ask or input
    try:
        if args.cmd in ("limits", "status") or (args.cmd == "instance" and args.icmd in ("start", "update", "list")):
            for n, size in limits.migrate_all(m):
                m.out(f"{n}: sizes moved to today's numbers for {size} (applies the next time it starts).")
        if args.cmd == "instance":
            _instance(m, args, ask if interactive else None, ui)
        elif args.cmd == "operator":
            from . import operator_link
            if args.ocmd == "link":
                operator_link.link(m, args.name, url=args.url, out=m.out)
            elif args.ocmd == "status":
                operator_link.status(m, out=m.out)
            else:
                operator_link.unlink(m, args.name, out=m.out)
        elif args.cmd == "connect":
            _connect(m, args)
        elif args.cmd == "limits":
            _limits(m, args, ask if interactive else None)
        elif args.cmd == "status":
            _status(m, args.instance)
        elif args.cmd == "phone" and getattr(args, "pcmd", "add") == "fingerprint":
            info = connect.e2e_info(m, m.load(args.instance))
            m.out(f"Server key fingerprint: {info['fingerprint']}")
            m.out("Compare it with My -> Devices in the app; scanning a new QR (assistant phone add) marks the key verified.")
        elif args.cmd == "keyguard":
            inst = m.load(args.instance)
            if args.kcmd == "enable":
                _keyguard_enable(m, inst, restart=not getattr(args, "no_restart", False))
            elif args.kcmd == "status":
                st = connect.keyguard_status(m, inst)
                where = "the phones" if st["mode"] == "phone" else "this server (master.key or ASSISTANT_SECRET_KEY)"
                m.out(f"Passwords, keys and cards: the key is held by {where}." + (" Locked: open Kelo on a phone that holds the key." if st["locked"] else ""))
                for p in st.get("phones") or []:
                    m.out(f"  phone #{p['device_id']} {p.get('name') or ''}".rstrip())
            else:
                code = args.code or (ask("Recovery code (24 characters): ") if interactive else "")
                connect.keyguard_recover(m, inst, code.strip())
                m.out("Unlocked. Add a phone again from the app (My -> Security) while it is unlocked.")
        elif args.cmd == "e2e":
            inst = m.load(args.instance)
            if not args.yes and (ask is None or not interactive or ask(
                    "Make a new end-to-end key? Every phone must pair again afterwards (assistant phone add). [y/N]: ").strip().lower()
                    not in ("y", "yes")):
                m.out("Nothing was changed. (Add --yes to do it without the question.)")
            else:
                info = connect.e2e_rotate(m, inst)
                m.out(f"New server key. Fingerprint: {info['fingerprint']}")
                m.out("Every phone must pair again: show a new QR with `assistant phone add`.")
        elif args.cmd == "phone" and getattr(args, "pcmd", "add") == "owner":
            m.out(OWNER_GONE_NOTE)
        elif args.cmd == "phone":
            inst = m.load(args.instance)
            link, qr = connect.phone_add(m, inst, address=args.url)   # `--owner` is an old option and is ignored
            if sys.stdout.isatty():                    # painted black on white: scans the same on dark and light terminals
                qr = connect.qr_text(link, color=True)
            if connect.local_only(args.url or inst.address):
                m.out("Note: this address only works on this computer or this network, not from a phone elsewhere. "
                      "Set up an outside address first (assistant connect ...).")
            m.out(qr.rstrip())
            m.out(f"Scan this with the phone's camera (or open the link on it). It works once and expires in 10 minutes:\n{link}")
            try:   # the key the QR carries, to compare later in the app (My -> Devices)
                m.out(f"Server key fingerprint: {connect.e2e_info(m, inst)['fingerprint']}")
            except connect.ConnectError:
                pass   # an older server without KE2E
    except (EOFError, KeyboardInterrupt):
        m.out("\nCancelled; nothing was changed.")
        return 1
    except InstanceError as e:
        m.out(f"error: {e}")
        return 1
    except subprocess.CalledProcessError as e:
        m.out(f"error: a docker command failed (exit {e.returncode}); see the output above")
        return 1
    return 0


OWNER_GONE_NOTE = ("There are no owner devices any more: every device signed in to this server has the same full rights "
                   "(Keyguard, operator settings, auto-pay and the rest). Nothing to grant or take back. "
                   "Sign a new phone in with: assistant phone add")


def _instance(m: Instances, args: Any, ask: Callable[[str], str] | None, ui: Any = None) -> None:
    c = args.icmd
    if c == "create":
        draft = Instance(args.name, m.env_path(args.name), 0, not args.no_browser, "")
        profile = getattr(args, "profile", None)
        wanted = _wanted(args, limits.wanted_for(profile, draft) if profile else None)
        if not wanted and ask is not None:                     # nothing said on the command line: ask, with the recommended size pre-selected
            wanted = limits.choose(m, draft, ask=ask, out=m.out)
        set_, clear, warn = limits.prepare(m, wanted)          # checked first, so a bad value leaves nothing half-made
        inst = m.create(args.name, browser=not args.no_browser, domain=args.domain)
        limits.save(inst, set_, clear)
        for w in warn:
            m.out(f"warning: {w}")
        m.out(f"Created {inst.name} (port {inst.server_port}).")
        paired = False
        if not args.no_start:
            m.start(inst.name)
            if ui is not None:                                 # a terminal: the same phone step as `assistant setup`
                from .wizard import phone_step
                m.out("")
                try:
                    paired = phone_step(ui, m, inst.name, suggestion=inst.name)
                except (KeyboardInterrupt, EOFError):          # the copy is made and running; only the phone part is skipped
                    m.out("")
                inst = m.load(inst.name)
        _closing(m, inst, running=not args.no_start, paired=paired)
    elif c == "start":
        inst = m.start(args.name)
        m.out(f"{inst.name} is up at {inst.local_url}" + (f" and at {inst.connect_url}" if inst.connect_url else ""))
    elif c == "stop":
        m.stop(args.name)
        m.out(f"{args.name} stopped (data kept). Start again with: {kelo_cmd()} instance start {args.name}")
    elif c == "token":
        m.out(m.token(args.name))
    elif c == "delete":
        if args.name == MAIN:
            m.delete(args.name)                    # explains how the main copy goes instead
        inst = m.load(args.name)
        what = [f"its containers, every chat, key, file and phone sign-in, and its settings folder {m.dir / inst.name}"]
        if inst.connect_mode == "kelo" and inst.connect_url:
            what.append(f"its address {inst.connect_url} is given back")
        m.out(f"This deletes {inst.name} for good: " + "; ".join(what) + ".")
        if not args.yes:
            if ask is None:
                raise InstanceError("deleting asks for confirmation, so it needs a terminal. Add --yes to delete without asking.")
            if ask(f"Type {inst.name} to delete it (anything else keeps it): ").strip() != inst.name:
                raise InstanceError(f"not deleted; {inst.name} is unchanged")
        for note in connect.disconnect(m, inst):   # stop publishing it (and give a Kelo name back) before it goes away
            m.out(note)
        m.delete(inst.name)
        m.out(f"{inst.name} is deleted.")
    elif c == "remove":                            # the old command: says what to use instead and changes nothing
        name = args.name or "<name>"
        raise InstanceError(f"`instance remove` is gone, so nothing was changed. Use `{kelo_cmd()} instance stop {name}` "
                            f"(stops it; its data stays) or `{kelo_cmd()} instance delete {name}` (deletes it completely).")
    elif c == "site-only":
        running = bool(m.running(args.name))
        inst = m.set_site_only(args.name, args.state == "on")
        if running and ask is not None and ask("Restart it now? [y/N]: ").strip().lower() in ("y", "yes"):
            m.start(args.name)
            m.out(f"{inst.name} restarted.")
        elif running:
            m.out(f"Restart it to apply: {kelo_cmd()} instance start {args.name}")
    elif c == "cli":
        _instance_cli(m, args, ask)
    elif c == "list":
        rows = [m.load(MAIN)] if m.env_path(MAIN).is_file() else []
        rows += [m.load(n) for n in m.names()]
        for inst in rows:
            state = "running" if m.running(inst.name) else "stopped"
            via = f"  via {inst.connect_mode}: {inst.connect_url}" if inst.connect_mode else ""
            kind = "site only" if inst.site_only else "browser" if inst.browser else "no browser"
            m.out(f"{inst.name:20} {state:8} {inst.local_url}  {kind}{via}")
        if len(rows) <= 1:
            m.out("Make another copy: assistant instance create <name>")
    elif c == "update":                            # normally routed to updates.run_command by cli.main (exit code, lock)
        from .updates import Updater
        if Updater(m).update(m.names(), build=not getattr(args, "no_build", False)) != 0:
            raise InstanceError("the update did not finish; see the messages above")
    elif c == "routes":
        m.out(m.routes(args.domain, args.format).rstrip())


def _cli_last_seconds(m: Instances, cli: str) -> float:
    """The last measured build time of this CLI (instances/.updater/state.json, written by the updater); 0.0 when there is none."""
    import json
    try:
        seconds = json.loads((m.dir / ".updater" / "state.json").read_text()).get("cli_measured", {}).get(cli, {}).get("seconds")
    except (OSError, ValueError, AttributeError):
        return 0.0
    return float(seconds) if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) else 0.0


def _instance_cli(m: Instances, args: Any, ask: Callable[[str], str] | None) -> None:
    from .cli_images import CliImages, clear_cli_record
    from .updater_service import HEARTBEAT
    from .updates import UpdateError, UpdateLock, Updater, _size

    inst = m.load(args.name)
    u = Updater(m)
    images = CliImages(m, u, wait_limit=HEARTBEAT)

    reason = images.refuse(inst)
    if reason:
        raise InstanceError(f"cannot manage subscription CLIs for {inst.name} ({reason})")

    lock = UpdateLock(m, host=socket.gethostname())
    lock.acquire()
    try:
        if args.action == "download":
            # every lookup raises LookupFailed when docker cannot answer: nothing is changed then
            cur_state = images.state(inst, args.cli)
            is_running = "server" in images.services_running(inst)   # the copy runs when its server runs
            if cur_state["profile"] and cur_state["image"]:
                if is_running and cur_state["running"]:
                    m.out(f"{args.cli} is already downloaded and running for {inst.name}.")
                    _clear_record(m, inst, args.cli)
                    return
                elif not is_running:
                    m.out(f"{args.cli} is already downloaded for {inst.name}.")
                    _clear_record(m, inst, args.cli)
                    return

            if is_running and images.restart_needed(inst):
                # the first start restarts this copy's server: its work is listed and asked about, as an update's restart is
                from .update_gate import WorkGate
                gate = WorkGate(u, yes=args.yes, ask=ask, what="download")
                if not gate.ask_once([inst], _cli_last_seconds(m, args.cli)):
                    raise InstanceError("not downloaded; nothing was changed")

            if not cur_state["image"]:
                need, free = images.need(inst, args.cli)
                if free is not None and free < need:
                    raise InstanceError(f"not enough free disk: {_size(need)} needed, {_size(free)} free")
                m.out(f"Building {args.cli} sidecar image...")
                images.build(args.cli, log=m.out, cancelled=threading.Event(), inst=inst)

            if is_running:
                m.out(f"Starting {args.cli} sidecar for {inst.name}...")
                images.turn_on(inst, args.cli, log=m.out)
                m.out(f"{args.cli} sidecar started for {inst.name}.")
            else:
                ensure_runner_token(inst.env)       # the server and the sidecar both read it when the copy starts
                existing = [p.strip() for p in read_env(inst.env, "COMPOSE_PROFILES").split(",") if p.strip()]
                if args.cli not in existing:
                    existing.append(args.cli)
                write_env(inst.env, {"COMPOSE_PROFILES": ",".join(existing)})
                m.out(f"It starts with the copy: {kelo_cmd()} instance start {inst.name}")
            _clear_record(m, inst, args.cli)

        elif args.action == "remove":
            with_login = bool(getattr(args, "with_login", False))
            if not getattr(args, "yes", False):
                if ask is None:
                    raise InstanceError("removing asks for confirmation, so it needs a terminal. Add --yes to remove without asking.")
                m.out("A chat that is using it stops; if it is the copy's main model, choose another model in the app.")
                prompt = (
                    f"Delete {args.cli} from {args.name}? Its sign-in is deleted too. [y/N]: "
                    if with_login
                    else f"Delete {args.cli} from {args.name}? Its sign-in stays. [y/N]: "
                )
                ans = ask(prompt).strip().lower()
                if ans not in ("y", "yes"):
                    m.out("Cancelled.")
                    return
            else:
                m.out("A chat that is using it stops; if it is the copy's main model, choose another model in the app.")

            res = images.remove(inst, args.cli, login=with_login)
            if res.get("warning"):
                m.out(f"Warning: {res['warning']}")
            m.out(f"{args.cli} removed from {args.name}.")
            _clear_record(m, inst, args.cli)
    except UpdateError as e:          # a failed step or a docker lookup that could not be read (LookupFailed): said, not a traceback
        raise InstanceError(str(e)) from e
    finally:
        lock.release()


def _clear_record(m: Instances, inst: Instance, cli: str) -> None:
    """A successful terminal download or remove of the main copy: the updater's record of this CLI goes (only the main copy has one)."""
    from .cli_images import clear_cli_record
    if inst.name == MAIN:
        clear_cli_record(m.dir, cli)


def _status_lines(m: Instances, inst: Any, check: bool) -> list[str]:
    st = connect.status(m, inst, check=check)
    if not st["mode"]:
        return [f"{_who(inst)}: {st['method']}"]
    line = f"{_who(inst)}: {st['mode']} -> {st['host']}"
    if st["host"] != st["address"]:
        line += f"  ({st['address']})"
    return [line + f"  [{st['method']}]", f"  health: {st['health']}"] if check else [line + f"  [{st['method']}]"]


def _duckdns_token(args: Any) -> str | None:
    """Only when asked for with --duckdns: from $DUCKDNS_TOKEN, else typed without being shown. Never printed."""
    if not getattr(args, "duckdns", False):
        return None
    import getpass
    import os

    token = os.environ.get("DUCKDNS_TOKEN", "").strip()
    if not token:
        if not sys.stdin.isatty():
            raise InstanceError("--duckdns needs the token: set DUCKDNS_TOKEN in the environment, or run this in a terminal to type it")
        token = getpass.getpass("DuckDNS token (not shown): ").strip()
    return token or None


def _connect(m: Instances, args: Any) -> None:
    mode = args.mode
    if mode == "status" and not args.instance:
        rows = ([m.load(MAIN)] if m.env_path(MAIN).is_file() else []) + [m.load(n) for n in m.names()]
        if not rows:
            m.load(MAIN)                                   # explains that there is no .env here
        for inst in rows:
            for line in _status_lines(m, inst, not getattr(args, "no_check", False)):
                m.out(line)
        return
    inst = m.load(args.instance)
    flag = "" if inst.is_main else f" --instance {inst.name}"
    if mode == "status":
        for line in _status_lines(m, inst, not getattr(args, "no_check", False)):
            m.out(line)
        return
    if mode == "off":
        if not inst.connect_mode:
            m.out("Nothing to turn off.")
            return
        for note in connect.disconnect(m, inst):
            m.out(note)
        if m.running(inst.name):
            m.start(inst.name, build_if_missing=False)     # drops the tunnel / Caddy / LAN binding and the public address
        m.out(f"{_who(inst)} is no longer open to the outside.")
        return
    if mode == "tailscale" and getattr(args, "public", False):
        mode = "funnel"
    if mode == "domain":
        mode = "direct" if args.direct else "proxy"
    if inst.connect_mode and inst.connect_mode != mode:   # one way at a time: undo the old one first
        m.out(f"Turning off {connect.MODES.get(inst.connect_mode, inst.connect_mode)} ({inst.connect_url}) first.")
        for note in connect.disconnect(m, inst):
            m.out(note)
        inst = m.load(inst.name)
    restart = True
    extra: list[str] = []
    if mode == "tailscale":
        url = connect.tailscale_connect(m, inst, https_port=args.https_port, force=args.force)
        restart = False
    elif mode == "funnel":
        url = connect.funnel_connect(m, inst, https_port=getattr(args, "https_port", None))
    elif mode == "kelo":
        url = connect.kelo_connect(m, inst, getattr(args, "name", None), broker=getattr(args, "broker", None))
        extra.append("Traffic to this address passes through Cloudflare (https ends there). For end-to-end encryption use "
                     "Tailscale Funnel or your own domain instead.")
    elif mode == "cloudflare":
        url = connect.cloudflare_connect(m, inst, args.domain, hostname=args.hostname)
    elif mode == "direct":
        url, extra = connect.domain_direct(m, inst, args.host, check_dns=not args.skip_dns_check, duckdns_token=_duckdns_token(args))
    else:
        url, settings, extra = connect.domain_proxy(m, inst, args.host, bind=args.bind or "0.0.0.0", duckdns_token=_duckdns_token(args))
        m.out(settings)
    if restart:
        m.start(inst.name, build_if_missing=False)     # starts the tunnel / Caddy and gives the server its public address
    m.out(f"{_who(inst)} is open at {url}")
    for line in extra:
        m.out(line)
    if mode == "tailscale":
        m.out("Your phone needs the Tailscale app signed in to the same account to open it.")
    m.out("")
    m.out("Check it:")
    m.out(f"    assistant connect status{flag}")
    m.out("Connect a phone (shows a QR code):")
    m.out(f"    assistant phone add{flag}")


def _limits(m: Instances, args: Any, ask: Callable[[str], str] | None) -> None:
    if getattr(args, "choose", False):
        if ask is None:
            raise InstanceError("--choose asks questions, so it needs a terminal. Use --profile or the single options instead.")
        wanted = limits.choose(m, m.load(args.instance), ask=ask, out=m.out)
    else:
        profile = getattr(args, "profile", None)
        wanted = _wanted(args, limits.wanted_for(profile, m.load(args.instance)) if profile else None)
    if not any(v is not None for v in wanted.values()):
        for line in limits.report(m, only=args.instance):
            m.out(line)
        return
    inst = m.load(args.instance)
    set_, clear, warn = limits.prepare(m, wanted)
    limits.save(inst, set_, clear)
    for w in warn:
        m.out(f"warning: {w}")
    cap = limits.capacity(m)
    m.out(f"{_who(inst)}: " + ", ".join(f"{limits.OPTIONS[o][2]} {limits.shown(inst, o, cap)}" for o, v in wanted.items() if v is not None)
          + f"  [{limits.PROFILE_LABEL[limits.current_profile(inst)]}]")
    if args.no_apply or not m.running(inst.name):
        m.out("Saved. It applies the next time this copy is started.")
    else:
        m.start(inst.name, build_if_missing=False)
        m.out("Applied (containers that changed were restarted; the data is kept).")


KEYGUARD_PHONE_STEP = ("Now turn it on from your phone: open Kelo on your phone, My -> Security -> Keyguard. The phone keeps the key "
                       "of your passwords, keys and cards; write down the recovery code it shows.")


def _keyguard_enable(m: Instances, inst: Any, *, restart: bool = True) -> None:
    """`assistant keyguard enable`: Keyguard cannot start while the master key sits in .env (ASSISTANT_SECRET_KEY). This moves it
    out safely: the running server first writes the same key into its master.key, .env is backed up (0600), the line is removed and
    the server restarted; then the phone takes over (enrollment from the app). The key is never printed."""
    if not read_env(inst.env, "ASSISTANT_SECRET_KEY"):
        m.out("The master key is not in .env: nothing to move.")
        m.out(KEYGUARD_PHONE_STEP)
        return
    if not m.running(inst.name):
        raise InstanceError(f"{_who(inst)} is not running: start it first, so it can keep its key in master.key before the key "
                            "leaves .env. Nothing was changed.")
    connect.keyguard_prepare(m, inst)
    import shutil
    import time as _time
    backup = inst.env.with_name(f"{inst.env.name}.bak-keyguard-{int(_time.time())}")
    shutil.copyfile(inst.env, backup)
    backup.chmod(0o600)
    remove_env(inst.env, ["ASSISTANT_SECRET_KEY"])
    m.out(f"Moved the master key out of {inst.env} into the server's master.key (a copy of the old file: {backup}).")
    m.out(f"Delete {backup} once Keyguard is on: it still holds the old key.")
    if restart:
        m.run(m.compose(inst, "up", "-d", "--no-deps", "--no-build", "server"), cwd=m.root, check=True)
        m.out("Restarted the server container to apply it (chats and data are kept).")
    else:
        m.out("It applies the next time this copy is started.")
    m.out(KEYGUARD_PHONE_STEP)


def _status(m: Instances, name: str | None) -> None:
    """`assistant status`: each copy, whether it runs, its address, and its optional settings."""
    if name:
        rows = [m.load(name)]
    else:
        rows = ([m.load(MAIN)] if m.env_path(MAIN).is_file() else []) + [m.load(n) for n in m.names()]
        if not rows:
            m.load(MAIN)                                   # explains that there is no .env here
    for inst in rows:
        state = "running" if m.running(inst.name) else "stopped"
        if inst.is_main and read_env(inst.env, "KELO_OPERATOR_SITE_URL"):
            m.out(f"operator site: {read_env(inst.env, 'KELO_OPERATOR_SITE_URL')} linked")
        m.out(f"{inst.name}: {state}  {inst.address}" + (f"  (via {inst.connect_mode})" if inst.connect_mode else "")
              + ("  (site only: kelo.chat and the operator's services)" if inst.site_only else ""))
        downloaded = ", ".join(c for c in CLIS if c in read_env(inst.env, "COMPOSE_PROFILES").split(",")) or "none"
        m.out(f"  Claude / agy downloaded: {downloaded}")

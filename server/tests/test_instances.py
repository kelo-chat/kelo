import stat
import subprocess

import pytest

from assistant.cli import read_env, write_env
from assistant.instances import InstanceError, Instances


class FakeRun:
    """Records docker commands instead of running them."""

    def __init__(self, image_present=True, running=""):
        self.calls, self.image_present, self.running = [], image_present, running

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        rc = 1 if cmd[:3] == ["docker", "image", "inspect"] and not self.image_present else 0
        return subprocess.CompletedProcess(cmd, rc, stdout=self.running if "ps" in cmd else "", stderr="")


def make(tmp_path, **kw):
    (tmp_path / "compose.yml").write_text("services: {}\n")
    (tmp_path / ".env").write_text("BROWSER=chrome\nASSISTANT_TOKEN=owner-token-owner-token-1234\n")
    msgs = []
    run = FakeRun(**kw)
    return Instances(tmp_path, run=run, port_free=lambda p: True, out=msgs.append), run, msgs


def test_each_copy_gets_its_own_secrets_ports_and_private_files(tmp_path):
    m, _, _ = make(tmp_path)
    a, b = m.create("alice"), m.create("bob", browser=False, domain="example.com")
    assert (a.server_port, b.server_port) == (8100, 8101)
    # the old browser viewer page (6080) is gone: no copy has a viewer port, in the object or in its env file
    assert not hasattr(a, "viewer_port") and "VIEWER_PORT" not in m.env_path("alice").read_text()
    ta, tb = m.token("alice"), m.token("bob")
    ka, kb = (read_env(m.env_path(n), "ASSISTANT_SECRET_KEY") for n in ("alice", "bob"))
    assert len(ta) >= 32 and ta != tb and ka and kb and ka != kb and ta != "owner-token-owner-token-1234"
    assert stat.S_IMODE(m.env_path("alice").stat().st_mode) == 0o600 and stat.S_IMODE(m.env_path("alice").parent.stat().st_mode) == 0o700
    assert a.browser and not b.browser and b.public_url == "https://bob.example.com" and a.public_url == ""
    assert read_env(m.env_path("alice"), "BROWSER") == "chrome" and read_env(m.env_path("alice"), "ENV_FILE") == "instances/alice/env"
    text = m.env_path("alice").read_text()
    assert f"ASSISTANT_TOKEN={ta}" in text and "owner-token" not in text and tb not in text
    assert m.names() == ["alice", "bob"] and m.load("bob").browser is False


def test_the_number_of_copies_on_one_computer_is_not_capped(tmp_path):
    m, _, _ = make(tmp_path)
    made = [m.create(f"user{i:03d}") for i in range(150)]
    server = [i.server_port for i in made]
    assert len(set(server)) == 150
    assert 8080 not in server                                            # the main copy's port is never reused
    assert max(server) < 65536 and len(m.names()) == 150


def test_ports_skip_ones_in_use_by_other_programs_and_a_freed_port_is_reused(tmp_path):
    m, _, _ = make(tmp_path)
    m.port_free = lambda p: p != 8101
    assert m.create("aaa").server_port == 8100
    assert m.create("bbb").server_port == 8102        # 8101 is taken by something else
    m.delete("aaa")
    assert m.create("ccc").server_port == 8100


def test_running_out_of_ports_is_explained(tmp_path):
    m, _, _ = make(tmp_path)
    m.port_free = lambda p: False
    with pytest.raises(InstanceError, match="no free port"):
        m.create("alice")
    assert m.names() == [] and not (tmp_path / "instances" / "alice").exists()          # nothing half-made is left behind


@pytest.mark.parametrize("bad", ["", "A", "ab", "-a", "a_b", "a b", "../x", "x" * 40, "ends-", "1abc", "main"])
def test_bad_names_are_refused(tmp_path, bad):
    m, _, _ = make(tmp_path)
    with pytest.raises(InstanceError):
        m.create(bad)
    assert m.names() == []


def test_duplicates_and_bad_domains_are_refused_and_unknown_names_explain(tmp_path):
    m, _, _ = make(tmp_path)
    m.create("alice")
    for call in (lambda: m.create("alice"), lambda: m.create("bob", domain="not a domain"), lambda: m.load("ghost"), lambda: m.token("../x")):
        with pytest.raises(InstanceError):
            call()
    assert m.names() == ["alice"]


def test_the_main_copy_is_managed_the_same_way_without_a_project_name(tmp_path):
    m, run, _ = make(tmp_path)
    main = m.load()
    assert main.is_main and main.project is None and main.server_port == 8080 and main.browser
    m.start()
    up = next(c for c in run.calls if "up" in c)
    assert up == ["docker", "compose", "-f", str(tmp_path / "compose.yml"), "up", "-d", "--no-build"]
    with pytest.raises(InstanceError, match="main copy"):
        m.delete("main")
    (tmp_path / ".env").unlink()
    with pytest.raises(InstanceError, match="assistant setup"):
        m.load()


def test_start_uses_the_copys_own_project_env_and_the_shared_image(tmp_path):
    m, run, _ = make(tmp_path)
    m.create("alice")
    m.create("bob", browser=False)
    m.start("alice")
    m.start("bob")
    a, b = [c for c in run.calls if "up" in c]
    assert a[:5] == ["docker", "compose", "-f", str(tmp_path / "compose.yml"), "-p"] and a[5] == "assistant-u-alice"
    assert a[a.index("--env-file") + 1] == str(tmp_path / "instances/alice/env") and a[-3:] == ["up", "-d", "--no-build"]
    assert b[5] == "assistant-u-bob" and b[-8:] == ["up", "-d", "--no-build", "--no-deps", "server", "workroom", "vpn", "voice"]   # no browser container for bob (the work room and the VPN sidecar are his too)
    assert not any("build" in c and "--no-build" not in c for c in run.calls)


def test_a_missing_image_is_built_once_before_the_first_start(tmp_path):
    m, run, _ = make(tmp_path, image_present=False)
    m.create("alice")
    m.start("alice")
    builds = [c for c in run.calls if c[-2:] == ["build", "server"]]
    assert len(builds) == 1 and run.calls.index(builds[0]) < next(i for i, c in enumerate(run.calls) if "up" in c)


def test_stop_keeps_everything_and_delete_takes_everything(tmp_path):
    m, run, _ = make(tmp_path)
    m.create("alice")
    m.stop("alice")
    assert run.calls[-1][-1] == "stop" and m.env_path("alice").is_file()
    m.delete("alice")
    downs = [i for i, c in enumerate(run.calls) if c[-3:] == ["down", "--volumes", "--remove-orphans"]]
    assert len(downs) == 1 and not (tmp_path / "instances" / "alice").exists()
    down = run.calls[downs[0]]
    assert down[down.index("--profile") + 1] == "*"          # profile-only networks (updater-net, updater-out) are removed too
    assert all(c[:3] == ["docker", "image", "ls"] for c in run.calls[downs[0] + 1:])   # then only its rollback tags are looked up
    assert not hasattr(m, "remove")


def test_running_state_comes_from_docker(tmp_path):
    m, _, _ = make(tmp_path, running="server\nbrowser\n")
    m.create("alice")
    assert m.running("alice") == ["server", "browser"]


def test_front_door_configs_list_every_copy(tmp_path):
    m, _, _ = make(tmp_path)
    m.create("alice")
    m.create("bob")
    assert m.routes("example.com") == ("ingress:\n  - hostname: alice.example.com\n    service: http://127.0.0.1:8100\n"
                                       "  - hostname: bob.example.com\n    service: http://127.0.0.1:8101\n  - service: http_status:404\n")
    caddy = m.routes("example.com", "caddy")
    assert "alice.example.com {\n\treverse_proxy 127.0.0.1:8100 {\n\t\tflush_interval -1" in caddy and "bob.example.com" in caddy
    for bad in (lambda: m.routes("nope"), lambda: m.routes("example.com", "nginx")):
        with pytest.raises(InstanceError):
            bad()


def test_site_only_copy_starts_only_the_server_and_its_tunnel(tmp_path):
    """Site-only (ASSISTANT_SITE_ONLY=1): the containers of the assistant's own work are removed (never their volumes), then only the
    server and the copy's tunnel are brought up; no command anywhere uses -v or --volumes."""
    m, run, _ = make(tmp_path)
    m.create("operator", browser=False)
    write_env(m.env_path("operator"), {"ASSISTANT_SITE_ONLY": "1", "CONNECT_MODE": "cloudflare", "BROWSER_CDP_HOST": ""})
    m.start("operator")
    cmds = [" ".join(c) for c in run.calls]
    up = [c for c in cmds if " up " in c]
    assert up and up[-1].endswith("--no-deps server cloudflared")
    rm = [c for c in cmds if " rm " in c]
    assert rm and "--stop --force" in rm[0]
    for svc in ("browser", "egress", "vpn", "keyring", "workroom", "claude-cli", "agy-cli", "android", "updater"):
        assert svc in rm[0].split(), svc
    assert cmds.index(rm[0]) < cmds.index(up[-1])
    assert not any(" -v" in c or "--volumes" in c for c in cmds if " down " not in c)


def test_site_only_on_off_writes_and_removes_the_two_lines(tmp_path):
    m, _, msgs = make(tmp_path)
    m.create("operator", browser=True)
    env = m.env_path("operator")
    assert m.set_site_only("operator", True)
    assert read_env(env, "ASSISTANT_SITE_ONLY") == "1" and read_env(env, "BROWSER_CDP_HOST") == ""
    assert m.load("operator").site_only is True and m.load("operator").browser is False
    assert any("No data is deleted" in x for x in msgs)
    m.set_site_only("operator", False)
    text = env.read_text()
    assert "ASSISTANT_SITE_ONLY" not in text and "BROWSER_CDP_HOST" not in text
    assert m.load("operator").site_only is False and m.load("operator").browser is True


def test_main_copy_cannot_be_site_only(tmp_path):
    m, _, _ = make(tmp_path)
    with pytest.raises(InstanceError, match="main copy"):
        m.set_site_only("main", True)


def test_the_instance_cli_command_parses():
    from assistant.cli import main
    with pytest.raises(SystemExit) as exc:
        main(["instance", "cli", "--help"])
    assert exc.value.code == 0


def _parse_instance_args(argv):
    import argparse
    from assistant.cli import main
    # Use parser from cli to parse argv
    # If cli does not support it, this will exit
    captured = []
    try:
        main(argv)
    except SystemExit as e:
        captured.append(e.code)
    return captured


def test_instance_cli_download_builds_turns_on_and_starts_only_that_copys_sidecar(tmp_path):
    from assistant.cli import main
    from assistant.manage import run_command
    from test_updates import World, world_popen
    (tmp_path / "compose.yml").write_text("services: {}\n")
    (tmp_path / ".env").write_text("BROWSER=chrome\nASSISTANT_TOKEN=owner-token-owner-token-1234\n")
    w = World(tmp_path)
    msgs = []
    m = Instances(tmp_path, run=w, port_free=lambda p: True, out=msgs.append)
    m.popen = world_popen(w)
    inst = m.create("alice")
    w.images.pop("assistant-cli-claude:local", None)
    w.containers[("assistant-u-alice", "server")] = {"image": "sha256:server", "running": True}
    # CLI command: kelo instance cli alice download claude
    import argparse
    parser = argparse.ArgumentParser(prog="assistant")
    sub = parser.add_subparsers(dest="cmd")
    isub = sub.add_parser("instance").add_subparsers(dest="icmd")
    ci = isub.add_parser("cli")
    ci.add_argument("name")
    ci.add_argument("action")
    ci.add_argument("cli")
    ci.add_argument("--yes", action="store_true")
    args = parser.parse_args(["instance", "cli", "alice", "download", "claude"])
    run_command(args, manager=m)
    assert "claude" in read_env(inst.env, "COMPOSE_PROFILES").split(",")
    assert ("assistant-u-alice", "claude-cli") in w.containers
    assert any("claude-cli" in cmd for cmd in w.build_cmds)


def test_instance_cli_download_on_a_stopped_copy_only_builds_and_saves(tmp_path):
    from assistant.manage import run_command
    from test_updates import World, world_popen
    (tmp_path / "compose.yml").write_text("services: {}\n")
    (tmp_path / ".env").write_text("BROWSER=chrome\nASSISTANT_TOKEN=owner-token-owner-token-1234\n")
    w = World(tmp_path)
    msgs = []
    m = Instances(tmp_path, run=w, port_free=lambda p: True, out=msgs.append)
    m.popen = world_popen(w)
    inst = m.create("alice")
    # stopped copy: no containers running
    import argparse
    parser = argparse.ArgumentParser(prog="assistant")
    sub = parser.add_subparsers(dest="cmd")
    isub = sub.add_parser("instance").add_subparsers(dest="icmd")
    ci = isub.add_parser("cli")
    ci.add_argument("name")
    ci.add_argument("action")
    ci.add_argument("cli")
    ci.add_argument("--yes", action="store_true")
    args = parser.parse_args(["instance", "cli", "alice", "download", "claude"])
    run_command(args, manager=m)
    assert "claude" in read_env(inst.env, "COMPOSE_PROFILES").split(",")
    assert ("assistant-u-alice", "claude-cli") not in w.containers
    assert any("It starts with the copy: assistant instance start alice" in msg for msg in msgs)


def test_instance_cli_remove_asks_then_stops_and_keeps_the_login(tmp_path):
    from assistant.manage import run_command
    from test_updates import World, world_popen
    (tmp_path / "compose.yml").write_text("services: {}\n")
    (tmp_path / ".env").write_text("BROWSER=chrome\nASSISTANT_TOKEN=owner-token-owner-token-1234\n")
    w = World(tmp_path)
    msgs = []
    m = Instances(tmp_path, run=w, port_free=lambda p: True, out=msgs.append)
    m.popen = world_popen(w)
    inst = m.create("alice")
    write_env(inst.env, {"COMPOSE_PROFILES": "claude"})
    w.containers[("assistant-u-alice", "server")] = {"image": "sha256:server", "running": True}
    w.containers[("assistant-u-alice", "claude-cli")] = {"image": "sha256:claude", "running": True}
    import argparse
    parser = argparse.ArgumentParser(prog="assistant")
    sub = parser.add_subparsers(dest="cmd")
    isub = sub.add_parser("instance").add_subparsers(dest="icmd")
    ci = isub.add_parser("cli")
    ci.add_argument("name")
    ci.add_argument("action")
    ci.add_argument("cli")
    ci.add_argument("--yes", action="store_true")
    # interactive ask
    asked = []
    def ask(prompt):
        asked.append(prompt)
        return "y"
    args = parser.parse_args(["instance", "cli", "alice", "remove", "claude"])
    run_command(args, manager=m, ask=ask)
    assert any("A chat that is using it stops" in msg for msg in msgs)
    assert len(asked) == 1
    assert "claude" not in read_env(inst.env, "COMPOSE_PROFILES").split(",")
    assert ("assistant-u-alice", "claude-cli") not in w.containers


def test_instance_cli_refuses_review_and_site_copies(tmp_path):
    from assistant.manage import run_command
    from test_updates import World, world_popen
    (tmp_path / "compose.yml").write_text("services: {}\n")
    (tmp_path / ".env").write_text("BROWSER=chrome\nASSISTANT_TOKEN=owner-token-owner-token-1234\n")
    w = World(tmp_path)
    msgs = []
    m = Instances(tmp_path, run=w, port_free=lambda p: True, out=msgs.append)
    m.popen = world_popen(w)
    rev = m.create("review-copy")
    write_env(rev.env, {"ASSISTANT_REVIEW_MODE": "1"})
    site = m.create("site-copy")
    write_env(site.env, {"ASSISTANT_SITE_ONLY": "1"})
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
    args = parser.parse_args(["instance", "cli", "review-copy", "download", "claude", "--yes"])
    assert run_command(args, manager=m) == 1 and any("cannot manage subscription CLIs" in msg for msg in msgs)
    msgs.clear()
    args_site = parser.parse_args(["instance", "cli", "site-copy", "download", "claude", "--yes"])
    assert run_command(args_site, manager=m) == 1 and any("cannot manage subscription CLIs" in msg for msg in msgs)


def test_instance_cli_waits_for_a_running_update(tmp_path):
    from assistant.manage import run_command
    from assistant.updates import UpdateLock
    from test_updates import World, world_popen
    (tmp_path / "compose.yml").write_text("services: {}\n")
    (tmp_path / ".env").write_text("BROWSER=chrome\nASSISTANT_TOKEN=owner-token-owner-token-1234\n")
    w = World(tmp_path)
    msgs = []
    m = Instances(tmp_path, run=w, port_free=lambda p: True, out=msgs.append)
    m.popen = world_popen(w)
    m.create("alice")
    lock = UpdateLock(m, host="other")
    lock.acquire()
    try:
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
        args = parser.parse_args(["instance", "cli", "alice", "download", "claude", "--yes"])
        assert run_command(args, manager=m) == 1 and any("another update" in msg for msg in msgs)
    finally:
        lock.release()


def test_instance_cli_remove_with_login_option(tmp_path):
    from assistant.manage import run_command
    from test_updates import World, world_popen
    (tmp_path / "compose.yml").write_text("services: {}\n")
    (tmp_path / ".env").write_text("BROWSER=chrome\nASSISTANT_TOKEN=owner-token-owner-token-1234\n")
    w = World(tmp_path)
    msgs = []
    m = Instances(tmp_path, run=w, port_free=lambda p: True, out=msgs.append)
    m.popen = world_popen(w)
    inst = m.create("alice")
    write_env(inst.env, {"COMPOSE_PROFILES": "claude"})
    w.containers[("assistant-u-alice", "server")] = {"image": "sha256:server", "running": True}
    w.containers[("assistant-u-alice", "claude-cli")] = {"image": "sha256:claude", "running": True}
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

    # 1. Without --with-login: prompt says "Its sign-in stays.", volume not removed
    asked_without = []
    args_without = parser.parse_args(["instance", "cli", "alice", "remove", "claude"])
    assert not args_without.with_login
    assert run_command(args_without, manager=m, ask=lambda p: asked_without.append(p) or "y") == 0
    assert len(asked_without) == 1 and "Its sign-in stays." in asked_without[0]
    assert getattr(w, "volumes_removed", []) == []

    # 2. With --with-login: prompt says "Its sign-in is deleted too.", volume is removed
    write_env(inst.env, {"COMPOSE_PROFILES": "claude"})
    w.containers[("assistant-u-alice", "claude-cli")] = {"image": "sha256:claude", "running": True}
    asked_with = []
    args_with = parser.parse_args(["instance", "cli", "alice", "remove", "claude", "--with-login"])
    assert args_with.with_login is True
    assert run_command(args_with, manager=m, ask=lambda p: asked_with.append(p) or "y") == 0
    assert len(asked_with) == 1 and "Its sign-in is deleted too." in asked_with[0]
    assert "assistant-u-alice_claude-home" in getattr(w, "volumes_removed", [])



def test_instance_cli_remove_without_a_terminal_refuses_unless_yes(tmp_path, monkeypatch):
    import sys
    from assistant.manage import run_command
    from test_updates import World, world_popen
    (tmp_path / "compose.yml").write_text("services: {}\n")
    (tmp_path / ".env").write_text("BROWSER=chrome\nASSISTANT_TOKEN=owner-token-owner-token-1234\n")
    w = World(tmp_path)
    msgs = []
    m = Instances(tmp_path, run=w, port_free=lambda p: True, out=msgs.append)
    m.popen = world_popen(w)
    inst = m.create("alice")
    write_env(inst.env, {"COMPOSE_PROFILES": "claude"})
    w.containers[("assistant-u-alice", "server")] = {"image": "sha256:server", "running": True}
    w.containers[("assistant-u-alice", "claude-cli")] = {"image": "sha256:claude", "running": True}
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

    class NoTerminal:
        def isatty(self):
            return False

    class Terminal:
        def isatty(self):
            return True

    def nothing_removed():
        assert "claude" in read_env(inst.env, "COMPOSE_PROFILES").split(",")
        assert ("assistant-u-alice", "claude-cli") in w.containers
        assert getattr(w, "volumes_removed", []) == []

    # no terminal, no --yes: refused before anything is removed (the test does not depend on pytest's stdin)
    monkeypatch.setattr(sys, "stdin", NoTerminal())
    for extra in ([], ["--with-login"]):
        args = parser.parse_args(["instance", "cli", "alice", "remove", "claude", *extra])
        msgs.clear()
        assert run_command(args, manager=m, ask=None) == 1
        assert any("needs a terminal" in msg for msg in msgs)
        nothing_removed()

    # a terminal, answer "n": nothing is removed
    monkeypatch.setattr(sys, "stdin", Terminal())
    asked = []

    def answer_no(prompt):
        asked.append(prompt)
        return "n"
    args = parser.parse_args(["instance", "cli", "alice", "remove", "claude"])
    assert run_command(args, manager=m, ask=answer_no) == 0
    assert asked and "Its sign-in stays" in asked[0]
    nothing_removed()

    # no terminal, with --yes: removed without asking
    monkeypatch.setattr(sys, "stdin", NoTerminal())
    args = parser.parse_args(["instance", "cli", "alice", "remove", "claude", "--with-login", "--yes"])
    assert run_command(args, manager=m, ask=None) == 0
    assert "claude" not in read_env(inst.env, "COMPOSE_PROFILES").split(",")
    assert "assistant-u-alice_claude-home" in getattr(w, "volumes_removed", [])

def _work_setup(tmp_path, *, token=None):
    (tmp_path / "compose.yml").write_text("services: {}\n")
    (tmp_path / ".env").write_text("BROWSER=chrome\nASSISTANT_TOKEN=owner-token-owner-token-1234\n")
    from test_updates import World, world_popen
    w = World(tmp_path)
    msgs = []
    m = Instances(tmp_path, run=w, port_free=lambda p: True, out=msgs.append)
    m.popen = world_popen(w)
    alice = m.create("alice")
    if token:
        write_env(alice.env, {"CLI_RUNNER_TOKEN": token})
    w.containers[("assistant-u-alice", "server")] = {"image": "sha256:server", "running": True}
    w.containers[("main", "server")] = {"image": "sha256:server", "running": True}
    w.server_token["assistant-u-alice"] = bool(token)       # the running server has the token only when the copy has one
    w.images.pop("assistant-cli-claude:local", None)
    return w, m, msgs, alice


def _download_args(name, *extra):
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
    return parser.parse_args(["instance", "cli", name, "download", "claude", *extra])


def _work_http(calls, items):
    def http(url, headers=None, timeout=5.0):
        calls.append(url)
        if "/api/server-update/work" in url:
            return 200, {"items": items}
        return 404, {}
    return http


def test_instance_cli_download_with_a_restart_lists_the_work_and_asks(tmp_path, monkeypatch):
    from assistant import updates as upd
    from assistant.manage import run_command
    w, m, msgs, alice = _work_setup(tmp_path)
    items = [
        {"kind": "chat", "name": "Mom chat", "state": "running", "at": 1700000000, "ref": "c1"},
        {"kind": "schedule", "name": "Night backup", "state": "starts", "at": 1700003600, "ref": "s1"},
    ]
    calls, prompts = [], []
    real = upd.Updater
    monkeypatch.setattr(upd, "Updater", lambda mm, **kw: real(mm, http=_work_http(calls, items), **kw))

    def answer_no(prompt):
        prompts.append(prompt)
        return "n"

    # an extra copy: the list is shown without names (O5 a)
    msgs.clear()
    assert run_command(_download_args("alice"), manager=m, ask=answer_no) == 1
    text = "\n".join(msgs)
    assert "chat reply" in text and "automatic run" in text
    assert "Mom chat" not in text and "Night backup" not in text
    assert prompts == ["Download anyway? [y/N]: "]
    assert any("/api/server-update/work" in c for c in calls)
    assert not any("claude-cli" in c for c in w.build_cmds)            # nothing built
    assert "claude" not in read_env(alice.env, "COMPOSE_PROFILES").split(",")
    assert read_env(alice.env, "CLI_RUNNER_TOKEN") == ""                # env unchanged

    # the main copy: names are shown (O5 a); its running server has no token either
    w.server_token["main"] = False
    msgs.clear()
    prompts.clear()
    assert run_command(_download_args("main"), manager=m, ask=answer_no) == 1
    text = "\n".join(msgs)
    assert "Mom chat" in text and "Night backup" in text
    assert prompts == ["Download anyway? [y/N]: "]


def test_instance_cli_download_without_a_restart_never_reads_the_work(tmp_path, monkeypatch):
    import assistant.updates as upd
    from assistant.manage import run_command
    w, m, msgs, alice = _work_setup(tmp_path, token="t" * 40)
    calls = []
    real = upd.Updater
    monkeypatch.setattr(upd, "Updater", lambda mm, **kw: real(mm, http=_work_http(calls, []), **kw))

    def ask_never(prompt):
        raise AssertionError(f"no question without a restart: {prompt}")
    assert run_command(_download_args("alice"), manager=m, ask=ask_never) == 0
    assert not any("/api/server-update/work" in c for c in calls)
    assert any("claude-cli" in c for c in w.build_cmds)                 # the download went on


def test_the_update_gate_texts_are_unchanged_by_default_and_take_the_download_word(tmp_path):
    from assistant.update_gate import WorkGate
    from assistant.updates import Updater
    w, m, msgs, alice = _work_setup(tmp_path)
    items = [{"kind": "chat", "name": "Mom chat", "state": "running", "at": 1700000000, "ref": "c1"}]
    calls = []
    u = Updater(m, http=_work_http(calls, items))
    prompts = []
    gate = WorkGate(u, yes=False, ask=lambda p: prompts.append(p) or "n")
    assert gate.first([m.load("main")], "build") is False
    assert prompts == ["Update anyway? [y/N]: "]
    assert any("has work that the update's restart would cut:" in x for x in msgs)
    assert any("Run the update again when the work is done" in x for x in msgs)

    msgs.clear()
    prompts.clear()
    gate = WorkGate(u, yes=False, ask=lambda p: prompts.append(p) or "n", what="download")
    assert gate.ask_once([m.load("main")], 0.0) is False
    assert prompts == ["Download anyway? [y/N]: "]
    assert any("has work that the download's restart would cut:" in x for x in msgs)
    assert not any("update" in x for x in msgs if "Mom" not in x)


def test_terminal_download_gate_with_yes_goes_on_without_asking(tmp_path, monkeypatch):
    from assistant import updates as upd
    from assistant.manage import run_command
    w, m, msgs, alice = _work_setup(tmp_path)
    items = [{"kind": "chat", "name": "Mom chat", "state": "running", "at": 1700000000, "ref": "c1"}]
    real = upd.Updater
    monkeypatch.setattr(upd, "Updater", lambda mm, **kw: real(mm, http=_work_http([], items), **kw))

    def ask_never(prompt):
        raise AssertionError(f"--yes does not ask: {prompt}")
    assert run_command(_download_args("alice", "--yes"), manager=m, ask=ask_never) == 0
    assert "Going on (--yes)." in msgs
    assert any("claude-cli" in c for c in w.build_cmds)


def test_terminal_download_gate_answer_y_goes_on(tmp_path, monkeypatch):
    from assistant import updates as upd
    from assistant.manage import run_command
    w, m, msgs, alice = _work_setup(tmp_path)
    items = [{"kind": "chat", "name": "Mom chat", "state": "running", "at": 1700000000, "ref": "c1"}]
    real = upd.Updater
    monkeypatch.setattr(upd, "Updater", lambda mm, **kw: real(mm, http=_work_http([], items), **kw))
    prompts = []

    def answer_y(prompt):
        prompts.append(prompt)
        return "y"
    assert run_command(_download_args("alice"), manager=m, ask=answer_y) == 0
    assert prompts == ["Download anyway? [y/N]: "]
    assert "claude" in read_env(alice.env, "COMPOSE_PROFILES").split(",")
    assert any("claude-cli" in c for c in w.build_cmds)


def test_terminal_download_on_a_stopped_copy_never_asks(tmp_path, monkeypatch):
    from assistant import updates as upd
    from assistant.manage import run_command
    w, m, msgs, alice = _work_setup(tmp_path)
    w.containers[("assistant-u-alice", "server")]["running"] = False     # no running server: no restart, no question
    calls = []
    real = upd.Updater
    monkeypatch.setattr(upd, "Updater", lambda mm, **kw: real(mm, http=_work_http(calls, []), **kw))

    def ask_never(prompt):
        raise AssertionError(f"a stopped copy is not asked about: {prompt}")
    assert run_command(_download_args("alice"), manager=m, ask=ask_never) == 0
    assert not any("/api/server-update/work" in c for c in calls)
    assert "claude" in read_env(alice.env, "COMPOSE_PROFILES").split(",")



# ------------------------------------------- review 4 (card 1): in the terminal too, a docker lookup that failed is not an answer
def _broken_world(tmp_path, monkeypatch, broken):
    """_work_setup's running copy alice (its server has the token), with one lookup failing as docker does when it cannot answer."""
    from test_updates import World
    w, m, msgs, alice = _work_setup(tmp_path, token="t" * 40)
    real = World.__call__

    def call(self, cmd, **kw):
        if broken(cmd):
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Cannot connect to the Docker daemon")
        return real(self, cmd, **kw)
    monkeypatch.setattr(World, "__call__", call)
    return w, m, msgs, alice


def _nothing_changed(w, alice):
    assert "claude" not in read_env(alice.env, "COMPOSE_PROFILES").split(",")
    assert not any("claude-cli" in c for c in w.build_cmds)
    assert ("assistant-u-alice", "claude-cli") not in w.containers


@pytest.mark.parametrize("what,broken", [
    ("running", lambda cmd: "ps" in cmd and "--status" in cmd),
    ("server", lambda cmd: "ps" in cmd and "-q" in cmd and "-a" not in cmd and cmd[-1] == "server"),
    ("token", lambda cmd: cmd[:2] == ["docker", "inspect"] and any("CLI_RUNNER_TOKEN" in c for c in cmd)),
    ("image", lambda cmd: cmd[:3] in (["docker", "image", "ls"], ["docker", "image", "inspect"]) and
     any("assistant-cli-claude:local" in c for c in cmd) and "{{.Size}}" not in cmd),
])
def test_terminal_download_stops_with_nothing_changed_when_a_lookup_fails(tmp_path, monkeypatch, what, broken):
    from assistant.manage import run_command
    w, m, msgs, alice = _broken_world(tmp_path, monkeypatch, broken)
    assert run_command(_download_args("alice", "--yes"), manager=m) == 1
    assert any(x.startswith("error: could not read") for x in msgs), msgs
    _nothing_changed(w, alice)


def test_terminal_download_on_a_stopped_copy_writes_the_runner_token_for_its_start(tmp_path):
    # the stopped copy's server and sidecar read CLI_RUNNER_TOKEN when the copy starts: the download writes it with the profile
    from assistant.manage import run_command
    w, m, msgs, alice = _work_setup(tmp_path)
    w.containers[("assistant-u-alice", "server")]["running"] = False
    assert read_env(alice.env, "CLI_RUNNER_TOKEN") == ""
    assert run_command(_download_args("alice"), manager=m, ask=lambda p: "n") == 0
    assert read_env(alice.env, "CLI_RUNNER_TOKEN") != ""
    assert "claude" in read_env(alice.env, "COMPOSE_PROFILES").split(",")


def test_terminal_remove_stops_with_nothing_changed_when_a_lookup_fails(tmp_path, monkeypatch):
    from assistant.manage import run_command
    import argparse
    w, m, msgs, alice = _broken_world(tmp_path, monkeypatch, lambda cmd: "ps" in cmd and "--status" in cmd)
    write_env(alice.env, {"COMPOSE_PROFILES": "claude"})
    w.containers[("assistant-u-alice", "claude-cli")] = {"image": "sha256:cli", "running": True}
    args = _download_args("alice", "--yes")
    args.action = "remove"
    assert run_command(args, manager=m) == 1
    assert any(x.startswith("error: could not read which containers of alice run") for x in msgs), msgs
    assert ("assistant-u-alice", "claude-cli") in w.containers
    assert "claude" in read_env(alice.env, "COMPOSE_PROFILES").split(",")


def test_extra_copy_gets_host_locale_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv("KELO_HOST_LANG", "de-DE")
    monkeypatch.setenv("KELO_HOST_TZ", "Europe/Berlin")
    m, _, _ = make(tmp_path)
    alice = m.create("alice")
    assert read_env(alice.env, "BROWSER_LANG") == "de-DE"
    assert read_env(alice.env, "BROWSER_TZ") == "Europe/Berlin"


def test_extra_copy_that_already_exists_is_refused_and_its_env_is_not_changed(tmp_path, monkeypatch):
    monkeypatch.setenv("KELO_HOST_LANG", "de-DE")
    monkeypatch.setenv("KELO_HOST_TZ", "Europe/Berlin")
    m, _, _ = make(tmp_path)
    alice = m.create("alice")
    before = alice.env.read_text()
    assert read_env(alice.env, "BROWSER_LANG") == "de-DE"
    with pytest.raises(InstanceError):
        m.create("alice")
    assert alice.env.read_text() == before


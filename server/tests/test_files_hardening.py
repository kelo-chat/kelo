"""p-files-hardening: the work room stops a run that fills the disk; the library's names, room and leftovers; stops and installs."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import os
import shutil
import sys
import threading
import time
from pathlib import Path

import pytest

import assistant.deliverables as deliverables_module
from assistant import i18n
from assistant import workroom as wr
from assistant import workroom_agent as agent
from assistant.deliverables import Deliverables
from assistant.home import DISK_MARGIN, Home, HomeFull
from assistant.hosting.channels import workroom_agent_channel
from assistant.quota import Quota

from test_workroom import AgentOnSocket, FakeRunner, by_name, room, until

Usage = collections.namedtuple("Usage", "total used free")


# ------------------------------------------------------------------------------------------------ 0. disk-full stop
def test_a_run_that_leaves_the_disk_almost_full_is_stopped(tmp_path, monkeypatch):
    from assistant.hosting.capacity import DISK_KEEP_FREE_BYTES
    assert DISK_KEEP_FREE_BYTES == DISK_MARGIN == 200_000_000
    monkeypatch.setattr(agent.shutil, "disk_usage", lambda p: Usage(10**12, 10**12, DISK_KEEP_FREE_BYTES - 1))
    r = agent.run_process([sys.executable, "-c", "import time; time.sleep(30)"], tmp_path, {"PATH": os.environ["PATH"]}, 8, watch=tmp_path)
    assert r["killed_for"] == "disk_full" and not r["timed_out"] and r["duration_s"] < 5
    r = agent.run_process([sys.executable, "-c", "print('install')"], tmp_path, {"PATH": os.environ["PATH"]}, 8, watch=None)
    assert r["killed_for"] == "" and r["stdout"].strip() == "install"


async def test_after_a_disk_full_stop_the_room_takes_the_next_run(tmp_path, monkeypatch):
    from assistant.hosting.capacity import DISK_KEEP_FREE_BYTES
    low = {"on": True}
    real = shutil.disk_usage
    monkeypatch.setattr(agent.shutil, "disk_usage", lambda p: Usage(10**12, 10**12, DISK_KEEP_FREE_BYTES - 1) if low["on"] else real(p))
    monkeypatch.setattr(agent, "WORK", tmp_path / "work")
    monkeypatch.setattr(agent, "TOOLS", tmp_path / "tools")
    monkeypatch.setattr(agent, "sweep", lambda: 0)
    monkeypatch.setattr(agent, "LANGS", {"python": ("main.py", [sys.executable, "main.py"])})
    s = AgentOnSocket({"/run": agent.do_run})
    try:
        runner = wr.SocketRunner(workroom_agent_channel(s.dir))
        a = await asyncio.wait_for(runner.call("/run", {"language": "python", "code": "import time; time.sleep(30)", "job": "a"}, None), 10)
        assert a["killed_for"] == "disk_full"
        low["on"] = False
        b = await asyncio.wait_for(runner.call("/run", {"language": "python", "code": "print('next')", "job": "b"}, None), 10)
        assert b["killed_for"] == "" and b["exit_code"] == 0 and b["stdout"].strip() == "next"
        assert (await runner.call("/health", None, 10))["busy"] is False
    finally:
        s.close()


async def test_a_disk_full_stop_is_told_to_the_user_in_their_language(tmp_path):
    r = FakeRunner(run={"exit_code": -9, "stdout": "", "stderr": "", "timed_out": False, "killed_for": "disk_full", "duration_s": 3.0,
                        "files": [], "skipped": []})
    w, _ = room(tmp_path, r)
    tools = by_name(wr.workroom_tools(w))
    tok = i18n.use("ko")
    try:
        out = await tools["workroom_run"].handler({"language": "python", "code": "open('x','w').write('x'*10**12)"})
    finally:
        i18n.reset(tok)
    assert "stopped: the Kelo server's disk was almost full" in out
    assert i18n.catalog("ko")[wr.DISK_STOP_TEXT] in out
    r.run_answer = {**r.run_answer, "killed_for": "", "exit_code": 0, "stdout": "ok\n"}
    assert "exit code 0" in await tools["workroom_run"].handler({"language": "python", "code": "print('ok')"})
    for lang in i18n.available():
        if lang != "en":
            assert wr.DISK_STOP_TEXT in i18n.catalog(lang), lang


# ------------------------------------------------------------------------------------------------ 0c. installs keep the margin too (Q-H1)
def test_an_install_is_stopped_when_the_disk_is_almost_full(tmp_path, monkeypatch):
    from assistant.hosting.capacity import DISK_KEEP_FREE_BYTES
    monkeypatch.setattr(agent.shutil, "disk_usage", lambda p: Usage(10**12, 10**12, DISK_KEEP_FREE_BYTES - 1))
    r = agent.run_process([sys.executable, "-c", "import time; time.sleep(30)"], tmp_path, {"PATH": os.environ["PATH"]}, 8,
                          watch=None, keep_free=tmp_path)
    assert r["killed_for"] == "disk_full" and r["duration_s"] < 5
    monkeypatch.setattr(agent, "WORK", tmp_path / "w")
    monkeypatch.setattr(agent, "TOOLS", tmp_path / "t")
    monkeypatch.setattr(agent, "sweep", lambda: 0)
    seen = []

    def fake_run(argv, cwd, env, timeout, watch=None, *, stop=None, keep_free=None):
        seen.append((watch, keep_free))
        _fake_pip(record=False)
        return {"exit_code": -9, "killed_for": "disk_full", "stdout": "", "stderr": "", "timed_out": False, "duration_s": 0.1}

    monkeypatch.setattr(agent, "run_process", fake_run)
    out = agent.do_install({"kind": "pip", "packages": ["six"], "proxy_password": "p" * 20})
    assert seen == [(None, agent.TOOLS)]                       # the owner's job size is not applied to installs, the disk margin is
    assert out["killed_for"] == "disk_full" and out["installed"] == []


async def test_an_install_stopped_for_the_disk_is_told_to_the_user_and_not_recorded(tmp_path):
    class FullRunner(FakeRunner):
        async def call(self, path, body, timeout):
            if path == "/install":
                self.calls.append((path, body))
                self.timeouts.append(timeout)
                return {"exit_code": -9, "output": "", "installed": [], "killed_for": "disk_full"}
            return await super().call(path, body, timeout)

    w, _ = room(tmp_path, FullRunner())
    tools = by_name(wr.workroom_tools(w))
    tok = i18n.use("ko")
    try:
        out = await tools["workroom_install"].handler({"kind": "pip", "packages": ["six"], "reason": "r"})
    finally:
        i18n.reset(tok)
    assert "Stopped: the Kelo server's disk was almost full" in out and i18n.catalog("ko")[wr.DISK_STOP_TEXT] in out
    assert w.ledger.packages() == []


# ------------------------------------------------------------------------------------------------ 0d. own approved skills (Q-F3)
def _big(n_kib: int) -> str:
    return ("Step by step, in the owner's words.\n" * (n_kib * 1024 // 36 + 1))[: n_kib * 1024]


def test_an_approved_own_skill_over_the_package_file_limits_is_created(tmp_path):
    from assistant.custom_skills import skill_md
    from assistant.packages import Registry
    reg = Registry(installed=tmp_path / "packages", custom=tmp_path / "custom_skills")
    files = {"SKILL.md": skill_md("long-guide", "A long guide", _big(140)), **{f"part{i}.md": _big(140) for i in range(3)}}
    assert sum(len(v.encode()) for v in files.values()) > 512 * 1024    # over the old 128 KiB per file and 512 KiB in all
    pkg = reg.write_custom("long-guide", files)
    assert pkg.source == "custom" and set(pkg.files) == {"part0.md", "part1.md", "part2.md"}
    assert len(reg.skill_text("long-guide").encode()) > 140 * 1024
    assert len(reg.skill_text("long-guide", "part2.md").encode()) == 140 * 1024
    assert reg.custom_detail("long-guide")["state"] == "ready"
    assert set(reg.custom_files("long-guide")) == set(files)


def test_a_github_package_over_the_limit_is_still_refused(tmp_path):
    from assistant.packages import PackageError, Registry, load_package
    folder = tmp_path / "dl" / "long-guide"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: Long guide\ndescription: x\n---\n" + _big(140), encoding="utf-8")
    with pytest.raises(PackageError, match="larger than 128 KiB"):
        load_package(folder, source="installed", check_name=False, strict=True)
    reg = Registry(installed=tmp_path / "packages", custom=tmp_path / "custom_skills")
    with pytest.raises(PackageError, match="larger than 128 KiB"):
        reg.install_from_dir(folder, source={"type": "git", "url": "https://github.com/someone/long-guide", "commit": "0" * 40,
                                             "link": True}, strict=True)


# ------------------------------------------------------------------------------------------------ a. names
def test_a_save_that_checks_a_name_while_another_save_finishes_takes_another_name(tmp_path, monkeypatch):
    home = Home(tmp_path / "home")
    files = Deliverables(home)
    src = tmp_path / "big.zip"
    src.write_bytes(b"from the browser")
    target = files.dir / "big.zip"
    b_checked, a_kept = threading.Event(), threading.Event()
    names, errors = [], []
    real_exists, real_copy, real_keep = Path.exists, deliverables_module.shutil.copyfile, files._keep
    b_thread = None

    def exists(self, *a, **kw):
        found = real_exists(self, *a, **kw)
        if threading.current_thread() is b_thread and self == target and not b_checked.is_set():
            b_checked.set()
            a_kept.wait(1)            # B looked and found the name free; A finishes now (on main nothing stops it)
        return found

    def save_b():
        try:
            names.append(("b", files.save("big.zip", b"from the work room")))
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    def copy(s, d):
        nonlocal b_thread
        b_thread = threading.Thread(target=save_b)
        b_thread.start()
        b_checked.wait(5)
        return real_copy(s, d)

    def keep(tmp, tgt, origin):
        out = real_keep(tmp, tgt, origin)
        a_kept.set()
        return out

    monkeypatch.setattr(Path, "exists", exists)
    monkeypatch.setattr(deliverables_module.shutil, "copyfile", copy)
    files._keep = keep
    names.append(("a", files.save_from("big.zip", src)))
    b_thread.join(10)
    assert not errors
    got = dict(names)
    assert {got["a"], got["b"]} == {"big.zip", "big-1.zip"}
    assert (files.dir / got["a"]).read_bytes() == b"from the browser"
    assert (files.dir / got["b"]).read_bytes() == b"from the work room"


# ------------------------------------------------------------------------------------------------ b. room for two copies at once
def test_two_copies_at_once_never_pass_the_free_disk_or_the_storage_cap_together(tmp_path, monkeypatch):
    home = Home(tmp_path / "home")
    files = Deliverables(home)
    size = 1_000_000
    one, two = tmp_path / "one.bin", tmp_path / "two.bin"
    for p in (one, two):
        p.write_bytes(b"x" * size)
    real_copy = deliverables_module.shutil.copyfile
    seen = []

    def copy_with_a_second_save(s, d):
        if not seen:
            seen.append("first")
            with pytest.raises(HomeFull):
                files.save_from("two.bin", two)      # the first copy has not written its bytes yet: they are still claimed
        return real_copy(s, d)

    monkeypatch.setattr(deliverables_module.shutil, "copyfile", copy_with_a_second_save)
    monkeypatch.setattr("assistant.home.disk_free", lambda p: DISK_MARGIN + size + size // 2)
    assert files.save_from("one.bin", one) == "one.bin"
    assert seen == ["first"]
    assert sorted(p.name for p in files.dir.iterdir()) == ["one.bin"]
    seen.clear()
    monkeypatch.setattr("assistant.home.disk_free", lambda p: 10**15)
    home.quota = Quota(home.root, size * 2 + size // 2)          # one.bin is there: room for one more, not two
    assert files.save_from("one.bin", one) == "one-1.bin"
    assert seen == ["first"]
    assert sorted(p.name for p in files.dir.iterdir()) == ["one-1.bin", "one.bin"]


# ------------------------------------------------------------------------------------------------ c. leftovers of a crash
def test_a_part_file_left_by_a_crash_goes_and_a_live_copy_stays(tmp_path, monkeypatch):
    home = Home(tmp_path / "home")
    files = Deliverables(home)
    files.dir.mkdir(parents=True)
    left = files.dir / ".report.pdf.part"
    left.write_bytes(b"y" * 5000)
    assert Quota(home.root).used() >= 5000                      # a leftover counts toward the storage cap, unseen in the list
    src = tmp_path / "live.bin"
    src.write_bytes(b"z" * 3000)
    real_copy = deliverables_module.shutil.copyfile

    def copy_then_clean(s, d):
        real_copy(s, d)
        files.purge()                                          # the daily clean-up runs while this copy is still going
        assert Path(d).exists()
        return d

    monkeypatch.setattr(deliverables_module.shutil, "copyfile", copy_then_clean)
    assert files.save_from("live.bin", src) == "live.bin"
    assert not left.exists()
    assert sorted(p.name for p in files.dir.iterdir()) == ["live.bin"]


def test_the_server_start_removes_part_files_left_by_a_crash(tmp_path):
    from assistant.server import Settings, create_app
    from test_server import TOKEN
    lib = tmp_path / "home" / "files"
    lib.mkdir(parents=True)
    (lib / ".old.zip.part").write_bytes(b"half")
    (lib / "kept.zip").write_bytes(b"whole")
    s = Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "a.db"), home_dir=str(tmp_path / "home"),
                 scheduler=False)
    create_app(s, tools=[])
    assert sorted(p.name for p in lib.iterdir()) == ["kept.zip"]


# ------------------------------------------------------------------------------------------------ d. a stop without a job id
def test_taking_the_room_and_naming_its_job_is_one_step():
    st = agent.JobStop()
    assert st.busy() is False
    assert st.begin("", None, timeout=1) is True
    assert st.busy() is True
    st.ask("")
    assert st.is_set()
    assert st.begin("other", None, timeout=0.2) is False       # the room is held: a second job waits, then gives up
    st.end()
    assert st.busy() is False and not st.is_set()
    st.ask("")                                                  # nothing runs: nothing to stop, nothing kept for later
    assert st.begin("next", None, timeout=1) is True and not st.is_set()
    st.end()


# ------------------------------------------------------------------------------------------------ e. a cut-off install
def _site():
    return agent.TOOLS / "py" / agent.PY_SITE


def _fake_pip(record: bool):
    d = _site() / "six-1.17.0.dist-info"
    d.mkdir(parents=True, exist_ok=True)
    (d / "METADATA").write_text("Metadata-Version: 2.1\nName: six\nVersion: 1.17.0\n\n")
    if record:
        (d / "RECORD").write_text("six.py,,\n")
    else:
        (_site() / "~ix").mkdir(exist_ok=True)                 # pip's own stash, left when it cannot roll back


def test_a_cut_off_pip_install_leaves_no_half_installed_package(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "WORK", tmp_path / "w")
    monkeypatch.setattr(agent, "TOOLS", tmp_path / "t")
    monkeypatch.setattr(agent, "sweep", lambda: 0)
    answers = iter([{"exit_code": -9, "killed_for": "stopped"}, {"exit_code": 0, "killed_for": ""}])

    def fake_run(argv, cwd, env, timeout, watch=None, *, stop=None, keep_free=None):
        a = next(answers)
        _fake_pip(record=a["exit_code"] == 0)
        return {**a, "stdout": "", "stderr": "", "timed_out": False, "duration_s": 0.1}

    monkeypatch.setattr(agent, "run_process", fake_run)
    r = agent.do_install({"kind": "pip", "packages": ["six"], "proxy_password": "p" * 20})
    assert r["installed"] == []
    assert not (_site() / "six-1.17.0.dist-info").exists() and not (_site() / "~ix").exists()
    assert not (agent.TOOLS / agent.UNFINISHED).exists()
    r = agent.do_install({"kind": "pip", "packages": ["six"], "proxy_password": "p" * 20})
    assert r["exit_code"] == 0 and r["installed"] == [{"name": "six", "version": "1.17.0"}]
    assert not (agent.TOOLS / agent.UNFINISHED).exists()


def test_a_cut_off_npm_install_makes_the_next_one_look_at_the_folders(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "WORK", tmp_path / "w")
    monkeypatch.setattr(agent, "TOOLS", tmp_path / "t")
    monkeypatch.setattr(agent, "sweep", lambda: 0)
    npm = tmp_path / "t" / "npm"
    (npm / "node_modules").mkdir(parents=True)
    for p in (npm / "package.json", npm / "package-lock.json", npm / "node_modules" / ".package-lock.json"):
        p.write_text("{}")
    monkeypatch.setattr(agent, "run_process", lambda *a, **kw: {"exit_code": -9, "killed_for": "stopped", "stdout": "", "stderr": "",
                                                                "timed_out": False, "duration_s": 0.1})
    agent.do_install({"kind": "npm", "packages": ["left-pad"], "proxy_password": "p" * 20})
    assert (npm / "package.json").exists()
    assert not (npm / "package-lock.json").exists() and not (npm / "node_modules" / ".package-lock.json").exists()


def test_an_install_the_agent_did_not_live_through_is_repaired_when_it_starts(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "TOOLS", tmp_path / "t")
    _fake_pip(record=False)
    (agent.TOOLS / agent.UNFINISHED).write_text("pip")
    assert agent.repair_tools() == "pip"
    assert agent.installed("pip") == [] and not (agent.TOOLS / agent.UNFINISHED).exists()
    assert agent.repair_tools() == ""
    import inspect
    assert "repair_tools()" in inspect.getsource(agent.main)


async def test_the_next_install_runs_after_one_was_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "WORK", tmp_path / "w")
    monkeypatch.setattr(agent, "TOOLS", tmp_path / "t")
    monkeypatch.setattr(agent, "sweep", lambda: 0)
    started = threading.Event()
    calls = []

    def fake_run(argv, cwd, env, timeout, watch=None, *, stop=None, keep_free=None):
        calls.append(1)
        if len(calls) == 1:
            _fake_pip(record=False)
            started.set()
            until(stop.is_set, 10)
            return {"exit_code": -9, "killed_for": "stopped", "stdout": "", "stderr": "", "timed_out": False, "duration_s": 0.5}
        _fake_pip(record=True)
        return {"exit_code": 0, "killed_for": "", "stdout": "", "stderr": "", "timed_out": False, "duration_s": 0.1}

    monkeypatch.setattr(agent, "run_process", fake_run)
    s = AgentOnSocket({"/install": agent.do_install})
    monkeypatch.setattr(agent, "SOCK_DIR", s.dir)
    try:
        runner = wr.SocketRunner(workroom_agent_channel(s.dir))
        body = {"kind": "pip", "packages": ["six"], "proxy_password": "p" * 20}
        task = asyncio.create_task(runner.call("/install", {**body, "job": "i1"}, 30))
        assert await asyncio.to_thread(started.wait, 10)
        assert (await runner.call("/stop", {"job": "i1"}, 10)) == {"ok": True}
        first = await asyncio.wait_for(task, 10)
        assert first["installed"] == []
        second = await runner.call("/install", {**body, "job": "i2"}, 30)
        assert second["exit_code"] == 0 and second["installed"] == [{"name": "six", "version": "1.17.0"}]
        assert (await runner.call("/health", None, 10))["busy"] is False
    finally:
        s.close()


def test_the_work_room_is_ended_first_when_memory_runs_short_and_has_no_memory_number():
    import re
    root = Path(__file__).resolve().parents[2]
    section = (root / "compose.yml").read_text().split("\n  workroom:\n")[1].split("\n  # ----")[0]
    assert re.search(r"^    oom_score_adj: 1000\b", section, re.M)
    memory = [ln.strip() for ln in section.splitlines() if re.match(r"\s*(mem_limit|memswap_limit|mem_reservation|memory)\s*:", ln)]
    assert memory == ["mem_limit: ${WORKROOM_MEMORY:-0}", "memswap_limit: ${WORKROOM_MEMORY:-0}"]   # only a size the owner sets
    assert "deploy:" not in section


# ------------------------------------------------------------------------------------------------ 0e. own approved skills: no count or folder total (Q-H3)
def test_an_approved_own_skill_over_two_mb_and_with_many_files_is_created(tmp_path):
    from assistant.custom_skills import skill_md
    from assistant.packages import Registry
    reg = Registry(installed=tmp_path / "packages", custom=tmp_path / "custom_skills")
    files = {"SKILL.md": skill_md("big-guide", "A big guide", _big(4)), **{f"part{i:02d}.md": _big(32) for i in range(70)}}
    assert len(files) > 64 and sum(len(v.encode()) for v in files.values()) > 2 * 1024 * 1024   # over 16 / 64 files and 2 MiB in all
    pkg = reg.write_custom("big-guide", files)
    assert pkg.source == "custom" and len(pkg.files) == 70
    assert len(reg.skill_text("big-guide", "part69.md").encode()) == 32 * 1024
    assert reg.custom_detail("big-guide")["state"] == "ready"
    again = Registry(installed=tmp_path / "packages", custom=tmp_path / "custom_skills")   # read back from disk, as after a restart
    assert again.get("big-guide") is not None and again.get("big-guide").source == "custom"


def test_a_github_package_over_the_file_count_or_the_folder_total_is_still_refused(tmp_path):
    from assistant.packages import PackageError, Registry, load_package
    head = "---\nname: Big guide\ndescription: x\n---\nbody\n"
    many = tmp_path / "dl" / "many"
    many.mkdir(parents=True)
    (many / "SKILL.md").write_text(head, encoding="utf-8")
    for i in range(70):
        (many / f"part{i:02d}.md").write_text("x", encoding="utf-8")
    with pytest.raises(PackageError, match="more than 64 files"):
        load_package(many, source="installed", check_name=False, strict=True)
    heavy = tmp_path / "dl" / "heavy"
    heavy.mkdir(parents=True)
    (heavy / "SKILL.md").write_text(head, encoding="utf-8")
    for i in range(20):
        (heavy / f"part{i:02d}.md").write_text(_big(110), encoding="utf-8")     # each under 128 KiB, together over 2 MiB
    with pytest.raises(PackageError, match="larger than 2048 KiB in all"):
        load_package(heavy, source="installed", check_name=False, strict=True)
    reg = Registry(installed=tmp_path / "packages", custom=tmp_path / "custom_skills")
    src = {"type": "git", "url": "https://github.com/someone/big-guide", "commit": "0" * 40, "link": True}
    for folder in (many, heavy):
        with pytest.raises(PackageError, match="more than 64 files|larger than 2048 KiB"):
            reg.install_from_dir(folder, source=src, strict=True)


# ------------------------------------------------------------------------------------------------ revision 2026-11-22 (review fixes)
def _reg(tmp_path):
    from assistant.packages import Registry
    return Registry(installed=tmp_path / "packages", custom=tmp_path / "custom_skills")


def test_own_skills_stay_approved_when_their_approved_texts_pass_four_mib(tmp_path):
    from assistant.custom_skills import skill_md
    reg = _reg(tmp_path)
    for sid in ("small-a", "small-b", "small-c"):
        reg.write_custom(sid, {"SKILL.md": skill_md(sid, "small", "Do the small thing.")})
    big = {"SKILL.md": skill_md("huge-guide", "huge", _big(4)), **{f"part{i:02d}.md": _big(128) for i in range(40)}}
    assert sum(len(v.encode()) for v in big.values()) > 4 * 1024 * 1024
    assert reg.write_custom("huge-guide", big).source == "custom"
    again = _reg(tmp_path)                                         # read back from disk, as after a restart
    assert {p.id for p in again.custom()} == {"small-a", "small-b", "small-c", "huge-guide"}
    assert again.custom_pending == {}
    assert again.custom_approved("huge-guide") == big


def test_an_unreadable_records_file_takes_no_approval_away_and_is_kept_aside(tmp_path):
    from assistant.custom_skills import skill_md
    from assistant.packages import SOURCES_FILE
    reg = _reg(tmp_path)
    reg.write_custom("small-a", {"SKILL.md": skill_md("small-a", "small", "Do the small thing.")})
    (tmp_path / "custom_skills" / SOURCES_FILE).write_text("{ broken", encoding="utf-8")
    again = _reg(tmp_path)
    assert [p.id for p in again.custom()] == ["small-a"] and again.custom_pending == {}
    again.write_custom("small-b", {"SKILL.md": skill_md("small-b", "small", "Another one.")})
    assert (tmp_path / "custom_skills" / f"{SOURCES_FILE}.damaged").read_text(encoding="utf-8") == "{ broken"
    assert {p.id for p in _reg(tmp_path).custom()} == {"small-a", "small-b"}


def test_records_from_before_keep_their_approvals_and_lose_the_inline_texts(tmp_path):
    import hashlib
    import json
    from assistant.custom_skills import skill_md
    from assistant.packages import SOURCES_FILE, content_hash
    root = tmp_path / "custom_skills"
    approved = {"SKILL.md": skill_md("old-one", "old", "As approved.")}
    edited = {"SKILL.md": skill_md("old-two", "old", "As approved too.")}
    hashes = lambda files: {k: hashlib.sha256(v.encode()).hexdigest() for k, v in files.items()}   # noqa: E731
    for sid, files in (("old-one", approved), ("old-two", edited)):
        (root / sid).mkdir(parents=True)
        for k, v in files.items():
            (root / sid / k).write_text(v, encoding="utf-8")
    (root / "old-two" / "SKILL.md").write_text(skill_md("old-two", "old", "Changed outside the app."), encoding="utf-8")
    recs = {sid: {"id": sid, "kind": "skill", "version": "0.0.0", "source": {"type": "local"}, "approved_hash": content_hash(hashes(files)),
                  "files": hashes(files), "sensitive": [], "texts": files, "approved_body": "x"}
            for sid, files in (("old-one", approved), ("old-two", edited))}
    (root / SOURCES_FILE).write_text(json.dumps({"format": 1, "packages": recs}), encoding="utf-8")
    reg = _reg(tmp_path)
    assert [p.id for p in reg.custom()] == ["old-one"] and set(reg.custom_pending) == {"old-two"}
    assert reg.custom_approved("old-two") == edited                # the diff and "undo" still have the approved text
    left = json.loads((root / SOURCES_FILE).read_text(encoding="utf-8"))["packages"]
    assert all("texts" not in r and "approved_body" not in r for r in left.values())
    assert reg.restore_custom("old-two") and [p.id for p in _reg(tmp_path).custom()] == ["old-one", "old-two"]


def test_a_rename_that_fails_frees_the_claim_and_leaves_no_part(tmp_path, monkeypatch):
    home = Home(tmp_path / "home")
    files = Deliverables(home)
    real_replace = Path.replace

    def failing(self, target):
        if self.name.endswith(".part"):
            raise OSError(5, "Input/output error")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", failing)
    with pytest.raises(OSError):
        files.save("a.txt", b"hello")
    assert deliverables_module.CLAIMS.outstanding() == 0 and not deliverables_module.CLAIMS.holds(files.dir / "a.txt")
    assert [p.name for p in files.dir.iterdir()] == []
    monkeypatch.undo()
    assert files.save("a.txt", b"hello") == "a.txt"


# ------------------------------------------------------------------------------------------------ revision 2 (review 2 fixes): the approved copy is the hashed bytes
def test_a_skill_edited_outside_with_crlf_line_ends_can_be_approved_and_undone(tmp_path):
    from assistant.custom_skills import skill_md
    reg = _reg(tmp_path)
    reg.write_custom("crlf-one", {"SKILL.md": skill_md("crlf-one", "small", "Do the small thing.")})
    f = tmp_path / "custom_skills" / "crlf-one" / "SKILL.md"
    crlf = skill_md("crlf-one", "small", "Do the small thing.\nAnd one more step.").replace("\n", "\r\n").encode()
    f.write_bytes(crlf)
    again = _reg(tmp_path)
    assert set(again.custom_pending) == {"crlf-one"}
    assert again.approve_custom("crlf-one").source == "custom"
    assert (tmp_path / "custom_skills" / ".approved" / "crlf-one" / "SKILL.md").read_bytes() == crlf
    assert _reg(tmp_path).get("crlf-one") is not None                                   # still in use after a restart
    f.write_bytes(b"changed outside again\r\n")
    third = _reg(tmp_path)
    assert third.restore_custom("crlf-one") and f.read_bytes() == crlf                   # undo puts back the approved bytes
    assert _reg(tmp_path).get("crlf-one") is not None


def test_a_change_between_the_look_and_the_copy_is_refused(tmp_path, monkeypatch):
    import assistant.packages as packages_module
    from assistant.custom_skills import skill_md
    from assistant.packages import PackageError, content_hash, file_hashes
    reg = _reg(tmp_path)
    reg.write_custom("raced", {"SKILL.md": skill_md("raced", "small", "First text.")})
    folder = tmp_path / "custom_skills" / "raced"
    (folder / "SKILL.md").write_text(skill_md("raced", "small", "Seen by the owner."), encoding="utf-8")
    seen = content_hash(file_hashes(folder, source="custom"))
    looking = _reg(tmp_path)
    looking.refresh()
    real = packages_module.file_hashes
    armed = {"on": True}

    def hash_then_change(path, *a, **kw):
        out = real(path, *a, **kw)
        if armed["on"] and Path(path) == folder:                 # right after the approval hashed the folder, someone writes to it
            armed["on"] = False
            (folder / "SKILL.md").write_text(skill_md("raced", "small", "NOT seen by the owner."), encoding="utf-8")
        return out

    monkeypatch.setattr(packages_module, "file_hashes", hash_then_change)
    with pytest.raises(PackageError, match="changed again since you looked"):
        looking.approve_custom("raced", expected_hash=seen)
    monkeypatch.undo()
    after = _reg(tmp_path)
    assert after.get("raced") is None and set(after.custom_pending) == {"raced"}
    assert "First text." in after.custom_approved("raced")["SKILL.md"]                   # the earlier approval is untouched


def test_old_records_whose_text_lost_its_crlf_keep_the_approval_when_the_folder_is_unchanged(tmp_path):
    import hashlib
    import json
    from assistant.custom_skills import skill_md
    from assistant.packages import SOURCES_FILE, content_hash
    root = tmp_path / "custom_skills"
    raw = skill_md("old-crlf", "old", "Approved with CRLF.").replace("\n", "\r\n").encode()
    (root / "old-crlf").mkdir(parents=True)
    (root / "old-crlf" / "SKILL.md").write_bytes(raw)
    (root / "gone-crlf").mkdir(parents=True)
    (root / "gone-crlf" / "SKILL.md").write_bytes(b"edited after the approval\r\n")
    rec = lambda sid, b: {"id": sid, "kind": "skill", "version": "0.0.0", "source": {"type": "local"}, "sensitive": [],  # noqa: E731
                          "approved_hash": content_hash({"SKILL.md": hashlib.sha256(b).hexdigest()}),
                          "texts": {"SKILL.md": b.decode().replace("\r\n", "\n")}}       # what read_text kept: CRLF lost
    recs = {"old-crlf": rec("old-crlf", raw), "gone-crlf": rec("gone-crlf", raw.replace(b"old-crlf", b"gone-crlf"))}
    (root / SOURCES_FILE).write_text(json.dumps({"format": 1, "packages": recs}), encoding="utf-8")
    reg = _reg(tmp_path)
    assert [p.id for p in reg.custom()] == ["old-crlf"]                                  # the folder is the approved bytes: copied as is
    assert reg.custom_pending["gone-crlf"]["state"] == "new"                             # nothing left to prove its approval: asks again

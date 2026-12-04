"""The helpers and triggers of the memory pass (memory_upkeep.py): the secret scrub, MEMORY.md layout and budget fitting, changed-line
counts, the switch, the idle and nightly triggers and the API shape the apps read. The pass itself (claims, reconcile, undo, usage
limit) is covered end to end in test_memory_pass.py, step by step in test_memory_claims.py and test_memory_reconcile.py. No request
ever leaves the process."""

import httpx
from types import SimpleNamespace

from assistant.memory_upkeep import (MemoryUpkeep, budget_from_env, fit_budget, in_layout, line_changes, migrate_layout, scrub)
from assistant.home import INJECT_CAPS, Home
from assistant.server import Settings, create_app
from assistant.store import Store

from test_memory_pass import Clock, brain, claim_of, read, say, setup, ts  # noqa: F401
from test_server import AUTH, TOKEN, Running


def test_finished_logs_go_first_and_durable_facts_stay_when_the_budget_bites():
    text = ("# MEMORY.md\n\n## About the user\n- Shoe size 255 mm\n- Deliveries to the office front desk\n\n## Ongoing\n- Renew the passport\n\n"
            "## Decided & done\n" + "\n".join(f"- Finished job {i}: " + "processed 400 items, 30 retried. " * 8 for i in range(20)) + "\n")
    out = fit_budget(text, 1_000)
    assert len(out) <= 1_000 and "Shoe size 255 mm" in out and "office front desk" in out and "Renew the passport" in out
    assert out.count("Finished job") < 20 and "Finished job 19" in out                  # the oldest finished items went first
    assert all(line in text for line in out.splitlines() if "Finished job" in line)   # R7: the per-line cut is gone; kept lines are whole
    assert INJECT_CAPS == {"user.md": 3_000, "assistant.md": 3_000, "AGENTS.md": 3_000} and in_layout(out)
    assert budget_from_env({"ASSISTANT_MEMORY_BUDGET": "5000"}) == 5000 and budget_from_env({}) == 20000
    assert budget_from_env({"ASSISTANT_MEMORY_BUDGET": "12"}) == 800 and budget_from_env({"ASSISTANT_MEMORY_BUDGET": "a lot"}) == 20000


def test_other_section_names_move_into_the_current_layout_keeping_every_item():
    text = "# MEMORY.md\n\n## Facts\n- a\n\n## Ongoing\n- c\n\n## 완료한 일\n- d\n\n## Decided & done\n- f\n\n## Odd name\n- e\nstill e\n"
    out = migrate_layout(text)   # only the three names of the layout are known; any other heading's items go to About the user
    assert out == "# MEMORY.md\n\n## About the user\n- a\n- d\n- e still e\n\n## Ongoing\n- c\n\n## Decided & done\n- f\n"
    assert migrate_layout(out) == out and in_layout(out)


def test_the_secret_scrub_takes_out_values_by_shape_only():
    # (hc-privacy: the old test also expected "password"/"PIN"/"OTP" words in several languages to drop a line; no word decides now,
    # the bare-code and spoken-password cases are the extracting model's `secret` flag: test_memory_claims.py)
    text = ("- Bank site: Hunter2024!\n- card 4111 1111 1111 1111 paid\n- Likes tea\n"
            "- API key sk-abcdefghijklmnopqrstu123\n- IBAN GB82 WEST 1234 5698 7654 32 (salary)\n- ID 900101-1234567\n")
    out, n = scrub(text)
    for secret in ("Hunter2024", "4111 1111", "sk-abcdef", "WEST 1234", "1234567"):
        assert secret not in out
    assert "Likes tea" in out and n == 5
    for kept in ("hotpot: 2 servings", "Timezone: Asia/Seoul", "laptop is 13 inch", "call 010-1234-5678", "order: 20261112", "GB82 WEST 1234 5698 7654 33"):
        assert scrub(kept) == (kept, 0)
    assert scrub("label: Tr0ub4dor&3") == ("", 1)                  # a "label: value" line whose value is password-shaped, in any language
    assert scrub("비밀번호: sunflower7") == ("", 1)


async def test_the_server_uses_the_look_backs_switch(tmp_path):
    store = Store()
    up = MemoryUpkeep(store, Home(tmp_path / "home"), None, brain(), lambda: ("p", "m"))
    assert up.enabled()
    store.set_meta("reflection:enabled", "0")
    assert not up.enabled()


def test_changes_count_rewrites_as_tidied():
    ch = line_changes("- Shoe size is 255 mm and clothing size is M; said while shopping\n- Old log line about job 1\n",
                      "- Shoe size 255 mm, clothing M\n- Lives near the river\n")
    assert ch["tidied"] == 2 and ch["new"] == 1 and ch["added"] == ["Shoe size 255 mm, clothing M", "Lives near the river"]


async def test_a_pass_runs_every_hour_when_there_is_something_new(tmp_path):
    from assistant.memory_upkeep import PASS_EVERY
    fn = brain()
    store, home, up, clock, inbox = setup(tmp_path, fn, swept=False)
    first = say(store, clock.t - 60, "user", "first")
    out = await up.idle_tick()
    assert out is not None and out["trigger"] == "hourly" and len(fn.calls) >= 1
    clock.t += 1800
    say(store, clock.t - 10, "user", "second")
    assert await up.idle_tick() is None                          # less than an hour after the last pass
    clock.t += PASS_EVERY + 1
    out = await up.idle_tick()
    assert out is not None and out["trigger"] == "hourly"       # an hour on, with a message nobody has filed yet
    clock.t += 3 * 3600
    assert await up.idle_tick() is None                          # no new message and an empty inbox: nothing new
    inbox.add("Likes oat milk", "preference", first)           # a note alone is new signal
    clock.t += PASS_EVERY + 1
    out = await up.idle_tick()
    assert out is not None and out["trigger"] == "hourly"


async def test_the_hourly_pass_runs_while_the_app_is_in_use(tmp_path):
    fn = brain()
    store, home, up, clock, inbox = setup(tmp_path, fn, swept=False)
    up.last_use = lambda: clock.t - 60                           # the app was used a minute ago: no 10-minute wait for the hourly pass
    say(store, clock.t - 60, "user", "first")
    out = await up.idle_tick()
    assert out is not None and out["trigger"] == "hourly"


async def test_the_nightly_pass_waits_until_the_app_is_left_alone(tmp_path):
    fn = brain()
    store, home, up, clock, inbox = setup(tmp_path, fn)
    used = [clock.t - 60]
    slept = []

    async def sleep(s):
        slept.append(s)
        clock.t += s
        if len(slept) == 3:
            used[0] = clock.t - 700
    up.last_use, up.sleep = (lambda: used[0]), sleep
    say(store, clock.t - 3600, "user", "hello")
    out = await up.nightly()
    assert len(slept) == 3 and out["status"] == "done" and out["trigger"] == "nightly"


async def test_memory_pass_api_shows_the_last_pass_its_changes_and_undoes_it(tmp_path):
    from test_memory_pass import plan_for
    fn = brain(extract={"claims": [claim_of(1, "Takes tea without sugar", "I always take my tea without sugar")]}, reconcile=plan_for)
    s = Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "a.db"), home_dir=str(tmp_path / "home"),
                 scheduler=False)
    async with Running(create_app(s, tools=[], stream_fn=fn)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        got = (await c.get("/api/reflection")).json()
        assert got["memory"] == {"last_pass": None, "last_attempt": None}
        assert (await c.post("/api/reflection/memory/undo")).status_code == 404
        store = Store(str(tmp_path / "a.db"))
        store.set_profile(timezone="Asia/Seoul")
        (tmp_path / "home" / "MEMORY.md").write_text("# MEMORY.md\n\n## About the user\n- Likes tea\n\n## Ongoing\n- Dentist visit is on "
                                                     "2026-11-10. Parking is behind the clinic.\n\n## Decided & done\n")
        store.add_message("user", "I always take my tea without sugar", author="owner")
        out = (await c.post("/api/reflection/memory/run")).json()
        assert out["status"] == "done" and "MEMORY.md" in out["files"]
        last = (await c.get("/api/reflection")).json()["memory"]["last_pass"]
        assert {"at", "status", "code", "added", "tidied", "files", "trigger", "undone", "can_undo"} <= set(last)   # fields are only added
        assert last["can_undo"] and last["trigger"] == "manual" and last["added"] >= 1 and last["stats"]["claims_admitted"] == 1
        changes = (await c.get("/api/reflection/memory")).json()["changes"]
        mem = next(ch for ch in changes if ch["file"] == "MEMORY.md")
        assert "Takes tea without sugar" in mem["added"] and any("Dentist" in x for x in mem["removed"])
        undone = (await c.post("/api/reflection/memory/undo")).json()
        assert "MEMORY.md" in undone["restored"] and undone["last_pass"]["undone"] is True
        assert "Takes tea" not in (tmp_path / "home" / "MEMORY.md").read_text()
        assert (await c.post("/api/reflection/memory/undo")).status_code == 404
        await c.put("/api/reflection/enabled", json={"enabled": False})
        n = len(fn.calls)
        assert (await c.post("/api/reflection/memory/run?force=true")).json()["code"] == "switched_off" and len(fn.calls) == n


def test_memory_md_size_counts_bytes_and_other_files_characters(tmp_path):
    from assistant.memory_reconcile import pin
    home = Home(tmp_path / "home")
    home.write("MEMORY.md", "# MEMORY.md\n\n## About the user\n- " + "가" * 7000 + "\n", by="system")      # 21,000 bytes
    assert pin(home, "MEMORY.md", "2026-11-16", 20000).over_budget is True
    home.write("MEMORY.md", "# MEMORY.md\n\n## About the user\n- " + "a" * 19000 + "\n", by="system")     # 19,000 bytes
    assert pin(home, "MEMORY.md", "2026-11-16", 20000).over_budget is False
    home.write("user.md", "가" * 1000, by="system")                                                       # 3,000 bytes, 1,000 characters
    assert pin(home, "user.md", "2026-11-16", 1500).over_budget is False
    home.write("user.md", "a" * 1600, by="system")
    assert pin(home, "user.md", "2026-11-16", 1500).over_budget is True


def test_the_pass_log_append_keeps_a_300000_byte_log_whole(tmp_path):
    home = Home(tmp_path / "home")
    old = "- an old line that stays\n" * 12_000                 # 300,000 bytes: past the agent's read cut
    home.write("memory/log/2026-11-16.md", old, by="system")
    upkeep = MemoryUpkeep(Store(), home, None, None, lambda: None)
    upkeep._log_append(SimpleNamespace(log_path="memory/log/2026-11-16.md"))("## Verified extraction runZ 10:00\n- claim:x")
    saved = home.read("memory/log/2026-11-16.md", whole=True)
    assert saved.startswith(old) and saved.endswith("- claim:x\n") and "[truncated" not in saved

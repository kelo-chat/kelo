"""Capture first, file later (memory_inbox.py + the memory pass) and reading only what is relevant (recall.py), with fake models:
the remember tool's dated inbox lines (filing and undo of the pass are in test_memory_pass.py), dated lines and oldest-first ageing, the section index (FTS5/BM25) and the turn's note (relevant
sections once, then by path; never in the cached system prompt)."""

import json

import httpx

from assistant.home import Home
from assistant.memory_inbox import INBOX, MemoryInbox, inbox_tools
from assistant.memory_upkeep import fit_budget, line_date, tag_new_lines
from assistant.providers import Done, TextDelta
from assistant.recall import Recall, TurnRecall, query_terms, search_tool, sections
from assistant.server import TURN_NOTE, Settings, create_app
from assistant.store import Store

from test_memory_pass import Clock, ts
from test_server import AUTH, TOKEN, Running, read_events

def answering(text):
    async def fn(provider, request, **kw):
        yield TextDelta(text)
        yield Done("stop")
    return fn


# ---------------------------------------------------------------------------------------------------------- the inbox
async def test_remember_writes_a_dated_line_with_its_source_newest_first(tmp_path):
    home = Home(tmp_path / "home")
    clock = Clock(ts(2026, 11, 9, 14, 3))
    inbox = MemoryInbox(home, tz=lambda: "Asia/Seoul", clock=clock)
    from assistant.owner_messages import OwnerMessages
    store = Store()
    seat = store.add_message("user", "Prefers  window seats", author="owner")
    fridays = store.add_message("user", "Works from home on Fridays", author="owner")
    secret = store.add_message("user", "password: hunter22", author="owner")
    turn = {"source": "chat", "unattended": False, "owner_message": seat}
    [tool] = inbox_tools(inbox, OwnerMessages(store), lambda: turn)
    assert tool.name == "remember"
    out = await tool.handler({"quote": "Prefers  window seats", "kind": "preference"})
    assert out == f'noted: 2026-11-09 14:03 · m{seat} · preference · "Prefers window seats"'
    clock.t += 60
    turn["owner_message"] = fridays
    await tool.handler({"quote": "Works from home on Fridays"})
    assert [ln.split(" · ")[-1] for ln in inbox.lines()] == ['"Works from home on Fridays"', '"Prefers window seats"']
    await tool.handler({"quote": "prefers window seats"})                      # already waiting: not twice
    assert len(inbox.lines()) == 2
    turn["owner_message"] = secret
    assert (await tool.handler({"quote": "password: hunter22"})).startswith("error:")   # a secret is never kept
    assert "hunter22" not in (home.root / INBOX).read_text()
    for i in range(255):
        inbox.add(f"fact number {i}", "fact", seat)
    assert len(inbox.lines()) == 257 and "fact number 254" in inbox.lines()[0]     # no line limit: nothing is dropped
    block = inbox.prompt_block()
    assert block.count("\n- ") == 257 and "fact number 254" in block.splitlines()[1] and "older in" not in block   # every line shown


async def test_a_long_note_is_kept_whole(tmp_path):
    from assistant.owner_messages import OwnerMessages
    home = Home(tmp_path / "home")
    inbox = MemoryInbox(home, tz=lambda: "UTC", clock=lambda: 1_800_000_000)
    store = Store()
    long = "Ask me before booking anything over 300 euros, " + ("and tell me which hotel it is, the rooms and the dates " * 6).strip()
    assert len(long) > 300
    mid = store.add_message("user", long, author="owner")
    [tool] = inbox_tools(inbox, OwnerMessages(store), lambda: {"source": "chat", "unattended": False, "owner_message": mid})
    out = await tool.handler({"quote": long, "kind": "preference"})
    assert out.startswith("noted:") and long in inbox.lines()[0]                   # the whole quote, not the first 300 characters


def test_new_lines_get_a_date_and_the_oldest_go_first():
    before = "## About the user\n- Old fact [2026-01-02, said m3]\n"
    after = tag_new_lines(before, "## About the user\n- Old fact [2026-01-02, said m3]\n- New fact\n- Group:\n", "2026-11-09")
    assert after.splitlines()[1:] == ["- Old fact [2026-01-02, said m3]", "- New fact [2026-11-09]", "- Group:"]
    assert line_date("- New fact [2026-11-09]") == "2026-11-09" and line_date("- no tag") == ""
    done = "\n".join(f"- job {d} " + "x" * 120 + f" [2026-{d:02d}-01, task]" for d in (5, 1, 9, 3))
    out = fit_budget("# MEMORY.md\n\n## About the user\n- keep me\n\n## Ongoing\n\n## Decided & done\n" + done + "\n", 400)
    assert "keep me" in out and "job 9" in out and "job 1 " not in out          # the oldest by date went, not the first by position
    assert all(ln.endswith("task]") for ln in out.splitlines() if ln.startswith("- job"))   # shortened lines keep their tag


# ---------------------------------------------------------------------------------------------------------- the section index
def people(home, slug, name, aliases, body):
    home.write(f"memory/people/{slug}.md", f"---\nname: {name}\naliases: [{', '.join(aliases)}]\nrelation: friend\ngroups: []\n---\n\n{body}", by="user")


def test_sections_and_terms():
    assert sections("intro\n# A\none\n## B\ntwo\n") == [("", "intro"), ("A", "one"), ("B", "two")]
    assert query_terms("지우랑 저녁 먹기로 했어 지우랑 7") == ["지우랑", "저녁", "먹기로", "했어"]   # no word list: whole words, once, a lone digit is no term


def test_common_words_count_for_nothing_by_frequency_not_by_a_list(tmp_path):
    home = Home(tmp_path)
    for i in range(6):
        home.write(f"memory/n{i}.md", f"# N{i}\n\n## Plan\nThe plan is that what we do is the thing number {i}.\n", by="user")
    home.write("memory/trip.md", "# Trip\n\n## Visa\nThe visa for Lisbon needs a photo.\n", by="user")
    r = Recall(home)
    assert r.search("what is the plan") == []                                   # every word is in most sections: nothing to go on
    hits = r.search("what is the visa for Lisbon")
    assert hits and hits[0]["path"] == "memory/trip.md"
    assert r.search("lisbons") and r.search("lisbons")[0]["path"] == "memory/trip.md"   # an ending after the word still finds it, in any script


def test_the_index_finds_the_right_section_and_keeps_up_with_changes(tmp_path):
    home = Home(tmp_path / "home")
    store = Store()
    people(home, "jiwoo", "지우", ["Jiwoo"], "# 지우\n\n## Work\nSame team, meets on Mondays.\n\n## Food\nVegetarian; no mushrooms.\n")
    people(home, "minho", "민호", [], "# 민호\n\n## Family\nOlder brother, lives in Busan.\n")
    home.write("memory/trips.md", "# Trips\n\n## Spring\nPassport renewal before the spring trip.\n", by="user")
    store._run("CREATE TABLE IF NOT EXISTS journal (id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT NOT NULL, title TEXT NOT NULL, "
               "summary TEXT NOT NULL, created_at REAL NOT NULL)")
    store._run("INSERT INTO journal(date, title, summary, created_at) VALUES('2026-11-07', 'Dentist', 'Booked a cleaning for Thursday', 1)")
    r = Recall(home, store)
    hits = r.search("지우랑 저녁 먹을 건데 뭐 먹지? food ideas")
    assert hits[0]["path"] == "memory/people/jiwoo.md" and "Vegetarian" in hits[0]["text"] and len(hits) <= 3
    assert r.search("when is the dentist")[0]["path"] == "journal/2026-11-07"
    assert r.search("passport")[0]["key"] == "memory/trips.md#Spring"
    assert r.search("hello yonder") == []   # (was "hello there": no stopword list any more; a frequent word is dropped by frequency, see the test below)
    home.write("memory/trips.md", "# Trips\n\n## Autumn\nVisa for the autumn trip.\n", by="user")
    assert r.search("passport") == [] and r.search("visa")[0]["key"] == "memory/trips.md#Autumn"
    (home.root / "memory/trips.md").unlink()
    assert r.search("visa") == []
    home.write("memory/inbox.md", "# inbox.md\n- 2026-11-09 10:00 · m1 · fact · visa\n", by="user")
    assert r.search("visa") == []                                   # the inbox is shown on its own, not indexed


def test_the_turn_note_carries_the_fresh_notes_and_no_memory_sections(tmp_path):
    home = Home(tmp_path / "home")
    store = Store()
    people(home, "jiwoo", "지우", [], "# 지우\n\n## Food\nVegetarian; no mushrooms.\n")
    inbox = MemoryInbox(home)
    inbox.add("Started a new job", "fact", 1)
    tr = TurnRecall(Recall(home, store), inbox)
    note = tr.block()
    assert "### Just noted" in note and "Started a new job" in note
    assert "Vegetarian" not in note and "From your notes" not in note and "memory/people/jiwoo.md" not in note   # memory is searched, not sent
    assert TurnRecall(Recall(home, store), None).block() == ""


async def test_the_turn_note_carries_the_notes_and_the_system_prompt_stays_the_same(tmp_path):
    seen = []

    async def fn(provider, request, **kw):
        seen.append(request.messages)
        yield TextDelta("ok")
        yield Done("stop")

    s = Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "a.db"), home_dir=str(tmp_path / "home"),
                 scheduler=False)
    app = create_app(s, tools=[], stream_fn=fn)
    home = Home(tmp_path / "home")
    people(home, "jiwoo", "지우", [], "# 지우\n\n## Food\nVegetarian; no mushrooms.\n")
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        for text in ("지우랑 저녁 뭐 먹지?", "지우가 좋아할 만한 곳 알려줘"):
            async with c.stream("POST", "/api/talk", json={"text": text}) as r:
                await read_events(r)
    assert len(seen) == 2 and seen[0][0]["content"] == seen[1][0]["content"]
    assert "Vegetarian" not in seen[0][0]["content"]                       # never in the cached system prompt
    note1, note2 = seen[0][-2]["content"], seen[1][-2]["content"]
    assert note1.startswith(TURN_NOTE) and "Vegetarian" not in note1       # no memory section is sent with the message
    assert "Vegetarian" not in note2 and "memory/people/jiwoo.md" not in note2


async def test_the_remember_tool_is_always_at_hand(tmp_path):
    from assistant.agent.toolbox import CORE_TOOLS
    assert "remember" in CORE_TOOLS
    s = Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "a.db"), home_dir=str(tmp_path / "home"),
                 scheduler=False)
    app = create_app(s, stream_fn=answering("ok"))
    assert "remember" in {t.name for t in app.state.tools}


async def test_a_note_taken_mid_chat_leaves_the_cached_system_prompt_as_it_was(tmp_path):
    """remember writes memory/inbox.md; the next turn's system text is byte for byte the same (the inbox shows in the turn note)."""
    from assistant.providers import ToolCall
    seen = []

    async def fn(provider, request, **kw):
        seen.append(request.messages)
        if len(seen) == 1:
            yield ToolCall(id="c1", name="remember", arguments=json.dumps({"quote": "allergic to peanuts", "kind": "fact"}))
            yield Done("tool_calls")
            return
        yield TextDelta("ok")
        yield Done("stop")

    from pathlib import Path
    s = Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "a.db"), home_dir=str(tmp_path / "home"),
                 scheduler=False, content_dir=str(Path(__file__).resolve().parents[2] / "server" / "content"))   # the real rules: the file list is in them
    app = create_app(s, stream_fn=fn)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        for text in ("I'm allergic to peanuts, by the way.", "What should I cook tonight?"):
            async with c.stream("POST", "/api/talk", json={"text": text}) as r:
                await read_events(r)
    home = Home(tmp_path / "home")
    assert "allergic to peanuts" in (home.root / INBOX).read_text()
    assert "## Your Files" in seen[2][0]["content"]
    assert len(seen) == 3 and seen[0][0]["content"] == seen[2][0]["content"]   # turn 2's system text is turn 1's
    assert INBOX not in seen[2][0]["content"] and "allergic to peanuts" not in seen[2][0]["content"]
    note = next(m["content"] for m in seen[2] if isinstance(m.get("content"), str) and m["content"].startswith(TURN_NOTE))
    assert "allergic to peanuts" in note                                         # the fresh note works before it is filed


def test_fresh_notes_say_they_are_newer_than_the_files(tmp_path):
    from assistant.memory_inbox import MemoryInbox
    from assistant.home import Home
    inbox = MemoryInbox(Home(tmp_path / "home"), tz=lambda: "UTC", clock=lambda: 1_800_000_000)
    inbox.add("Sizes: women's top L", "correction", 5)
    assert "newer than your files" in inbox.prompt_block()


# ---------------------------------------------------------------------------------------------------------- memory_search
def test_memory_search_finds_memory_md_pages_and_the_journal_with_several_phrasings(tmp_path):
    import asyncio
    from pathlib import Path
    home = Home(tmp_path / "home")
    store = Store()
    home.write("MEMORY.md", "# MEMORY.md\n\n## About the user\n- Shirt sizes: women's top L, men's top XL\n", by="user")
    home.write("memory/trips.md", "# Trips\n\n## Spring\nPassport renewal before the spring trip.\n", by="user")
    store._run("CREATE TABLE IF NOT EXISTS journal (id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT NOT NULL, title TEXT NOT NULL, "
               "summary TEXT NOT NULL, created_at REAL NOT NULL)")
    store._run("INSERT INTO journal(date, title, summary, created_at) VALUES('2026-11-07', 'Dentist', 'Booked a cleaning for Thursday', 1)")
    [tool] = [search_tool(lambda: Recall(home, store))]
    assert tool.name == "memory_search" and tool.read_only is True
    out = asyncio.run(tool.handler({"queries": ["shirt sizes", "passport renewal", "when is the dentist", "Passport renewal"]}))
    assert "[MEMORY.md · About the user]" in out and "women's top L" in out
    assert "[memory/trips.md · Spring]" in out and out.count("Passport renewal before") == 1          # each section once
    assert "[journal/2026-11-07" in out and "Booked a cleaning" in out
    assert asyncio.run(tool.handler({"queries": ["zebrafruit"]})) == "Nothing in memory matches these phrasings."
    cfg = Path(__file__).resolve().parents[2] / "server" / "content" / "prompts" / "system.md"
    assert "look in memory with `memory_search`" in cfg.read_text(encoding="utf-8")
    s = Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "a.db"), home_dir=str(tmp_path / "home"),
                 scheduler=False)
    app = create_app(s, stream_fn=answering("ok"))
    assert "memory_search" in {t.name for t in app.state.tools}


def test_memory_search_shows_ten_by_default_and_at_most_a_hundred(tmp_path):
    import asyncio
    home = Home(tmp_path / "home")
    home.write("memory/filler.md", "# Filler\n\n" + "".join(f"## Filler {i}\nordinary text {i}\n\n" for i in range(300)), by="user")
    home.write("memory/quinces.md", "# Quinces\n\n" + "".join(f"## Q{i}\nquince number {i}\n\n" for i in range(120)), by="user")
    [tool] = [search_tool(lambda: Recall(home))]
    assert asyncio.run(tool.handler({"queries": ["quince"]})).count("[memory/quinces.md") == 10
    assert asyncio.run(tool.handler({"queries": ["quince"], "limit": 500})).count("[memory/quinces.md") == 100
    assert asyncio.run(tool.handler({"queries": ["quince"], "limit": 3})).count("[memory/quinces.md") == 3


def test_memory_search_marks_a_record_replaced_by_a_newer_one(tmp_path):
    import asyncio
    home = Home(tmp_path / "home")
    store = Store()
    home.write("memory/2026-11-10.md", "## Verified extraction r1 10:00\n"
               "- claim:c_old · fact · high · owner · m5 · \"women's shirt M\" · Shirt size is M for women\n", by="system")
    store._db.execute("INSERT INTO memory_claims(claim_id, run_id, kind, salience, text, quote, speaker, handle, supersedes, status, "
                      "valid_until, source_path, source_line, created_at, updated_at) VALUES('c_old','r1','fact','high','Shirt size is M for women',"
                      "'women''s shirt M','owner','m5',NULL,'superseded',NULL,'memory/2026-11-10.md',2,1,1)")
    store._db.execute("INSERT INTO memory_claims(claim_id, run_id, kind, salience, text, quote, speaker, handle, supersedes, status, "
                      "valid_until, source_path, source_line, created_at, updated_at) VALUES('c_new','r2','correction','high',"
                      "'Shirt size is L for women','women''s top: L','owner','m9','c_old','active',NULL,'memory/2026-11-16.md',2,2,2)")
    store._db.commit()
    [tool] = [search_tool(lambda: Recall(home, store))]
    out = asyncio.run(tool.handler({"queries": ["shirt size women"]}))
    assert "[memory/2026-11-10.md" in out and "replaced by a newer record" in out and "Shirt size is L for women" in out


def _claim(store, cid, status, supersedes, text, created):
    store._db.execute("INSERT INTO memory_claims(claim_id, run_id, kind, salience, text, quote, speaker, handle, supersedes, status, "
                      "valid_until, source_path, source_line, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (cid, "r", "fact", "high", text, "q", "owner", "m1", supersedes, status, None, "memory/x.md", 2, created, created))
    store._db.commit()


def test_a_section_with_two_replaced_claims_names_which_record_replaced_which(tmp_path):
    import asyncio
    home = Home(tmp_path / "home")
    store = Store()
    home.write("memory/sizes.md", "## Verified extraction r1 10:00\n"
               "- claim:c_a · fact · high · owner · m5 · \"q\" · Shirt size is M for women\n"
               "- claim:c_b · fact · high · owner · m6 · \"q\" · Shoe size is 240\n", by="system")
    _claim(store, "c_a", "superseded", None, "Shirt size is M for women", 1)
    _claim(store, "n_a", "active", "c_a", "Shirt size is L for women", 2)
    _claim(store, "c_b", "superseded", None, "Shoe size is 240", 1)
    _claim(store, "n_b", "active", "c_b", "Shoe size is 250", 2)
    [tool] = [search_tool(lambda: Recall(home, store))]
    out = asyncio.run(tool.handler({"queries": ["shirt shoe size"]}))
    lines = out.splitlines()
    note_a = [x for x in lines if "claim:c_a" in x and "replaced" in x]
    note_b = [x for x in lines if "claim:c_b" in x and "replaced" in x]
    assert len(note_a) == 1 and "claim:n_a: Shirt size is L for women" in note_a[0] and "250" not in note_a[0]
    assert len(note_b) == 1 and "claim:n_b: Shoe size is 250" in note_b[0] and "L for women" not in note_b[0]


def test_a_replaced_record_shows_the_newest_active_record_of_its_chain(tmp_path):
    import asyncio
    home = Home(tmp_path / "home")
    store = Store()
    home.write("memory/sizes.md", "## Verified extraction r1 10:00\n"
               "- claim:c_a · fact · high · owner · m5 · \"q\" · Shirt size is M for women\n", by="system")
    _claim(store, "c_a", "superseded", None, "Shirt size is M for women", 1)
    _claim(store, "c_b", "superseded", "c_a", "Shirt size is L for women", 2)
    _claim(store, "c_c", "active", "c_b", "Shirt size is XL for women", 3)
    [tool] = [search_tool(lambda: Recall(home, store))]
    out = asyncio.run(tool.handler({"queries": ["shirt size women"]}))
    assert "claim:c_a replaced by a newer record, claim:c_c: Shirt size is XL for women" in out
    assert "Shirt size is L for women" not in out


def test_the_text_of_a_newer_record_that_is_no_longer_active_is_not_shown(tmp_path):
    import asyncio
    home = Home(tmp_path / "home")
    store = Store()
    home.write("memory/sizes.md", "## Verified extraction r1 10:00\n"
               "- claim:c_a · fact · high · owner · m5 · \"q\" · Shirt size is M for women\n"
               "- claim:c_d · fact · high · owner · m7 · \"q\" · Shirt size is S for women\n", by="system")
    _claim(store, "c_a", "superseded", None, "Shirt size is M for women", 1)
    _claim(store, "c_b", "superseded", "c_a", "Shirt size is L for women", 2)     # replaced again, nothing newer active
    _claim(store, "c_d", "superseded", None, "Shirt size is S for women", 1)      # its newer record was removed on forget
    [tool] = [search_tool(lambda: Recall(home, store))]
    out = asyncio.run(tool.handler({"queries": ["shirt size women"]}))
    assert "claim:c_a replaced by a newer record" in out and "Shirt size is L for women" not in out
    assert "claim:c_d replaced by a newer record" in out
    assert "claim:c_d replaced by a newer record," not in out

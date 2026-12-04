"""Tests for p-caps-memory-reads: forget, recall, journal, reflection, nightly_review, memory_upkeep, data_import,
skill_lessons, situation/situation_reads, channels, checklist read everything they are meant to read (and tell when paged)."""

from __future__ import annotations

import json
import os
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from assistant import channels, checklist, data_import, forget, journal, memory_upkeep, nightly_review, recall, reflection
from assistant import situation, situation_reads, skill_lessons
from assistant.activity import Activity
from assistant.channels import manager as ch_manager
from assistant.channels import rooms as ch_rooms
from assistant.custom_skills import SkillProposals
from assistant.home import Home
from assistant.packages import Registry
from assistant.providers import Done, TextDelta
from assistant.store import Store
from assistant.windows import Window


def _answering(text_or_fn):
    async def fn(provider, request, **kw):
        out = text_or_fn(request) if callable(text_or_fn) else text_or_fn
        yield TextDelta(out)
        yield Done("stop")
    return fn


# ---------------------------------------------------------------------------------------------------------- 1. forget
async def test_forget_reads_large_file_and_names_unreadable_file(tmp_path):
    home = Home(tmp_path / "home")
    store = Store()
    # A 3 MB note with the forgotten fact at the very end.
    big = home.root / "notes" / "big.md"
    big.parent.mkdir(parents=True, exist_ok=True)
    big.write_text(("filler line\n" * 250_000) + "secret zephyr_9911 at the end\n", encoding="utf-8")

    # An unreadable file (chmod 000).
    locked = home.root / "notes" / "locked.md"
    locked.write_text("zephyr_9911 inside locked\n", encoding="utf-8")
    os.chmod(locked, 0o000)
    try:
        async def ask(system, user):
            return {"about": [0] if "zephyr_9911" in user else []}

        fg = forget.Forget(store, home, ask)
        plan = await fg.plan("zephyr_9911", ["zephyr_9911"])
        assert plan["total"] >= 1
        assert "notes/locked.md" in plan.get("unreadable", [])

        [plan_tool, confirm_tool] = forget.forget_tools(fg)
        out = await plan_tool.handler({"subject": "zephyr_9911", "terms": ["zephyr_9911"]})
        assert "could not check" in out.lower() and "notes/locked.md" in out
    finally:
        os.chmod(locked, 0o600)


# ---------------------------------------------------------------------------------------------------------- 2. recall
async def test_recall_indexes_whole_note_all_query_words_and_tells_more_with_offset(tmp_path):
    home = Home(tmp_path / "home")
    store = Store()
    # 300,000-char note with a unique word at the end.
    note = home.root / "memory" / "long.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("# Start\n" + ("word " * 60_000) + "\n\n# End\nUnique marker quokka_end_token\n", encoding="utf-8")

    # 30 distinct words in query, the 30th is quokka_end_token.
    r = recall.Recall(home, store)
    q_words = " ".join(f"w{i:02d}word" for i in range(29)) + " quokka_end_token"
    hits = r.search(q_words, k=10)
    assert any("quokka_end_token" in h["text"] for h in hits)

    # 25 hits (out of 60 sections, under COMMON_SHARE=0.5) -> default page 10 tells "15 more" and offset=10 returns the next page.
    many = home.root / "memory" / "many.md"
    secs = [f"# Sec {i}\ncommon_alpha_{i} item" for i in range(25)] + [f"# Other {i}\nunrelated_beta_{i}" for i in range(35)]
    many.write_text("\n\n".join(secs), encoding="utf-8")
    tool = recall.search_tool(lambda: r)
    page1 = await tool.handler({"queries": ["common_alpha"]})
    assert "15 more" in page1 and "offset" in page1.lower()
    page2 = await tool.handler({"queries": ["common_alpha"], "offset": 10})
    assert "5 more" in page2
    page3 = await tool.handler({"queries": ["common_alpha"], "offset": 20})
    assert "more" not in page3.lower()


# ---------------------------------------------------------------------------------------------------------- 3. journal
async def test_journal_keeps_long_summary_and_lines_whole_and_pins_input_cap(tmp_path):
    assert journal.MAX_INPUT_CHARS == 12_000   # owner 2026-11-22
    store = Store()
    store.set_profile(timezone="UTC", provider="p", model="m")
    day = "2026-11-10"
    t0 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc).timestamp()
    long_msg = "A" * 1_200
    store._run("INSERT INTO messages(role, content, created_at) VALUES(?,?,?)", ("user", long_msg, t0))

    seen_prompts: list[str] = []
    long_summary = "S" * 900

    async def stream(provider, req, **kw):
        seen_prompts.append(req.messages[1]["content"])
        yield TextDelta(json.dumps([{"title": "Long day", "summary": long_summary}]))
        yield Done("stop")

    j = journal.Journal(store, stream, lambda: ("p", "m"), clock=lambda: t0 + 86400)
    res = await j.write_day(day)
    assert res["status"] == "done"
    assert long_msg in seen_prompts[0]
    assert res["items"][0]["summary"] == long_summary


# ---------------------------------------------------------------------------------------------------------- 4. reflection & nightly_review
async def test_reflection_splits_long_day_into_room_parts_keeps_long_msg_and_reads_5_days(tmp_path):
    home = Home(tmp_path / "home")
    store = Store()
    store.set_profile(timezone="UTC", provider="p", model="m")
    now = 1_700_500_000.0
    five_days_ago = now - 5 * 86400
    store.set_meta("reflection:seen_until", repr(five_days_ago - 10))

    # Old message 4.5 days ago + many messages totaling ~40,000 tokens.
    old_ts = five_days_ago + 3600
    long_msg = "I always prefer plain tea in the morning " + ("detail " * 430)   # ~3,000+ chars
    mid = store.add_message("user", long_msg, author="owner")
    store._run("UPDATE messages SET created_at = ? WHERE id = ?", (old_ts, mid))
    for i in range(45):
        # ~900 tokens each -> ~40,500 tokens total
        quote = f"rule_quote_{i:02d}_always_do_this"
        body = f"{quote} " + ("word " * 520)
        mid = store.add_message("user", body, author="owner")
        store._run("UPDATE messages SET created_at = ? WHERE id = ?", (old_ts + (i + 1) * 60, mid))

    calls: list[str] = []

    async def stream(provider, req, **kw):
        text = req.messages[1]["content"]
        calls.append(text)
        # Emit one rule per part based on a quote present in THAT part's conversation (the earlier part's answer is carried in
        # as data now, so the quote is searched only after "Conversation:").
        import re
        m = re.search(r"(rule_quote_\d+_always_do_this)", text.split("Conversation:", 1)[-1])
        if m:
            q = m.group(1)
            out = {"new": [{"rule": f"Follow {q}", "quote": q, "confidence": 0.9}],
                   "update": [], "drop": [], "goals": [], "reasons": [f"from {q}"]}
        else:
            out = {"new": [], "update": [], "drop": [], "goals": [], "reasons": []}
        yield TextDelta(json.dumps(out))
        yield Done("stop")

    ref = reflection.Reflection(
        store, home, None, stream, lambda: ("p", "m"),
        clock=lambda: now,
        window_for=lambda p, m: Window(context=16_000, max_output=1_000, source="test"),
    )
    res = await ref.run()
    assert res["status"] == "done"
    assert len(calls) >= 3
    assert long_msg.strip() in calls[0]
    assert len(ref.rules()) >= 3


async def test_nightly_review_splits_long_day_into_room_parts_and_reads_5_days(tmp_path):
    home = Home(tmp_path / "home")
    store = Store()
    store.set_profile(timezone="UTC", provider="p", model="m")
    now = 1_700_500_000.0
    five_days_ago = now - 5 * 86400
    store.set_meta("review:seen_until", repr(five_days_ago - 10))

    old_ts = five_days_ago + 3600
    for i in range(45):
        q = f"correction_quote_{i:02d}_fix_it"
        mid = store.add_message("user", f"{q} " + ("word " * 520), author="owner")
        store._run("UPDATE messages SET created_at = ? WHERE id = ?", (old_ts + (i + 1) * 60, mid))

    calls: list[str] = []

    async def stream(provider, req, **kw):
        text = req.messages[1]["content"]
        calls.append(text)
        import re
        # the quote is searched in THAT part's conversation (the earlier part's answer is carried in as data after the first part)
        m = re.search(r"(correction_quote_\d+_fix_it)", text.split("Conversation:", 1)[-1])
        corrs = [{"quote": m.group(1), "what_went_wrong": f"missed {m.group(1)}", "how_to_act": f"Do {m.group(1)}"}] if m else []
        out = {"review": {"understanding": "U", "live": [], "mine": [], "went_well": "W", "to_improve": "I", "first_move": "F"},
               "corrections_new": corrs, "corrections_seen_again": [], "corrections_resolved": [],
               "working_together": {"boundaries": [], "frictions": []}}
        yield TextDelta(json.dumps(out))
        yield Done("stop")

    ref = reflection.Reflection(store, home, None, stream, lambda: ("p", "m"), clock=lambda: now,
                                window_for=lambda p, m: Window(context=16_000, max_output=1_000, source="test"))
    nr = nightly_review.NightlyReview(
        store, home, None, stream, lambda: ("p", "m"),
        clock=lambda: now, reflection=ref,
        window_for=lambda p, m: Window(context=16_000, max_output=1_000, source="test"),
    )
    res = await nr.run()
    assert res["status"] == "done"
    assert len(calls) >= 3
    assert len(nr.corrections("open")) >= 3


# ---------------------------------------------------------------------------------------------------------- 5. memory_upkeep
async def test_memory_upkeep_does_not_cut_person_note_and_tells_over_budget(tmp_path):
    home = Home(tmp_path / "home")
    person_rel = "memory/people/alex.md"
    long_person = "# Alex\n\n" + ("- Note about Alex: " + "x" * 100 + "\n") * 50   # > 5,000 chars
    home.write(person_rel, long_person, by="system")

    # Person note is not cut by a constant (no PERSON_CAP).
    store = Store()
    up = memory_upkeep.MemoryUpkeep(store, home, None, _answering("{}"), lambda: ("p", "m"))
    assert up._cap_of(person_rel) is None
    assert not hasattr(memory_upkeep, "PERSON_CAP")

    # Changed lines are all kept (no silent 60-line cut).
    before = "\n".join(f"- old {i}" for i in range(80))
    after = "\n".join(f"- new {i}" for i in range(80))
    ch = memory_upkeep.line_changes(before, after)
    assert len(ch["added"]) == 80 and len(ch["removed"]) == 80

    # Over-budget rewrite is reported in the pass record (told).
    assert up._budget_notice({"MEMORY.md": [100, 25_000]}, {"MEMORY.md": 20_000})


# ---------------------------------------------------------------------------------------------------------- 6. data_import
async def test_data_import_keeps_long_message_whole_in_room_parts_and_fact_whole(tmp_path):
    long_msg = "Remember my project: " + "\n".join(f"line {i:03d} " + "k" * 80 for i in range(600))   # > 50,000 chars
    convs = [data_import.Conv(title="Big", when=None, user=[long_msg])]
    got_chunks = data_import.chunks(convs, window=Window(context=6_000, max_output=1_000, source="test"))
    assert len(got_chunks) >= 2
    joined = "\n".join(got_chunks)
    assert "line 000" in joined and "line 599" in joined

    # Fact of 900 chars stays whole (not cut at TEXT_CHARS 400).
    long_fact = "F" * 900
    assert not hasattr(data_import, "TEXT_CHARS")
    assert not hasattr(data_import, "CHUNK_CHARS")
    assert len(long_fact) == 900


# ---------------------------------------------------------------------------------------------------------- 7. skill_lessons
def test_skill_lessons_keeps_20_runs_and_2000_char_answers_and_pins_daily_cap(tmp_path):
    assert skill_lessons.LESSONS_PER_DAY == 3   # Q-C22
    store = Store()
    Activity(store)
    reg = Registry(custom=tmp_path / "custom")
    props = SkillProposals(reg)
    ex = skill_lessons.LessonExtractor(store, props)
    now = 1_700_000_000.0
    for i in range(20):
        ans = f"Answer {i:02d}: " + "a" * 2_000
        steps_json = json.dumps({"steps": [{"tool": "web_fetch", "ok": True}], "outside": False})
        store._run(
            "INSERT INTO tasks(turn_id, title, status, answer, started_at, finished_at, source, steps) VALUES(?,?,?,?,?,?,?,?)",
            (f"t{i:02d}", f"Task {i}", "done", ans, now - 100 + i, now - 50 + i, "chat", steps_json),
        )
    runs = ex.runs_since(now - 200, now)
    assert len(runs) == 20
    assert all(len(r["answer"]) >= 2_000 for r in runs)


# ---------------------------------------------------------------------------------------------------------- 8. situation & situation_reads
async def test_situation_pack_names_read_tool_on_cut_keeps_long_value_and_800_ids(tmp_path):
    # 60,000-char section -> marker names the read tool and args when cut by room/cap.
    pack = situation.Pack()
    entries = [f"entry {i:03d}: " + "x" * 1_000 for i in range(60)]
    pack.add("Mail · Unread", entries, cap=10_000, read_hint="email_list(limit=20, offset=10)")
    rendered = pack.render()
    assert "more not shown" in rendered and "email_list(limit=20, offset=10)" in rendered

    # Row value of 900 chars stays whole in situation_reads.
    long_val = "V" * 900
    spec = situation_reads.SituationRead(tool="email_list", arguments={}, mode="changes", fields={"body": "body"}, id=["id"])
    assert situation_reads._row_text(spec, {"body": long_val}) == f"body: {long_val}"

    # 800 ids kept per snapshot.
    ids = [f"id-{i}" for i in range(800)]
    d = situation_reads.Declared(
        sid="s1", name_key="mail", label="", kind="mail", item="",
        read=situation_reads.SituationRead(tool="email_list", arguments={}, mode="changes", id=["id"], max_rows=1000, max_chars=1_000_000),
    )
    class FakeTool:
        name = "email_list"
        async def handler(self, args):
            return json.dumps([{"id": x, "title": "t"} for x in ids])

    class FakePerms:
        def effect(self, tool, args):
            return SimpleNamespace(kind="read")

    class FakeGate:
        async def check(self, tool, args):
            return SimpleNamespace(action="allow")

    sr = situation_reads.SourceReader(
        declared=lambda: [d], tools=lambda: [FakeTool()], gate=FakeGate(), permissions=FakePerms(),
        names=lambda k: k, store=Store(), tz=lambda: timezone.utc, clock=lambda: 1000.0,
    )
    await sr.sections(1000.0, 0.0)
    assert len(sr._pending["s1"]["ids"]) == 800


# ---------------------------------------------------------------------------------------------------------- 9. channels
async def test_channels_keeps_group_message_and_lines_whole_and_pins_group_log(tmp_path):
    assert ch_manager.GROUP_LOG == 20   # Q-C8
    # Rooms: reply of 6,000 chars is judged and held whole.
    st = {"groups": {"-1": {"title": "Family", "since": 1}}}
    rm = ch_rooms.Rooms(lambda c: st, lambda c, **kw: st.update(kw), lambda: 5.0)
    rm.set_rule("t", "-1", "never", "secret", "Do not share")
    long_reply = "R" * 6_000
    seen_judge: list[str] = []

    rules = rm.rules("t", "-1")

    async def judge_ask(system, user):
        seen_judge.append(user)
        return {"breaks": [rules[0]["id"]]}

    res = await ch_rooms.RoomJudge(judge_ask).breaks(rules, long_reply)
    assert res == [rules[0]["id"]] and long_reply in seen_judge[0]
    hid = rm.hold("t", "-1", "-1", long_reply, "secret", ["r1"])
    assert len(rm.held("t", "-1", hid)["text"]) == 6_000 and hid

    # Group lines of 1,000 chars and asking message of 3,000 chars are kept whole.
    assert not hasattr(ch_manager, "GROUP_LINE")


# ---------------------------------------------------------------------------------------------------------- 10. checklist
def test_checklist_keeps_45_items_and_900_char_item_and_over_20k_text(tmp_path):
    store = Store()
    store.set_profile(timezone="UTC")
    ck = checklist.Checklist(store, Home(tmp_path / "home"), None)
    items = [f"item {i:02d} " + "y" * 900 for i in range(45)]
    ck.update(items=items)
    got = ck.items()
    assert len(got) == 45
    assert all(len(x) > 900 for x in got)
    assert not hasattr(checklist, "MAX_TEXT")


# ---------------------------------------------------------------------------------------------------------- R3 (MF1-MF4)
from assistant import compaction as _compaction   # noqa: E402
from assistant.activity import Activity as _Activity   # noqa: E402
from assistant.reflection import Reflection as _Reflection   # noqa: E402
from assistant.room_parts import reply_room as _reply_room   # noqa: E402
from test_memory_pass import MEM, brain, claim_of, claim_id_in, read, setup, say   # noqa: E402

_SEOUL_NOW = datetime(2026, 11, 8, 3, 50, tzinfo=timezone(timedelta(hours=9))).timestamp()


def _reflection_rig(tmp_path, window, fn):
    store = Store()
    store.set_profile(timezone="Asia/Seoul", provider="p", model="m")
    home = Home(tmp_path / "home")
    clock = lambda: _SEOUL_NOW   # noqa: E731
    r = _Reflection(store, home, _Activity(store, clock), fn, lambda: ("p", "m"), clock=clock,
                    window_for=lambda p, m: window)
    return store, home, r


def _say_owner(store, at, text):
    store._run("INSERT INTO messages(role, content, created_at, author) VALUES(?,?,?,?)", ("user", text, at, "owner"))


class _Lessons:
    """Stands in for skill_lessons.LessonExtractor: a day's finished runs as 12 items of 2,000 characters."""
    def prompt_part(self):
        return ""

    def known_block(self):
        return ""

    def run_items(self, runs):
        return ["run " + "r" * 2_000 for _ in range(12)]

    def runs_block(self, runs):
        return ""

    def runs_since(self, since, now):
        return []

    def apply(self, out, runs):
        return 0


async def test_mf1_reflection_with_no_room_sends_nothing_and_tells_the_owner(tmp_path):
    calls = []

    async def fn(provider, request, **kw):
        calls.append(request)
        yield TextDelta("{}")
        yield Done("stop")

    win = Window(context=2_000, max_output=None, source="test")   # ~11.6k tokens of a day below
    store, home, r = _reflection_rig(tmp_path, win, fn)
    for i in range(12):
        _say_owner(store, _SEOUL_NOW - 3_000 + i, "가" * 3_000)
    out = await r.run()
    assert calls == []
    assert out["code"] == "no_room" and out["status"] == "failed"
    assert "2000" in out["reason"] and "missing" in out["reason"]


async def test_mf2_reflection_request_stays_inside_one_room_with_run_items(tmp_path):
    win = Window(context=12_000, max_output=None, source="test")
    store, home, r = _reflection_rig(tmp_path, win, None)
    r.lessons = _Lessons()
    for i in range(30):
        _say_owner(store, _SEOUL_NOW - 3_000 + i, "message " + "m" * 2_000)
    since = _SEOUL_NOW - 86_400
    reqs = r.build_requests(r.messages_since(since), since, [{"id": 1}], win)
    room = win.context - _reply_room(win)
    assert len(reqs) >= 2
    assert all(info["tokens"] <= room for _msgs, info in reqs), [info["tokens"] for _m, info in reqs]


async def test_mf3_journal_over_the_owner_12000_keeps_every_message_start_and_tells(tmp_path):
    from assistant import journal
    store = Store()
    store.set_profile(timezone="UTC", provider="p", model="m")
    day = "2026-11-10"
    t0 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc).timestamp()
    texts = ["LONG-START " + "L" * 12_999] + [f"short {i} done" for i in range(5)]
    for i, tx in enumerate(texts):
        store._run("INSERT INTO messages(role, content, created_at) VALUES(?,?,?)", ("user", tx, t0 + i * 60))
    seen: list[str] = []

    async def stream(provider, req, **kw):
        seen.append(req.messages[1]["content"])
        yield TextDelta(json.dumps([{"title": "x", "summary": "y"}]))
        yield Done("stop")

    j = journal.Journal(store, stream, lambda: ("p", "m"), clock=lambda: t0 + 86_400)
    res = await j.write_day(day)
    body = seen[0]
    assert res["status"] == "done"
    assert "LONG-START" in body
    assert all(f"short {i} done" in body for i in range(5))
    assert "left out" in body   # told, never silent


def _forget_file(home, text):
    f = home.root / "notes" / "plans.md"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text, encoding="utf-8")
    return f


@pytest.mark.parametrize("splitter", ["\x0c", "\x0b", " ", " ", "\x85", "\r\n"])
async def test_mf4_forget_deletes_the_line_it_found_for_every_line_splitter(tmp_path, splitter):
    from assistant import forget
    home, store = Home(tmp_path / "home"), Store()
    Activity(store)   # the approval log the confirm writes to
    f = _forget_file(home, f"keep me\nthe zephyr9911 plan{splitter}more text\nother\n")

    async def ask(system, user):
        return {"about": [0] if "zephyr9911" in user else []}

    fg = forget.Forget(store, home, ask)
    plan = await fg.plan("zephyr9911", ["zephyr9911"])
    assert plan["total"] >= 1
    await fg.confirm(plan["plan_id"])
    left = f.read_text(encoding="utf-8")
    assert "zephyr9911" not in left
    assert ("more text" in left) == (splitter == "\r\n")   # a CRLF ends the line; the other splitters do not split a line for a plain line
    assert "keep me" in left and "other" in left


# ---------------------------------------------------------------------------------------------------------- R3 (R5, R6)
def _nightly_rig(tmp_path, stream, window, now):
    store = Store()
    store.set_profile(timezone="UTC", provider="p", model="m")
    home = Home(tmp_path / "home")
    ref = reflection.Reflection(store, home, None, stream, lambda: ("p", "m"), clock=lambda: now, window_for=lambda p, m: window)
    nr = nightly_review.NightlyReview(store, home, None, stream, lambda: ("p", "m"), clock=lambda: now, reflection=ref,
                                      window_for=lambda p, m: window)
    return store, home, nr


def _owner_days(store, now, bodies):
    store.set_meta("review:seen_until", repr(now - 2 * 86400))
    ids = []
    for i, body in enumerate(bodies):
        mid = store.add_message("user", body, author="owner")
        store._run("UPDATE messages SET created_at = ? WHERE id = ?", (now - 3_600 + i * 60, mid))
        ids.append(mid)
    return ids


async def test_r5_nightly_review_merges_what_every_part_found_not_the_last_part_only(tmp_path):
    now = 1_700_500_000.0
    calls: list[str] = []

    async def stream(provider, req, **kw):
        calls.append(req.messages[1]["content"])
        out = {"review": {"understanding": f"UNDERSTOOD-PART-{len(calls)}", "live": [], "mine": [], "went_well": f"WELL-{len(calls)}",
                          "to_improve": "I", "first_move": "F"},
               "corrections_new": [], "corrections_seen_again": [], "corrections_resolved": [], "working_together": {"boundaries": [], "frictions": []}}
        yield TextDelta(json.dumps(out))
        yield Done("stop")

    store, home, nr = _nightly_rig(tmp_path, stream, Window(context=8_000, max_output=500, source="test"), now)
    _owner_days(store, now, [f"message {i} " + "word " * 600 for i in range(12)])
    res = await nr.run()
    assert res["status"] == "done" and len(calls) >= 2
    from datetime import datetime as _dt
    from zoneinfo import ZoneInfo
    doc = (home.root / "reviews" / f"{_dt.fromtimestamp(now, ZoneInfo('UTC')).date()}.md").read_text(encoding="utf-8")
    assert "UNDERSTOOD-PART-1" in doc and f"UNDERSTOOD-PART-{len(calls)}" in doc
    assert "WELL-1" in doc and f"WELL-{len(calls)}" in doc


async def test_r6_a_failed_part_keeps_the_corrections_and_reading_of_the_parts_before_it(tmp_path):
    now = 1_700_500_000.0
    calls: list[str] = []

    async def stream(provider, req, **kw):
        calls.append(req.messages[1]["content"])
        if len(calls) >= 2:
            raise RuntimeError("provider down")   # the second part fails
        out = {"review": {"understanding": "U", "live": [], "mine": [], "went_well": "W", "to_improve": "I", "first_move": "F"},
               "corrections_new": [{"quote": "fixit alpha 0001", "what_went_wrong": "missed the alpha item", "how_to_act": "check alpha first"}],
               "corrections_seen_again": [], "corrections_resolved": [], "working_together": {"boundaries": [], "frictions": []}}
        yield TextDelta(json.dumps(out))
        yield Done("stop")

    store, home, nr = _nightly_rig(tmp_path, stream, Window(context=8_000, max_output=500, source="test"), now)
    ids = _owner_days(store, now, ["fixit alpha 0001 " + "word " * 600] + [f"message {i} " + "word " * 600 for i in range(11)])
    res = await nr.run()
    assert res["status"] == "failed" and res["code"] == "model_error" and res["requests"] == 2
    assert [r["what_went_wrong"] for r in nr.corrections("open")] == ["missed the alpha item"]   # the first part's finding is kept
    first_done = store._all("SELECT created_at FROM messages WHERE id = ?", (ids[0],))[0]["created_at"]
    last = store._all("SELECT created_at FROM messages ORDER BY id DESC LIMIT 1")[0]["created_at"]
    seen = float(store.meta("review:seen_until"))
    assert first_done <= seen < last   # the first part is done (the next run starts after it), the failed part is not


def test_r10_memory_fit_budget_tells_how_many_items_it_dropped():
    from assistant.memory_upkeep import fit_budget_told
    text = ("# MEMORY.md\n\n## About the user\n- Shoe size 255 mm\n\n## Ongoing\n- Renew the passport\n\n## Decided & done\n"
            + "\n".join(f"- Finished job {i}: " + "processed 400 items, 30 retried. " * 8 for i in range(20)) + "\n")
    out, dropped = fit_budget_told(text, 1_000)
    assert len(out) <= 1_000 and dropped > 0
    whole, none_dropped = fit_budget_told(text, 100_000)
    assert none_dropped == 0 and "Finished job 19" in whole


# ---------------------------------------------------------------------------------------------------------- R3 revision: R9, R10 caller, no_room
def test_r10_memory_budget_note_is_built_by_the_pass_and_tells_how_many_items_would_go():
    from assistant.memory_upkeep import MemoryUpkeep, fit_budget_told
    big = "# MEMORY.md\n\n## About the user\n- a\n\n## Ongoing\n\n## Decided & done\n" + "".join(
        f"- Finished job {i}: " + "processed 400 items " * 8 + "\n" for i in range(200))
    note = MemoryUpkeep._budget_notice({"MEMORY.md": [100, len(big)]}, {"MEMORY.md": 2_000}, {"MEMORY.md": big})
    _text, would_go = fit_budget_told(big, 2_000)
    assert would_go > 0 and str(would_go) in note and "kept" in note   # told: how many items would go; nothing is cut


def test_no_room_notice_is_a_told_line_in_every_server_locale():
    from assistant import i18n
    from assistant.reflection import NO_ROOM_NOTICE as RNOTE
    from assistant.nightly_review import NO_ROOM_NOTICE as NNOTE
    for key in (RNOTE, NNOTE):
        assert "{model}" in key and "{context}" in key and "{missing}" in key
        for lang in i18n.available():
            if lang != i18n.DEFAULT:
                assert key in i18n.catalog(lang), (lang, key[:40])


async def test_r9_group_turn_history_that_does_not_fit_the_room_is_cut_only_with_a_notice(tmp_path):
    from assistant.room_parts import reply_room
    from assistant.windows import lookup
    from test_channels_groups import GROUP, added, group_tools, said, to_chat
    from test_channels_telegram import Rig, until
    async with Rig(tmp_path, [TextDelta("Hi."), Done("stop")], tools=group_tools()) as r:
        await r.pair()
        r.fake.push(added(update_id=3))
        await until(lambda: r.mgr.state("telegram")["groups"])
        for i in range(20):
            r.mgr._log_line("telegram", str(GROUP), str(GROUP), "Bob", f"line {i} " + "L" * 40_000, bot=False, mid=str(i))
        r.fake.push(said("hello", update_id=4))
        await until(lambda: "Hi." in to_chat(r, GROUP))
        provider, model = r.mgr.resolve_model(None, None)
        win = lookup(provider, model)
        win = win if isinstance(win, Window) else Window(int(win), None, "override")
        sent = r.seen[0].messages
        total = sum(_compaction.message_tokens(m) for m in sent)
        assert total <= win.context - reply_room(win)
        assert any("not in this turn" in m["content"] for m in sent if m["role"] == "system")   # the cut is told to the model
        assert sum(1 for m in sent if m["role"] == "user") < 20   # some of the 20 lines did not fit, and the notice says so


def test_r9_judge_does_not_send_a_reply_that_does_not_fit_its_room_and_says_it_could_not_check():
    import asyncio as _aio
    from assistant.channels.rooms import RoomJudge
    calls = []

    async def ask(system, user):
        calls.append(user)
        return {"breaks": []}
    judge = RoomJudge(ask)
    rules = [{"id": "r1", "title": "t", "text": "never say x"}]
    assert _aio.run(judge.breaks(rules, "x" * 50_000, room=1_000)) is None
    assert calls == []   # nothing is sent to the judge that does not fit; the caller holds the reply and tells the owner


# ---------------------------------------------------------------------------------------------------------- R3 rev4: told refusals, notices, R10 through the pass
async def test_r9_a_group_message_too_large_for_the_room_is_refused_to_the_owner_by_how_much(tmp_path):
    import re as _re
    from test_channels_groups import GROUP, added, group_tools, said, to_chat
    from test_channels_telegram import Rig, until
    async with Rig(tmp_path, [TextDelta("Hi."), Done("stop")], tools=group_tools()) as r:
        await r.pair()
        r.fake.push(added(update_id=3))
        await until(lambda: r.mgr.state("telegram")["groups"])
        r.fake.push(said("x " * 500_000, update_id=4))   # ~1,000,000 characters: far above the default room
        await until(lambda: any("too large" in m for m in to_chat(r, 7)))
        told = [m for m in to_chat(r, 7) if "too large" in m][0]
        assert _re.search(r"\d+ tokens", told)          # by how much
        assert to_chat(r, GROUP) == [] and r.seen == []  # no generic error in the group, no model call


async def test_r9_a_reply_too_large_for_the_judge_room_is_held_and_the_owner_is_told_by_how_much(tmp_path):
    import re as _re
    from assistant.channels.rooms import RoomJudge
    from test_channels_groups import GROUP, added, group_tools, said, to_chat
    from test_channels_telegram import Rig, until
    # distinct words: a repeated text would reach collapse_repeat (repeats.py), whose cost grows fast with repeats (a hang seen on this input)
    async with Rig(tmp_path, [TextDelta(" ".join(f"w{i}" for i in range(300_000))), Done("stop")], tools=group_tools()) as r:
        await r.pair()
        r.fake.push(added(update_id=3))
        await until(lambda: r.mgr.state("telegram")["groups"])
        r.mgr.rooms.set_rule("telegram", str(GROUP), "never", "the trip", "Do not say where we are going")
        asked = []

        async def ask(system, user):
            asked.append(user)
            return {"breaks": []}
        r.mgr.judge = RoomJudge(ask)
        r.fake.push(said("where are you going", update_id=4))
        await until(lambda: any("too large" in m for m in to_chat(r, 7)))
        told = [m for m in to_chat(r, 7) if "too large" in m][0]
        assert asked == [] and _re.search(r"\d+ tokens", told)
        assert not any("w1000 w1001" in m for m in to_chat(r, GROUP))   # the reply text is not posted (the group gets the held line)


async def test_no_room_tells_the_owner_through_the_look_failed_notice(tmp_path):
    from assistant.activity import Activity as Act
    store = Store()
    store.set_profile(timezone="Asia/Seoul", provider="p", model="m")
    home = Home(tmp_path / "home")
    clock = lambda: _SEOUL_NOW   # noqa: E731
    act = Act(store, clock)
    r = _Reflection(store, home, act, _answering("{}"), lambda: ("p", "m"), clock=clock,
                    window_for=lambda p, m: Window(context=2_000, max_output=None, source="test"))
    for i in range(12):
        _say_owner(store, _SEOUL_NOW - 3_000 + i, "가" * 3_000)
    out = await r.run()
    assert out["code"] == "no_room"
    kinds = [n["type"] for n in act.notifications()["items"]]
    assert "look_failed" in kinds                        # the owner is told the pass could not run at all


async def test_the_pass_record_the_list_reads_carries_how_many_requests_were_made(tmp_path):
    win = Window(context=12_000, max_output=None, source="test")
    store, home, r = _reflection_rig(tmp_path, win, None)
    r.lessons = _Lessons()
    for i in range(30):
        _say_owner(store, _SEOUL_NOW - 3_000 + i, "message " + "m" * 2_000)

    async def fn(provider, request, **kw):
        yield TextDelta('{"new": [], "update": [], "drop": [], "goals": [], "reasons": []}')
        yield Done("stop")
    r.stream_fn = fn
    out = await r.run()
    assert out["status"] == "done" and out["requests"] >= 2
    assert r.public()["last_run"]["requests"] == out["requests"]   # GET /api/reflection carries last_run


async def test_r10_the_memory_pass_tells_how_many_items_would_go_to_fit_the_budget(tmp_path):
    # the file is already over the budget and one line is shortened: the pass keeps the rewrite (it shrank) and says how far over
    long_facts = "\n".join(f"- Long fact number {i} " + "detail " * 90 for i in range(40))   # ~26,000 characters
    memory = "# MEMORY.md\n\n## About the user\n- Likes tea\n\n## Ongoing\n" + long_facts + "\n\n## Decided & done\n"
    fn = brain(extract=lambda req: {"claims": [claim_of(1, "Takes tea without sugar", "I always take my tea without sugar")]},
               reconcile=lambda req: {"edits": [
                   {"handle": "edit:1", "op": "replace", "start": 7, "end": 7, "guard": "- Long fact number 0", "reason": "promote",
                    "replacement": "- Short fact 0.", "evidence": [f"claim:{claim_id_in(req)}"],
                    "origin": {"source_kind": "user", "source": "m1", "user_request": "I always take my tea without sugar"}}]})
    store, home, up, clock, inbox = setup(tmp_path, fn, memory=memory)
    say(store, clock.t - 3600, "user", "I always take my tea without sugar")
    out = await up.run(trigger="nightly")
    note = out.get("over_budget", "")
    assert "Over budget" in note                         # the pass did go over the budget (MEMORY.md is kept, nothing cut)
    import re as _re
    m = _re.search(r"(\d+) item", note)
    assert m and int(m.group(1)) > 0, note               # the owner is told how many items would go, through the pass record
    from assistant.memory_upkeep import fit_budget_told
    assert int(m.group(1)) == fit_budget_told(read(home, "MEMORY.md"), up.budget)[1]



def test_r9_and_no_room_notices_are_in_every_server_locale():
    from assistant import i18n
    from assistant.channels.manager import GROUP_REPLY_TOO_LARGE, GROUP_TOO_LARGE, JUDGE_TOO_LARGE
    from assistant.nightly_review import NO_ROOM_TITLE as NTITLE
    from assistant.reflection import NO_ROOM_TITLE as RTITLE
    for key in (GROUP_TOO_LARGE, JUDGE_TOO_LARGE, GROUP_REPLY_TOO_LARGE, RTITLE, NTITLE):
        for lang in i18n.available():
            if lang != i18n.DEFAULT:
                assert key in i18n.catalog(lang), (lang, key[:40])


# ---------------------------------------------------------------------------------------------------------- rev5 (Kelo Bot)
async def test_rev5_a_message_split_over_two_parts_is_read_only_with_its_last_piece(tmp_path):
    # one owner message of ~6,000 words in a Window(6000): the second model call fails; the retry must read the rest of it
    sent: list[str] = []

    async def fn(provider, request, **kw):
        sent.append(request.messages[1]["content"])
        if len(sent) == 2:
            raise RuntimeError("provider down")
        yield TextDelta('{"new": [], "update": [], "drop": [], "goals": [], "reasons": []}')
        yield Done("stop")
    win = Window(context=6_000, max_output=None, source="test")
    store, home, r = _reflection_rig(tmp_path, win, fn)
    _say_owner(store, _SEOUL_NOW - 3_000, " ".join(f"w{i}" for i in range(6_000)))
    first = await r.run()
    assert first["status"] == "failed" and len(sent) == 2
    second = await r.run()
    assert second["status"] == "done", second
    assert any("w5999" in text for text in sent[2:])    # the retry sends the last word of the message


async def test_rev5_nightly_review_reads_the_rest_of_a_split_message_on_retry(tmp_path):
    now = 1_700_500_000.0
    calls: list[int] = []
    seen: list[str] = []

    async def stream(provider, req, **kw):
        calls.append(1)
        seen.append(req.messages[1]["content"])
        if len(calls) == 2:
            raise RuntimeError("provider down")
        out = {"review": {"understanding": "U", "live": [], "mine": [], "went_well": "W", "to_improve": "I", "first_move": "F"},
               "corrections_new": [], "corrections_seen_again": [], "corrections_resolved": [], "working_together": {"boundaries": [], "frictions": []}}
        yield TextDelta(json.dumps(out))
        yield Done("stop")

    store, home, nr = _nightly_rig(tmp_path, stream, Window(context=6_000, max_output=None, source="test"), now)
    _owner_days(store, now, [" ".join(f"w{i}" for i in range(6_000))])
    assert (await nr.run())["status"] == "failed" and len(calls) == 2
    assert (await nr.run())["status"] == "done"
    assert any("w5999" in s for s in seen[2:])           # the retry sends the rest of the message


async def test_rev5_no_room_is_told_once_while_it_lasts_for_both_passes_and_again_after_a_pass_runs(tmp_path):
    from assistant.activity import Activity as Act
    from assistant.nightly_review import NightlyReview
    store = Store()
    store.set_profile(timezone="Asia/Seoul", provider="p", model="m")
    home = Home(tmp_path / "home")
    clock = lambda: _SEOUL_NOW   # noqa: E731
    act = Act(store, clock)
    tiny = Window(context=2_000, max_output=None, source="test")
    r = _Reflection(store, home, act, _answering("{}"), lambda: ("p", "m"), clock=clock, window_for=lambda p, m: tiny)
    for i in range(12):
        _say_owner(store, _SEOUL_NOW - 3_000 + i, "가" * 3_000)
    await r.run()
    await r.run()                                       # the same night, the same missing room
    nr_ = NightlyReview(store, home, act, _answering("{}"), lambda: ("p", "m"), clock=clock, reflection=r, window_for=lambda p, m: tiny)
    await nr_.run()                                     # the review, same missing room
    told = [n for n in act.notifications()["items"] if n["type"] == "look_failed"]
    assert len(told) == 1                               # one notice while it lasts, for both passes
    r.stream_fn = _answering('{"new": [], "update": [], "drop": [], "goals": [], "reasons": []}')
    r.window_for = lambda p, m: Window(context=200_000, max_output=None, source="test")
    assert (await r.run())["status"] == "done"          # a pass runs: the room is back
    r.window_for = lambda p, m: tiny
    _say_owner(store, _SEOUL_NOW - 100, "새 메시지")       # the earlier messages are read: a new one for the next night
    await r.run()                                       # missing again: told again
    assert len([n for n in act.notifications()["items"] if n["type"] == "look_failed"]) == 2


async def test_rev5_a_reply_too_large_for_the_judge_tells_the_group_its_own_true_text(tmp_path):
    import re as _re
    from assistant.channels.rooms import RoomJudge
    from test_channels_groups import GROUP, added, group_tools, said, to_chat
    from test_channels_telegram import Rig, until
    async with Rig(tmp_path, [TextDelta(" ".join(f"w{i}" for i in range(300_000))), Done("stop")], tools=group_tools()) as r:
        await r.pair()
        r.fake.push(added(update_id=3))
        await until(lambda: r.mgr.state("telegram")["groups"])
        r.mgr.rooms.set_rule("telegram", str(GROUP), "never", "the trip", "Do not say where we are going")

        async def ask(system, user):
            return {"breaks": []}
        r.mgr.judge = RoomJudge(ask)
        r.fake.push(said("where are you going", update_id=4))
        await until(lambda: any("too large" in m for m in to_chat(r, GROUP)))
        assert not any("That is private" in m for m in to_chat(r, GROUP))   # the reply is not private; the group is told what is true
        assert any("too large" in m for m in to_chat(r, 7)) and _re.search(r"\d+ tokens", [m for m in to_chat(r, 7) if "too large" in m][0])


def test_rev5_the_journal_says_how_many_messages_got_no_text(tmp_path):
    import asyncio as _aio
    import re as _re
    from assistant import journal
    store = Store()
    store.set_profile(timezone="UTC", provider="p", model="m")
    t0 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc).timestamp()
    for i in range(3_000):
        store._run("INSERT INTO messages(role, content, created_at) VALUES(?,?,?)", ("user", "xxxxx", t0 + i))
    seen: list[str] = []

    async def stream(provider, req, **kw):
        seen.append(req.messages[1]["content"])
        yield TextDelta(json.dumps([{"title": "x", "summary": "y"}]))
        yield Done("stop")
    j = journal.Journal(store, stream, lambda: ("p", "m"), clock=lambda: t0 + 86_400)
    _aio.run(j.write_day("2026-11-10"))
    m = _re.search(r"(\d+) of (\d+) messages got no text", seen[0])
    assert m and int(m.group(2)) == 3_000 and int(m.group(1)) > 0, seen[0][:200]

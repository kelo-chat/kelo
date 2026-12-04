"""The hourly situation research (situation.py): tick timing, the research switch, no change = no model call, the context pack, the read-only
tool role, proposals (dedupe, told / dropped refused), selection limits, expiry."""

from __future__ import annotations

import json
from datetime import date, datetime

import pytest
from situation_fake import ACTING, READS, SEOUL, DeviceSource, FakeMail, Rig, app_tools, label_of, mail, ts

from assistant import tool_roles
from assistant.effects import TOOL_FAMILY
from assistant.situation import MAX_SELECTED, SEND_ATTEMPT, Section


def rig(tmp_path, t=None, **kw) -> Rig:
    return Rig(tmp_path, t or ts(2026, 11, 17, 9, 9), **kw)


async def propose(r: Rig, key="k1", **kw):
    """The research script of a pass: one proposal, citing the first conversation entry."""
    async def script(tools, user):
        return await tools["propose_help"].handler({"key": key, "title": "T " + key, "prepared": "Why now. Checked X. Unknown Y.",
                                                   "evidence": kw.pop("evidence", ["source:1"]), **kw})
    r.agent.on("situation", script)


# ---------------------------------------------------------------------------------------------------------------- timing
async def test_the_pace_is_a_setting(tmp_path):
    r = rig(tmp_path)
    r.p.update(research_every_minutes=120)
    assert r.sit.slot_start(ts(2026, 11, 17, 11, 20)) == ts(2026, 11, 17, 10, 0)
    for bad in (0, 5000):
        with pytest.raises(ValueError):
            r.p.update(research_every_minutes=bad)
    assert r.p.config()["research"] is True and r.p.config()["research_every_minutes"] == 120
    r.p.update(research_every_minutes=5)
    assert r.sit.slot_start(ts(2026, 11, 17, 11, 22)) == ts(2026, 11, 17, 11, 20)


async def test_research_on_replaces_the_old_pass_and_off_brings_it_back(tmp_path):
    r = rig(tmp_path, mail_box=FakeMail([mail("1", "Hello")]))
    assert (await r.p.tick())["status"] == "done"                           # on: the research pass runs, no old classification (its model was not asked)
    assert r.judged == 0 and r.agent.count("situation") == 1
    r.p.update(research=False)
    r.mail.items = [mail("2", "Again")]
    r.advance(3 * 3600)
    out = await r.p.tick()
    assert out["status"] == "done" and r.judged == 1                        # off: the old pass reads the mail and asks its model


# ---------------------------------------------------------------------------------------------------------------- no change
async def test_the_same_pack_twice_makes_no_second_model_call(tmp_path):
    r = rig(tmp_path)
    r.say("user", "회의 준비해야 해", r.clock.t - 600)
    r.agent.on("situation", lambda tools, user: "nothing to propose")
    first = await r.p.run()
    assert first["status"] == "done" and r.agent.count() == 1
    r.advance(3600)
    second = await r.p.run()
    assert second["status"] == "nothing_new" and r.agent.count() == 1       # the same pack: no model call
    assert [p["status"] for p in r.sit.passes()] == ["no_change", "nothing"]
    r.advance(3600)
    r.say("user", "아, 그리고 우유 사야 해", r.clock.t - 60)
    assert (await r.p.run())["status"] == "done" and r.agent.count() == 2   # something changed: researched again


async def test_an_open_item_and_an_unchanged_pack_do_not_research_again(tmp_path):
    r = rig(tmp_path)
    r.say("user", "내일 일정 있어", r.clock.t - 600)
    await propose(r, useful_until="2026-11-19")
    await r.p.run()
    assert r.agent.count("situation") == 1 and r.agent.count("situation_select") == 1 and len(r.items("prepared")) == 1
    r.advance(3600)
    await r.p.run()
    r.advance(3600)
    await r.p.run()
    assert r.agent.count("situation") == 1          # the open item is not a change: the pack is the same, no research
    assert r.agent.count("situation_select") == 1   # nothing changed for the selector either: it is not asked again
    r.advance(3600)
    r.say("user", "새 소식이 있어", r.clock.t - 60)
    await r.p.run()
    assert r.agent.count("situation") == 2 and r.agent.count("situation_select") == 2   # something new: both look again


# ---------------------------------------------------------------------------------------------------------------- the pack
async def test_the_pack_has_every_section_split_at_the_checkpoint_with_unique_labels_and_the_owners_rules_inline(tmp_path):
    ev = [{"id": "e1", "title": "치과", "start": ts(2026, 11, 18, 15, 0), "where": "역삼"}]
    r = rig(tmp_path, mail_box=FakeMail([mail("7", "Invoice due")]), events=ev)
    r.sit.sources.append(DeviceSource(["Desktop PC: on"]))
    r.home.write("NOTIFY_PREFS.md", "# NOTIFY_PREFS.md\n\n## Do not tell me\n- 광고\n", by="user")
    r.store.add_goal("영어 공부", "study", "매일 30분")
    r.say("user", "어제 한 말", r.clock.t - 5 * 3600)
    r.say("assistant", "알겠어요", r.clock.t - 5 * 3600 + 5)
    r.say("user", "[Handoff from a job, not from the user] secret", r.clock.t - 4000)
    r.store.set_meta("situation:checkpoint", str(r.clock.t - 3600))
    r.say("user", "방금 한 말", r.clock.t - 600)
    r.p.owner_marks = ("[Handoff from a job, not from the user]",)
    pack = await r.sit.build_pack(r.clock.t, r.clock.t - 3600, r.clock.t - 3600)
    text = pack.render()
    for head in ("## Clock", "## Conversation: new since the checkpoint", "## Conversation: earlier in the last 24 hours", "## Mail: new since the checkpoint",
                 "## Calendar: next 7 days", "## Goals and follow-through", "## Schedules and watchers", "## Home devices",
                 "## Memory: added or revised since the checkpoint", "## Told:", "## Dropped:", "## Prepared:", "## Preferences"):
        assert head in text, head
    new = text.split("## Conversation: new", 1)[1].split("## Conversation: earlier", 1)[0]
    old = text.split("## Conversation: earlier", 1)[1].split("## Mail:", 1)[0]
    assert "방금 한 말" in new and "어제 한 말" not in new                  # New = after the checkpoint
    assert "어제 한 말" in old and "알겠어요" in old and "secret" not in text   # earlier ones as context; a hidden job row is left out
    assert "Invoice due" in text and "치과" in text and "Desktop PC: on" in text
    assert "- 광고" in text and "law" in text                               # the owner's saved rules, inline and marked as theirs
    labels = [int(n) for n in __import__("re").findall(r"\[source:(\d+)\]", text)]
    assert labels == sorted(set(labels)) and set(labels) == set(pack.index)   # unique, and every one is in the index


async def test_a_section_is_capped_and_the_newest_conversation_is_kept(tmp_path):
    r = rig(tmp_path)
    for i in range(60):
        r.say("user", f"message {i} " + "x" * 1400, r.clock.t - 3000 + i)
    pack = await r.sit.build_pack(r.clock.t, r.clock.t - 3600, None)
    text = pack.render()
    conv = text.split("## Conversation: new", 1)[1].split("## Conversation: earlier", 1)[0]
    assert len(conv) < 31_500 and "message 59 " in conv and "message 0 " not in conv


async def test_changed_calendar_events_are_marked_after_the_first_pass(tmp_path):
    ev = [{"id": "e1", "title": "치과", "start": ts(2026, 11, 18, 15, 0)}]
    r = rig(tmp_path, events=ev)
    r.agent.on("situation", lambda tools, user: "")
    await r.p.run()
    assert "NEW or CHANGED" not in (await r.sit.build_pack(r.clock.t, 0, 1)).render()
    r.events.append({"id": "e2", "title": "동창회", "start": ts(2026, 11, 19, 19, 0)})
    r.events[0]["start"] = ts(2026, 11, 18, 16, 0)
    text = (await r.sit.build_pack(r.clock.t, 0, 1)).render()
    assert text.count("NEW or CHANGED") == 2


async def test_memory_goals_schedules_and_the_told_ledger_are_in_the_pack(tmp_path):
    r = rig(tmp_path)
    r.store._run("INSERT INTO memory_claims(claim_id, run_id, kind, salience, text, quote, speaker, handle, status, source_path, source_line, "
                 "created_at, updated_at) VALUES('c1','r','fact','high','The owner is allergic to peanuts','q','user','h','active','memory/x.md',1,?,?)",
                 (r.clock.t - 60, r.clock.t - 60))
    r.store.add_goal("영어 공부", "study", "매일 30분")
    r.p._record(__import__("assistant.proactive", fromlist=["Candidate"]).Candidate("k", "mail", "Parcel"), "sent", "r", urgency="보통",
                message="택배가 도착했어요", keep=86400)
    text = (await r.sit.build_pack(r.clock.t, r.clock.t - 3600, r.clock.t - 3600)).render()
    assert "allergic to peanuts" in text and "택배가 도착했어요" in text
    assert "영어 공부" in text and "CHANGED since the checkpoint" in text


# ---------------------------------------------------------------------------------------------------------------- the research role
def test_the_research_role_has_no_acting_tool():
    got = {t.name for t in tool_roles.research_tools(app_tools())}
    assert got and got <= set(READS)
    for name in ACTING:
        assert name not in got and name not in tool_roles.RESEARCH_TOOLS, name
    for name in tool_roles.RESEARCH_TOOLS:   # every connector tool in it reads, by the effect kinds (not by words)
        if name in TOOL_FAMILY:
            assert TOOL_FAMILY[name][1] == ("read",), name
    for name in ("email_read", "email_list", "gcal_events", "web_search", "read_earlier_messages", "memory_explain"):
        assert name in tool_roles.RESEARCH_TOOLS
    assert not any(n.startswith(("android_", "phone_", "browser_")) for n in tool_roles.RESEARCH_TOOLS)
    assert not tool_roles.RESEARCH_TOOLS & tool_roles.PAY_TOOLS
    assert set(tool_roles.RESEARCH_OWN) == {"propose_help", "record_owner_preference"} and set(tool_roles.SELECTION_OWN) == {"select_help", "drop_help"}


async def test_the_research_turn_is_given_reads_and_its_own_tools_and_a_budget(tmp_path):
    r = rig(tmp_path)
    r.say("user", "무언가", r.clock.t - 60)
    r.agent.on("situation", lambda tools, user: "")
    await r.p.run()
    call = r.agent.calls[0]
    assert set(call["tools"]) == set(READS) | {"propose_help", "record_owner_preference"}
    assert not set(call["tools"]) & set(ACTING)
    assert call["steps"] == 20 and call["seconds"] == 240 and call["scope"] == "situation"
    assert "propose nothing" in call["system"] and "[source:" in call["user"]


# ---------------------------------------------------------------------------------------------------------------- propose_help
async def test_propose_help_dedupes_by_key_and_checks_evidence(tmp_path):
    r = rig(tmp_path)
    r.say("user", "무언가", r.clock.t - 60)
    seen = []

    async def script(tools, user):
        h = tools["propose_help"].handler
        seen.append(await h({"key": "a", "title": "A", "prepared": "p1", "evidence": ["source:1"], "useful_until": "2026-11-18 12:00"}))
        seen.append(await h({"key": "a", "title": "A2", "prepared": "p2", "evidence": ["[source:1]"]}))     # the same key: updated
        seen.append(await h({"key": "b", "title": "B", "prepared": "p", "evidence": []}))                   # no evidence
        seen.append(await h({"key": "b", "title": "B", "prepared": "p", "evidence": ["source:999"]}))       # a label not in this pack
        seen.append(await h({"key": "b", "title": "B", "prepared": "p", "evidence": ["source:1"], "useful_until": "2026-11-01"}))   # past
        seen.append(await h({"key": "b", "title": "B", "prepared": "p", "evidence": ["source:1"], "useful_until": "soon"}))         # unreadable
        seen.append(await h({"key": "c", "title": "C", "prepared": "p", "evidence": ["https://example.org/x"]}))
    r.agent.on("situation", script)
    await r.p.run()
    assert seen[0] == "saved: a" and seen[1].startswith("updated: a")
    assert all(s.startswith("Error:") for s in seen[2:6]) and seen[6].startswith("saved: c")
    rows = r.items("prepared")
    assert sorted(i["key"] for i in rows) == ["a", "c"]
    a = next(i for i in rows if i["key"] == "a")
    assert a["title"] == "A2" and a["evidence"] == ["source:1"] and a["useful_until"] == ts(2026, 11, 18, 12, 0)   # updated in place, no duplicate
    c = next(i for i in rows if i["key"] == "c")
    assert c["useful_until"] is None and c["expires_at"] == r.clock.t + 48 * 3600


async def test_a_told_or_dropped_key_is_refused_without_a_new_fact(tmp_path):
    r = rig(tmp_path)
    r.say("user", "무언가", r.clock.t - 60)
    out = []

    async def first(tools, user):
        await tools["propose_help"].handler({"key": "a", "title": "A", "prepared": "p", "evidence": ["source:1"]})
        await tools["propose_help"].handler({"key": "b", "title": "B", "prepared": "p", "evidence": ["source:1"]})
    r.agent.on("situation", first)
    r.agent.on("situation_select", lambda tools, user: tools["drop_help"].handler({"item": "a", "why": "already handled"}))
    await r.p.run()
    r.sit.store._run("UPDATE help_items SET status = 'told', reason = 'told as regular' WHERE key = 'b'")
    assert [i["status"] for i in r.items() if i["key"] == "a"] == ["dropped"]
    r.say("user", "또 무언가", r.clock.t + 1)
    r.advance(3600)

    async def again(tools, user):
        h = tools["propose_help"].handler
        out.append(await h({"key": "a", "title": "A", "prepared": "p", "evidence": ["source:1"]}))
        out.append(await h({"key": "b", "title": "B", "prepared": "p", "evidence": ["source:1"]}))
        out.append(await h({"key": "a", "title": "A", "prepared": "p", "evidence": ["source:1"], "new_fact": "the owner said the clinic moved it"}))
    r.agent.on("situation", again)
    r.agent.on("situation_select", lambda tools, user: "")
    await r.p.run()
    assert out[0].startswith("Refused") and "dropped" in out[0] and "already handled" in out[0]
    assert out[1].startswith("Refused") and "told" in out[1]
    assert out[2].startswith("saved: a")                                           # a new fact reopens it
    assert [i["key"] for i in r.items("prepared")] == ["a"]
    # after 7 days a told key may be proposed again
    r.advance(8 * 86400)
    r.say("user", "한참 뒤", r.clock.t - 60)
    out.clear()
    r.agent.on("situation", lambda tools, user: tools["propose_help"].handler({"key": "b", "title": "B", "prepared": "p", "evidence": ["source:1"]}))
    await r.p.run()
    assert [i["key"] for i in r.items("prepared")] == ["b"]


async def test_the_owners_preference_is_written_only_from_their_own_words(tmp_path):
    r = rig(tmp_path)
    r.say("user", "택배 알림은 보내지 마", r.clock.t - 120)
    seen = []

    async def script(tools, user):
        t = tools["record_owner_preference"].handler
        seen.append(await t({"line": "Never tell me about parcels", "owner_words": "택배 알림은 보내지 마"}))
        seen.append(await t({"line": "Never tell me about news", "owner_words": "뉴스도 보내지 마"}))     # the owner did not say this
        seen.append(await t({"line": "Never tell me about parcels", "owner_words": "택배 알림은 보내지 마"}))   # twice: once
    r.agent.on("situation", script)
    await r.p.run()
    assert seen[0] == "noted" and seen[1].startswith("Error") and seen[2] == "Already noted."
    text = r.home.read("NOTIFY_PREFS.md")
    assert text.count("parcels") == 1 and "news" not in text
    assert "parcels" not in r.p.prefs()      # the owner's saved copy is only theirs: Kelo's note is read as a note


# ---------------------------------------------------------------------------------------------------------------- selection
async def _two_open(r: Rig, n: int = 2):
    r.say("user", "무언가", r.clock.t - 60)

    async def script(tools, user):
        for i in range(n):
            await tools["propose_help"].handler({"key": f"k{i}", "title": f"T{i}", "prepared": "p", "evidence": ["source:1"], "useful_until": "2026-11-20"})
    r.agent.on("situation", script)


async def test_selection_takes_at_most_one_today_and_one_regular_and_at_most_eight_items(tmp_path):
    r = rig(tmp_path)
    await _two_open(r, 10)
    seen = []

    async def pick(tools, user):
        s = tools["select_help"].handler
        seen.append(await s({"items": ["k0"], "priority": "today", "handoff": "h"}))
        seen.append(await s({"items": ["k1"], "priority": "today", "handoff": "h"}))                      # a second today message
        seen.append(await s({"items": [f"k{i}" for i in range(2, 10)], "priority": "regular", "handoff": "h"}))   # 8 + 1 > 8
        seen.append(await s({"items": [f"k{i}" for i in range(2, 9)], "priority": "regular", "handoff": "h"}))   # 7 + 1 = 8
        seen.append(await s({"items": ["k9"], "priority": "regular", "handoff": "h"}))                    # a second regular
        seen.append(await s({"items": ["nope"], "priority": "bogus", "handoff": "h"}))
        seen.append(await s({"items": ["k9"], "priority": "regular", "handoff": ""}))
    r.agent.on("situation_select", pick)
    r.agent.on("situation_write", lambda tools, user: "NO_REPLY not now")
    await r.p.run()
    assert seen[0].startswith("selected 1") and seen[1].startswith("Error") and "at most one" in seen[1]
    assert seen[2].startswith("Error") and "at most 8" in seen[2] and seen[3].startswith("selected 7") and MAX_SELECTED == 8
    assert all(s.startswith("Error") for s in seen[4:])
    assert r.agent.count("situation_write") == 2                              # one message per priority
    assert len(r.items("dropped")) == 8 and len(r.items("prepared")) == 2     # the writer dropped the 8; k1 and k9 stay open


async def test_drop_records_the_reason_and_unselected_items_expire_at_useful_until(tmp_path):
    r = rig(tmp_path)
    await _two_open(r, 2)
    r.agent.on("situation_select", lambda tools, user: tools["drop_help"].handler({"item": "k0", "why": "the owner already did it"}))
    await r.p.run()
    dropped = r.items("dropped")
    assert [d["key"] for d in dropped] == ["k0"] and dropped[0]["reason"] == "the owner already did it"
    assert [x["status"] for x in r.p.log() if x["key"] == "situation:k0"] == ["dropped"]   # in the ledger too, with its reason
    assert [i["key"] for i in r.items("prepared")] == ["k1"]                               # unselected: stays open
    r.clock.t = ts(2026, 11, 20, 12, 0)                                                    # past its useful_until (2026-11-20 end of day) is later
    assert r.sit.expire(r.clock.t) == 0
    r.clock.t = ts(2026, 11, 21, 0, 1)
    assert r.sit.expire(r.clock.t) == 1 and [i["key"] for i in r.items("expired")] == ["k1"] and r.sit.open_items() == []
    assert "Expired" in [x for x in r.p.log() if x["key"] == "situation:k1"][0]["reason"]
    # the pack's "prepared" section no longer lists it
    assert "key k1" not in (await r.sit.build_pack(r.clock.t, 0, None)).render().split("## Prepared:", 1)[1].split("## Preferences", 1)[0]


def test_the_delivery_estimate_names_the_next_opening(tmp_path):
    r = rig(tmp_path, ts(2026, 11, 17, 23, 30))
    est = r.sit.estimate(r.clock.t)
    assert "today: earliest opening 2026-11-18 07:00" in est and "outside waking hours" in est
    r.clock.t = ts(2026, 11, 17, 10, 0)
    assert "a message could go out now" in r.sit.estimate(r.clock.t)


def test_the_hourly_look_has_no_daily_count_of_messages_only_the_caps(tmp_path):
    from assistant.proactive import SENT_KEEP, Candidate
    r = rig(tmp_path, ts(2026, 11, 17, 10, 0))
    r.say("user", "hi", r.clock.t - 60)
    r.p.update(daily_regular=10, daily_total=20)
    for i in range(5):                                                      # five ordinary messages told today already
        r.p._record(Candidate(key=f"situation:x{i}", source="situation", title="x"), "sent", "r", urgency="보통", keep=SENT_KEEP, task_id=i + 1)
    assert r.sit.blocked("regular", r.clock.t) == "" and r.sit.blocked("today", r.clock.t) == ""
    r.p.update(daily_regular=5, daily_total=5)
    assert r.sit.blocked("regular", r.clock.t) == "over_cap"


def test_pack_fingerprint_ignores_the_clock_and_the_split():
    from assistant.situation import Pack
    a, b = Pack(), Pack()
    a.add("Clock", ["Now: 10:00"], hashed=False, labelled=False)
    b.add("Clock", ["Now: 11:00"], hashed=False, labelled=False)
    a.add("Mail", ["m1"])
    b.add("Mail", ["m1"])
    assert a.fingerprint() == b.fingerprint()
    b.add("More", ["x"])
    assert a.fingerprint() != b.fingerprint()
    json.dumps(a.index)
    assert Section("t", ["x"]).fingerprint is None


def test_label_helper_finds_a_labelled_entry():
    assert label_of("## S\n[source:3] hello world\n\n[source:4] other", "other") == "source:4"


# ---------------------------------------------------------------------------------------------------------------- delivery and the owner's example
async def test_a_selected_regular_message_goes_through_deliver_as_regular_and_waits_for_the_daily_cap(tmp_path):
    r = rig(tmp_path, ts(2026, 11, 17, 10, 9))
    r.say("user", "계약서 회신 기한을 알려줘", r.clock.t - 600)
    r.p.update(daily_regular=0)                                              # no regular message room today
    await propose(r, "k1", evidence=["source:1"])
    r.agent.on("situation_select", lambda tools, user: tools["select_help"].handler({"items": ["k1"], "priority": "regular", "handoff": "The deadline is tomorrow."}))
    r.agent.on("situation_write", lambda tools, user: "계약서 회신 기한은 내일입니다.")
    await r.p.run()
    assert r.sent == [] and r.agent.count("situation_write") == 0                 # over the cap: nothing written, nothing sent
    assert r.items("prepared")[0]["reason"] == "waiting: over_cap"
    r.p.update(daily_regular=1)
    r.advance(3600)
    await r.p.run()                                                         # the next pass: the room is there, the item goes out as regular
    assert len(r.sent) == 1 and r.sent[0]["urgency"] == "보통" and r.sent[0]["key"] == "situation:k1"
    assert r.sent[0]["message"] == "계약서 회신 기한은 내일입니다." and r.agent.count("situation_write") == 1
    assert [x["status"] for x in r.p.log() if x["key"] == "situation:k1"] == ["sent"]
    assert [i["key"] for i in r.items("told")] == ["k1"]
    pack = (await r.sit.build_pack(r.clock.t, r.clock.t - 3600, r.sit.checkpoint())).render()
    assert "계약서 회신 기한은 내일입니다." in pack.split("## Told:", 1)[1].split("## Dropped", 1)[0]   # the next pass sees it as told


async def test_the_owners_example_a_device_left_on_when_they_go_out_is_found_proposed_chosen_and_told_once(tmp_path):
    r = rig(tmp_path, ts(2026, 11, 17, 9, 9))
    r.sit.sources.append(DeviceSource(["Desktop PC: on"]))                  # a connected source: what the smart-home source will later add
    r.say("user", "나 나간다", ts(2026, 11, 17, 9, 5))                      # the owner's words in the New section
    seen: dict[str, str] = {}

    async def research(tools, user):
        seen["user"] = user
        return await tools["propose_help"].handler({
            "key": "desktop-on-while-away", "title": "The desktop is on while the owner is out",
            "prepared": "The owner said they are going out and the desktop is on. Checked: the chat and the device line. Unknown: whether they want it off.",
            "evidence": [label_of(user, "나 나간다"), label_of(user, "Desktop PC")], "suggested_action": "Ask whether to turn the desktop off",
            "useful_until": "2026-11-17 18:00"})
    r.agent.on("situation", research)
    r.agent.on("situation_select", lambda tools, user: tools["select_help"].handler(
        {"items": ["desktop-on-while-away"], "priority": "regular", "handoff": "The owner is out and the desktop is on. Say it once; do nothing."}))
    r.agent.on("situation_write", lambda tools, user: "나가신 것 같은데 데스크톱 PC가 켜져 있어요. 끌까요?")
    await r.p.run()
    assert "나 나간다" in seen["user"] and "Desktop PC: on" in seen["user"] and "## Home devices" in seen["user"]   # the research saw both
    assert len(r.sent) == 1 and r.sent[0]["urgency"] == "보통" and "끌까요" in r.sent[0]["message"]
    assert r.agent.count("situation") == 1

    r.advance(3600)                                                          # an hour later, nothing new: no model call at all
    await r.p.run()
    assert r.agent.count("situation") == 1 and len(r.sent) == 1

    r.advance(600)
    r.say("user", "회의 자료 좀 정리해줘", r.clock.t - 60)                   # something new (after the last pass): the research runs again and must not repeat it
    again: list[str] = []

    async def research_again(tools, user):
        again.append(await tools["propose_help"].handler({"key": "desktop-on-while-away", "title": "The desktop is on",
                                                         "prepared": "Same as before.", "evidence": [label_of(user, "Desktop PC")]}))
    r.agent.on("situation", research_again)
    await r.p.run()
    assert r.agent.count("situation") == 2 and again[0].startswith("Refused") and "told" in again[0]
    assert len(r.sent) == 1


async def test_the_old_pass_does_not_tell_the_device_case(tmp_path):
    r = rig(tmp_path, ts(2026, 11, 17, 9, 9))
    r.p.update(research=False)                                              # the candidate pass of proactive.py, as before
    r.sit.sources.append(DeviceSource(["Desktop PC: on"]))
    r.say("user", "나 나간다", ts(2026, 11, 17, 9, 5))
    await r.p.run()
    assert r.sent == [] and r.agent.count("situation") == 0


def test_the_research_route_shows_the_config_the_passes_and_the_open_items(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from assistant.situation import situation_routes

    async def scenario() -> dict:
        r = rig(tmp_path, ts(2026, 11, 17, 9, 9))
        r.say("user", "회의 자료 좀 정리해줘", r.clock.t - 600)   # the entry the proposal cites (source:1)
        await propose(r, "k1")
        r.agent.on("situation_select", lambda tools, user: "")
        await r.p.run()
        app = FastAPI()
        situation_routes(app, r.sit, lambda: None)
        return TestClient(app).get("/api/proactive/research").json()

    import asyncio
    body = asyncio.run(scenario())
    assert body["research"] is True and body["every_minutes"] == 60 and body["checkpoint"]
    assert body["passes"][0]["status"] in ("selected", "proposed") and body["passes"][0]["proposed"] == 1
    assert [i["key"] for i in body["open"]] == ["k1"] and "evidence" not in body["open"][0] and "prepared" not in body["open"][0]


def test_the_prompts_come_from_the_content_dir_the_server_image_sets(tmp_path, monkeypatch):
    """2026-11-17: the deployed server (content at /app/content, ASSISTANT_CONTENT_DIR) looked for the prompts in the checkout path and
    every hourly pass failed with FileNotFoundError."""
    from assistant import situation
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "situation_research.md").write_text("from the image", encoding="utf-8")
    monkeypatch.setenv("ASSISTANT_CONTENT_DIR", str(tmp_path))
    assert situation.prompts_dir() == tmp_path / "prompts"
    assert (situation.prompts_dir() / "situation_research.md").read_text(encoding="utf-8") == "from the image"
    monkeypatch.delenv("ASSISTANT_CONTENT_DIR")
    assert (situation.prompts_dir() / "situation_research.md").is_file()   # the checkout's own copy


def test_the_hourly_prompts_leave_corrections_to_the_check_and_write_them_plainly():
    from assistant import situation as S
    research = (S.prompts_dir() / "situation_research.md").read_text(encoding="utf-8")
    select = (S.prompts_dir() / "situation_select.md").read_text(encoding="utf-8")
    write = (S.prompts_dir() / "situation_write.md").read_text(encoding="utf-8")
    assert "arrive as items whose key starts with `correction:`; do not propose them yourself." in research
    assert "A new development about health or safety can be \"today\"." in select and "think of the facts that would make it wrong" in select
    assert "corrects something you told the owner earlier" in write and "revisit the advice that rested on it" in write


# ---------------------------------------------------------------------------------------------------------------- send times (owner 2026-11-19)
def owner_day(tmp_path, t, **kw) -> Rig:
    """The owner's case: contact hours 08:00-24:00, at most 3 a day, the briefing on at 08:00 -> send times 12:00, 16:00, 20:00."""
    r = Rig(tmp_path, t, **kw)
    r.p.update(wake_start="08:00", wake_end="00:00")
    r.sit.briefing_at = lambda day: datetime(day.year, day.month, day.day, 8, 0, tzinfo=SEOUL).timestamp()
    r.store.set_meta(SEND_ATTEMPT, str(t - 60))   # nothing from before the test is caught up
    return r


def kinds(r: Rig) -> list[str]:
    return [p["kind"] for p in reversed(r.sit.passes())]   # oldest first


def test_the_owners_send_times_are_12_16_and_20_with_the_briefing_at_8(tmp_path):
    r = owner_day(tmp_path, ts(2026, 11, 17, 13, 0))
    v = r.sit.send_times_view(r.clock.t)
    assert v == {"day": "2026-11-17", "times": ["12:00", "16:00", "20:00"], "briefing": "08:00", "next_at": ts(2026, 11, 17, 16, 0)}
    assert r.p.public()["send_times"] == v
    r.sit.briefing_at = lambda day: None                                    # the briefing off: 16 h / 3 from the window start
    assert r.sit.send_times_view(r.clock.t)["times"] == ["08:00", "13:20", "18:40"]
    r.p.update(research=False)
    assert r.p.public()["send_times"] is None                               # the old pass has no send times


def test_weekends_use_their_own_window(tmp_path):
    r = owner_day(tmp_path, ts(2026, 11, 21, 11, 0))                        # a Saturday
    r.p.update(weekend_start="10:00", weekend_end="00:00")                  # 14 h / 4
    r.sit.briefing_at = lambda day: datetime(day.year, day.month, day.day, 10, 0, tzinfo=SEOUL).timestamp()
    v = r.sit.send_times_view(r.clock.t)
    assert v["day"] == "2026-11-21" and v["times"] == ["13:30", "17:00", "20:30"] and v["briefing"] == "10:00"


def test_after_the_window_the_view_shows_the_next_day(tmp_path):
    r = owner_day(tmp_path, ts(2026, 11, 18, 2, 0))                         # 02:00: the 17th's window ended at 24:00
    assert r.sit.send_times_view(r.clock.t)["day"] == "2026-11-18"


async def test_a_watch_on_the_hour_and_a_full_look_at_each_send_time(tmp_path):
    r = owner_day(tmp_path, ts(2026, 11, 17, 7, 30))
    assert await r.p.tick() is None                                         # before the window
    for h, m in ((8, 0), (9, 0), (12, 0), (13, 0), (16, 0), (20, 0), (23, 0)):
        r.clock.t = ts(2026, 11, 17, h, m)
        assert await r.p.tick() is not None, (h, m)
        r.clock.t += 20 * 60
        assert await r.p.tick() is None, (h, m)                             # nothing more in that hour
    assert kinds(r) == ["watch", "watch", "send", "watch", "send", "send", "watch"]
    assert r.sit.slot_start(ts(2026, 11, 17, 9, 8)) == ts(2026, 11, 17, 9, 0)


async def test_a_missed_send_time_is_caught_up_once_and_never_past_the_next_one(tmp_path):
    r = owner_day(tmp_path, ts(2026, 11, 17, 11, 0))
    r.clock.t = ts(2026, 11, 17, 12, 40)                                    # the server was off at 12:00
    await r.p.tick()
    r.clock.t = ts(2026, 11, 17, 21, 10)                                    # off again from 13:00: 16:00 is gone, 20:00 is caught up
    await r.p.tick()
    r.clock.t = ts(2026, 11, 18, 7, 0)
    assert await r.p.tick() is None                                         # the next morning, before the window: nothing from yesterday
    assert kinds(r) == ["send", "send"]


async def test_with_the_days_sends_used_no_more_full_look_but_the_watch_goes_on(tmp_path):
    from assistant.proactive import SENT_KEEP, Candidate
    r = owner_day(tmp_path, ts(2026, 11, 17, 11, 59))
    for i in range(3):                                                      # daily_total 3 used: three sends
        r.p._record(Candidate(key=f"situation:x{i}", source="situation", title="x"), "sent", "r", urgency="보통" if i else "오늘",
                    keep=SENT_KEEP, task_id=i + 1, delivery=f"situation:{i + 100}")
    r.clock.t = ts(2026, 11, 17, 12, 0)
    await r.p.tick()
    assert kinds(r) == ["watch"] and r.agent.count() == 0                   # no research, no correction check, no selection
    r.clock.t = ts(2026, 11, 17, 12, 30)
    assert await r.p.tick() is None
    assert r.sit.send_times_view(r.clock.t)["next_at"] == ts(2026, 11, 18, 12, 0)   # today's are used up: tomorrow's first
    r.sit.briefing_at = lambda day: None                                    # send times 08:00, 13:20, 18:40
    r.clock.t = ts(2026, 11, 17, 13, 0)
    await r.p.tick()                                                        # the 13:00 watch
    r.clock.t = ts(2026, 11, 17, 13, 20)
    assert await r.p.tick() is None and r.p.state()["last_pass"]["reason_code"] == "cap_used"


async def test_the_watch_reads_only_new_mail_and_outside_changes_and_is_silent_without_them(tmp_path):
    class OutsideSource(DeviceSource):
        outside = True
    r = owner_day(tmp_path, ts(2026, 11, 17, 9, 0), mail_box=FakeMail([mail("1", "Invoice due")]))
    r.sit.sources.append(OutsideSource(["Front door: open"]))
    r.sit.sources.append(DeviceSource(["Desktop PC: on"]))                 # not an outside change: send times only
    r.store.add_goal("영어 공부", "study", "매일 30분")
    r.say("user", "우유 사야 해", r.clock.t - 600)
    r.agent.on("situation", lambda tools, user: "")
    await r.p.tick()
    call = r.agent.calls[-1]
    assert "Invoice due" in call["user"] and "Front door: open" in call["user"] and "Next send time: 2026-11-17 12:00" in call["user"]
    for gone in ("## Conversation", "## Goals", "## Schedules", "## Memory", "## Dropped", "Desktop PC: on", "우유"):
        assert gone not in call["user"], gone
    assert "propose_help" in call["tools"] and "record_owner_preference" not in call["tools"] and "web_search" in call["tools"]
    assert not set(call["tools"]) & set(ACTING)                             # read-only tools only
    r.clock.t = ts(2026, 11, 17, 10, 0)
    r.say("user", "그리고 빵도", r.clock.t - 60)                             # a chat message is not the watch's news
    await r.p.tick()
    assert r.agent.count("situation") == 1 and kinds(r) == ["watch", "watch"] and r.sit.passes()[0]["status"] == "no_change"


async def test_what_the_model_finds_urgent_goes_out_at_once_as_one_urgent_send_and_the_rest_waits(tmp_path):
    box = FakeMail([mail("1", "오늘 14:00 미팅 취소"), mail("2", "오늘 15:00 장소 변경"), mail("3", "다음 주 일정 문의")])
    r = owner_day(tmp_path, ts(2026, 11, 17, 13, 0), mail_box=box)

    async def watch(tools, user):
        h = tools["propose_help"].handler
        await h({"key": "cancel", "title": "14:00 미팅 취소", "prepared": "취소됨.", "level": "now", "evidence": [label_of(user, "미팅 취소")]})
        await h({"key": "place", "title": "15:00 장소 변경", "prepared": "바뀜.", "level": "now", "evidence": [label_of(user, "장소 변경")]})
        await h({"key": "ask", "title": "다음 주 일정 문의", "prepared": "답장이 필요함.", "level": "regular", "evidence": [label_of(user, "일정 문의")]})
    r.agent.on("situation", watch)
    r.agent.on("situation_write", lambda tools, user: "14시 미팅이 취소됐고 15시 장소가 바뀌었어요.")
    await r.p.tick()
    assert [s["urgency"] for s in r.sent] == ["지금"]                         # the two urgent items: one message
    assert r.p.today_counts() == {"보통": 0, "오늘": 0, "지금": 1}            # one urgent send, outside daily_total
    assert r.agent.count("situation_select") == 0 and r.agent.count("situation_write") == 1   # no selection in a watch
    assert [i["key"] for i in r.items("prepared")] == ["ask"] and sorted(i["key"] for i in r.items("told")) == ["cancel", "place"]
    r.clock.t = ts(2026, 11, 17, 16, 0)                                     # the next send time: the rest is chosen there
    r.agent.on("situation", lambda tools, user: "")
    r.agent.on("situation_select", lambda tools, user: tools["select_help"].handler({"items": ["ask"], "priority": "regular", "handoff": "Answer it."}))
    r.agent.on("situation_write", lambda tools, user: "다음 주 일정 문의가 왔어요.")
    await r.p.tick()
    assert [s["urgency"] for s in r.sent] == ["지금", "보통"] and kinds(r) == ["watch", "send"]
    assert r.p.today_counts() == {"보통": 1, "오늘": 0, "지금": 1}


async def test_over_daily_now_an_urgent_send_counts_as_today_and_waits_when_the_day_is_full(tmp_path):
    from assistant.proactive import SENT_KEEP, Candidate
    box = FakeMail([mail("1", "미팅 취소")])
    r = owner_day(tmp_path, ts(2026, 11, 17, 13, 0), mail_box=box)
    r.p.update(daily_now=0)
    r.agent.on("situation", lambda tools, user: tools["propose_help"].handler({"key": "c", "title": "취소", "prepared": "p", "level": "now",
                                                                               "evidence": [label_of(user, "미팅 취소")]}))
    r.agent.on("situation_write", lambda tools, user: "취소됐어요.")
    await r.p.tick()
    assert [s["urgency"] for s in r.sent] == ["오늘"]                          # over daily_now (0): an ordinary send
    assert r.p.today_counts() == {"보통": 0, "오늘": 1, "지금": 0}
    for i in range(2):                                                      # the day's daily_total (3) is now used
        r.p._record(Candidate(key=f"situation:x{i}", source="situation", title="x"), "sent", "r", urgency="보통", keep=SENT_KEEP,
                    task_id=9 + i, delivery=f"situation:{i + 100}")
    box.items = [mail("2", "미팅 취소 둘")]
    r.clock.t = ts(2026, 11, 17, 14, 0)
    r.agent.on("situation", lambda tools, user: tools["propose_help"].handler({"key": "c2", "title": "취소 둘", "prepared": "p", "level": "now",
                                                                               "evidence": [label_of(user, "취소 둘")]}))
    await r.p.tick()
    assert len(r.sent) == 1 and r.items("prepared")[0]["reason"] == "waiting: over_cap"   # never past the caps


async def test_the_correction_check_runs_only_at_send_times(tmp_path):
    class Check:
        calls = 0

        async def check(self, now):
            Check.calls += 1
            return []

        def owns(self, key):
            return False
    r = owner_day(tmp_path, ts(2026, 11, 17, 11, 0), mail_box=FakeMail([mail("1", "Hello")]))
    r.sit.corrections = Check()
    await r.p.tick()                                                        # 11:00 watch: new mail, a research turn, no check
    assert r.agent.count("situation") == 1 and Check.calls == 0
    r.clock.t = ts(2026, 11, 17, 12, 0)
    await r.p.tick()                                                        # 12:00: a send time
    assert kinds(r) == ["watch", "send"] and Check.calls == 1


def test_the_watch_prompt_leaves_the_level_to_judgment_and_the_rest_waits():
    from assistant import situation as S
    text = (S.prompts_dir() / "situation_watch.md").read_text(encoding="utf-8")
    assert 'choose "today"' in text and "never from alarming words" in text and "waits for the owner's next send time" in text
    assert "act_by" not in text


# ---------------------------------------------------------------------------------------------------------------- the checklist (owner 2026-11-19)
async def test_the_send_time_look_reads_the_checklist_in_a_pass_that_runs_and_an_unchanged_pack_makes_no_model_call(tmp_path):
    from assistant.checklist import Checklist, JobKind
    r = rig(tmp_path)
    ck = Checklist(r.store, r.home, None)
    ck.jobs = {"schedule": JobKind(get=lambda i: {"name": "Own", "description": "", "on": True} if i == 1 else None, remove=lambda i: True)}
    r.sit.checklist = ck
    ck.update(items=["Look over A", "Look over B"])
    ck.link("Look over B", "schedule:1")
    r.agent.on("situation", lambda tools, user: "nothing to propose")
    assert (await r.p.run())["status"] == "done" and r.agent.count("situation") == 1
    call = r.agent.calls[-1]
    assert "Checklist: what the owner asked Kelo to keep an eye on" in call["user"]
    assert "Look over A" in call["user"] and "Look over B" not in call["user"]       # it has a job of its own
    assert "checklist section" in call["system"]                                      # the research prompt says what to do with it
    r.advance(3600)
    assert (await r.p.run())["status"] == "nothing_new" and r.agent.count("situation") == 1   # the same pack: no change, no model call (owner 2026-11-19)
    ck.update(items=[])
    r.advance(3600)
    assert (await r.p.run())["status"] == "done" and r.agent.count("situation") == 2  # the section went: a change
    r.advance(3600)
    assert (await r.p.run())["status"] == "nothing_new" and r.agent.count("situation") == 2   # nothing listed, nothing new: no model call


# ---------------------------------------------------------------------------------------------------------------- the pass record
class FailingMail(FakeMail):
    async def arrivals(self, account, cursor, kind: str = "inbox"):
        if kind == "inbox":
            raise OSError("imap down")
        return None


def sections_of(r: Rig) -> dict[str, dict]:
    return {s["id"]: s for s in r.sit.passes()[0]["sources"]}


async def test_a_pass_records_mail_and_calendar_as_sections(tmp_path):
    r = rig(tmp_path, mail_box=FakeMail([mail("1", "Hello"), mail("2", "Again")]))
    r.agent.on("situation", lambda tools, user: "nothing to propose")
    await r.p.run()
    sources = r.sit.passes()[0]["sources"]
    assert [s["id"] for s in sources[:2]] == ["mail", "calendar"]   # the sections come before the declared reads
    got = sections_of(r)
    assert got["mail"] == {"id": "mail", "name": "", "kind": "section", "state": "new", "entries": 2}
    assert got["calendar"] == {"id": "calendar", "name": "", "kind": "section", "state": "same", "entries": 0}


async def test_a_failing_mailbox_is_recorded_failed(tmp_path):
    r = rig(tmp_path, mail_box=FailingMail())
    r.agent.on("situation", lambda tools, user: "nothing to propose")
    await r.p.run()
    got = sections_of(r)
    assert got["mail"]["state"] == "failed" and got["mail"]["entries"] == 0
    assert got["calendar"]["state"] == "same"


async def test_mail_check_off_and_no_calendar_are_recorded_off(tmp_path):
    r = rig(tmp_path, mail_box=FakeMail([mail("1", "Hello")]))
    r.p.update(mail_check=False)
    r.agent.on("situation", lambda tools, user: "nothing to propose")
    await r.p.run()
    assert sections_of(r)["mail"]["state"] == "off"
    assert r.mail.calls == 0   # no mailbox is opened: the section says so and nothing else

    r2 = rig(tmp_path / "second", mail_box=FakeMail())
    r2.p.calendar = None
    r2.agent.on("situation", lambda tools, user: "nothing to propose")
    await r2.p.run()
    assert sections_of(r2)["calendar"]["state"] == "off"


async def test_an_unchanged_calendar_with_events_is_recorded_same(tmp_path):
    ev = [{"id": "e1", "title": "치과", "start": ts(2026, 11, 18, 15, 0)},
          {"id": "e2", "title": "동창회", "start": ts(2026, 11, 19, 19, 0)}]
    r = rig(tmp_path, events=ev)
    r.agent.on("situation", lambda tools, user: "nothing to propose")
    await r.p.run()
    r.advance(3600)
    await r.p.run()   # the same two events: nothing changed since the snapshot
    assert sections_of(r)["calendar"] == {"id": "calendar", "name": "", "kind": "section", "state": "same", "entries": 0}
    r.advance(3600)
    r.events[0]["start"] = ts(2026, 11, 18, 16, 0)   # one event moved
    r.agent.on("situation", lambda tools, user: "nothing to propose")
    await r.p.run()
    assert sections_of(r)["calendar"] == {"id": "calendar", "name": "", "kind": "section", "state": "new", "entries": 1}


# ---------------------------------------------------------------------------------------------------------------- lead times, kinds, skim
LEADS_TITLE = "Coming up at the owner's lead times"
FLIGHT = {"id": "f1", "title": "ICN-PVG", "start": ts(2026, 11, 24, 10, 0), "end": ts(2026, 11, 24, 12, 0)}   # 7 days after the clock
WORDS_TRIP = {"id": "w1", "title": "서울 방문", "start": ts(2026, 11, 21, 14, 0), "end": ts(2026, 11, 21, 16, 0)}   # 4 days, no structure


async def lead_ids(r: Rig) -> list[str] | None:
    """The ids of the lead-time section of the pack as a send pass builds it now (None: no such section)."""
    pack = await r.sit.build_pack(r.clock.t, r.clock.t - 3600, r.sit.checkpoint())
    sec = next((s for s in pack.sections if s["title"] == LEADS_TITLE), None)
    return None if sec is None else sec["ids"]


class FakeKinds:
    """The main model's judgement of the events (event_kinds.EventKinds.classify): every event is one kind and needs care."""

    def __init__(self, kind="trip"):
        self.kind = kind

    async def classify(self, events, tz, around=None):
        from assistant.big_events import event_key
        return {event_key(e): self.kind for e in events}


class FakeSkimMail(FakeMail):
    """The junk folder holds one mail on the first look of the day (the promotions folder is empty)."""

    def __init__(self, items, junk):
        super().__init__(items)
        self.junk = junk

    async def arrivals(self, account, cursor, kind="inbox"):
        if kind == "junk":
            return {"rows": [dict(m) for m in self.junk], "cursor": {"t": 1}}
        return await super().arrivals(account, cursor, kind)


async def test_a_big_event_at_a_lead_time_wakes_the_send_pass_once(tmp_path):
    r = rig(tmp_path, events=[dict(FLIGHT)])
    r.p.kinds = FakeKinds("flight")
    r.agent.on("situation", lambda tools, user: "")
    await r.p.run()                                                          # the flight is 7 days away: its lead time 7 is in the pack
    assert r.agent.count("situation") == 1
    assert "coming up: a flight, in 7 days" in r.agent.calls[-1]["user"]
    ids = await lead_ids(r)
    assert ids is not None and len(ids) == 1 and ids[0].endswith(":7")

    await r.p.run()                                                          # the same pack again: no model call
    assert r.agent.count("situation") == 1

    r.clock.t = ts(2026, 11, 23, 9, 9)                                       # the day before: lead time 1 is new, so the pass wakes
    await r.p.run()
    assert r.agent.count("situation") == 2
    ids = await lead_ids(r)
    assert ids is not None and len(ids) == 1 and ids[0].endswith(":1")


async def test_ahead_days_off_adds_no_lead_section(tmp_path):
    r = rig(tmp_path, events=[dict(FLIGHT)])
    r.p.kinds = FakeKinds("flight")
    r.p.update(ahead_days=[])
    assert await lead_ids(r) is None


async def test_research_refreshes_the_kinds_of_events(tmp_path):
    r = rig(tmp_path, events=[dict(WORDS_TRIP)])
    assert await lead_ids(r) is None                                         # structure alone does not call it big
    r.p.kinds = FakeKinds()
    r.agent.on("situation", lambda tools, user: "")
    await r.p.run()
    assert r.p.kind_map                                                      # the model's kinds are kept for the next look too
    assert "서울 방문" in r.agent.calls[-1]["user"] and "coming up: a trip, in 4 days" in r.agent.calls[-1]["user"]


async def test_mail_found_in_spam_is_shown_with_where_it_was_found(tmp_path):
    junk = [mail("77", "Your flight receipt", "Airline <noreply@air.example>")]
    r = rig(tmp_path, mail_box=FakeSkimMail([], junk))
    r.agent.on("situation", lambda tools, user: "")
    await r.p.run()
    user = r.agent.calls[-1]["user"]
    assert "found in spam" in user and "Your flight receipt" in user


async def test_the_watch_pack_shows_the_skimmed_mail_with_where_it_was_found(tmp_path):
    junk = [mail("78", "Order update", "Shop <news@shop.example>")]
    r = rig(tmp_path, mail_box=FakeSkimMail([], junk))
    pack = await r.sit.build_watch_pack(r.clock.t, r.clock.t - 3600)
    assert "mailbox" in pack.render() and "found in spam" in pack.render() and "Order update" in pack.render()


# ---------------------------------------------------------------------------------------------------------------- one notice per lead
FLIGHT_TONIGHT = {"id": "f3", "title": "KE 901", "start": ts(2026, 11, 17, 23, 40), "end": ts(2026, 11, 18, 2, 20)}   # the owner's case
FLIGHT_TOMORROW = {"id": "f2", "title": "KE 123", "start": ts(2026, 11, 18, 10, 0), "end": ts(2026, 11, 18, 12, 0)}


def lead_items(r: Rig) -> list[dict]:
    return [i for i in r.items() if i["key"].startswith("ahead:")]


def script_select_and_write(r: Rig, text: str) -> None:
    """The selection picks the one open lead item as a regular message; the writer words it."""
    async def select(tools, user):
        keys = [i["key"] for i in r.sit.open_items()]
        return await tools["select_help"].handler({"items": keys, "priority": "regular", "handoff": "The flight is tonight. Say what to prepare."})
    r.agent.on("situation_select", select)
    r.agent.on("situation_write", lambda tools, user: text)


async def test_a_lead_whose_mark_passed_unsent_is_proposed_once_on_the_day(tmp_path):
    r = rig(tmp_path, ts(2026, 11, 17, 13, 0), events=[dict(FLIGHT_TONIGHT)])
    r.p.kinds = FakeKinds("flight")
    r.agent.on("situation", lambda tools, user: "")
    script_select_and_write(r, "오늘 밤 11시 40분 비행기예요. 준비할 것을 알려 드릴까요?")
    await r.p.run()                                          # the 7-day and 1-day marks are gone; today's lead is proposed in code
    assert len(lead_items(r)) == 1 and lead_items(r)[0]["key"].endswith(":1")
    assert len(r.sent) == 1                                  # the item was selected and told
    key = lead_items(r)[0]["key"]

    r.clock.t = ts(2026, 11, 17, 16, 0)                      # an hour later, the same notice: not proposed again
    await r.p.run()
    assert [i["key"] for i in lead_items(r)] == [key] and lead_items(r)[0]["status"] == "told"
    assert len(r.sent) == 1


async def test_a_lead_told_the_day_before_is_not_told_again_on_the_day(tmp_path):
    r = rig(tmp_path, ts(2026, 11, 16, 9, 0), events=[dict(FLIGHT_TONIGHT)])
    r.p.kinds = FakeKinds("flight")
    r.agent.on("situation", lambda tools, user: "")
    await r.p.run()                                          # the day before: lead 1 is proposed
    (item,) = lead_items(r)
    r.sit._set(item["id"], "told", "told the day before")    # as delivery leaves it
    r.clock.t = ts(2026, 11, 17, 13, 0)
    await r.p.run()
    assert [(i["key"], i["status"]) for i in lead_items(r)] == [(item["key"], "told")]


async def test_a_started_event_gets_no_lead_item(tmp_path):
    r = rig(tmp_path, ts(2026, 11, 17, 23, 50), events=[dict(FLIGHT_TONIGHT)])   # the flight left at 23:40
    r.p.kinds = FakeKinds("flight")
    r.agent.on("situation", lambda tools, user: "")
    await r.p.run()
    assert lead_items(r) == []


async def test_a_lead_told_by_the_old_pass_is_not_repeated(tmp_path):
    from assistant.big_events import first_day
    from assistant.proactive import SENT_KEEP, Candidate
    from assistant.situation import lead_key
    r = rig(tmp_path, ts(2026, 11, 17, 13, 0), events=[dict(FLIGHT_TONIGHT)])
    r.p.kinds = FakeKinds("flight")
    key = lead_key("KE 901", date(2026, 11, 17), ts(2026, 11, 16, 12, 0), [7, 1], SEOUL)
    assert key is not None and key.endswith(":1")
    r.p._record(Candidate(key=key, source="calendar", title="KE 901"), "sent", "told by the old pass", keep=SENT_KEEP)
    r.agent.on("situation", lambda tools, user: "")
    await r.p.run()
    assert lead_items(r) == []


async def test_a_lead_covered_by_a_follow_plan_is_left_to_follow_through(tmp_path):
    r = rig(tmp_path, ts(2026, 11, 17, 13, 0), events=[dict(FLIGHT_TOMORROW)])
    r.p.kinds = FakeKinds("flight")
    r.sit.follow_items = lambda: [{"key": "cal:f2", "aliases": [], "state": "planned", "title": "KE 123", "starts_at": ts(2026, 11, 18, 10, 0),
                                   "plan": {"tell": {"lead": ["-1d"], "reminded": []}}, "updated_at": ts(2026, 11, 17, 9, 0)}]
    r.agent.on("situation", lambda tools, user: "")
    await r.p.run()
    assert lead_items(r) == []                               # follow-through sends the -1d reminder instead


async def test_the_same_lead_without_a_follow_plan_is_one_item(tmp_path):
    r = rig(tmp_path, ts(2026, 11, 17, 13, 0), events=[dict(FLIGHT_TOMORROW)])
    r.p.kinds = FakeKinds("flight")
    r.agent.on("situation", lambda tools, user: "")
    await r.p.run()
    assert len(lead_items(r)) == 1 and lead_items(r)[0]["key"].endswith(":1")


async def test_a_lead_item_asks_to_work_out_what_helps_not_what_to_prepare(tmp_path):
    r = rig(tmp_path, ts(2026, 11, 17, 13, 0), events=[dict(FLIGHT_TOMORROW)])
    r.p.kinds = FakeKinds("flight")
    r.agent.on("situation", lambda tools, user: "")
    await r.p.run()
    (item,) = lead_items(r)
    assert "work out" in item["prepared"] and "what to prepare" not in item["prepared"].lower()


# ---- revision 2, point 4: a follow lead covers the look's lead only when it is at that lead
async def test_a_later_follow_lead_on_the_day_does_not_cover_the_day_before(tmp_path):
    r = rig(tmp_path, ts(2026, 11, 16, 9, 0), events=[dict(FLIGHT_TONIGHT)])
    r.p.kinds = FakeKinds("flight")
    r.sit.follow_items = lambda: [{"key": "cal:f3", "aliases": [], "state": "planned", "title": "KE 901", "starts_at": ts(2026, 11, 17, 23, 40),
                                   "plan": {"tell": {"lead": ["-3h"], "reminded": []}}, "updated_at": ts(2026, 11, 16, 9, 0)}]
    r.agent.on("situation", lambda tools, user: "")
    await r.p.run()
    assert len(lead_items(r)) == 1 and lead_items(r)[0]["key"].endswith(":1")


async def test_a_follow_lead_due_after_the_look_does_not_cover_it(tmp_path):
    r = rig(tmp_path, ts(2026, 11, 16, 9, 0), events=[dict(FLIGHT_TONIGHT)])
    r.p.kinds = FakeKinds("flight")
    r.sit.follow_items = lambda: [{"key": "cal:f3", "aliases": [], "state": "planned", "title": "KE 901", "starts_at": ts(2026, 11, 17, 23, 40),
                                   "plan": {"tell": {"lead": ["-1d"], "reminded": []}}, "updated_at": ts(2026, 11, 16, 9, 0)}]
    r.agent.on("situation", lambda tools, user: "")
    await r.p.run()
    assert len(lead_items(r)) == 1 and lead_items(r)[0]["key"].endswith(":1")


async def test_a_follow_lead_marked_without_a_notice_covers_nothing(tmp_path):
    r = rig(tmp_path, ts(2026, 11, 17, 13, 0), events=[dict(FLIGHT_TOMORROW)])
    r.p.kinds = FakeKinds("flight")
    r.sit.follow_items = lambda: [{"key": "cal:f2", "aliases": [], "state": "planned", "title": "KE 123", "starts_at": ts(2026, 11, 18, 10, 0),
                                   "plan": {"tell": {"lead": ["-1d"], "reminded": ["-1d"]}}, "updated_at": ts(2026, 11, 17, 9, 0)}]
    r.agent.on("situation", lambda tools, user: "")
    await r.p.run()
    assert len(lead_items(r)) == 1 and lead_items(r)[0]["key"].endswith(":1")


async def test_a_preference_is_added_to_a_notify_prefs_file_of_any_length(tmp_path, monkeypatch):
    from assistant import situation
    from assistant.home import NOTIFY_PREFS

    class OwnerSays:
        def __init__(self, store):
            pass

        def since(self, _t):
            return [{"id": 7, "text": "no sales mail, ever"}]

    monkeypatch.setattr(situation, "OwnerMessages", OwnerSays)
    r = rig(tmp_path)
    old = "# NOTIFY_PREFS.md\n\n## Do not tell me\n" + "- an old rule that stays\n" * 12_000   # past the agent's read cut
    r.home.write(NOTIFY_PREFS, old, by="user")
    out = await r.sit.preference_tool().handler({"line": "no sales mail", "owner_words": "no sales mail, ever"})
    assert out == "noted"
    saved = r.home.read(NOTIFY_PREFS, whole=True)
    assert saved.startswith(old) and "no sales mail" in saved and "[truncated" not in saved

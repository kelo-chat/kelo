"""A background reader never keeps or sends a cut reply as a whole one (p-background-reads-unfinished). Scripted streams only: no model,
no network. Each reader test runs once for each cut finish, plus a "stop" control that passes before and after the fix."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from assistant import compaction
from assistant.providers import Done, TextDelta
from assistant.store import Store
from assistant.windows import Window

sys.path.insert(0, str(Path(__file__).parent))

CUTS = ["length", "dropped"]


def ending(text: str, finish: str):
    async def fn(provider, request, **kw):
        yield TextDelta(text)
        yield Done(finish)
    return fn


def scripted(replies: list[tuple[str, str]]):
    """One (text, finish) per call, the last one repeating; `calls` records each request."""
    calls: list[object] = []
    queue = list(replies)

    async def fn(provider, request, **kw):
        calls.append(request)
        text, finish = queue.pop(0) if len(queue) > 1 else queue[0]
        yield TextDelta(text)
        yield Done(finish)
    return calls, fn


def _fold_store(tmp_path) -> tuple[Store, int]:
    store = Store(tmp_path / "db.sqlite")
    for i in range(4):
        store.add_message("user" if i % 2 == 0 else "assistant", f"head {i}")
    through = store.add_message("user", "fold me " + "x" * 300)
    return store, through


W = Window(6_000, None, "override")


# --------------------------------------------------------------------------------------------------------------------- compaction
@pytest.mark.parametrize("finish", CUTS)
async def test_a_cut_summary_is_not_stored_and_the_fold_is_told_failed(tmp_path, finish):
    store, through = _fold_store(tmp_path)
    before = store.conversation_summary()
    calls, fn = scripted([("요약 A의 앞부", finish), ("요약 A", "stop")])
    c = compaction.Compactor(store, fn)
    res = await c.fold_through("p", "m", W, through)
    assert res["status"] == "failed" and "cut" in res["reason"] and "folded" in res, res
    assert res["folded"] == 0 and c.last_error
    assert store.conversation_summary() == before                  # nothing saved, the mark did not move past the messages
    assert len(store.messages_after(before["up_to_message_id"], before_id=through + 1)) >= 1   # the originals are still there
    again = await c.fold_through("p", "m", W, through)             # the retry: the next fold
    assert again["status"] == "done" and store.conversation_summary()["summary"] == "요약 A"
    assert c.last_error == ""


async def test_a_whole_summary_is_stored_as_before(tmp_path):
    store, through = _fold_store(tmp_path)
    c = compaction.Compactor(store, ending("요약 A", "stop"))
    assert (await c.fold_through("p", "m", W, through))["status"] == "done"
    assert store.conversation_summary()["summary"] == "요약 A"


@pytest.mark.parametrize("finish", CUTS)
async def test_a_cut_in_a_later_fold_keeps_the_whole_earlier_summary(tmp_path, finish):
    store, through = _fold_store(tmp_path)
    calls, fn = scripted([("요약 1", "stop"), ("요약 2의 앞", finish)])
    c = compaction.Compactor(store, fn)
    assert (await c.fold_through("p", "m", W, through))["status"] == "done"
    before = store.conversation_summary()
    later = store.add_message("assistant", "later " + "y" * 300)
    res = await c.fold_through("p", "m", W, later)
    assert res["status"] == "failed" and "cut" in res["reason"], res
    assert store.conversation_summary() == before                  # the whole earlier summary stays; the cut one never replaces it


@pytest.mark.parametrize("finish", CUTS)
async def test_a_cut_condensed_summary_is_not_stored_even_when_it_is_shorter(tmp_path, finish):
    store, through = _fold_store(tmp_path)
    long_reply = "Summary: " + ("word " * 600)   # over the share of a 6,000 window: condensed once
    calls, fn = scripted([(long_reply, "stop"), ("Summary: cut sho", finish)])
    c = compaction.Compactor(store, fn)
    res = await c.fold_through("p", "m", W, through)
    assert res["status"] == "failed" and "cut" in res["reason"], res
    assert len(calls) == 2
    assert store.conversation_summary()["summary"] == long_reply.strip()   # the shorter cut text did not replace the whole one


# ----------------------------------------------------------------------------------------------------------------------- briefing
from assistant.briefing import PART  # noqa: E402
from assistant import i18n  # noqa: E402
from test_briefing_missing import one_event_today, weather_down, when  # noqa: E402,F401
from test_look_outage import look  # noqa: E402


def ko(key: str, **fields) -> str:
    return i18n.t(key, lang="ko", **fields)


async def run_card(lk, monkeypatch, fn, when):
    monkeypatch.setattr(lk.app.state.briefing, "night", lambda now=None: None)
    monkeypatch.setattr(lk.app.state.briefing, "stream_fn", fn)
    one_event_today(lk, monkeypatch, when)
    assert (await lk.c.post("/api/briefing/location", json={"lat": 37.5, "lon": 127.0, "name": "Seoul"})).status_code == 200
    r = await lk.c.post("/api/briefing/run")
    assert r.status_code == 200, r.text
    return r.json()["card"]


WHOLE_DAY = json.dumps({"headline": "바쁜 하루", "connections": [], "suggestions": [], "important": []}, ensure_ascii=False)


@pytest.mark.parametrize("finish", CUTS)
async def test_a_cut_day_call_leaves_the_notes_off_the_card_and_says_so(tmp_path, monkeypatch, finish, when):
    async with look(tmp_path, monkeypatch, weather_fetcher=weather_down) as lk:
        card = await run_card(lk, monkeypatch, ending(WHOLE_DAY, finish), when)
        assert not card.get("headline")
        why = "model" if finish == "dropped" else "failed"
        assert {"part": "notes", "why": why, "name": ""} in card["missing"], card["missing"]
        assert any(ko(PART["notes"]) in c["text"] for c in card["connections"] if c["refs"] == [])


async def test_a_whole_day_call_is_on_the_card_as_before(tmp_path, monkeypatch, when):
    async with look(tmp_path, monkeypatch, weather_fetcher=weather_down) as lk:
        card = await run_card(lk, monkeypatch, ending(WHOLE_DAY, "stop"), when)
        assert card["headline"] == "바쁜 하루" and "notes" not in {m["part"] for m in card["missing"]}


@pytest.mark.parametrize("finish", CUTS)
async def test_a_cut_rewrite_leaves_those_texts_off_and_the_card_says_notes_are_missing(tmp_path, monkeypatch, finish, when):
    english = json.dumps({"headline": "A busy day", "connections": [], "suggestions": [], "important": []})
    calls, fn = scripted([(english, "stop"), ("바쁜 하", finish)])
    async with look(tmp_path, monkeypatch, weather_fetcher=weather_down) as lk:
        card = await run_card(lk, monkeypatch, fn, when)
        assert len(calls) == 2 and not card.get("headline")
        assert "notes" in {m["part"] for m in card["missing"]}, card["missing"]


# ------------------------------------------------------------------------------------------------------------------------ journal
from assistant.journal import Journal  # noqa: E402

SEOUL = ZoneInfo("Asia/Seoul")


def ts(*a) -> float:
    return datetime(*a, tzinfo=SEOUL).timestamp()


class Clock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


def day_messages(store, day, texts):
    base = datetime.fromisoformat(day).replace(hour=10, tzinfo=SEOUL).timestamp()
    for i, (role, text) in enumerate(texts):
        store._run("INSERT INTO messages(role, content, created_at) VALUES(?,?,?)", (role, text, base + i * 60))


HALF_JOURNAL = '[{"title": "산책", "summary": "공원에 갔'
WHOLE_JOURNAL = '[{"title": "산책", "summary": "공원에 갔어요."}]'


def journal_rig():
    store = Store()
    store.set_profile(timezone="Asia/Seoul", provider="p", model="m")
    day_messages(store, "2026-11-05", [("user", "공원에 다녀왔어"), ("assistant", "좋았겠어요.")])
    return store


@pytest.mark.parametrize("finish", CUTS)
async def test_a_cut_journal_day_is_failed_and_writes_no_entry_then_the_next_night_writes_it(tmp_path, finish):
    store = journal_rig()
    calls, fn = scripted([(HALF_JOURNAL, finish), (WHOLE_JOURNAL, "stop")])
    j = Journal(store, fn, lambda: ("p", "m"), clock=Clock(ts(2026, 11, 7, 3, 30)))
    out = await j.write_day("2026-11-05")
    assert out["status"] == "failed" and "cut" in out["reason"]
    assert store._all("SELECT * FROM journal WHERE date = ?", ("2026-11-05",)) == [] and j.day_status("2026-11-05") == "failed"
    again = await j.daily()                                          # the retry: failed days are written again
    assert [o["status"] for o in again if o["date"] == "2026-11-05"] == ["done"]
    assert [e["summary"] for e in j.entries(date="2026-11-05")] == ["공원에 갔어요."]


async def test_a_journal_day_cut_on_the_wire_through_a_real_adapter_is_failed(tmp_path):
    import httpx
    from assistant.providers.transports import openai_chat as oc
    from test_cut_calls_adapters import client_for
    body = ("data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": HALF_JOURNAL}, "finish_reason": None}]}) + "\n\n").encode()

    async def fn(provider, request, **kw):
        async for ev in oc.stream(client_for(body), "https://x", {}, request):
            yield ev
    store = journal_rig()
    j = Journal(store, fn, lambda: ("p", "m"), clock=Clock(ts(2026, 11, 7, 3, 30)))
    out = await j.write_day("2026-11-05")
    assert out["status"] == "failed" and store._all("SELECT * FROM journal") == [] and j.day_status("2026-11-05") == "failed"


async def test_a_whole_journal_day_is_written_as_before():
    store = journal_rig()
    j = Journal(store, ending(WHOLE_JOURNAL, "stop"), lambda: ("p", "m"), clock=Clock(ts(2026, 11, 7, 3, 30)))
    assert (await j.write_day("2026-11-05"))["status"] == "done"


# --------------------------------------------------------------------------------------------------------------------- reflection
from assistant.activity import Activity  # noqa: E402
from assistant.home import Home  # noqa: E402
import test_reflection as tr  # noqa: E402


@pytest.mark.parametrize("finish", CUTS + ["stop"])
async def test_a_reflection_part_that_ended_cut_changes_nothing_and_fails_as_model_error(tmp_path, finish):
    fn = ending(tr.reply(), finish)
    store, home, r, clock = tr.setup(tmp_path, fn)
    tr.say(store, tr.ts(2026, 11, 7, 21, 0), "user", "[Sat 2026-11-07 21:00:00 KST] [client_timezone=Asia/Seoul]\n" + tr.SAID)
    out = await r.run()
    if finish == "stop":
        assert out["status"] == "done" and len(r.rules()) == 2
        return
    assert r.last_run()["status"] == "failed" and r.last_run()["code"] == "model_error", r.last_run()
    assert r.rules() == [] and store.meta("reflection:seen_until") in (None, "")


# ------------------------------------------------------------------------------------------------------------------ nightly review
import test_nightly_review as tn  # noqa: E402


@pytest.mark.parametrize("finish", CUTS + ["stop"])
async def test_a_review_part_that_ended_cut_writes_no_document_and_fails_as_model_error(tmp_path, finish):
    store, home, r, clock = tn.setup(tmp_path, ending(tn.review(), finish))
    tn.two_turns(store)
    out = await tn.run_ko(r)
    if finish == "stop":
        assert out["status"] == "done" and (home.root / "reviews/2026-11-08.md").is_file()
        return
    assert r.last_run()["status"] == "failed" and r.last_run()["code"] == "model_error", r.last_run()
    assert not (home.root / "reviews/2026-11-08.md").exists() and not store.meta("review:seen_until")


# --------------------------------------------------------------------------------------------------------------------- memory claims
from assistant.memory_claims import run_claims  # noqa: E402
from assistant.memory_claims import active_claims  # noqa: E402
import test_memory_claims as tmc  # noqa: E402
import test_memory_pass as tmp_  # noqa: E402


def finishing(fn, step: str | None, finish: str):
    """`fn` with the Done of the call under test (a step of test_memory_pass.kind_of, or the first call: None) replaced by `finish`."""
    seen = {"n": 0}

    async def wrapped(provider, req, **kw):
        seen["n"] += 1
        mine = seen["n"] == 1 if step is None else tmp_.kind_of(req) == step
        async for ev in fn(provider, req, **kw):
            yield Done(finish) if isinstance(ev, Done) and mine else ev
    wrapped.calls = getattr(fn, "calls", None)
    return wrapped


@pytest.mark.parametrize("finish", CUTS)
async def test_a_cut_claims_extract_admits_nothing_and_reports_the_cut(tmp_path, finish):
    from assistant.home import Home as H
    store = Store()
    home = H(tmp_path / "home")
    window = tmc.make_window(messages=[{"id": 1, "role": "user", "text": "I always take my tea without sugar"}])
    claim = tmp_.claim_of(1, "Takes tea without sugar", "I always take my tea without sugar")
    fn = finishing(tmp_.brain(extract={"claims": [claim]}), "extract", finish)
    admitted, stats = await run_claims(window, store, home, fn, model=("p", "m"))
    assert admitted == [] and str(stats["error"]).startswith("CutReply"), stats
    assert store._all("SELECT * FROM memory_claims") == []


async def test_a_whole_claims_extract_is_admitted_as_before(tmp_path):
    from assistant.home import Home as H
    store = Store()
    window = tmc.make_window(messages=[{"id": 1, "role": "user", "text": "I always take my tea without sugar"}])
    claim = tmp_.claim_of(1, "Takes tea without sugar", "I always take my tea without sugar")
    admitted, stats = await run_claims(window, store, H(tmp_path / "home"), finishing(tmp_.brain(extract={"claims": [claim]}), "extract", "stop"),
                                       model=("p", "m"))
    assert len(admitted) == 1


@pytest.mark.parametrize("finish", CUTS)
async def test_a_cut_reconcile_leaves_memory_as_it_was_and_the_pass_failed(tmp_path, finish):
    fn = finishing(tmp_.brain(extract=lambda req: {"claims": [tmp_.claim_of(1, "Takes tea without sugar", "I always take my tea without sugar")]},
                              reconcile=tmp_.plan_for), "reconcile", finish)
    store, home, up, clock, inbox = tmp_.setup(tmp_path, fn, memory=tmp_.MEM)
    tmp_.say(store, clock.t - 3600, "user", "I always take my tea without sugar")
    before = tmp_.read(home, "MEMORY.md")
    out = await up.run(trigger="nightly")
    assert out["status"] == "failed" and out["code"] == "model_error", out
    assert tmp_.read(home, "MEMORY.md") == before
    assert json.loads(store.meta("memory:unreconciled") or "[]"), "the claims wait for the next pass"


# ------------------------------------------------------------------------------------------------------------------------ proactive
import test_proactive as tp  # noqa: E402


class CutJudge(tp.Judge):
    """The proactive judge, its reply ending with `finish`."""

    def __init__(self, decide, finish):
        super().__init__(decide)
        self.finish = finish

    async def __call__(self, provider, request, **kw):
        async for ev in super().__call__(provider, request, **kw):
            yield Done(self.finish) if isinstance(ev, Done) else ev


class Outage:
    """Stands for outages.LookOutage: records what the pass told it."""

    def __init__(self):
        self.failures, self.answered_n, self.through = [], 0, 0

    def failed(self, e, now):
        self.failures.append(e)

    def answered(self):
        self.answered_n += 1

    def got_through(self, t):
        self.through += 1


@pytest.mark.parametrize("finish", CUTS)
async def test_a_cut_look_delivers_nothing_is_told_as_a_failed_look_and_is_looked_at_again(tmp_path, finish):
    decide = lambda items: [{"n": n, "urgency": "지금", "reason": "테스트", "message": f"알림 {n}"} for n, t in items]   # noqa: E731
    store, home, clock, p, sent = tp.setup(tmp_path, CutJudge(decide, finish), tp.FakeMail(tp.mails("항공권 변경")))
    p.outage = Outage()
    out = await p.run()
    assert out["status"] == "failed" and sent == [] and p.log() == []
    assert len(p.outage.failures) == 1 and p.outage.failures[0].outage == (finish == "dropped")
    assert p.outage.through == 0                                     # a dropped call does not end an outage
    p.stream_fn = tp.Judge(decide)                                   # the retry: the next look sees the same mail
    clock.t += 3 * 3600
    assert (await p.run())["sent"] == 1 and len(sent) == 1


async def test_a_whole_look_is_delivered_as_before(tmp_path):
    decide = lambda items: [{"n": n, "urgency": "지금", "reason": "테스트", "message": f"알림 {n}"} for n, t in items]   # noqa: E731
    store, home, clock, p, sent = tp.setup(tmp_path, CutJudge(decide, "stop"), tp.FakeMail(tp.mails("항공권 변경")))
    assert (await p.run())["sent"] == 1 and len(sent) == 1


# ------------------------------------------------------------------------------------------------------------------------ followups
import test_followups as tf  # noqa: E402


async def one_reminder(writer) -> str:
    f, store, clock, sent, _ = tf.make(writer=writer)
    tf.login_slot(store)
    f.login_requested("login-tickets", "Tickets", "tickets.example.com", task={"task_id": 3, "source": "chat"})
    clock.t += 30 * tf.MIN
    assert await f.tick() == 1
    return sent[0][1]


class Failing:
    async def __call__(self, provider, request, **kw):
        raise RuntimeError("model down")
        yield  # pragma: no cover


@pytest.mark.parametrize("finish", CUTS)
async def test_a_cut_reminder_is_not_sent_the_template_is(finish):
    template = await one_reminder(Failing())
    assert await one_reminder(ending("결제 승인이 아직", finish)) == template != "결제 승인이 아직"


async def test_a_whole_reminder_is_sent_as_written():
    assert await one_reminder(ending("결제 승인이 아직 안 됐어요.", "stop")) == "결제 승인이 아직 안 됐어요."


# --------------------------------------------------------------------------------------------------------------------- custom skills
from assistant.custom_skills import draft_from_run  # noqa: E402
from assistant.providers import CutReply  # noqa: E402
import test_custom_skills as tcs  # noqa: E402
import test_skill_worth as tsw  # noqa: E402


@pytest.mark.parametrize("finish", CUTS + ["stop"])
async def test_a_cut_skill_draft_raises_and_no_proposal_is_kept(tmp_path, finish):
    reg, props = tcs.make(tmp_path)
    fn = ending(json.dumps(tsw.DRAFT), finish)
    msgs = [{"role": "user", "content": "check my parcel"}]
    if finish == "stop":
        got = await draft_from_run(props, fn, ("anthropic", "x"), {}, title="Parcel", messages=msgs, answer="Found.", origin={"type": "draft"})
        assert got["skill"] == "check-parcel"
        return
    with pytest.raises(CutReply):
        await draft_from_run(props, fn, ("anthropic", "x"), {}, title="Parcel", messages=msgs, answer="Found.", origin={"type": "draft"})
    assert props.entries() == []


# ----------------------------------------------------------------------------------------------------------------------- skill worth
@pytest.mark.parametrize("finish", CUTS + ["stop"])
def test_a_cut_worth_verdict_is_no_verdict_and_gets_no_button(tmp_path, monkeypatch, finish):
    monkeypatch.setattr(tsw.skill_worth_module, "WORTH_CHECK", True)   # the test conftest turns the judgment off
    app, c, asked = tsw.app_with(tmp_path, [])
    app.state.skill_worth.stream_fn = ending('{"reusable": true}', finish)
    tid = tsw.finished_task(app, "renew my library book online", ["web_search", "web_fetch"])
    got = tsw.judged(c, f"/api/tasks/{tid}")
    if finish == "stop":
        assert tsw.fields(got) == {"reusable": True, "reusable_pending": False}
        return
    assert tsw.fields(got) == tsw.UNKNOWN and app.state.activity.reusable(tid) is None
    assert app.state.skill_worth._tried                               # one try per run state per server start, as for any failure


# ----------------------------------------------------------------------------------------------------------------------- goal summary
from assistant.server import create_app  # noqa: E402
from test_server import settings  # noqa: E402


@pytest.mark.parametrize("finish", CUTS + ["stop"])
async def test_a_cut_goal_line_keeps_the_old_whole_one(tmp_path, finish):
    async def fn(provider, request, **kw):
        if request.messages[0]["content"].startswith("You keep the one-line summary"):
            yield TextDelta("NEW: Booked for Fri")
            yield Done(finish)
        else:
            yield TextDelta("ok")
            yield Done("stop")
    app = create_app(settings(db_path=str(tmp_path / "a.db")), tools=[], stream_fn=fn, with_goal_tools=True)
    book = app.state.goal_book
    g = book.create("Dentist", summary="Check-up due in May")
    book.entry(g["id"], "Booked", "", "Booked the dentist for Friday.")
    await asyncio.gather(*book.summary_tasks)
    assert book.store.goal(g["id"])["summary"] == ("Booked for Fri" if finish == "stop" else "Check-up due in May")

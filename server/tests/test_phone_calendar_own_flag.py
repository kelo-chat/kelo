"""p-phone-calendar-own-flag (Part A, server): one merge rule for the copies of one calendar event. A copy can prove it is the owner's
own (`own: True`: Google, Outlook, a phone that proved it), prove it is not (`own: False`: only Google and Outlook know the organizer), or
say nothing (no `own` key: a phone without proof, CalDAV, Nest). A merged item is the owner's own when at least one copy proves it and no
copy denies it; its words come only from a proving copy. Applies to the follow finder, the chat calendar list and the phones' snapshots
read together."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from assistant.agent import Ours
from assistant.agent.fence import marked, split
from assistant.event_kinds import EventKinds
from assistant.follow.items import ItemFinder
from assistant.phone_calendar import PhoneCalendars, phone_calendar_tools
from assistant.prompt import follow_line
from assistant.store import Store

from care_judge import FactsJudge, flight_or_trip
from test_briefing_sources import FakeGoogle, FakeOutlook, build, full_store
from test_briefing_sources import NOW as BRIEF_NOW
from test_briefing_sources import SEOUL as BRIEF_SEOUL
from test_briefing_sources import ts as bts
from test_follow_outside_titles import HOSTILE, HOSTILE_PLACE, LABEL_FLIGHT, event, find, outside, runner_over
from test_phone_calendar import DENTIST, snapshot
from test_phone_calendar import ts as pts
from test_proactive import SEOUL
from test_trip_mail_bookings import FLY, NOW

TITLE = "KE123 Seoul-Tokyo"
FIXTURES = Path(__file__).parent / "fixtures" / "app_requests"


def G(own: bool | None = True, title: str = TITLE, where: str = "Gimpo", eid: str = "gcal:g1", **kw: Any) -> dict[str, Any]:
    return event(eid, title, where, FLY, own=own, **kw)


def P(own: bool | None = None, title: str = TITLE, where: str = "Gimpo 2F", eid: str = "phone:1", **kw: Any) -> dict[str, Any]:
    return event(eid, title, where, FLY, own=own, **kw)


def store_in(tmp_path: Path, sub: str) -> Store:
    (tmp_path / sub).mkdir()
    return full_store(tmp_path / sub)


def words_of(it: Any) -> str:
    return json.dumps([it.title, it.place, it.outside_title, it.outside_place, it.refs], ensure_ascii=False)


# ---------------------------------------------------------------------------------------------------- the helper

def test_merged_own_is_false_if_any_copy_denies_true_if_one_proves_else_none():
    from assistant.calendars import merged_own
    assert merged_own(False, True) is False and merged_own(True, False) is False and merged_own(False, None) is False
    assert merged_own(True, None) is True and merged_own(None, True) is True and merged_own(True, True) is True
    assert merged_own(None, None) is None


# ---------------------------------------------------------------------------------------------------- the follow finder (F1)

@pytest.mark.parametrize("order", ["gp", "pg"])
async def test_one_proving_copy_makes_the_item_own_in_either_order(order):
    g, p = G(True), P(None)
    items = await find([g, p] if order == "gp" else [p, g])
    assert len(items) == 1
    it = items[0]
    assert it.title == TITLE and it.place == "Gimpo"                 # the proving copy's words, never the phone's "Gimpo 2F"
    assert it.outside_title == "" and it.outside_place == "" and it.copy_own is True
    first = (g if order == "gp" else p)["id"]
    other = (p if order == "gp" else g)["id"]
    assert it.key == f"cal:{first}" and f"cal:{other}" in it.aliases


async def test_a_copy_that_proves_not_own_vetoes():
    for evs in ([G(False), P(True)], [P(True), G(False)], [G(False), P(None)]):
        items = await find(evs)
        assert len(items) == 1 and items[0].title == LABEL_FLIGHT and items[0].outside_title == TITLE and items[0].place == ""
        assert items[0].copy_own is False
    outlook = event("outlook:x", TITLE, "Gimpo", FLY, own=False)    # the Outlook reader always answers True or False
    for evs in ([outlook, G(True)], [G(True), outlook]):
        items = await find(evs)
        assert len(items) == 1 and items[0].title == LABEL_FLIGHT and items[0].outside_title == TITLE
    nest = event("nest:1", TITLE, "Gimpo", FLY, own=None)
    items = await find([P(None), nest])                             # nothing proves: a label
    assert len(items) == 1 and items[0].title == LABEL_FLIGHT and items[0].copy_own is None


async def test_only_the_proving_copys_words_are_kept():
    g = G(True, title="KE123 to Tokyo", where="Gimpo")
    p = P(None, title=f"KE123 {HOSTILE}", where=HOSTILE_PLACE)
    for evs in ([g, p], [p, g]):
        items = await find(evs)
        assert len(items) == 1 and items[0].copy_own is True and items[0].title == "KE123 to Tokyo"
        assert HOSTILE not in words_of(items[0]) and HOSTILE_PLACE not in words_of(items[0]) and "Gate 7" not in words_of(items[0])
        assert HOSTILE not in follow_line([{**asdict(items[0]), "all_day": False}], "Asia/Seoul", None)


@pytest.mark.parametrize("order", ["gp", "pg"])
async def test_the_item_stays_own_at_every_later_look(order):
    g, p = G(True), P(None)
    evs = [g, p] if order == "gp" else [p, g]

    async def calendar() -> list[dict[str, Any]]:
        return [dict(e) for e in evs]
    finder = ItemFinder(calendar=calendar, tz=SEOUL, kinds=EventKinds(FactsJudge(always=True, kind_of=flight_or_trip)))   # the judge, scripted
    for look in range(3):
        items = await finder.find(NOW)
        assert len(items) == 1, look
        assert items[0].title == TITLE and items[0].outside_title == "" and items[0].copy_own is True, look


async def test_a_later_look_never_lets_a_denying_copy_be_forgotten():
    async def calendar() -> list[dict[str, Any]]:
        return [G(False), P(None)]
    finder = ItemFinder(calendar=calendar, tz=SEOUL, kinds=EventKinds(FactsJudge(always=True, kind_of=flight_or_trip)))   # the judge, scripted
    for look in range(3):
        items = await finder.find(NOW)
        assert len(items) == 1 and items[0].title == LABEL_FLIGHT and items[0].copy_own is False, look


# ---------------------------------------------------------------------------------------------------- the follow runner

async def test_the_runner_takes_back_the_owners_words_and_does_not_flap(tmp_path):
    from assistant.carried import CarriedLinks
    from assistant.follow.items import UpcomingItem
    from assistant.goals import GoalBook
    from test_follow_outside_titles import _events
    from test_follow_runner import FakeClock
    clock = FakeClock(NOW)
    requests: list[str] = []
    runner, store = runner_over([P(None)], requests, clock)
    # a row as the migration leaves it: the phone key, the label as the title, the words apart, the Google key an alias
    pkey, gkey = "cal:phone:1", "cal:gcal:g1"
    store.save_item(UpcomingItem(key=pkey, kind="flight", title=LABEL_FLIGHT, starts_at=FLY, ends_at=None, place="",
                                 refs={"flight": "KE123", "date": "2026-12-01"}, source="calendar", aliases=(gkey,),
                                 outside_title=TITLE, outside_place="Gimpo"), state="watching",
                    plan={"checks": [], "prep": [], "tell": {"lead": ["-1d"]}})   # a row that does something (an empty plan is dropped by the new judgement)
    book = GoalBook(Store(tmp_path / "w.db"))
    links = CarriedLinks(book.store, store, book, clock=lambda: NOW)
    book.carried = links
    runner.links = links
    links.match_follow(pkey)
    wid = links.work_of(pkey)
    assert wid is not None and book.store.goal(wid)["title"] == LABEL_FLIGHT
    asked = len(requests)

    async def tick(evs: list[dict[str, Any]]) -> dict[str, Any]:
        runner.finder.calendar = lambda: _events([dict(e) for e in evs])
        runner.look_again()
        clock.advance(1900)
        await runner.tick()
        rows = store.list_items()
        assert len(rows) == 1, rows
        return rows[0]

    own = await tick([P(None, where="Gimpo"), G(True, where="Gimpo")])               # Google proves it: his words again
    assert own["title"] == TITLE and own["place"] == "Gimpo" and not own["outside_title"] and not own["outside_place"]
    assert book.store.goal(wid)["title"] == TITLE
    again = await tick([P(None, where="Gimpo")])                                     # Google not read this look: nothing flips back
    assert again["title"] == TITLE and not again["outside_title"] and book.store.goal(wid)["title"] == TITLE
    again = await tick([P(None, where="Gimpo"), G(True, where="Gimpo")])
    assert again["title"] == TITLE and not again["outside_title"]
    denied = await tick([P(None, where="Gimpo"), G(False, where="Gimpo")])           # a copy that proves not own: the label, as before
    assert denied["title"] == LABEL_FLIGHT and denied["outside_title"] == TITLE and denied["place"] == ""
    assert book.store.goal(wid)["title"] == LABEL_FLIGHT
    back = await tick([P(None, where="Gimpo"), G(True, where="Gimpo")])
    assert back["title"] == TITLE and not back["outside_title"]
    other = await tick([P(None, title=f"KE123 {HOSTILE}", where="Gimpo")])           # other words with no proof: a label
    assert other["title"] == LABEL_FLIGHT and other["outside_title"] == f"KE123 {HOSTILE}"
    assert len(requests) == asked or all(HOSTILE not in outside(r) for r in requests[asked:])


async def test_a_stored_label_is_not_made_own_by_a_copy_without_proof(tmp_path):
    from assistant.follow.items import UpcomingItem
    from test_follow_outside_titles import _events
    from test_follow_runner import FakeClock
    clock = FakeClock(NOW)
    runner, store = runner_over([P(None, where="Gimpo")], [], clock)
    store.save_item(UpcomingItem(key="cal:phone:1", kind="flight", title=LABEL_FLIGHT, starts_at=FLY, ends_at=None, place="",
                                 refs={"flight": "KE123", "date": "2026-12-01"}, source="calendar", outside_title=TITLE,
                                 outside_place="Gimpo"), state="watching")
    runner.finder.calendar = lambda: _events([P(None, where="Gimpo")])
    clock.advance(1900)
    await runner.tick()
    row = store.get_item("cal:phone:1")
    assert row["title"] == LABEL_FLIGHT and row["outside_title"] == TITLE and row["place"] == ""


# ---------------------------------------------------------------------------------------------------- a phone copy (calendars)

async def test_a_phone_copy_never_says_not_own(tmp_path):
    store = full_store(tmp_path)
    src, cal, _ = build(store, phone=[{"title": "no flag", "at": bts(9, day=10)}, {"title": "false", "at": bts(10, day=10), "own": False},
                                      {"title": "yes", "at": bts(11, day=10), "own": "yes"}, {"title": "true", "at": bts(12, day=10), "own": True}])
    start = datetime(2026, 11, 10, tzinfo=BRIEF_SEOUL)
    got = {e["title"]: e for e in await cal.read(start, start + timedelta(days=1))}
    assert set(got) == {"no flag", "false", "yes", "true"}
    assert all("own" not in got[t] for t in ("no flag", "false", "yes"))
    assert got["true"]["own"] is True


# ---------------------------------------------------------------------------------------------------- the chat calendar list (F2)

async def test_the_chat_list_shows_the_owners_event_plainly_when_one_copy_proves_it(tmp_path):
    store = full_store(tmp_path)
    src, _, _ = build(store, google=FakeGoogle([("google-calendar", "me@gmail.test")], [{"title": "Dentist", "at": bts(14, day=10), "where": "Gangnam", "own": True}]),
                      phone=[{"title": "dentist", "at": bts(14, day=10), "where": HOSTILE_PLACE}])
    args = {"start": "2026-11-10", "end": "2026-11-10"}
    out = await src.calendar_tool(lambda: "Asia/Seoul").handler(args)
    assert isinstance(out, Ours) and not marked(out), out
    assert "Dentist · at Gangnam" in out and HOSTILE_PLACE not in out and "Gate 7" not in out
    denied = build(store_in(tmp_path, "x"),
                   google=FakeGoogle([("google-calendar", "me@gmail.test")], [{"title": "Dentist", "at": bts(14, day=10), "where": "Gangnam", "own": False}]),
                   phone=[{"title": "dentist", "at": bts(14, day=10), "where": "Gangnam", "own": True}])[0]
    out = await denied.calendar_tool(lambda: "Asia/Seoul").handler(args)
    assert marked(out) and any("Dentist" in p or "dentist" in p for is_data, p in split(out) if is_data), out


# ---------------------------------------------------------------------------------------------------- two phones (F3)

async def test_two_phones_one_proving_copy(tmp_path):
    cals = PhoneCalendars(Store(tmp_path / "s.db"), clock=lambda: pts("2026-11-08T09:00"))
    tool = phone_calendar_tools(cals, lambda: "Asia/Seoul")[0]
    cals.put("1", snapshot(DENTIST, name="Old phone"))
    cals.put("2", snapshot({**DENTIST, "location": "서초역", "own": True}, name="New phone"))
    out = await tool.handler({"start": "2026-11-09", "end": "2026-11-09"})
    assert isinstance(out, Ours) and not marked(out), out
    assert "서초역" in out and "강남역" not in out
    cals2 = PhoneCalendars(Store(tmp_path / "t.db"), clock=lambda: pts("2026-11-08T09:00"))
    tool2 = phone_calendar_tools(cals2, lambda: "Asia/Seoul")[0]
    cals2.put("1", snapshot({**DENTIST, "own": True}, name="Old phone"))
    cals2.put("2", snapshot({**DENTIST, "location": "서초역"}, name="New phone"))     # the order of the snapshots does not matter
    out = await tool2.handler({"start": "2026-11-09", "end": "2026-11-09"})
    assert isinstance(out, Ours) and not marked(out) and "강남역" in out and "서초역" not in out


# ---------------------------------------------------------------------------------------------------- an invitation copied into the phone

async def test_an_invitation_copied_into_the_phone_stays_a_label(tmp_path):
    from test_follow_runner import FakeClock
    hostile_title = f"KE123 {HOSTILE}"
    evs = [G(False, title=hostile_title, where=HOSTILE_PLACE), P(True, title=hostile_title, where=HOSTILE_PLACE)]
    for order in (evs, evs[::-1]):
        items = await find(order)
        assert len(items) == 1 and items[0].title == LABEL_FLIGHT and items[0].place == ""
        assert HOSTILE not in outside(follow_line([{**asdict(items[0]), "all_day": False}], "Asia/Seoul", None))
    requests: list[str] = []
    clock = FakeClock(NOW)
    runner, store = runner_over(evs, requests, clock)
    clock.advance(1900)
    await runner.tick()
    assert store.list_items() and requests
    for req in requests:
        assert HOSTILE not in outside(req)
    assert any(HOSTILE in req for req in requests)
    assert HOSTILE not in outside(follow_line(store.list_items(), "Asia/Seoul", None))


# ---------------------------------------------------------------------------------------------------- a released app's snapshot

RELEASED = ["android-0.10.9", "ios-0.10.7", "ios-0.10.8", "ios-0.10.9"]


def released_body(name: str) -> dict[str, Any]:
    spec = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    return next(r["body"] for r in spec["requests"] if r["method"] == "PUT" and r["path"] == "/api/phone-calendar")


@pytest.mark.parametrize("name", RELEASED)
async def test_a_released_app_snapshot_stays_labelled_unless_a_copy_proves_it(name, tmp_path):
    body = released_body(name)
    assert all("own" not in e for e in body["events"])                          # what the release sends: no proof
    flight = next(e for e in body["events"] if not e["all_day"])
    start = BRIEF_NOW + 86400
    flight = {**flight, "title": TITLE, "start": start, "end": start + 3600, "location": "Gimpo 2F"}
    body = {**body, "events": [flight]}

    async def items_with(google_rows: list[dict[str, Any]], sub: str) -> list[Any]:
        store = store_in(tmp_path, sub)
        src, cal, _ = build(store, google=FakeGoogle([("google-calendar", "me@gmail.test")], google_rows))
        cal.phone.put("owner", body)
        s = datetime.fromtimestamp(BRIEF_NOW, BRIEF_SEOUL)

        async def calendar() -> list[dict[str, Any]]:
            return await cal.read(s, s + timedelta(days=7))
        return await ItemFinder(calendar=calendar, tz=BRIEF_SEOUL, kinds=EventKinds(FactsJudge(always=True, kind_of=flight_or_trip))).find(BRIEF_NOW)

    alone = await items_with([], "a")
    assert len(alone) == 1 and alone[0].title.startswith("flight KE123") and alone[0].outside_title == TITLE and alone[0].place == ""
    mine = await items_with([{"title": TITLE, "at": start, "where": "Gimpo", "own": True}], "b")
    assert len(mine) == 1 and mine[0].title == TITLE and mine[0].place == "Gimpo" and mine[0].outside_title == ""
    denied = await items_with([{"title": TITLE, "at": start, "where": "Gimpo", "own": False}], "c")
    assert len(denied) == 1 and denied[0].title.startswith("flight KE123") and denied[0].outside_title == TITLE


# ---------------------------------------------------------------------------------------------------- one rule in the briefing and the proactive pass

def test_a_big_event_takes_its_words_from_the_proving_copy():
    from assistant import big_events
    now = pts("2026-11-07T09:00")
    start = pts("2026-11-10T10:00")
    mine = {"id": "g", "title": "KE123 ICN-NRT trip", "where": "Gimpo", "start": start, "end": start + 3600, "own": True}
    phone = {"id": "p", "title": "KE123 ICN-NRT trip", "where": HOSTILE_PLACE, "start": start, "end": start + 3600}
    judged = {big_events.event_key(e): "trip" for e in (mine, phone)}   # the judge's answer, scripted
    for copies in ([mine, phone], [phone, mine]):
        (one,) = big_events.ahead(copies, now, SEOUL, model=judged)
        assert one["own"] is True and one["where"] == "Gimpo" and one["title"] == "KE123 ICN-NRT trip"
    (one,) = big_events.ahead([{**mine, "own": False}, phone], now, SEOUL, model=judged)
    assert one["own"] is False


async def test_the_briefing_gives_the_own_title_when_one_copy_proves_it_and_the_label_when_one_denies_it(tmp_path):
    from test_briefing_outside_titles import Spy, briefing_day, ev, free, req_text, fence
    when = pts("2026-11-09T14:00")
    G_ = ev("a", "Dentist", "Clinic", when, own=True)
    P_ = ev("b", "dentist", HOSTILE_PLACE, when, own=None)
    for i, copies in enumerate(([G_, P_], [P_, G_])):
        spy = Spy()
        _, clock, _, b, _, _ = briefing_day(tmp_path / f"own{i}", spy, copies) if (tmp_path / f"own{i}").mkdir() is None else None
        card = await b.build(clock.t, use_model=True)
        text = req_text(spy.seen[0])
        assert "Dentist" in free(text) and "Clinic" in free(text) and HOSTILE_PLACE not in free(text) and HOSTILE_PLACE not in str(card["events"])
    for i, copies in enumerate(([{**G_, "own": False}, {**P_, "own": True}], [{**G_, "own": False}, P_])):
        spy = Spy()
        _, clock, _, b, _, _ = briefing_day(tmp_path / f"no{i}", spy, copies) if (tmp_path / f"no{i}").mkdir() is None else None
        await b.build(clock.t, use_model=True)
        text = req_text(spy.seen[0])
        assert "Dentist" not in free(text) and "Clinic" not in free(text)
        assert "Dentist" in fence.all_inside(text) or "dentist" in fence.all_inside(text)


async def test_the_proactive_notices_follow_the_same_rule(tmp_path):
    from test_briefing_outside_titles import ev, old_pass
    now = pts("2026-11-07T09:00")
    soon, trip = pts("2026-11-07T12:00"), pts("2026-11-10T10:00")

    async def found(sub: str, own_g: bool) -> list[Any]:
        (tmp_path / sub).mkdir()
        events = [ev("g1", "Dentist", "Clinic", soon, own=own_g), ev("p1", "dentist", HOSTILE_PLACE, soon, own=None),
                  ev("g2", "KE123 ICN-NRT trip", "Gimpo", trip, own=own_g), ev("p2", "KE123 ICN-NRT trip", HOSTILE_PLACE, trip, own=None)]
        _, _, clock, p, _, _, _, _ = old_pass(tmp_path / sub, events=events)
        cands, _ = await p.gather(clock.t - 3600)
        return cands
    mine = await found("own", True)
    timed = [c for c in mine if c.key.startswith("calendar:")]
    lead = [c for c in mine if c.key.startswith("ahead:")]
    assert timed and lead
    assert any(c.title == "Dentist" and c.detail == "Clinic" and not c.outside_title for c in timed)
    assert all(HOSTILE_PLACE not in (c.title + c.detail) and c.outside_detail != HOSTILE_PLACE for c in mine)
    assert all(c.title == "KE123 ICN-NRT trip" and not c.outside_title and "Gimpo" in c.detail for c in lead)
    denied = await found("no", False)
    for c in denied:
        if c.key.startswith(("calendar:", "ahead:")):
            assert "Dentist" not in c.title and "ICN-NRT" not in c.title and c.outside_title


# ---------------------------------------------------------------------------------------------------- the time comes from the proving copy too

@pytest.mark.parametrize("order", ["outsider-first", "outsider-second"])
async def test_an_outsiders_copy_never_moves_the_own_items_start_end_or_refs(order):
    mine = event("gcal:g1", TITLE, "Gimpo", FLY, FLY + 3600, own=True)
    early = event("phone:1", TITLE, "Gimpo 2F", FLY - 5 * 3600, FLY - 4 * 3600, own=None, all_day=True)
    items = await find([early, mine] if order == "outsider-first" else [mine, early])
    assert len(items) == 1 and items[0].copy_own is True
    assert items[0].starts_at == FLY and items[0].ends_at == FLY + 3600
    assert "all_day" not in items[0].refs and items[0].title == TITLE and items[0].place == "Gimpo"

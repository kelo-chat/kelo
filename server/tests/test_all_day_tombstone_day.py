"""p-all-day-tombstone-day: a removed all-day item stays removed when the owner's zone changes.

A removal is a tombstone (key, starts_at). The start of an all-day item is a midnight in some zone, so it moves when the zone does. The
tombstone therefore also keeps the item's own when (follow_removed.own_when): an all-day item's own day, or the day and the time the owner
said in chat. When both sides have one, key + own when decide and the start is not looked at; otherwise key + the 600 s start, as before.

Every runner test uses a home with no notify rules (the policy says "") so an item that is not removed is really planned, and proves the
pipeline first (one item, one plan) before it removes it. No test asserts a follow outcome that depends on kind(): the fake kinds say
"trip" for every event.
"""

from __future__ import annotations

import sqlite3
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from assistant.calendars import title_digest
from assistant.follow.items import UpcomingItem
from assistant.follow.runner import FIND_EVERY_SECONDS as STEP
from assistant.follow.store import FollowStore
from assistant.follow.upcoming import UpcomingExtractor

from test_all_day_zone import DAY, NOW, SEOUL, SHANGHAI, adz_runner, after, all_day, android_body, midnight, read_phone
from test_follow_runner import FakeClock

HONOLULU, KIRITIMATI = "Pacific/Honolulu", "Pacific/Kiritimati"
OTHER_DAY = "2026-12-04"


class NoRules:
    """A home with no notify rules: the policy says "", so nothing is suppressed and an item that is not removed is planned."""
    def policy(self, _name: str) -> str:
        return ""


def google_all_day(eid: str, title: str, day: str, zone: str) -> dict[str, Any]:
    return {"id": f"gcal:{eid}", "title": title, "all_day": True, "day": day, "last_day": day, "where": "", "own": True,
            "start": midnight(day, zone), "end": midnight(after(day), zone)}


def google_timed(eid: str, title: str, start: float) -> dict[str, Any]:
    return {"id": f"gcal:{eid}", "title": title, "all_day": False, "where": "", "own": True, "start": start, "end": start + 3600}


def keys(store: FollowStore) -> list[str]:
    return sorted(i["key"] for i in store.list_items())


class Rig:
    """One runner over a mutable event list and a mutable profile zone."""
    def __init__(self, events: list[dict[str, Any]], zone: str = "Asia/Seoul", store: FollowStore | None = None) -> None:
        self.events, self.zone, self.requests = events, [zone], []
        self.clock = FakeClock(NOW)
        self.runner, self.store = adz_runner(lambda: self.events, self.clock, lambda: ZoneInfo(self.zone[0]), store=store, requests=self.requests)
        self.runner.home = NoRules()

    async def look(self) -> None:
        self.clock.advance(STEP)
        await self.runner.tick()

    async def first(self, count: int = 1) -> list[dict[str, Any]]:
        """The pipeline makes the item(s) and plans them (so a later absence is the removal's doing, not a broken pipeline)."""
        await self.runner.tick()
        got = self.store.list_items()
        assert len(got) == count and self.requests == ["planned"] * count, (keys(self.store), self.requests)
        return got

    async def move(self, events: list[dict[str, Any]], zone: str) -> None:
        self.events[:] = events
        self.zone[0] = zone
        await self.look()


async def phone_events(zone: str, titles: list[str]) -> list[dict[str, Any]]:
    return await read_phone(android_body(zone, [all_day(t) for t in titles]), "Asia/Seoul")


# ------------------------------------------------------------------------------------------------------------- T1, T2: phone
@pytest.mark.parametrize("zone", ["Asia/Shanghai", "America/New_York", KIRITIMATI, HONOLULU])
async def test_t1_a_removed_phone_all_day_event_stays_removed_when_the_phone_moves(zone):
    """Section 3: a phone all-day item removed in Seoul stays removed after the phone's midnight moved. A control event of the same day,
    never removed, is kept and planned (the pipeline works)."""
    rig = Rig(await phone_events("Asia/Seoul", ["Busan trip", "Control"]))
    await rig.runner.tick()
    items = rig.store.list_items()
    assert len(items) == 2 and rig.requests == ["planned", "planned"]
    gone = next(i for i in items if i["outside_title"] == "Busan trip")
    control = next(i for i in items if i["outside_title"] == "Control")
    assert rig.store.remove_item(gone["key"])
    await rig.move(await phone_events(zone, ["Busan trip", "Control"]), "Asia/Seoul")
    assert keys(rig.store) == [control["key"]]
    assert rig.requests == ["planned", "planned"]


async def test_t2_across_the_date_line_a_removed_phone_event_stays_removed_at_every_look():
    """Section 3: removed with the phone in Kiritimati, then a look in Honolulu, then back in Kiritimati: removed at both looks."""
    rig = Rig(await phone_events(KIRITIMATI, ["Busan trip"]))
    (item,) = await rig.first()
    rig.store.remove_item(item["key"])
    await rig.move(await phone_events(HONOLULU, ["Busan trip"]), "Asia/Seoul")
    assert keys(rig.store) == []
    await rig.move(await phone_events(KIRITIMATI, ["Busan trip"]), "Asia/Seoul")
    assert keys(rig.store) == [] and rig.requests == ["planned"]


# ------------------------------------------------------------------------------------------------------------- T3: google
@pytest.mark.parametrize("zones", [["Asia/Shanghai", "America/New_York"]])
async def test_t3_a_removed_google_all_day_event_stays_removed_when_the_profile_zone_moves(zones):
    """Section 3: Google's all-day start is the profile-zone midnight at read time; the removed event stays removed across zones."""
    rig = Rig([google_all_day("g1", "Busan trip", DAY, "Asia/Seoul")])
    (item,) = await rig.first()
    rig.store.remove_item(item["key"])
    for z in zones:
        await rig.move([google_all_day("g1", "Busan trip", DAY, z)], z)
        assert keys(rig.store) == [], z
    assert rig.requests == ["planned"]


# ------------------------------------------------------------------------------------------------------------- T4: moved day
async def test_t4_an_event_that_moved_to_the_next_day_is_found_again_even_when_its_start_instant_is_the_same():
    """Section 3 (exclusive, not OR): midnight of D in Honolulu is midnight of D+1 in Kiritimati. When both sides have an own day, the
    start is not looked at, so a moved event is new again."""
    assert midnight(DAY, HONOLULU) == midnight(after(DAY), KIRITIMATI)   # the trap itself
    rig = Rig([google_all_day("g1", "Busan trip", DAY, HONOLULU)], HONOLULU)
    (item,) = await rig.first()
    assert item["starts_at"] == midnight(DAY, HONOLULU)
    rig.store.remove_item(item["key"])
    moved = google_all_day("g1", "Busan trip", after(DAY), KIRITIMATI)
    assert moved["start"] == item["starts_at"]
    await rig.move([moved], KIRITIMATI)
    assert keys(rig.store) == ["cal:gcal:g1"] and rig.requests == ["planned", "planned"]


# ------------------------------------------------------------------------------------------------------------- T5: key required
async def test_t5_only_the_removed_event_stays_removed_the_other_of_that_day_is_kept():
    """Section 3: the key is still required. Two Google events and two phone events of one day: removing one leaves exactly the other."""
    rig = Rig([google_all_day("a", "Busan", DAY, "Asia/Seoul"), google_all_day("b", "Daejeon", DAY, "Asia/Seoul")])
    await rig.runner.tick()
    assert keys(rig.store) == ["cal:gcal:a", "cal:gcal:b"] and rig.requests == ["planned", "planned"]
    rig.store.remove_item("cal:gcal:a")
    await rig.move([google_all_day("a", "Busan", DAY, "Asia/Shanghai"), google_all_day("b", "Daejeon", DAY, "Asia/Shanghai")], "Asia/Shanghai")
    assert keys(rig.store) == ["cal:gcal:b"] and rig.requests == ["planned", "planned"]

    # B first seen after A was removed (a kept B is not looked at again, so only a new B shows that A's day does not remove it)
    rig = Rig([google_all_day("a", "Busan", DAY, "Asia/Seoul")])
    await rig.first()
    rig.store.remove_item("cal:gcal:a")
    await rig.move([google_all_day("a", "Busan", DAY, "Asia/Shanghai"), google_all_day("b", "Daejeon", DAY, "Asia/Shanghai")], "Asia/Shanghai")
    assert keys(rig.store) == ["cal:gcal:b"] and rig.requests == ["planned", "planned"]

    rig = Rig(await phone_events("Asia/Seoul", ["Busan", "Daejeon"]))
    await rig.runner.tick()
    one, two = sorted(rig.store.list_items(), key=lambda i: i["key"])
    assert rig.requests == ["planned", "planned"]
    rig.store.remove_item(one["key"])
    await rig.move(await phone_events("Asia/Shanghai", ["Busan", "Daejeon"]), "Asia/Seoul")
    assert keys(rig.store) == [two["key"]] and rig.requests == ["planned", "planned"]


# ------------------------------------------------------------------------------------------------------------- T6: timed, unchanged
async def test_t6a_a_removed_timed_event_stays_removed_when_the_profile_zone_moves():
    """Unchanged rule: a timed instant does not move with the zone, so key + 600 s keeps it removed."""
    start = midnight(DAY, "Asia/Seoul") + 10 * 3600
    rig = Rig([google_timed("t1", "Dentist", start)])
    (item,) = await rig.first()
    rig.store.remove_item(item["key"])
    await rig.move([google_timed("t1", "Dentist", start)], "Asia/Shanghai")
    assert keys(rig.store) == []


async def test_t6b_the_600_second_bound_is_kept_as_it_is():
    """Unchanged rule (store.py's 600 s): +600 s is the same event, +601 s is found again."""
    start = midnight(DAY, "Asia/Seoul") + 10 * 3600
    for delta, expect in ((600, []), (601, ["cal:gcal:t1"])):
        rig = Rig([google_timed("t1", "Dentist", start)])
        (item,) = await rig.first()
        rig.store.remove_item(item["key"])
        await rig.move([google_timed("t1", "Dentist", start + delta)], "Asia/Seoul")
        assert keys(rig.store) == expect, delta


async def test_t6c_a_timed_event_moved_to_another_hour_is_found_again():
    """Unchanged rule: a timed item is never matched by its day."""
    start = midnight(DAY, "Asia/Seoul") + 10 * 3600
    rig = Rig([google_timed("t1", "Dentist", start)])
    (item,) = await rig.first()
    rig.store.remove_item(item["key"])
    await rig.move([google_timed("t1", "Dentist", midnight(DAY, "Asia/Seoul") + 15 * 3600)], "Asia/Seoul")
    assert keys(rig.store) == ["cal:gcal:t1"]


def test_t6d_is_removed_keeps_its_two_argument_form():
    """Unchanged rule: the default of the new third argument leaves the two-argument call as test_follow_api uses it."""
    store = FollowStore(sqlite3.connect(":memory:"), clock=lambda: NOW)
    s = 1763500000.0
    store.save_item(UpcomingItem("cal:123", "trip", "t", s, None, "", {"date": DAY}, "calendar"), state="later")
    assert store.remove_item("cal:123")
    assert store.is_removed("cal:123", s) and store.is_removed("cal:123", s + 600)
    assert not store.is_removed("cal:123", s + 2 * 86400)


# ------------------------------------------------------------------------------------------------------------- T7, T8: chat
def chat_apply(store: FollowStore, zone: str, time: str, date: str = DAY) -> int:
    up = UpcomingExtractor(store, tz=lambda: ZoneInfo(zone), clock=lambda: NOW)
    return up.apply({"upcoming": [{"title": "Busan trip", "date": date, "time": time, "quote": "Busan trip on the 3rd"}]},
                    ["Busan trip on the 3rd"])


def chat_store() -> FollowStore:
    return FollowStore(sqlite3.connect(":memory:"), clock=lambda: NOW)


def test_t7_a_removed_chat_item_without_a_time_stays_removed_when_the_profile_zone_moves():
    """Section 3: a chat item with a date only is an all-day item; its own day keeps it removed after the zone moved."""
    store = chat_store()
    assert chat_apply(store, "Asia/Seoul", "") == 1
    store.remove_item(store.list_items()[0]["key"])
    assert chat_apply(store, "Asia/Shanghai", "") == 0 and store.list_items() == []


def test_t8_a_removed_chat_item_with_a_time_stays_removed_for_the_same_said_time_only():
    """Section 3: day + the time the owner said. "19:00" holds across zones, "9:00" and "09:00" are one time, "20:00" is a new thing."""
    store = chat_store()
    assert chat_apply(store, "Asia/Seoul", "19:00") == 1
    store.remove_item(store.list_items()[0]["key"])
    assert chat_apply(store, "Asia/Shanghai", "19:00") == 0 and store.list_items() == []

    store = chat_store()
    assert chat_apply(store, "Asia/Seoul", "9:00") == 1
    store.remove_item(store.list_items()[0]["key"])
    assert chat_apply(store, "Asia/Shanghai", "09:00") == 0 and store.list_items() == []

    store = chat_store()
    assert chat_apply(store, "Asia/Seoul", "19:00") == 1
    store.remove_item(store.list_items()[0]["key"])
    assert chat_apply(store, "Asia/Seoul", "20:00") == 1 and len(store.list_items()) == 1


# ------------------------------------------------------------------------------------------------------------- T9, T10: own_when, remove_item
def test_t9_own_when():
    """Section 3: the helper. All-day -> its day (a bad date -> ""), chat time -> day + zero-padded time, timed calendar and flight -> ""."""
    from assistant.follow.items import own_when
    assert own_when({"all_day": "true", "date": DAY}) == DAY
    assert own_when({"all_day": "true", "date": "2026-13-45"}) == ""
    assert own_when({"date": DAY, "time": "9:05"}) == f"{DAY} 09:05"
    assert own_when({"date": DAY, "time": "19:00"}) == f"{DAY} 19:00"
    assert own_when({"date": DAY}) == ""
    assert own_when({"flight": "KE123", "date": DAY}) == ""
    assert own_when({"all_day": "true", "time_as_written": "19:00", "date": DAY}) == DAY
    assert own_when({}) == ""


def test_t10_remove_item_writes_the_own_when_on_the_key_and_on_every_alias():
    """Section 3: every tombstone row of a removed item carries the item's own when; a timed item's is ""."""
    store = chat_store()
    store.save_item(UpcomingItem("cal:phone:2026-12-03:abc", "trip", "t", midnight(DAY, SHANGHAI), None, "", {"date": DAY, "all_day": "true"},
                                 "calendar", aliases=("cal:phone:1:abc", "cal:gcal:g1")), state="later")
    store.save_item(UpcomingItem("cal:gcal:t1", "trip", "t", midnight(DAY, SHANGHAI) + 3600, None, "", {"date": DAY}, "calendar"), state="later")
    store.remove_item("cal:phone:2026-12-03:abc")
    store.remove_item("cal:gcal:t1")
    rows = {r[0]: r[1] for r in store._db.execute("SELECT key, own_when FROM follow_removed")}
    assert rows == {"cal:phone:2026-12-03:abc": DAY, "cal:phone:1:abc": DAY, "cal:gcal:g1": DAY, "cal:gcal:t1": ""}


# ------------------------------------------------------------------------------------------------------------- T11-T13: stored rows
OLD_DDL = "CREATE TABLE follow_removed (key TEXT NOT NULL, starts_at REAL NOT NULL, removed_at REAL NOT NULL, PRIMARY KEY (key, starts_at))"
D_A = title_digest("A")
ST = midnight(DAY, SEOUL)
DAY_FORMS = {f"cal:phone:{DAY}:{D_A}": DAY, f"cal:caldav:0123456789:{DAY}": DAY}
OTHERS = [f"cal:gcal:x", f"cal:phone:{int(ST)}:{D_A}", f"cal:nest:pkg:{DAY}", f"chat:{DAY}:busan-trip", f"cal:phone:2026-13-45:{D_A}"]


def old_db(path: Any, flags: tuple[str, ...], keys_: list[str]) -> sqlite3.Connection:
    """A raw database from before the own_when column: the old 3-column follow_removed and the given meta flags."""
    raw = sqlite3.connect(str(path), check_same_thread=False)
    raw.execute(OLD_DDL)
    raw.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    for f in flags:
        raw.execute("INSERT INTO meta(key, value) VALUES(?, 'done')", (f,))
    for k in keys_:
        raw.execute("INSERT INTO follow_removed(key, starts_at, removed_at) VALUES(?,?,?)", (k, ST, NOW))
    raw.commit()
    return raw


def dump(raw: sqlite3.Connection) -> list[tuple]:
    return sorted(tuple(r) for r in raw.execute("SELECT key, starts_at, removed_at, own_when FROM follow_removed"))


def own_of(raw: sqlite3.Connection) -> dict[str, str]:
    return {r[0]: r[1] for r in raw.execute("SELECT key, own_when FROM follow_removed")}


async def test_t11_the_column_and_the_day_fill_on_an_old_database(tmp_path):
    """Section 4 S3: the column is added once and filled with the day only for the two day-form ids Kelo builds; the filled day then
    matches after a zone change; a second open changes nothing."""
    raw = old_db(tmp_path / "t11.db", ("event_keys", "event_keys_nest"), [*DAY_FORMS, *OTHERS])
    store = FollowStore(raw, clock=lambda: NOW)
    got = own_of(raw)
    assert {k: got[k] for k in DAY_FORMS} == DAY_FORMS
    assert all(got[k] == "" for k in OTHERS), got
    rig = Rig(await phone_events("Asia/Shanghai", ["A"]), store=store)
    await rig.runner.tick()
    assert keys(store) == [] and rig.requests == []
    before = dump(raw)
    FollowStore(raw, clock=lambda: NOW)
    assert dump(raw) == before


async def test_t12_migration_orders(tmp_path):
    """Brief section 5: the column fill and the event-key steps meet in every order without losing an own when."""
    old = f"cal:phone:{int(ST)}:출근"
    new = f"cal:phone:{int(ST)}:{title_digest('출근')}"
    # (i) old schema, event-key flags absent: the title-bearing key moves (own when ""), the day forms keep their day
    raw = old_db(tmp_path / "i.db", (), [old, *DAY_FORMS])
    FollowStore(raw, clock=lambda: NOW)
    got = own_of(raw)
    assert got.get(new) == "" and old not in got and {k: got[k] for k in DAY_FORMS} == DAY_FORMS, got
    # (ii) the same with the flags set (the fill only)
    raw = old_db(tmp_path / "ii.db", ("event_keys", "event_keys_nest"), [old, *DAY_FORMS])
    FollowStore(raw, clock=lambda: NOW)
    got = own_of(raw)
    assert got.get(old) == "" and {k: got[k] for k in DAY_FORMS} == DAY_FORMS, got
    # (iii) new schema written by a live runner, then the event-key flags deleted: every (starts_at, own_when) pair is unchanged
    raw = sqlite3.connect(str(tmp_path / "iii.db"), check_same_thread=False)
    rig = Rig(await phone_events("Asia/Seoul", ["A", "Busan trip"]), store=FollowStore(raw, clock=lambda: NOW))
    await rig.runner.tick()
    for it in rig.store.list_items():
        rig.store.remove_item(it["key"])
    pairs = sorted(r[:2] for r in raw.execute("SELECT starts_at, own_when FROM follow_removed"))
    assert pairs and all(p[1] == DAY for p in pairs)
    raw.execute("DELETE FROM meta WHERE key LIKE 'event_keys%'")
    raw.commit()
    FollowStore(raw, clock=lambda: NOW)
    assert sorted(r[:2] for r in raw.execute("SELECT starts_at, own_when FROM follow_removed")) == pairs
    # (iv) a Nest all-day tombstone with its own day, flags deleted: whatever its key is now, the row keeps its day
    raw = old_db(tmp_path / "iv.db", ("event_keys", "event_keys_nest"), [])
    FollowStore(raw, clock=lambda: NOW)
    raw.execute("INSERT INTO follow_removed(key, starts_at, removed_at, own_when) VALUES(?,?,?,?)", (f"cal:nest:pkg:{DAY}", ST + 7, NOW, DAY))
    raw.execute("DELETE FROM meta WHERE key LIKE 'event_keys%'")
    raw.commit()
    FollowStore(raw, clock=lambda: NOW)
    assert [r[0] for r in raw.execute("SELECT own_when FROM follow_removed WHERE starts_at = ?", (ST + 7,))] == [DAY]


async def test_t13_residual_r1_a_tombstone_with_no_own_day_is_matched_by_its_start(tmp_path):
    """Residual R1, brief section 5: a tombstone written without an own when (the old 3-column INSERT) is matched by key + 600 s as
    before: removed in the same zone, found again after a zone change of an hour."""
    rig = Rig(await phone_events("Asia/Seoul", ["Busan trip"]))
    (item,) = await rig.first()
    rig.store.delete_item(item["key"])
    rig.store._db.execute("INSERT INTO follow_removed(key, starts_at, removed_at) VALUES(?,?,?)", (item["key"], item["starts_at"], NOW))
    rig.store._db.commit()
    await rig.move(await phone_events("Asia/Seoul", ["Busan trip"]), "Asia/Seoul")
    assert keys(rig.store) == []
    await rig.move(await phone_events("Asia/Shanghai", ["Busan trip"]), "Asia/Seoul")
    assert keys(rig.store) == [item["key"]]


async def test_t14_open_an_old_phone_tombstone_from_another_zone_is_found_again():
    """OPEN, pinned (coordinator case 1): a tombstone cal:phone:<midnight int of another zone>:<digest> written before this card has no
    own when, and its key is neither the item's day-form key nor its legacy alias (the legacy alias holds the int of the zone read now),
    so nothing matches it, not even by 600 s. all-day-zone's B1 identity (same digest + the row's refs.date) works on stored ROWS; a tombstone
    has no refs, so no day to compare. Its day cannot be told without guessing the zone of its int, which is refused. The digest alone
    is not an identity (the same title on another day has it). It stays OPEN until the stored tombstone carries a day."""
    events = await phone_events("Asia/Seoul", ["Busan trip"])
    rig = Rig(events)
    (item,) = await rig.first()
    digest = item["key"].rsplit(":", 1)[1]
    old_key = f"cal:phone:{int(midnight(DAY, SHANGHAI))}:{digest}"   # removed while the phone was at +08:00, read now at +09:00
    assert old_key != item["key"] and old_key not in item["aliases"]
    rig.store.delete_item(item["key"])
    rig.store._db.execute("INSERT INTO follow_removed(key, starts_at, removed_at) VALUES(?,?,?)", (old_key, midnight(DAY, SHANGHAI), NOW))
    rig.store._db.commit()
    await rig.move(await phone_events("Asia/Seoul", ["Busan trip"]), "Asia/Seoul")
    assert keys(rig.store) == [item["key"]]


# ------------------------------------------------------------------------------------------------------------- T15: timed + all-day, one title, one day
def both_body(zone: str) -> dict[str, Any]:
    start = midnight(DAY, "Asia/Seoul") + 10 * 3600
    return android_body(zone, [all_day("Busan"), {"title": "Busan", "start": start, "end": start + 3600}])


@pytest.mark.parametrize("remove_all_day", [False, True])
async def test_t15_a_timed_and_an_all_day_phone_event_of_one_title_and_day_do_not_remove_each_other(remove_all_day):
    """Section 3: a tombstone of the timed event has no own day and one of the all-day event has one, so removing one never removes the
    other (the day identity needs both to be all-day). The other is deleted without a tombstone before the zone change, so its return
    shows it was not tombstoned; the removed one stays removed after the phone moved."""
    rig = Rig(await read_phone(both_body("Asia/Seoul"), "Asia/Seoul"))
    await rig.runner.tick()
    items = rig.store.list_items()
    assert len(items) == 2 and rig.requests == ["planned", "planned"], (keys(rig.store), rig.requests)
    whole = next(i for i in items if i["refs"].get("all_day"))
    timed = next(i for i in items if not i["refs"].get("all_day"))
    gone, other = (whole, timed) if remove_all_day else (timed, whole)
    assert rig.store.remove_item(gone["key"])
    rig.store.delete_item(other["key"])
    await rig.move(await read_phone(both_body("Asia/Shanghai"), "Asia/Seoul"), "Asia/Seoul")
    assert keys(rig.store) == [other["key"]], (keys(rig.store), gone["key"], other["key"])

"""Flight watch Revision 3, D1 and S-a (security): a fact taken from a page is bound to the passage that holds THIS flight's designator
and, when the page shows the flight on more than one day, THIS flight's date; a kept page whose final host changed is a failed read."""

from __future__ import annotations

from typing import Any

import pytest

from assistant.follow.sources.flight_page import FlightStatusPage, in_flight_passage, validated_facts
from test_flight_watch import (BOOKED, DATE, FLIGHT, H, PAGE_URL, FakeAsk, FakeClock, FakeWatchers, RedirectingWatchers, at_hm,
                               page_answer, search_for)

TWO_DAYS = "ZZ123 2026-11-29 10:00 Cancelled ZZ123 2026-11-30 10:00 On time Gate A1"
OTHER_DAY = "2026-11-29"


def _cancel(quote: str = "Cancelled", **extra: Any) -> dict[str, Any]:
    return {"cancelled": True, "cancelled_quote": quote, "evidence": {"cancelled": quote}, **extra}


def test_another_days_cancelled_row_does_not_cancel_this_flight():
    got = validated_facts(_cancel(), TWO_DAYS, flight="ZZ123", date="2026-11-30")
    assert got["cancel_confirmed"] is False and "cancelled" not in got
    mine = validated_facts(_cancel(), TWO_DAYS, flight="ZZ123", date=OTHER_DAY)
    assert mine["cancel_confirmed"] is True and mine["cancelled"] is True      # the same words, on the day they belong to


def test_a_quote_that_names_the_flight_after_the_words_is_not_inside_a_dated_row():
    page = "ZZ123 2026-11-29 10:00 On time Cancelled ZZ123 2026-11-30 10:00 Gate A1"
    for date in ("2026-11-29", "2026-11-30"):
        got = validated_facts(_cancel("Cancelled ZZ123"), page, flight="ZZ123", date=date)
        assert got["cancel_confirmed"] is False, date     # the words come before the designator and the date: no row is theirs
    ok = validated_facts(_cancel("Cancelled ZZ123 2026-11-30"), page, flight="ZZ123", date="2026-11-30")
    assert ok["cancel_confirmed"] is False       # Revision 5: a quote must lie inside one row; this one starts in the row before


def test_a_quote_with_another_flights_designator_inside_is_never_inside_this_flights_passage():
    page = "ZZ123 2026-11-30 10:00 Gate A1 YY999 2026-11-30 11:00 Cancelled"
    assert not in_flight_passage("Gate A1 YY999 2026-11-30 11:00 Cancelled".casefold(), page.casefold(), "ZZ123", "2026-11-30")
    assert not in_flight_passage("YY999 2026-11-30 11:00 Cancelled".casefold(), page.casefold(), "ZZ123", "2026-11-30")


def test_a_date_written_before_the_designator_of_the_next_row_is_not_this_rows():
    page = "29 Nov ZZ123 10:00 Cancelled 30 Nov ZZ123 10:00 On time"
    # "Cancelled" is followed by 30 Nov, which belongs to the next row: it must not cancel the 30th
    assert validated_facts(_cancel(), page, flight="ZZ123", date="2026-11-30")["cancel_confirmed"] is False


def test_a_time_gate_or_terminal_from_another_days_row_is_dropped():
    page = "ZZ123 2026-11-29 09:00 Gate B2 ZZ123 2026-11-30 10:00 Gate A1"
    raw = {"gate": "B2", "scheduled_departure": at_hm("09:00"), "evidence": {"gate": "Gate B2", "scheduled_departure": "09:00"}}
    got = validated_facts(raw, page, flight="ZZ123", date="2026-11-30")
    assert "gate" not in got and "scheduled_departure" not in got
    raw = {"gate": "A1", "scheduled_departure": at_hm("10:00"), "evidence": {"gate": "Gate A1", "scheduled_departure": "10:00"}}
    got = validated_facts(raw, page, flight="ZZ123", date="2026-11-30")
    assert got["gate"] == "A1" and "scheduled_departure" in got


def test_an_actual_arrival_from_another_days_row_does_not_end_the_watch():
    page = "ZZ123 2026-11-29 Landed 12:00 ZZ123 2026-11-30 Scheduled 10:00"
    raw = {"actual_arrival": at_hm("12:00", "2026-11-29"), "scheduled_departure": at_hm("10:00"),
           "evidence": {"actual_arrival": "Landed 12:00", "scheduled_departure": "Scheduled 10:00"}}
    got = validated_facts(raw, page, flight="ZZ123", date="2026-11-30")
    assert "actual_arrival" not in got and "scheduled_departure" in got


def test_a_fact_in_another_flights_row_is_dropped_whatever_the_date():
    page = "YY999 2026-11-30 Gate B2 ZZ123 2026-11-30 10:00"
    got = validated_facts({"gate": "B2", "evidence": {"gate": "Gate B2"}}, page, flight="ZZ123", date="2026-11-30")
    assert "gate" not in got


def test_a_fact_far_from_this_flights_designator_is_dropped():
    page = "ZZ123 " + "x " * 150 + "Gate A1"
    assert "gate" not in validated_facts({"gate": "A1", "evidence": {"gate": "Gate A1"}}, page, flight="ZZ123", date=DATE)


def test_a_page_with_one_day_keeps_its_facts_without_a_date_in_the_row():
    page = "ZZ123 Flight status Scheduled 10:00 Gate A1"
    raw = {"gate": "A1", "scheduled_departure": at_hm("10:00"), "evidence": {"gate": "Gate A1", "scheduled_departure": "10:00"}}
    got = validated_facts(raw, page, flight="ZZ123", date=DATE)
    assert got["gate"] == "A1" and "scheduled_departure" in got


def test_dates_written_as_two_numbers_are_told_apart_in_every_numeric_form():
    for page, mine, other in (
        ("ZZ123 2026-11-29 10:00 Cancelled ZZ123 2026-11-30 10:00 On time", "2026-11-29", "2026-11-30"),
        ("ZZ123 11/29 10:00 Cancelled ZZ123 11/30 10:00 On time", "2026-11-29", "2026-11-30"),
        ("ZZ123 29.11. 10:00 Cancelled ZZ123 30.11. 10:00 On time", "2026-11-29", "2026-11-30"),
        ("ZZ123 29.11.2026 10:00 Cancelled ZZ123 30.11.2026 10:00 On time", "2026-11-29", "2026-11-30"),
        ("ZZ123 2026/11/29 10:00 Cancelled ZZ123 2026/11/30 10:00 On time", "2026-11-29", "2026-11-30"),
        ("ZZ123 11\u6708 29\u65e5 10:00 Cancelled ZZ123 11\u6708 30\u65e5 10:00 On time", "2026-11-29", "2026-11-30"),   # two numbers and a sign: no sign is named in code
    ):
        assert validated_facts(_cancel(), page, flight="ZZ123", date=mine)["cancel_confirmed"] is True, page
        assert validated_facts(_cancel(), page, flight="ZZ123", date=other)["cancel_confirmed"] is False, page


def test_a_date_written_in_front_of_the_row_counts_for_that_row_only():
    page = "2026-11-29 ZZ123 10:00 Cancelled 2026-11-30 ZZ123 10:00 On time"
    assert validated_facts(_cancel(), page, flight="ZZ123", date="2026-11-29")["cancel_confirmed"] is True
    assert validated_facts(_cancel(), page, flight="ZZ123", date="2026-11-30")["cancel_confirmed"] is False
    page = "29.11. ZZ123 10:00 Cancelled 30.11. ZZ123 10:00 On time"
    assert validated_facts(_cancel(), page, flight="ZZ123", date="2026-11-29")["cancel_confirmed"] is True
    assert validated_facts(_cancel(), page, flight="ZZ123", date="2026-11-30")["cancel_confirmed"] is False


def test_the_previous_rows_date_is_not_this_rows_when_the_date_follows_the_designator():
    page = "ZZ123 2026-11-29 Cancelled ZZ123 2026-11-30 On time"
    assert validated_facts(_cancel(), page, flight="ZZ123", date="2026-11-30")["cancel_confirmed"] is False
    assert validated_facts({"gate": "A1", "evidence": {"gate": "On time A1"}}, "ZZ123 2026-11-29 Cancelled ZZ123 2026-11-30 On time A1",
                           flight="ZZ123", date="2026-11-29").get("gate") is None


def test_a_wrong_year_next_to_the_day_is_not_the_booked_day():
    page = "ZZ123 2025-11-30 10:00 Cancelled ZZ123 2026-11-30 10:00 On time"
    assert validated_facts(_cancel(), page, flight="ZZ123", date="2026-11-30")["cancel_confirmed"] is False
    page = "ZZ123 30.11.2025 10:00 Cancelled ZZ123 29.11.2026 10:00 On time"
    assert validated_facts(_cancel(), page, flight="ZZ123", date="2026-11-30")["cancel_confirmed"] is False


def test_a_time_is_not_taken_for_a_date():
    page = "ZZ123 2026-11-29 11:30 Cancelled ZZ123 2026-12-01 09:00 On time"
    assert validated_facts(_cancel(), page, flight="ZZ123", date="2026-11-30")["cancel_confirmed"] is False


def test_a_row_without_the_booked_date_gives_no_fact_when_the_flight_is_listed_more_than_once():
    page = "ZZ123 Sat 10:00 Gate B2 ZZ123 Sun 10:00 Gate A1"
    raw = {"gate": "A1", "scheduled_departure": at_hm("10:00"), "evidence": {"gate": "Gate A1", "scheduled_departure": "10:00"}}
    got = validated_facts(raw, page, flight="ZZ123", date="2026-11-30")
    assert "gate" not in got and "scheduled_departure" not in got


NO_NUMBERS = (
    "ZZ123 29 novembre 10:00 Annul\u00e9 ZZ123 30 novembre 10:00 \u00c0 l'heure",
    "ZZ123 Sat 10:00 Cancelled ZZ123 Sun 10:00 On time",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("text, quote", [(NO_NUMBERS[0], "Annul\u00e9"), (NO_NUMBERS[1], "Cancelled")])
async def test_another_days_cancellation_on_a_page_with_dates_the_code_cannot_read_is_never_taken(text, quote):
    clock = FakeClock(BOOKED - 10 * H)
    ans = page_answer(gate="A1")
    ans.update({"cancelled": True, "cancelled_quote": quote, "status": "cancelled"})
    ans["evidence"].update({"cancelled": quote, "gate": "A1"})
    page = FlightStatusPage(watchers=FakeWatchers({PAGE_URL: text}), ask=FakeAsk(ans), clock=clock)
    r = await page.read({"flight": FLIGHT, "date": DATE, "status_page": PAGE_URL, "departs_at": str(BOOKED)})
    assert r.fields.get("cancel_confirmed") is not True and "cancelled" not in r.fields
    assert r.ok is False                                   # no row holds the booked day: a failed read, so another page is found


@pytest.mark.asyncio
async def test_a_page_with_no_row_for_the_booked_day_is_a_failed_read_with_that_reason():
    clock = FakeClock(BOOKED - 10 * H)
    text = "ZZ123 2026-11-29 Scheduled 10:00 Gate B2 ZZ123 2026-12-01 Scheduled 10:00 Gate C3"
    page = FlightStatusPage(watchers=FakeWatchers({PAGE_URL: text}), ask=FakeAsk(page_answer(gate="B2")), clock=clock)
    r = await page.read({"flight": FLIGHT, "date": DATE, "status_page": PAGE_URL, "departs_at": str(BOOKED)})
    assert r.ok is False and r.detail == "the flight's day is not on the page"


@pytest.mark.asyncio
async def test_a_dotted_time_on_a_page_with_one_row_keeps_its_gate():
    clock = FakeClock(BOOKED - 10 * H)
    text = "ZZ123 2026-11-30 Scheduled 10:00 Boarding 10.30 Gate A1"
    ans = page_answer(hm="10:00", gate="A1")
    ans["evidence"]["gate"] = "Gate A1"
    page = FlightStatusPage(watchers=FakeWatchers({PAGE_URL: text}), ask=FakeAsk(ans), clock=clock)
    r = await page.read({"flight": FLIGHT, "date": DATE, "status_page": PAGE_URL, "departs_at": str(BOOKED)})
    assert r.fields.get("gate") == "A1"                    # a designator once: no date is asked for, "10.30" is no date here


def test_the_date_code_names_no_month_and_no_unit_and_uses_no_calendar_names():
    import inspect
    import assistant.follow.sources.flight_page as fp
    src = inspect.getsource(fp)
    for banned in ("calendar.month", "month_name", "month_abbr", "_MONTHS", "\\uc6d4", "\\u6708", "\\uc77c", "\\u65e5"):
        assert banned not in src, banned


@pytest.mark.asyncio
async def test_a_read_of_a_two_day_page_never_tells_the_other_days_cancellation():
    clock = FakeClock(BOOKED - 10 * H)
    ans = page_answer(gate="A1")
    ans["cancelled"] = True
    ans["cancelled_quote"] = "Cancelled"
    ans["evidence"]["cancelled"] = "Cancelled"
    ans["status"] = "cancelled"
    ans["evidence"]["gate"] = "Gate A1"
    page = FlightStatusPage(watchers=FakeWatchers({PAGE_URL: TWO_DAYS}), ask=FakeAsk(ans), clock=clock)
    r = await page.read({"flight": FLIGHT, "date": DATE, "status_page": PAGE_URL, "departs_at": str(BOOKED)})
    assert r.ok is True and r.fields.get("cancel_confirmed") is False and "cancelled" not in r.fields
    assert r.fields.get("status") != "cancelled"


# S-a: the final host of a kept page

KEPT = "https://status.example-air.test/zz123"
ELSEWHERE = "https://other.example.test/zz123"
TEXT = "ZZ123 2026-11-30 Scheduled 10:00 Gate A1"


@pytest.mark.asyncio
async def test_a_kept_page_that_now_redirects_to_another_host_is_a_failed_read():
    clock = FakeClock(BOOKED - 10 * H)
    ask = FakeAsk(page_answer(gate="A1"))
    watchers = RedirectingWatchers({KEPT: ELSEWHERE}, {ELSEWHERE: TEXT})
    page = FlightStatusPage(watchers=watchers, ask=ask, clock=clock)
    r = await page.read({"flight": FLIGHT, "date": DATE, "status_page": KEPT})
    assert r.ok is False and r.fields == {} and ask.calls == []          # the page is not even shown to the model
    assert page.skips["kept page moved to another host"] == 1


@pytest.mark.asyncio
async def test_a_kept_page_that_redirects_inside_its_own_host_is_still_read():
    clock = FakeClock(BOOKED - 10 * H)
    final = "https://status.example-air.test/zz123/en"
    watchers = RedirectingWatchers({KEPT: final}, {final: TEXT})
    page = FlightStatusPage(watchers=watchers, ask=FakeAsk(page_answer(gate="A1")), clock=clock)
    r = await page.read({"flight": FLIGHT, "date": DATE, "status_page": KEPT})
    assert r.ok is True and r.page == final


@pytest.mark.asyncio
async def test_a_found_page_is_kept_at_the_host_it_was_reached_at_and_a_later_move_is_a_failed_read():
    clock = FakeClock(BOOKED - 10 * H)
    hit = "https://search.example.test/hit"
    watchers = RedirectingWatchers({hit: KEPT}, {hit: TEXT, KEPT: TEXT, ELSEWHERE: TEXT})
    page = FlightStatusPage(watchers=watchers, ask=FakeAsk(page_answer(gate="A1")), search=search_for(hit), clock=clock)
    first = await page.read({"flight": FLIGHT, "date": DATE, "may_find": "yes"})
    assert first.ok and first.page == KEPT                       # a find follows the redirect of the search result (the host the page is at)
    watchers.redirects[KEPT] = ELSEWHERE
    again = await page.read({"flight": FLIGHT, "date": DATE, "status_page": first.page})
    assert again.ok is False


def test_a_quote_that_starts_in_another_flights_row_and_ends_in_this_one_is_not_inside_this_flights_passage():
    page = "YY999 2026-11-30 11:00 Cancelled ZZ123 2026-11-30 10:00 Gate A1"
    quote = "YY999 2026-11-30 11:00 Cancelled ZZ123 2026-11-30 10:00"
    assert not in_flight_passage(quote.casefold(), page.casefold(), "ZZ123", "2026-11-30")
    got = validated_facts(_cancel(quote), page, flight="ZZ123", date="2026-11-30")
    assert got["cancel_confirmed"] is False


# Revision 5

def test_a_row_is_its_whole_extent_so_a_short_quote_cannot_borrow_the_previous_rows_trailing_date():
    page = "ZZ123 On time 2026-11-30\nZZ123 Cancelled 2026-11-29"
    assert validated_facts(_cancel("Cancelled"), page, flight="ZZ123", date="2026-11-30")["cancel_confirmed"] is False
    assert validated_facts(_cancel("Cancelled"), page, flight="ZZ123", date="2026-11-29")["cancel_confirmed"] is False   # fails closed in both readings
    page = "ZZ123 Cancelled 2026-11-29\nZZ123 On time 2026-11-30"
    assert validated_facts(_cancel("Cancelled"), page, flight="ZZ123", date="2026-11-30")["cancel_confirmed"] is False
    # a date right in front of the next designator is read as that row's leading date, so a layout with trailing dates fails closed
    assert validated_facts(_cancel("Cancelled"), page, flight="ZZ123", date="2026-11-29")["cancel_confirmed"] is False


def test_a_trailing_date_of_another_day_rejects_the_row():
    page = "ZZ123 2026-11-30 Cancelled until 2026-12-01 (see notes) ZZ123 2026-11-29 On time"
    assert validated_facts(_cancel("Cancelled"), page, flight="ZZ123", date="2026-11-30")["cancel_confirmed"] is False


def test_a_two_digit_year_after_the_pair_is_the_year_not_an_extra_date():
    page = "ZZ123 30.11.26 10:00 Cancelled ZZ123 29.11.26 10:00 On time"
    assert validated_facts(_cancel(), page, flight="ZZ123", date="2026-11-30")["cancel_confirmed"] is True
    page = "ZZ123 30.11.25 10:00 Cancelled ZZ123 29.11.26 10:00 On time"
    assert validated_facts(_cancel(), page, flight="ZZ123", date="2026-11-30")["cancel_confirmed"] is False       # the wrong year
    page = "ZZ123 11/29 10:00 Cancelled ZZ123 11/30 11/30 On time"
    assert validated_facts({"gate": "A1", "evidence": {"gate": "On time"}}, page, flight="ZZ123", date="2026-11-30").get("gate") is None


def test_a_number_longer_than_two_digits_is_never_a_month_or_a_day():
    page = "ZZ123 0011 0030 Cancelled ZZ123 2026-12-01 On time"
    assert validated_facts(_cancel(), page, flight="ZZ123", date="2026-11-30")["cancel_confirmed"] is False


def test_the_word_list_guard_covers_the_flight_rules_and_catches_name_building():
    import inspect
    import re

    import assistant.follow.flight_rules as rules
    import assistant.follow.sources.flight_page as page
    for module in (page, rules):
        src = inspect.getsource(module)
        assert not re.search(r"\bcalendar\.|month_name|month_abbr|day_name|day_abbr|import calendar|locale\.", src), module.__name__
        assert not re.search(r"strftime\(\s*[\"'][^\"']*%[aAbBcxXp]", src), module.__name__      # a name written by the clock (a month, a weekday)


def test_the_second_number_of_a_pair_is_also_never_longer_than_two_digits():
    page = "ZZ123 11 0030 Cancelled ZZ123 2026-12-01 On time"
    assert validated_facts(_cancel(), page, flight="ZZ123", date="2026-11-30")["cancel_confirmed"] is False


def test_the_operating_again_notice_needs_a_fact_of_the_row():
    from assistant.follow.flight_rules import FlightTells, FlightWatchState

    def run(reading):
        state = FlightWatchState.from_told({"known": {"cancelled": True}, "cancel_quote": "Cancelled"}, booked_departure=BOOKED)
        return FlightTells().evaluate(state, reading, now=BOOKED - 9 * H, departure=BOOKED, from_page=True)
    assert run({"cancelled": False}).operating_again is False                                    # no fact of the row
    assert run({"cancelled": False, "scheduled_departure": at_hm("10:00")}).operating_again is True
    assert run({"cancelled": False, "scheduled_departure": at_hm("10:00"), "cancel_still_shown": True}).operating_again is False

"""The morning card made while parts of it could not be read says which parts are missing and why (briefing.py): on the card
("Worth noticing"), in the chat text and in the notification body. Real server, real key container (test_look_outage.look); the
weather service and the provider are fake, and the name check is real."""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from assistant import briefing as briefing_mod, i18n
from assistant.briefing import MISSING_SHORT, PART
from assistant.netguard import NameUnresolved

sys.path.insert(0, str(Path(__file__).parent))
from test_look_outage import look  # noqa: E402


async def weather_down(*args, **kwargs):
    """The forecast service's name does not resolve (no network): every try fails."""
    raise NameUnresolved("the forecast service's name did not resolve")


# The card's day is the owner's zone's day (UTC when the profile has none), so these tests run at a fixed moment, never at the wall clock:
# "later today" made as now + 30 minutes fell on tomorrow from 23:30 to 24:00 UTC, the card was quiet and made no model call.
NOON_UTC = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc).timestamp()
MORNING_IN_SEOUL = datetime(2026, 12, 3, 23, 46, tzinfo=timezone.utc).timestamp()   # 08:46 on Dec 4 in Seoul


@pytest.fixture(params=[("noon-utc-empty-profile", NOON_UTC, None), ("2346-utc-empty-profile", MORNING_IN_SEOUL, None), ("0846-seoul", MORNING_IN_SEOUL, "Asia/Seoul")], ids=lambda w: w[0])
def when(request):
    return request.param


def one_event_today(lk, monkeypatch, when=("noon", NOON_UTC, None)):
    """One calendar event later today: the card is not quiet, so the model is asked for the day (a quiet card makes no model call).
    The briefing's clock is frozen at `when` (name, moment, owner's zone or None) and the event is five minutes after it, inside that day."""
    _, now, zone = when
    if zone:
        lk.store.set_profile(timezone=zone)
    monkeypatch.setattr(lk.app.state.briefing, "clock", lambda: now)

    async def calendar():
        return [{"id": "e1", "title": "Dentist", "start": now + 300, "where": ""}]
    monkeypatch.setattr(lk.app.state.briefing, "calendar", calendar)
    monkeypatch.setattr(briefing_mod, "WEATHER_RETRY_WAITS", (0, 0, 0))   # the retries wait 5 and 20 seconds in the real card: none here


def ko(key: str, **fields) -> str:
    return i18n.t(key, lang="ko", **fields)


async def test_a_briefing_made_while_nothing_could_be_reached_says_what_is_missing_and_why(tmp_path, monkeypatch, when):
    async with look(tmp_path, monkeypatch, weather_fetcher=weather_down) as lk:
        lk.dns["down"] = True   # the model's name does not resolve too: Kelo's notes on the day are missing as well
        monkeypatch.setattr(lk.app.state.briefing, "night", lambda now=None: None)   # "Get one now" is turned down at night: the test runs at any hour
        one_event_today(lk, monkeypatch, when)
        assert (await lk.c.post("/api/briefing/location", json={"lat": 37.5, "lon": 127.0, "name": "Seoul"})).status_code == 200
        r = await lk.c.post("/api/briefing/run")
        assert r.status_code == 200, r.text
        card = r.json()["card"]
        parts = f"{ko(PART['weather'])}, {ko(PART['notes'])}"
        notes = [c for c in card["connections"] if c["refs"] == []]
        assert len(notes) == 1 and ko(PART["weather"]) in notes[0]["text"] and ko(PART["notes"]) in notes[0]["text"], card["connections"]
        assert card["missing"] and {m["part"] for m in card["missing"]} == {"weather", "notes"}
        print("\n[card note]", notes[0]["text"])

        chat = (await lk.c.get("/api/messages")).json()
        assert any(notes[0]["text"] in m["content"] for m in chat), "the chat text has the same sentence"

        note = [n for n in lk.store._all("SELECT * FROM notifications ORDER BY id") if n["type"] == "briefing"]
        assert note and note[-1]["body"].endswith(ko(MISSING_SHORT, parts=parts)), [n["body"] for n in note]
        print("[briefing notification]", note[-1]["body"])


async def test_a_briefing_that_did_not_try_the_model_says_nothing_about_its_notes(tmp_path, monkeypatch):
    async with look(tmp_path, monkeypatch, weather_fetcher=weather_down, consent=False) as lk:   # the owner has not agreed to the AI service: no model call
        monkeypatch.setattr(lk.app.state.briefing, "night", lambda now=None: None)
        assert (await lk.c.post("/api/briefing/location", json={"lat": 37.5, "lon": 127.0, "name": "Seoul"})).status_code == 200
        card = (await lk.c.post("/api/briefing/run")).json()["card"]
        assert ko(PART["notes"]) not in " ".join(c["text"] for c in card["connections"])   # not tried is not missing
        assert {m["part"] for m in card.get("missing", [])} == {"weather"}

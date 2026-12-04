"""Tests for removing silent caps on phone data and phone calendar uploads."""

from __future__ import annotations

import asyncio
import json

import httpx

from assistant.phone_calendar import PhoneCalendars
from assistant.phone_data import KEEP_NOTIFICATION_DAYS, PhoneData
from assistant.store import Store


def test_phone_calendar_stores_4500_events():
    cals = PhoneCalendars(Store(":memory:"), clock=lambda: 1_700_000_000.0)
    events = [{"title": f"Event {i}", "start": 1_700_000_000.0 + i * 60, "end": 1_700_000_060.0 + i * 60} for i in range(4500)]
    res = cals.put("owner", {"device_name": "Pixel", "window_start": 1_700_000_000.0, "window_end": 1_705_000_000.0, "events": events})
    assert res["count"] == 4500
    assert cals.status("owner")["count"] == 4500


def test_phone_notifications_batch_of_700_and_3500_kept_within_retention():
    import time
    now = time.time()
    data = PhoneData(Store(":memory:"), clock=lambda: now)
    batch = [{"app": "Chat", "package": "com.chat", "title": f"Msg {i}", "text": f"Body {i}", "at": now - i} for i in range(700)]
    res = data.add_notes("1", {"device_name": "Pixel", "items": batch})
    assert res["added"] == 700
    assert res["count"] == 700

    # 3,500 notes within retention (KEEP_NOTIFICATION_DAYS) are all kept after prune
    more = [{"app": "Chat", "package": "com.chat", "title": f"More {i}", "text": f"Text {i}", "at": now - 1000 - i} for i in range(2800)]
    res2 = data.add_notes("1", {"device_name": "Pixel", "items": more})
    assert res2["added"] == 2800
    assert res2["count"] == 3500
    kept, _ = data.notes()
    assert len(kept) == 3500


def test_phone_health_accepts_over_400_days():
    from datetime import date, timedelta
    data = PhoneData(Store(":memory:"), clock=lambda: 1_700_000_000.0)
    base = date(2024, 1, 1)
    days = [{"day": (base + timedelta(days=i)).isoformat(), "steps": 5000 + i} for i in range(500)]
    res = data.put("1", "health", {"device_name": "Pixel", "types": ["steps"], "days": days})
    assert res["count"] == 500


async def test_2mb_notifications_and_big_calendar_accepted_with_token_and_refused_without_before_body(tmp_path):
    from test_devices import add_phone, bearer
    from test_phone_calendar import app_for
    from test_server import Running

    import time
    now = time.time()
    notes = [{"app": "Mail", "package": "com.mail", "title": f"T{i}", "text": "x" * 3200, "at": now - i} for i in range(650)]
    raw_notes = json.dumps({"device_name": "Pixel", "items": notes}).encode()
    assert len(raw_notes) > 2_000_000

    events = [{"title": f"E{i}", "notes": "n" * 600, "start": now + i * 60, "end": now + i * 60 + 30} for i in range(4500)]
    raw_cal = json.dumps({"device_name": "Pixel", "window_start": now, "window_end": now + 1000, "events": events}).encode()
    assert len(raw_cal) > 3_000_000

    async with Running(app_for(tmp_path)) as srv, httpx.AsyncClient(base_url=srv.url, timeout=120) as c:
        _, r = await add_phone(c, "Pixel")
        phone = {**bearer(r.json()["token"]), "content-type": "application/json"}

        got_notes = await c.post("/api/phone/notifications", content=raw_notes, headers=phone)
        assert got_notes.status_code == 200, got_notes.text[:200]
        assert got_notes.json()["added"] == 650

        got_cal = await c.put("/api/phone-calendar", content=raw_cal, headers=phone)
        assert got_cal.status_code == 200, got_cal.text[:200]
        assert got_cal.json()["count"] == 4500

        # dialer stays protected (tiny status body)
        big_dialer = json.dumps({"device_name": "d" * 12_000}).encode()
        assert (await c.put("/api/phone/dialer", content=big_dialer, headers=phone)).status_code == 413

        # without a valid token, a huge body is refused with 401 before it is read
        for method, path in ((b"POST", b"/api/phone/notifications"), (b"PUT", b"/api/phone/health"), (b"PUT", b"/api/phone-calendar")):
            for auth in (b"", b"Authorization: Bearer not-a-token\r\n"):
                reader, writer = await asyncio.open_connection("127.0.0.1", srv.port)
                try:
                    writer.write(method + b" " + path + b" HTTP/1.1\r\nHost: kelo\r\n" + auth +
                                 b"Content-Type: application/json\r\nContent-Length: " + str(1 << 30).encode() + b"\r\n\r\n")
                    writer.write(b'{"items": [' + b'{"title": "x"},' * 20000)
                    await writer.drain()
                    status = await asyncio.wait_for(reader.readline(), 15)
                    assert status.split(b" ")[1] == b"401", (path, auth, status)
                finally:
                    writer.close()


def test_phone_text_fields_and_exercise_list_kept_whole():
    # the server clipped notification, call and exercise text; the full text must arrive
    from assistant.phone_data import clean_call, clean_day, clean_note
    now = 1_700_000_000.0
    n = clean_note({"app": "A" * 200, "package": "p" * 300, "title": "T" * 400, "text": "X" * 3000, "at": now})
    assert (len(n["app"]), len(n["package"]), len(n["title"]), len(n["text"])) == (200, 300, 400, 3000)
    c = clean_call({"number": "0" * 80, "name": "N" * 200, "type": "incoming", "at": now})
    assert (len(c["number"]), len(c["name"])) == (80, 200)
    day = clean_day({"day": "2024-01-01", "exercise": [
        {"type": "t" * 60, "title": "x" * 150, "start": now + i * 60, "end": now + i * 60 + 30} for i in range(40)]})
    assert len(day["exercise"]) == 40
    assert (len(day["exercise"][0]["type"]), len(day["exercise"][0]["title"])) == (60, 150)

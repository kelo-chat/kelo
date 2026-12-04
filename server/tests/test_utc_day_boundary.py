"""A day is the owner's day: the old pass judges an event by the date in the owner's zone, whatever the UTC date is."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from test_briefing_outside_titles import _proactive_task_of, _done


def utc(h: int, m: int, day: int = 7) -> float:   # 2026-12-07 is a Monday
    return datetime(2026, 12, day, h, m, tzinfo=timezone.utc).timestamp()


@pytest.mark.parametrize("now", [utc(23, 30), utc(0, 30, 8)])
async def test_an_event_an_hour_ahead_is_today_for_a_seoul_owner_wherever_the_utc_date_is(tmp_path, now):
    """Asia/Seoul: 23:30 UTC is 08:30 KST and 00:30 UTC is 09:30 KST; an event an hour later is the same Seoul day, so the old pass
    (events after today) does not judge it and its label stays the plain one."""
    srv, c, tid, original, judge = await _proactive_task_of(tmp_path, "invitation", now=now)
    try:
        row = srv.server.config.app.state.proactive.store._all("SELECT title FROM tasks WHERE id = ?", (tid,))[0]
        assert row["title"] == "event"
    finally:
        await _done(srv, c)


async def test_a_utc_owner_at_23_30_utc_has_the_event_on_tomorrows_date_and_it_is_judged(tmp_path):
    """A UTC profile is unchanged: 23:30 UTC plus an hour is the next UTC day, so the old pass judges it (the scripted judge says trip)."""
    srv, c, tid, original, judge = await _proactive_task_of(tmp_path, "invitation", now=utc(23, 30), zone="UTC")
    try:
        row = srv.server.config.app.state.proactive.store._all("SELECT title FROM tasks WHERE id = ?", (tid,))[0]
        assert row["title"] == "trip"
    finally:
        await _done(srv, c)

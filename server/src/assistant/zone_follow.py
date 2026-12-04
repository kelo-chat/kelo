"""The owner's time zone follows the owner (owner 2026-12-02, item 44: "follow at once").

# source: owner 2026-12-02 item 44
When the same phone reports a zone different from its own previous snapshot (phone_calendar.PhoneCalendars.on_zone), the profile zone
follows it, as a chat message's zone always has. Only a change of a phone's OWN reported zone moves the profile; a phone that keeps
reporting the same zone never moves it back, so two phones in two zones never flip it. The owner is told once, through the notice path,
that the zone is now this and that briefings, notices and scheduled runs follow it. A schedule with no zone of its own follows the
profile zone, so its next run is moved to the same local hour (schedules.Schedules.rezone). What was allowed for a schedule belongs to
the schedule, not to a time, and is not touched.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from zoneinfo import ZoneInfo

from .i18n import N_, t

ZONE_NOW = N_("Your time zone is now {zone}. Briefings, notices and scheduled runs follow it.")


class ZoneFollow:
    def __init__(self, store: Any, schedules: Any, notify: Callable[..., Any]) -> None:
        self.store, self.schedules, self.notify = store, schedules, notify

    def moved(self, zone: str, *, notify: bool = True) -> bool:
        """Set the profile zone to `zone` (a valid zone name). True when it changed; the owner is told once, when `notify`."""
        try:
            ZoneInfo(zone)
        except Exception:  # noqa: BLE001 - an odd name never moves anything
            return False
        if zone == (self.store.profile().get("timezone") or ""):
            return False
        old = self.store.profile().get("timezone") or ""
        self.store.set_profile(timezone=zone)
        try:
            self.schedules.rezone()
        except Exception:
            self.store.set_profile(timezone=old)   # one step: the zone and the schedules move together, or neither does (a retry sees the change)
            raise
        if notify:
            said = t(ZONE_NOW, zone=zone)
            self.notify("proactive", said, said)   # the existing notice type for a line Kelo says on its own: every released app shows its body
        return True

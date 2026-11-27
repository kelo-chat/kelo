"""For tests about something else than the second reading of the amount (assistant/amount_reading.py): the second reading is scripted
to find the total the first reading stated, so a payment that a task's permission or an auto-pay rule covers still goes with no card.
Use it in a module with `from fixtures.second_reading import second_reading_agrees  # noqa: F401` (autouse)."""

from __future__ import annotations

import pytest

from assistant import amount_reading


@pytest.fixture(autouse=True)
def second_reading_agrees(monkeypatch):
    async def agrees(ask, page_text, order):
        return amount_reading.Reading(order.total_minor, order.currency)
    monkeypatch.setattr(amount_reading, "read", agrees)

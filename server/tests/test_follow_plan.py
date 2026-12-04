"""Tests for FollowPlan and Planner validation."""

from __future__ import annotations

import pytest

from dataclasses import replace

from assistant import i18n
from assistant.follow.checks import Reading, Source
from assistant.follow.items import UpcomingItem
from assistant.follow.plan import FollowPlan, Planner
from assistant.providers.types import Done, TextDelta


class FakeFlightSource(Source):
    kind = "flight_status"

    def __init__(self, is_available: bool = True):
        self._available = is_available

    def available(self) -> bool:
        return self._available

    def covers(self, refs: dict[str, str]) -> bool:
        return "flight" in refs

    async def read(self, refs: dict[str, str]) -> Reading:
        return Reading(fields={"gate": "A11", "status": "on_time"}, ok=True)


class FakePageSource(Source):
    kind = "page"

    def available(self) -> bool:
        return True

    def covers(self, refs: dict[str, str]) -> bool:
        return "url" in refs

    async def read(self, refs: dict[str, str]) -> Reading:
        return Reading(fields={"value": "open"}, ok=True)


def make_item(key: str = "cal:1", kind: str = "flight", starts_at: float = 1763500000.0) -> UpcomingItem:
    return UpcomingItem(
        key=key,
        kind=kind,
        title="Flight to Tokyo",
        starts_at=starts_at,
        ends_at=starts_at + 7200,
        place="Incheon",
        refs={"flight": "KE123", "date": "2026-11-20"},
        source="calendar",
    )


def test_planner_validate_unknown_kinds_dropped():
    sources = [FakeFlightSource(is_available=True)]
    planner = Planner(sources=sources)
    item = make_item()

    raw_plan = {
        "checks": [
            {"kind": "flight_status", "refs": {"flight": "KE123"}, "every_minutes": 10},
            {"kind": "weather", "refs": {"lat": "37.5"}, "every_minutes": 30},
            {"kind": "train_status", "refs": {"train": "KTX101"}, "every_minutes": 15},
        ],
        "prep": [],
    }

    plan = planner.validate(raw_plan, item)
    assert len(plan.checks) == 1
    assert plan.checks[0]["kind"] == "flight_status"


def test_planner_validate_intervals_clamped():
    sources = [FakeFlightSource(is_available=True)]
    planner = Planner(sources=sources)
    item = make_item()

    raw_plan = {
        "checks": [
            {"kind": "flight_status", "refs": {"flight": "KE123"}, "every_minutes": 2},
        ],
        "prep": [],
    }

    plan = planner.validate(raw_plan, item)
    assert len(plan.checks) == 1
    assert plan.checks[0]["every_minutes"] == 5  # clamped to MIN_EVERY = 5


def test_planner_validate_window_clamped_to_3_days():
    sources = [FakeFlightSource(is_available=True), FakePageSource()]
    planner = Planner(sources=sources)
    item = make_item()
    item = replace(item, refs={**item.refs, "url": "https://example.test/page"})   # a page check is kept only for the item's own page address

    # Window from -10 days to +1 day (span of 11 days)
    raw_plan = {
        "checks": [
            {
                "kind": "page",
                "refs": {"url": "https://example.test/page"},
                "from": "-10d",
                "until": "+1d",
                "every_minutes": 10,
            },
        ],
        "prep": [],
    }

    plan = planner.validate(raw_plan, item)
    assert len(plan.checks) == 1
    span = plan.checks[0]["window_end"] - plan.checks[0]["window_start"]
    assert span <= 3 * 86400  # at most 3 days


def test_a_flight_window_is_the_one_exception_to_the_clamp():
    sources = [FakeFlightSource(is_available=True)]
    planner = Planner(sources=sources)
    item = make_item()
    raw_plan = {
        "checks": [
            {
                "kind": "flight_status",
                "refs": {"flight": "KE123"},
                "from": "-10d",
                "until": "+1d",
                "every_minutes": 10,
            },
        ],
        "prep": [],
    }

    plan = planner.validate(raw_plan, item)
    assert len(plan.checks) == 1
    # a flight watch starts 3 days before departure and ends 30 minutes after the arrival (not the 3-day span of the clamp)
    assert plan.checks[0]["window_start"] == pytest.approx(item.starts_at - 3 * 86400)
    assert plan.checks[0]["window_end"] == pytest.approx((item.ends_at or item.starts_at + 7200) + 1800)


def test_planner_validate_max_checks_capped_at_6():
    sources = [FakeFlightSource(is_available=True)]
    planner = Planner(sources=sources)
    item = make_item()

    raw_plan = {
        "checks": [
            {"kind": "flight_status", "refs": {"flight": f"KE{i}"}, "every_minutes": 10}
            for i in range(10)
        ],
        "prep": [],
    }

    plan = planner.validate(raw_plan, item)
    assert len(plan.checks) == 6  # capped at MAX_CHECKS = 6


def test_planner_validate_nothing_to_do_kept():
    sources = [FakeFlightSource(is_available=True)]
    planner = Planner(sources=sources)
    item = make_item()

    raw_plan = {"checks": [], "prep": []}
    plan = planner.validate(raw_plan, item)
    assert plan.is_empty()
    assert plan.checks == []
    assert plan.prep == []


def test_no_key_drops_flight_check_page_check_still_works():
    # Flight source unavailable (no key), page source available
    flight_src = FakeFlightSource(is_available=False)
    page_src = FakePageSource()
    planner = Planner(sources=[flight_src, page_src])

    item = UpcomingItem(
        key="cal:2",
        kind="other",
        title="Event with page and flight",
        starts_at=1763500000.0,
        ends_at=None,
        place="",
        refs={"url": "https://example.com/status", "flight": "KE123"},
        source="calendar",
    )

    raw_plan = {
        "checks": [
            {"kind": "flight_status", "refs": {"flight": "KE123"}, "every_minutes": 10},
            {"kind": "page", "refs": {"url": "https://example.com/status"}, "every_minutes": 15},
        ],
        "prep": [],
    }

    plan = planner.validate(raw_plan, item)
    # Flight check dropped because FakeFlightSource is not available
    assert len(plan.checks) == 1
    assert plan.checks[0]["kind"] == "page"


@pytest.mark.asyncio
async def test_planner_model_call():
    sources = [FakeFlightSource(is_available=True)]

    async def fake_stream(_provider, _req, **_kw):
        json_output = (
            '{"checks": [{"kind": "flight_status", "refs": {"flight": "KE123"}, "every_minutes": 10}], '
            '"tell": {"on_change": true}}'
        )
        yield TextDelta(text="```json\n" + json_output + "\n```")

    planner = Planner(
        stream_fn=fake_stream,
        model=lambda: ("openai", "gpt-4o-mini"),
        sources=sources,
    )

    item = make_item()
    plan = await planner.plan(item)
    assert len(plan.checks) == 1
    assert plan.checks[0]["kind"] == "flight_status"
    assert plan.prep == []   # a model preparation is never kept to run (follow-through does not act)


def test_plan_is_empty_false_when_tell_lead_has_offsets():
    # Empty checks and prep, but tell.lead has offsets -> not empty
    p1 = FollowPlan(checks=[], prep=[], tell={"lead": ["-1d", "-3h"], "on_change": True})
    assert not p1.is_empty()

    # Empty tell or no lead -> empty
    p2 = FollowPlan(checks=[], prep=[], tell={"on_change": True})
    assert p2.is_empty()

    p3 = FollowPlan(checks=[], prep=[], tell={"lead": []})
    assert p3.is_empty()




KINDS = ["flight", "train", "stay", "dining", "appointment", "parcel", "trip", "deadline", "other"]


def answering(answers: list, calls: list):
    """A stream fake: call n yields answers[n] (a list of events); every call is recorded."""
    async def fake_stream(_provider, req, **_kw):
        calls.append(req)
        for ev in answers[min(len(calls), len(answers)) - 1]:
            yield ev

    return fake_stream


CUT = [TextDelta(text='{"checks": [], "tell": {"lead": ["-1d"'), Done(finish_reason="length")]
WHOLE_NOTHING = [TextDelta(text='{"checks": [], "tell": {"lead": ["-3h"], "on_change": true}}'), Done(finish_reason="stop")]


@pytest.mark.asyncio
async def test_the_fallback_plan_tells_only_the_event_at_the_owners_lead_times():
    planner = Planner(model=lambda: None, sources=[FakeFlightSource()], lead_days=lambda: [7, 1])
    for kind in KINDS:
        for source in ("calendar", "mail", "chat"):
            item = replace(make_item(kind=kind), source=source, refs={})
            plan = await planner.plan(item)
            assert plan.checks == [] and plan.prep == []
            assert plan.tell == {"lead": ["-7d", "-1d"]}, (kind, source)
    empty = Planner(model=lambda: None, sources=[], lead_days=lambda: [])
    assert (await empty.plan(make_item())).is_empty()


def test_the_scripted_check_in_is_gone(monkeypatch):
    import assistant.follow.plan as plan_module
    assert not hasattr(Planner, "_scripted_plan")
    assert not hasattr(plan_module, "PREP_KINDS")
    planner = Planner(sources=[FakeFlightSource()], lead_days=lambda: [7, 1])
    monkeypatch.setattr(i18n, "_fallback", [lambda: "ko"], raising=False)
    prompt = planner._build_prompt(make_item(), "")
    assert "check_in" not in prompt and "check-in" not in prompt.lower()
    assert "7, 1" in prompt
    assert "Korean" in prompt


@pytest.mark.asyncio
async def test_a_cut_answer_is_asked_once_more_then_gets_the_bare_plan():
    calls: list = []
    planner = Planner(stream_fn=answering([CUT], calls), model=lambda: ("agy", "m"), sources=[FakeFlightSource()], lead_days=lambda: [7, 1])
    plan = await planner.plan(make_item())
    assert len(calls) == 2
    assert plan.tell == {"lead": ["-7d", "-1d"]} and plan.prep == [] and plan.checks == []


@pytest.mark.asyncio
async def test_a_cut_answer_then_a_whole_one_uses_the_whole_one():
    calls: list = []
    planner = Planner(stream_fn=answering([CUT, WHOLE_NOTHING], calls), model=lambda: ("agy", "m"), sources=[], lead_days=lambda: [7, 1])
    plan = await planner.plan(make_item())
    assert len(calls) == 2
    assert plan.tell["lead"] == ["-3h"]


@pytest.mark.asyncio
async def test_an_answer_without_json_is_asked_once_more_then_bare():
    calls: list = []
    prose = [TextDelta(text="The flight is on time."), Done(finish_reason="stop")]
    planner = Planner(stream_fn=answering([prose], calls), model=lambda: ("agy", "m"), sources=[], lead_days=lambda: [1])
    plan = await planner.plan(make_item())
    assert len(calls) == 2
    assert plan.tell == {"lead": ["-1d"]}


@pytest.mark.asyncio
async def test_an_empty_json_object_is_still_nothing_to_do():
    calls: list = []
    planner = Planner(stream_fn=answering([[TextDelta(text="{}"), Done(finish_reason="stop")]], calls), model=lambda: ("agy", "m"),
                      sources=[], lead_days=lambda: [7, 1])
    plan = await planner.plan(make_item())
    assert plan.is_empty() and plan.checks == [] and plan.prep == []
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_a_failed_model_call_gets_the_bare_plan():
    calls: list = []

    async def boom(_provider, req, **_kw):
        calls.append(req)
        raise RuntimeError("provider down")
        yield  # pragma: no cover

    planner = Planner(stream_fn=boom, model=lambda: ("agy", "m"), sources=[], lead_days=lambda: [1])
    plan = await planner.plan(make_item())
    assert len(calls) == 1
    assert plan.tell == {"lead": ["-1d"]}


@pytest.mark.asyncio
async def test_the_plan_request_carries_no_output_cap():
    calls: list = []
    planner = Planner(stream_fn=answering([WHOLE_NOTHING], calls), model=lambda: ("agy", "m"), sources=[], lead_days=lambda: [])
    await planner.plan(make_item())
    assert calls[0].max_tokens is None


@pytest.mark.asyncio
async def test_reasoning_that_shares_the_output_cap_no_longer_cuts_the_plan():
    REASONING = 700   # test data: hidden reasoning spent before the answer, as the vendor describes it

    answer = '{"checks": [], "tell": {"lead": ["-1d", "-3h"], "on_change": true, "recommend": "R"}}'

    async def reasoning_model(_provider, req, **_kw):
        if req.max_tokens is not None and req.max_tokens < REASONING + len(answer) // 4:
            yield Done(finish_reason="length")
            return
        yield TextDelta(text=answer)
        yield Done(finish_reason="stop")

    item = replace(make_item(kind="other"), refs={})
    plan = await Planner(stream_fn=reasoning_model, model=lambda: ("agy", "m"), sources=[], lead_days=lambda: [7, 1]).plan(item)
    assert plan.tell["lead"] == ["-1d", "-3h"]
    assert plan.tell.get("recommend") == "R"


@pytest.mark.asyncio
async def test_a_model_preparation_is_never_kept_to_run():
    planner = Planner(sources=[], lead_days=lambda: [])
    plan = planner.validate({"prep": [{"what": "online check-in", "when": "-24h", "kind": "check_in", "needs": ["browser"]}],
                             "tell": {"lead": ["-1d"]}}, make_item())
    assert plan.prep == []
    assert plan.tell["lead"] == ["-1d"]


def test_the_recommendation_is_kept_as_words_only():
    planner = Planner(sources=[])
    assert planner.validate({"tell": {"recommend": "  R  "}}, make_item()).tell["recommend"] == "R"
    assert "recommend" not in planner.validate({"tell": {"recommend": ["x"]}}, make_item()).tell
    assert "recommend" not in planner.validate({"tell": {"recommend": ""}}, make_item()).tell


# ---- revision 2, point 1: the stored lead grammar and its bound
@pytest.mark.asyncio
async def test_a_lead_is_kept_only_when_well_formed_and_before_the_event():
    planner = Planner(sources=[], lead_days=lambda: [7, 1])
    tell = {"lead": [{"a": 1}, -3600, None, "+1d", "-0h", "soon", "-3x", "-90", "-1d", "-3h"]}
    assert planner.validate({"tell": tell}, make_item()).tell["lead"] == ["-1d", "-3h"]


def test_one_lead_per_moment():
    planner = Planner(sources=[], lead_days=lambda: [7, 1])
    assert planner.validate({"tell": {"lead": ["-1d", "-24h", "-1440m", "-86400s"]}}, make_item()).tell["lead"] == ["-1d"]


def test_a_bare_lead_string_is_one_lead():
    planner = Planner(sources=[], lead_days=lambda: [7, 1])
    plan = planner.validate({"tell": {"lead": "-1d"}}, make_item())
    assert plan.tell["lead"] == ["-1d"]
    assert not plan.is_empty()


def test_leads_are_bounded_by_the_owners_lead_times_plus_one():
    planner = Planner(sources=[], lead_days=lambda: [7, 1])
    plan = planner.validate({"tell": {"lead": [f"-{n}m" for n in range(1, 400)] + ["-7d", "-1d"]}}, make_item())
    assert len(plan.tell["lead"]) == 3
    assert "-7d" in plan.tell["lead"] and "-1d" in plan.tell["lead"] and "-1m" in plan.tell["lead"]
    none_owner = Planner(sources=[], lead_days=lambda: [])
    assert none_owner.validate({"tell": {"lead": ["-3h", "-1h"]}}, make_item()).tell["lead"] == ["-3h"]


def test_a_lead_farther_than_the_farthest_owner_lead_is_dropped():
    planner = Planner(sources=[], lead_days=lambda: [7, 1])
    assert planner.validate({"tell": {"lead": ["-15d", "-14d"]}}, make_item()).tell["lead"] == ["-14d"]
    assert "lead" not in planner.validate({"tell": {"lead": ["-9999d"]}}, make_item()).tell


def test_runner_state_from_the_model_is_not_kept():
    planner = Planner(sources=[], lead_days=lambda: [7, 1])
    tell = {"lead": ["-1d"], "reminded": ["-1d"], "recommended": True, "x": 1}
    assert planner.validate({"tell": tell}, make_item()).tell == {"lead": ["-1d"]}


def test_plan_leads_reads_any_stored_value_safely():
    from assistant.follow.plan import plan_leads
    assert plan_leads("-1d") == [("-1d", -86400)]
    assert plan_leads([{"a": 1}, "-24h", "-1d"]) == [("-24h", -86400)]
    assert plan_leads(None) == plan_leads(5) == plan_leads({"a": 1}) == []


# ---- revision 2, point 2: a time limit around each attempt
@pytest.mark.asyncio
async def test_a_plan_attempt_that_hangs_gets_the_bare_plan(monkeypatch):
    import asyncio
    import assistant.follow.plan as plan_module
    monkeypatch.setattr(plan_module, "ATTEMPT_SECONDS", 0.05)
    calls: list = []

    async def hang(_provider, req, **_kw):
        calls.append(req)
        await asyncio.sleep(30)
        yield TextDelta(text="{}")

    planner = Planner(stream_fn=hang, model=lambda: ("agy", "m"), sources=[], lead_days=lambda: [7, 1])
    plan = await asyncio.wait_for(planner.plan(make_item()), 2)
    assert plan.tell == {"lead": ["-7d", "-1d"]}
    assert len(calls) == 1


def test_the_plan_attempt_limit_is_the_json_request_limit():
    import assistant.follow.plan as plan_module
    from assistant import model_json
    assert plan_module.ATTEMPT_SECONDS == model_json.TIMEOUT == 40.0

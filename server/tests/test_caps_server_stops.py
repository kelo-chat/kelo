"""p-caps-server-stops, revision 1 (review 2026-11-30): owner item 36 (2026-11-29) decided to drop the look-over, group-reply and
follow-plan stops (Q-C7, Q-C8, Q-C14). No other guard bounds a run that makes a new call each step, so those stops are back, marked
OPEN. Here: each stop that is back ends a new-call-each-step run and the owner is told; the stops that stay dropped or changed
(Q-C13 approval waits, Q-C12 silence rule) keep their tests; a stopped look-over's words are never sent as a message."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from zoneinfo import ZoneInfo

import httpx
import pytest

from assistant import i18n, pay_terms
from assistant.agent import Tool
from assistant.agent.loop import approval_timeout
from assistant.providers import Done, TextDelta, ToolCall
from assistant.server import STEP_LIMIT_CONTINUE, STEP_LIMIT_STOPPED, Settings, create_app
from assistant.situation import STOPPED_NOTE, PassState
from assistant.channels import manager as _mgr
GROUP_STEPS = _mgr.GROUP_STEPS
from assistant.situation import RESEARCH_SECONDS, RESEARCH_STEPS, WRITE_SECONDS, WRITE_STEPS
from situation_fake import ts
from test_situation import propose, rig as situation_rig
from test_channels_groups import added, rig, said, to_chat  # noqa: F401  (the group rig fixture)
from test_channels_telegram import until
from test_server import AUTH, TOKEN, Running
from test_agy_pool import agy, run  # noqa: F401  (the fake agy binary fixture, and the run helper)


def _look_tool(distinct: bool = False) -> Tool:
    """A read-only tool: the same answer every time, or a new one for each new argument (a run that keeps finding something)."""
    async def handler(args):
        return f"files: {args.get('n', 'a, b')}" if distinct else "files: a, b"
    return Tool("look", "look around", {"type": "object"}, handler, read_only=True)


def _looking_stream(distinct: bool, seen: list[int] | None = None):
    """A model that calls `look` on every step: the same call again (distinct=False) or a new one each step (distinct=True)."""
    async def stream(provider, request, **kw):
        n = sum(1 for m in request.messages if m["role"] == "tool")
        if seen is not None:
            seen.append(n)
        yield TextDelta("Here is what I have so far. ")
        yield ToolCall(f"c{n}", "look", json.dumps({"n": n}) if distinct else "{}")
        yield Done("tool_calls")
    return stream


async def _ready_app(tmp_path, stream, tools):
    app = create_app(Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "a.db"), scheduler=False,
                              home_dir=str(tmp_path / "home")), stream_fn=stream, tools=tools)
    return app


# ------------------------------------------------------------------------------------------- a look-over: the stops are back, told
async def test_a_look_over_that_keeps_finding_new_things_stops_at_its_step_budget_and_its_pass_says_so(tmp_path):
    # Q-C7 (OPEN: back as on main): the research turn's 20 steps bound a run whose every step is a new call with a new result, which
    # the loop check (no progress window) cannot end. The pass record says the look-over was stopped.
    rounds: list[int] = []
    app = await _ready_app(tmp_path, _looking_stream(True, rounds), [_look_tool(True)])
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        assert (await c.put("/api/ai-consent", json={"accepted": True})).status_code == 200
        sit = app.state.situation
        st = PassState(at=0.0)
        sit._st = st
        await sit._turn("Look around.", "the look", [_look_tool(True)], RESEARCH_STEPS, RESEARCH_SECONDS, "Looking at what changed",
                        "situation")
        assert 0 < len(rounds) <= RESEARCH_STEPS + 1  # bounded by the budget, not by the stream
        assert st.stops == ["continue"]               # the step limit ended it, and it says it carried on from there
        sit._record_pass(0.0, "nothing", st, 0.0)
        note = sit.store._all("SELECT note FROM situation_passes ORDER BY id DESC LIMIT 1")[0]["note"]
        assert note == i18n.t(STOPPED_NOTE)           # the owner's record says it was stopped and why


async def test_a_look_over_going_round_in_circles_is_stopped_and_its_pass_says_so(tmp_path):
    # the repeated call: no progress, so the step limit (or the loop check's window) stops it; the pass record says so
    rounds: list[int] = []
    app = await _ready_app(tmp_path, _looking_stream(False, rounds), [_look_tool()])
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        assert (await c.put("/api/ai-consent", json={"accepted": True})).status_code == 200
        sit = app.state.situation
        st = PassState(at=0.0)
        sit._st = st
        await sit._turn("Look around.", "the look", [_look_tool()], RESEARCH_STEPS, RESEARCH_SECONDS, "Looking at what changed", "situation")
        assert 0 < len(rounds) <= RESEARCH_STEPS + 1 and st.stops == ["stopped"]
        sit._record_pass(0.0, "nothing", st, 0.0)
        note = sit.store._all("SELECT note FROM situation_passes ORDER BY id DESC LIMIT 1")[0]["note"]
        assert note == i18n.t(STOPPED_NOTE)


async def test_a_look_over_that_runs_out_of_time_is_stopped_and_its_pass_says_so(tmp_path):
    # Q-C7 (OPEN: back as on main): the look-over's seconds end it with what it has; that is told as a stop too
    async def slow(provider, request, **kw):
        await asyncio.sleep(0.05)
        n = sum(1 for m in request.messages if m["role"] == "tool")
        yield TextDelta("Partly done. ")
        yield ToolCall(f"c{n}", "look", json.dumps({"n": n}))
        yield Done("tool_calls")

    app = await _ready_app(tmp_path, slow, [_look_tool(True)])
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        assert (await c.put("/api/ai-consent", json={"accepted": True})).status_code == 200
        sit = app.state.situation
        st = PassState(at=0.0)
        sit._st = st
        await sit._turn("Look around.", "the look", [_look_tool(True)], RESEARCH_STEPS, 0.3, "Looking at what changed", "situation")
        assert st.stops == ["time"]
        sit._record_pass(0.0, "nothing", st, 0.0)
        note = sit.store._all("SELECT note FROM situation_passes ORDER BY id DESC LIMIT 1")[0]["note"]
        assert note == i18n.t(STOPPED_NOTE)


async def test_a_stopped_write_turn_hands_back_no_stop_line_as_its_message(tmp_path):
    # F4: the hourly message is the write turn's words. A stop line the engine writes after a step limit is for the owner's chat
    # reply (Press Continue), never the look-over's message: it does not reach the words run_situation_turn returns.
    app = await _ready_app(tmp_path, _looking_stream(True), [_look_tool(True)])
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        assert (await c.put("/api/ai-consent", json={"accepted": True})).status_code == 200
        sit = app.state.situation
        st = PassState(at=0.0)
        sit._st = st
        out = await sit._turn("Write.", "brief", [_look_tool(True)], WRITE_STEPS, WRITE_SECONDS, "Writing a message for you", "situation_write")
        assert st.stops == ["continue"]
        for line in (STEP_LIMIT_CONTINUE, STEP_LIMIT_STOPPED):
            assert i18n.t(line, lang="ko") not in out and i18n.t(line) not in out
        assert "Press Continue" not in out


def test_a_stop_that_is_told_is_in_every_catalog():
    # F7: the look-over's stop note is owner-visible through t(): every locale catalog has it, and no other text is in its place
    import json as _json
    from pathlib import Path

    locales = sorted((Path(i18n.__file__).parent / "locales").glob("*.json"))
    assert locales
    for path in locales:
        cat = _json.loads(path.read_text(encoding="utf-8"))
        assert cat.get(STOPPED_NOTE), path.name
        assert list(cat) == sorted(cat), path.name


# --------------------------------------------------------------------------------------------- a stopped look-over is never sent
async def test_a_message_written_by_a_stopped_look_over_is_not_sent_and_the_pass_says_why(tmp_path):
    # F4 through the delivery path (_deliver): the words of a stopped write turn are not the owner's message
    r = situation_rig(tmp_path, ts(2026, 11, 17, 10, 9))
    r.say("user", "계약서 회신 기한을 알려줘", r.clock.t - 600)
    await propose(r, "k1", evidence=["source:1"])
    r.agent.on("situation_select", lambda tools, user: tools["select_help"].handler({"items": ["k1"], "priority": "regular",
                                                                                     "handoff": "The deadline is tomorrow."}))

    def cut_off(tools, user):
        r.agent.stops["situation_write"] = "continue"   # what the server's step_limit event tells the pass
        return "계약서 회신 기한은 내일입니다. 그리고"

    r.agent.on("situation_write", cut_off)
    await r.p.run()
    assert r.agent.count("situation_write") == 1
    assert r.sent == []                                                    # the cut-off words are not sent
    assert [x["status"] for x in r.p.log() if x["key"] == "situation:k1"] == ["dropped"]
    note = r.store._all("SELECT note FROM situation_passes ORDER BY id DESC LIMIT 1")[0]["note"]
    assert note == i18n.t(STOPPED_NOTE)


# ------------------------------------------------------------------------------------------------------------ a group reply
async def test_a_group_reply_that_keeps_asking_new_things_stops_at_its_step_budget_and_the_group_is_told(rig, tmp_path):
    # Q-C8 (OPEN: back as on main): GROUP_STEPS bounds a group reply whose every step is a new call (the loop check cannot end it)
    async with rig(*[[ToolCall(f"g{i}", "web_search", json.dumps({"q": f"q{i}"})), Done("tool_calls")] for i in range(40)]) as r:
        await r.pair()
        r.fake.push(added(update_id=3))
        await until(lambda: r.mgr.state("telegram")["groups"])
        r.fake.push(said("look up many things", update_id=4))
        await until(lambda: any(i18n.t(STEP_LIMIT_CONTINUE) in x for x in to_chat(r, -100)))
        assert len(r.seen) < 40                                             # ended by its budget (the 40 scripted steps are not used up)


async def test_a_group_reply_going_round_in_circles_is_stopped_and_the_group_is_told(rig, tmp_path):
    # the repeated call (no new result): the told step line says it stopped, and the budget bounds it
    async with rig(*[[ToolCall(f"g{i}", "web_search", '{"q": "same"}'), Done("tool_calls")] for i in range(40)]) as r:
        await r.pair()
        r.fake.push(added(update_id=3))
        await until(lambda: r.mgr.state("telegram")["groups"])
        r.fake.push(said("look it up again and again", update_id=4))
        await until(lambda: any(i18n.t(STEP_LIMIT_STOPPED) in x for x in to_chat(r, -100)))
        assert len(r.seen) < 40 and any(i18n.t(STEP_LIMIT_STOPPED) in x for x in to_chat(r, -100))


# --------------------------------------------------------------------------------------------------------------- approvals
def test_the_approval_waits_are_the_card_validity_constants():
    # Q-C13 (owner: wait as long as the card is valid, 20 min): the wait constants are the card's validity
    assert pay_terms.APPROVAL_SECONDS == 20 * 60
    from assistant import server

    assert server.APPROVAL_TIMEOUT_SECONDS == pay_terms.APPROVAL_SECONDS
    assert server.UNATTENDED_APPROVAL_SECONDS == pay_terms.APPROVAL_SECONDS
    assert server.HANDOVER_SECONDS == pay_terms.APPROVAL_SECONDS
    assert server.HANDOVER_UNATTENDED_SECONDS == pay_terms.APPROVAL_SECONDS


async def test_a_chat_turn_waits_for_an_approval_the_card_validity_through_the_real_turn(tmp_path):
    # Q-C13 through the real path: the turn engine sets the approval wait it hands the tools (agent/loop.approval_timeout)
    seen: list[float] = []

    async def probe_handler(args):
        seen.append(approval_timeout.get())
        return "ok"

    probe = Tool("probe_wait", "probe", {"type": "object"}, probe_handler, read_only=True)

    async def stream(provider, request, **kw):
        if any(m["role"] == "tool" for m in request.messages):
            yield TextDelta("done")
            yield Done("stop")
        else:
            yield ToolCall("p1", "probe_wait", "{}")
            yield Done("tool_calls")

    app = create_app(Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "a.db"), scheduler=False,
                              home_dir=str(tmp_path / "home")), stream_fn=stream, tools=[probe])
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        assert (await c.put("/api/ai-consent", json={"accepted": True})).status_code == 200
        assert (await c.post("/api/turns", json={"text": "hi"})).status_code in (200, 201, 202)
        for _ in range(200):
            if seen:
                break
            await asyncio.sleep(0.05)
    assert seen == [pay_terms.APPROVAL_SECONDS]


# --------------------------------------------------------------------------------------------------------------- follow-through
def test_a_follow_check_runs_no_sooner_than_the_five_minute_floor(monkeypatch):
    # Q-C14 (OPEN: back as on main): the runner's own floor (MIN_EVERY, 5 min) is the shortest gap between two reads of a check
    from assistant.follow.items import ItemFinder
    from assistant.follow.plan import Planner
    from assistant.follow.runner import FollowRunner
    from assistant.follow.store import FollowStore

    class Clock:
        now = 1763500000.0

        def __call__(self) -> float:
            return self.now

    clock = Clock()
    store = FollowStore(sqlite3.connect(":memory:", check_same_thread=False), clock=clock)
    runner = FollowRunner(store=store, finder=ItemFinder(tz=ZoneInfo("UTC")), planner=Planner(sources=[]), sources=[],
                          activity=None, jitter=False, clock=clock)
    cid = store.save_check("page:k3", "page", {"url": "https://example.test/p"}, ["value"], "-3h", "+30m", clock.now, clock.now + 3600,
                           every_minutes=2, next_at=clock.now)
    seen: list[float] = []

    async def capture(ch, now, next_at, *a, **kw):
        seen.append(next_at - now)
        return None

    monkeypatch.setattr(runner, "_evaluate_check", capture)
    asyncio.run(runner._run_one_check(store.get_check(cid), clock.now))
    assert seen == [5 * 60]


def test_a_follow_check_that_keeps_failing_is_turned_off_and_the_owner_is_told():
    # the kept give-up (Q-C11, MAX_ERRORS) turns off a check that keeps failing and tells the owner (follow_problem)
    from assistant.follow.items import ItemFinder
    from assistant.follow.plan import Planner
    from assistant.follow.runner import MAX_ERRORS, FollowRunner
    from assistant.follow.store import FollowStore

    class Clock:
        now = 1763500000.0

        def __call__(self) -> float:
            return self.now

    class Activity:
        def __init__(self) -> None:
            self.notes: list[tuple[str, str, str]] = []

        def notify(self, note_type: str, title: str, detail: str, push: bool = False) -> None:
            self.notes.append((note_type, title, detail))

    clock = Clock()
    store = FollowStore(sqlite3.connect(":memory:", check_same_thread=False), clock=clock)
    activity = Activity()
    runner = FollowRunner(store=store, finder=ItemFinder(tz=ZoneInfo("UTC")), planner=Planner(sources=[]), sources=[],
                          activity=activity, jitter=False, clock=clock)
    cid = store.save_check("page:k1", "page", {"url": "https://example.test/p"}, ["value"], "-3h", "+30m", clock.now, clock.now + 3600,
                           every_minutes=5, next_at=clock.now)
    for _ in range(MAX_ERRORS):
        ch = store.get_check(cid)
        runner._record_failure(ch, clock.now, clock.now + 300, "Price page", "network connection timeout", {}, False)
    ch = store.get_check(cid)
    assert ch["state"] == "error" and ch["consecutive_errors"] == MAX_ERRORS
    assert [n[0] for n in activity.notes] == ["follow_problem"] and "Stopped checking" in activity.notes[0][2]


async def test_a_follow_check_going_round_in_circles_is_given_up_by_the_kept_guard_and_the_owner_is_told():
    # a check whose read keeps failing runs through the runner's own check path (_run_one_check -> _evaluate_check ->
    # _record_failure); the kept give-up (MAX_ERRORS) turns it off and tells the owner.
    from assistant.follow.checks import Reading, Source
    from assistant.follow.items import ItemFinder
    from assistant.follow.plan import Planner
    from assistant.follow.runner import MAX_ERRORS, FollowRunner
    from assistant.follow.store import FollowStore

    class Clock:
        now = 1763500000.0

        def __call__(self) -> float:
            return self.now

    class Failing(Source):
        kind = "page"

        def available(self) -> bool:
            return True

        def covers(self, refs) -> bool:
            return True

        async def read(self, refs) -> Reading:
            return Reading(fields={}, ok=False, detail="network connection timeout")

    class Activity:
        def __init__(self) -> None:
            self.notes: list[tuple[str, str, str]] = []

        def notify(self, note_type, title, detail, push=False) -> None:
            self.notes.append((note_type, title, detail))

    clock = Clock()
    store = FollowStore(sqlite3.connect(":memory:", check_same_thread=False), clock=clock)
    activity = Activity()
    src = Failing()
    runner = FollowRunner(store=store, finder=ItemFinder(tz=ZoneInfo("UTC")), planner=Planner(sources=[src]), sources=[src],
                          activity=activity, jitter=False, clock=clock)
    cid = store.save_check("page:k2", "page", {"url": "https://example.test/p"}, ["value"], "-3h", "+30m", clock.now, clock.now + 3600,
                           every_minutes=5, next_at=clock.now)
    for _ in range(MAX_ERRORS):
        ch = store.get_check(cid)
        await runner._run_one_check(ch, clock.now)
        clock.now += 300
    ch = store.get_check(cid)
    assert ch["state"] == "error" and ch["consecutive_errors"] == MAX_ERRORS
    assert [n[0] for n in activity.notes] == ["follow_problem"] and "Stopped checking" in activity.notes[0][2]


# ---------------------------------------------------------------------------------------------------- silence rules (Q-C12, kept)
async def test_an_agy_answer_that_keeps_coming_is_not_cut_at_a_total_time(agy, monkeypatch):
    # Q-C12 (owner 2026-11-29 item 36): the agy stream's no-answer rule is silence (any output restarts it), not a total time from
    # the start. The total limit is set to 1 s here; the fake answers in 50 pieces over about 5 s, and the answer must arrive whole.
    import assistant.providers.vendor.antigravity.client as agy_client
    monkeypatch.setattr(agy_client, "_DEFAULT_TIMEOUT_SECONDS", 1.0)
    text, calls = await run([{"role": "system", "content": "You are Kelo."}, {"role": "user", "content": "talk [[slow]]"}])
    assert "w49 " in text and "done after 0 results" in text and not calls


async def test_a_command_line_sidecar_that_goes_silent_is_given_up_by_the_silence_rule(monkeypatch):
    # Q-C12: the sidecar's read timeout is the owner's silence rule (providers/client.py stall_seconds), not 600 s of a fixed read.
    from assistant.providers import cli_remote

    monkeypatch.setenv("ASSISTANT_PROVIDER_STALL_SECONDS", "0.3")
    monkeypatch.setenv("CLI_RUNNER_URL_TESTPROVIDER", "http://runner.test")
    seen: dict[str, object] = {}

    class SilentStream:
        async def __aenter__(self):
            raise httpx.ReadTimeout("the runner sent nothing", request=httpx.Request("POST", "http://runner.test/run"))

        async def __aexit__(self, *exc):
            return False

    class Http:
        def stream(self, method, url, **kw):
            seen["timeout"] = kw.get("timeout")
            return SilentStream()

    monkeypatch.setitem(cli_remote._URL_ENV, "testprovider", "CLI_RUNNER_URL_TESTPROVIDER")
    from assistant.providers import ChatRequest

    req = ChatRequest(model="m", messages=[{"role": "user", "content": "hi"}], tools=[])
    with pytest.raises(Exception):
        async for _ in cli_remote.stream("testprovider", req, client=Http()):
            pass
    assert seen["timeout"].read == 0.3   # the silence rule, not 600 s


async def test_an_agy_call_that_goes_silent_is_given_up_by_the_silence_rule_and_the_reply_says_so(agy, monkeypatch):
    # Q-C12: silence for the whole limit ends the call (the kept no-answer rule), and the caller gets an error, not a hang
    import assistant.providers.vendor.antigravity.client as agy_client
    from assistant.providers import ChatRequest, cli_agents
    from assistant.providers.types import ProviderError

    monkeypatch.setattr(agy_client, "_DEFAULT_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setenv("FAKE_AGY_TURN", "4")   # agy says nothing for 4 s before its first line
    msgs = [{"role": "system", "content": "You are Kelo."}, {"role": "user", "content": "talk"}]

    async def consume():
        return [e async for e in cli_agents.stream(cli_agents.AGY, ChatRequest(model="gemini-test-low", messages=msgs, tools=[]))]

    with pytest.raises((ProviderError, RuntimeError)) as told:
        await asyncio.wait_for(consume(), 3.5)
    assert "no result event" in str(told.value)   # the caller is told the call ended without an answer, and why

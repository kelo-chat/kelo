"""p-step-reason-record, Revision 1 (Kelo Bot review): M1 reason rows do not count against the forget cap, M2 a password restated in the
reasoning is masked in the stored row and in the events API, M3 the forget plan shows a fixed label for a reason row, never its text;
plus the should-fix cases (every reader of the turn events, the display match, the released-app contract with a reasoning event)."""

import json

import httpx
import pytest

from assistant.providers import reasoning_ask
from assistant.server import Settings, create_app
from assistant.store import Store
from assistant.turn_log import TurnLog

from test_forget import SUBJECT, TERMS, judge_of, world
from test_memory_pass import say
from test_providers import client_for
from test_server import AUTH, TOKEN, Running, follow
from test_step_reason_record import block, delta, message, stop, stream_chat

PW = "Tr0ub4dor&3x"   # password-shaped: a letter and a digit or a symbol (secret_guard.password_shaped)


# ---- M1: the reason rows need no judging, so they do not count against MAX_CANDIDATES (400) --------------------------------------------
async def test_m1_401_reason_rows_with_the_owners_word_do_not_block_the_forget_and_are_deleted(tmp_path):
    store, home, sched, forget = world(tmp_path, judge_of())
    TurnLog(store)
    say(store, 100.0, "user", "My sister has a lawsuit against the landlord, please remember it")
    for i in range(401):
        store._run("INSERT INTO turn_events(turn_id, seq, ev) VALUES ('t1', ?, ?)",
                   (i, json.dumps({"type": "reasoning", "text": f"step {i}: the lawsuit paperwork"})))
    got = await forget.plan(SUBJECT, TERMS)
    assert got["counts"].get("history") == 401
    await forget.confirm(got["plan_id"])
    assert store._all("SELECT ev FROM turn_events") == []


# ---- M2: a password the model restates in its reasoning is masked in the stored row and in the events API ----------------------------
@pytest.mark.parametrize("phrase", [f"the login password is {PW}", f"password: {PW}"])
async def test_m2_a_password_restated_in_the_reasoning_is_masked_in_the_stored_row_and_the_events_api(tmp_path, phrase):
    reason = f"The owner asked me to log in. His {phrase}, so I will type it."
    handler_body = message(block(0, "thinking"), delta(0, {"type": "thinking_delta", "thinking": reason}), stop(0),
                           block(1, "text"), delta(1, {"type": "text_delta", "text": "Logged in."}), stop(1))

    def handler(request):
        return httpx.Response(200, content=handler_body)

    async def wire(provider, request, **kw):
        async for ev in stream_chat("anthropic", request, api_key="k", client=client_for(handler)):
            yield ev
    db = str(tmp_path / "s.db")
    app = create_app(Settings(token=TOKEN, provider="anthropic", model="m", cdp_host=None, db_path=db, home_dir=str(tmp_path / "h")),
                     tools=[], stream_fn=wire)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=60) as c:
        turn = (await c.post("/api/turns", json={"text": "log in for me"})).json()["id"]
        await follow(c, turn)
        api = (await c.get(f"/api/turns/{turn}")).json()["events"]
    stored = [json.loads(r["ev"]) for r in Store(db)._all("SELECT ev FROM turn_events", ())]
    rec_stored = [e["text"] for e in stored if e.get("type") == "reasoning"]
    rec_api = [e["text"] for e in api if e.get("type") == "reasoning"]
    assert len(rec_stored) == 1 and len(rec_api) == 1, (stored, api)
    for text in (*rec_stored, *rec_api):
        assert PW not in text and "[hidden]" in text, text
    assert PW not in json.dumps(stored) and PW not in json.dumps(api)


# ---- M3: the plan list shows a fixed label for a reason row, never its text -----------------------------------------------------------
async def test_m3_the_plan_shows_a_fixed_label_for_a_reason_row_and_never_its_text(tmp_path):
    store, home, sched, forget = world(tmp_path, judge_of())
    TurnLog(store)
    secret_text = "The sister's lawsuit is why the page matters"
    store._run("INSERT INTO turn_events(turn_id, seq, ev) VALUES ('t1', 0, ?)", (json.dumps({"type": "reasoning", "text": secret_text}),))
    got = await forget.plan(SUBJECT, TERMS)
    plan = forget.get_plan(got["plan_id"])
    rows = [i for i in plan["items"] if i["ref"].startswith("turn_events:")]
    assert len(rows) == 1 and rows[0]["show"] == "Reasoning record (text not shown)", rows
    raw = store._all("SELECT items FROM forget_plans WHERE id = ?", (got["plan_id"],))[0]["items"]
    assert "page matters" not in raw and "sister's lawsuit is why" not in raw
    assert "page matters" not in json.dumps(forget.plan_view(got["plan_id"]), ensure_ascii=False)


# ---- should fix: the display match names the field, not any 400 that says "display" -----------------------------------------------------
def test_a_400_that_names_only_display_is_not_a_refusal_of_the_thinking_field():
    assert reasoning_ask.mentions("thinking.display: Extra inputs are not permitted")
    assert reasoning_ask.mentions("'thinking' is not supported for this model")
    assert not reasoning_ask.mentions("display is not a valid option for this endpoint")
    assert not reasoning_ask.mentions("reasoning_effort is not supported")


# ---- should fix: a marker in a reasoning event reaches no reader that feeds a model, a notice, an export or the lock screen --------------
MARK = "ledger is there, marker-7731"


def _readers_of_turn_events(events, store):
    from types import SimpleNamespace

    from assistant.eval_export import threads
    from assistant.live_activity import state_of, steps_of
    from assistant.reply_text import ReplyText
    from assistant.scheduled_runs import RunEvidence
    from assistant.skill_lessons import run_steps
    reply, evidence = ReplyText(), RunEvidence()
    for e in events:
        reply.feed(e)
        evidence.feed(e)
    turn = SimpleNamespace(status_text="Thinking", events=list(events), ended=SimpleNamespace(is_set=lambda: False), waiting=False, final_status="")
    return {"run_steps": run_steps(events), "reply_text": reply.steps_text() + "".join(reply.streamed), "evidence": vars(evidence),
            "lock_screen": state_of(turn), "steps": steps_of(turn), "export": threads(store, 1000, 3.0)}


def test_a_marker_in_a_reasoning_event_reaches_no_reader_of_the_turn_events(tmp_path):
    store = Store()
    TurnLog(store)
    store._run("INSERT INTO turn_log(turn_id, status, started_at, ended_at) VALUES ('t1', 'done', 1.0, 2.0)")
    events = [{"type": "thinking"}, {"type": "reasoning", "text": MARK}, {"type": "tool_started", "id": "c1", "name": "browser_read", "arguments": {}},
              {"type": "tool_result", "id": "c1", "name": "browser_read", "output": "page", "is_error": False}, {"type": "text", "text": "Done."}]
    for seq, ev in enumerate(events):
        store._run("INSERT INTO turn_events(turn_id, seq, ev) VALUES ('t1', ?, ?)", (seq, json.dumps(ev)))
    plain = [e for e in events if e["type"] != "reasoning"]
    got = _readers_of_turn_events(events, store)
    assert MARK not in json.dumps(got, default=str)
    without = _readers_of_turn_events(plain, store)
    assert {k: v for k, v in got.items() if k != "export"} == {k: v for k, v in without.items() if k != "export"}


async def test_a_marker_in_a_reasoning_event_is_in_no_request_after_a_restart_or_in_the_next_turn(tmp_path):
    """The outgoing requests: the next chat turn (its history) and the resumed reply after a restart. The apps may read the events (GET)."""
    bodies: list[str] = []

    def handler(request):
        bodies.append(request.content.decode())
        return httpx.Response(200, content=message(block(0, "thinking"), delta(0, {"type": "thinking_delta", "thinking": MARK}), stop(0),
                                                   block(1, "text"), delta(1, {"type": "text_delta", "text": "Done."}), stop(1)))

    async def wire(provider, request, **kw):
        async for ev in stream_chat("anthropic", request, api_key="k", client=client_for(handler)):
            yield ev
    db = str(tmp_path / "s.db")
    settings = Settings(token=TOKEN, provider="anthropic", model="m", cdp_host=None, db_path=db, home_dir=str(tmp_path / "h"))
    async with Running(create_app(settings, tools=[], stream_fn=wire)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=60) as c:
        await follow(c, (await c.post("/api/turns", json={"text": "one"})).json()["id"])
    async with Running(create_app(settings, tools=[], stream_fn=wire)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=60) as c:
        await follow(c, (await c.post("/api/turns", json={"text": "two"})).json()["id"])
    assert len(bodies) == 2 and all(MARK not in b for b in bodies)


# ---- should fix: a released app (newest fixture header) still reads a live turn that has a reasoning event ----------------------------
async def test_the_released_app_reads_a_turn_with_a_reasoning_event_and_its_other_events_unchanged(tmp_path):
    import json as _json
    from pathlib import Path

    from assistant.app_releases import AppReleases
    repo = Path(__file__).resolve().parents[2]
    rel = AppReleases.read(repo / "releases" / "apps.json").latest("android")
    spec = _json.loads((Path(__file__).parent / "fixtures" / "app_requests" / f"android-{rel.version}.json").read_text(encoding="utf-8"))

    def handler(request):
        return httpx.Response(200, content=message(block(0, "thinking"), delta(0, {"type": "thinking_delta", "thinking": "why"}), stop(0),
                                                   block(1, "text"), delta(1, {"type": "text_delta", "text": "Done."}), stop(1)))

    async def wire(provider, request, **kw):
        async for ev in stream_chat("anthropic", request, api_key="k", client=client_for(handler)):
            yield ev
    s = Settings(token=TOKEN, provider="anthropic", model="m", cdp_host=None, db_path=str(tmp_path / "a.db"), home_dir=str(tmp_path / "home"))
    async with Running(create_app(s, tools=[], stream_fn=wire)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=60) as c:
        turn = (await c.post("/api/turns", json={"text": "one"})).json()["id"]
        await follow(c, turn)
        got = await c.get(f"/api/turns/{turn}", headers=spec["headers"])
    assert got.status_code == 200, got.text[:200]
    events = got.json()["events"]
    assert [e["type"] for e in events if e["type"] in ("thinking", "reasoning", "text")] == ["thinking", "reasoning", "text"]
    assert [e for e in events if e["type"] == "text"][-1]["text"] == "Done."

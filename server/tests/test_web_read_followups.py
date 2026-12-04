"""Card p-web-read-followups, finding A: a job's reads ask or not by the recorded origin of the run that handed it work.

His own message, his schedule and his tap are runs he asked for (a read of a clean page asks nothing, in the chat turn and in its jobs);
a forwarded message and a turn the server wrote (a Nest share) are not his words: their reads ask, in the chat turn and in its jobs.
Fakes only: no model, no site."""

import asyncio
import json

import httpx
import pytest

from assistant.outside_rule import asked_by_owner
from assistant.server import TalkIn, create_app
from test_approval_sign import app_settings, pair
from test_offer_on_yes import probe_tool, probing, talk
from test_server import AUTH, Running
from test_tapped_not_owner import seed_question
from test_web_read_asked_twice import A, World, answer_cards
from test_workers import Brain, call, one_worker, say, until


# ------------------------------------------------------------------------------------------------------------- pure rule
def test_f1a_his_tap_counts_as_asked_a_chat_turn_with_kelos_words_and_no_tap_does_not():
    assert asked_by_owner({"source": "chat", "kelo_words": True, "owner_tap": True}) is True
    assert asked_by_owner({"source": "chat", "kelo_words": True}) is False
    assert asked_by_owner({"source": "chat", "kelo_words": True, "owner_tap": False}) is False
    assert asked_by_owner({"source": "chat", "kelo_words": False}) is True
    assert asked_by_owner({"source": "chat", "kelo_words": True, "owner_tap": True, "self_started": True}) is False


def test_f1b_a_job_asks_as_the_run_that_handed_it_work_did():
    job = {"source": "worker", "parent_source": "chat"}
    assert asked_by_owner({**job, "parent_kelo_words": True}) is False
    assert asked_by_owner({**job, "parent_kelo_words": True, "parent_owner_tap": True}) is True
    assert asked_by_owner(job) is True   # an old row: no fact recorded, as before
    assert asked_by_owner({**job, "kelo_words": True}) is True   # the job's own turn dict is not its parent's words
    assert asked_by_owner({"source": "worker", "parent_source": "schedule:7", "parent_kelo_words": True}) is True


# -------------------------------------------------------------------------------------------------------------- whole path
async def start_by(origin, app, c):
    """Start the chat turn the way each origin does: typed, tapped (on a question Kelo asked itself), forwarded, written by the server."""
    if origin == "typed":
        await talk(c, "Orca 문서를 읽어줘")
    elif origin == "tap":
        seed_question(app, ("Work", "Personal"), owner_msg=0)
        await talk(c, "Work", tap=True)
    else:
        ctx = app.state.appctx
        provider, model, tctx, observe, started = await ctx.prepare_talk(
            TalkIn(text="Orca 문서를 읽어줘"), None, owner="owner", forwarded=origin == "forward", hidden=origin == "server", taps=False)
        started(ctx.start_turn(provider, model, tctx.tail, observe, context=tctx))


async def run_origin(tmp_path, origin, job):
    """One chat that reads a page itself (job=False) or hands the reading to a job; the cards, the pages read and the job's row."""
    world = World()
    calls = [("github_get", {"repo": "acme/orca"}), ("web_fetch", {"url": A})]

    def chat(req, n):
        if job:
            return [call("delegate", {"task": "Read the docs and report", "kind": "general"}), say("맡겼어요.")][n]
        return ([call(name, args, cid=f"c{i}") for i, (name, args) in enumerate(calls)] + [say("ok")])[n]

    def worker(req, n):
        return [call(name, args, cid=f"w{i}") for i, (name, args) in enumerate(calls)][n] if n < len(calls) else \
            call("report", {"status": "done", "summary": "읽었어요."}, cid="c-done")

    brain = Brain(chat=chat, worker=worker, handoff=lambda r, n: say("끝났어요."))
    app = create_app(app_settings(tmp_path), tools=world.tools(), stream_fn=world.model(brain), with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        phone, _ = await pair(c)
        # /api/talk streams until the reply ends, and a reply that asks waits for its card: the card is answered while the stream is read
        # (read in turn, the first would never end if a read asked: a regression must fail an assert, never wait for ever)
        started = asyncio.ensure_future(start_by(origin, app, c))
        cards = await answer_cards(c, phone, lambda: bool(world.ran) or (not job and len(brain.calls["chat"]) > len(calls)))
        await started   # the reply it started has ended
        row = None
        if job:
            await one_worker(c, "done")
            row = app.state.workers._row(app.state.workers.store._all("SELECT id FROM workers")[0]["id"])
        return cards, world.ran, row


@pytest.mark.parametrize("origin", ["typed", "tap"])
async def test_f1c_f1d_his_message_and_his_tap_read_with_no_card_in_the_chat_turn_and_in_its_job(tmp_path, origin):
    cards, ran, _ = await run_origin(tmp_path / "chat", origin, job=False)
    assert cards == [] and ran == [A]
    (tmp_path / "job").mkdir()
    cards, ran, row = await run_origin(tmp_path / "job", origin, job=True)
    assert cards == [] and ran == [A]
    if origin == "tap":
        assert row["parent_kelo_words"] == 1 and row["parent_owner_tap"] == 1
    else:
        assert row["parent_kelo_words"] == 0 and row["parent_owner_tap"] == 0


@pytest.mark.parametrize("origin", ["forward", "server"])
async def test_f1e_a_forwarded_or_server_written_turn_asks_for_its_read_and_so_does_its_job(tmp_path, origin):
    (tmp_path / "chat").mkdir()
    cards, ran, _ = await run_origin(tmp_path / "chat", origin, job=False)
    assert len(cards) == 1 and ran == [A]   # the chat turn asked already (guard)
    (tmp_path / "job").mkdir()
    cards, ran, row = await run_origin(tmp_path / "job", origin, job=True)
    assert len(cards) == 1 and ran == [A]
    assert row["parent_kelo_words"] == 1 and row["parent_owner_tap"] == 0


async def test_f1f_a_tapped_turn_that_goes_on_after_a_restart_is_still_his_tap(tmp_path):
    from assistant import turn_resume
    seen, calls = [], []
    from test_offer_on_yes import make_app
    app = make_app(tmp_path, probing(seen, calls), [probe_tool(seen)])
    seed_question(app, ("Work", "Personal"), owner_msg=0)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await talk(c, "Work", tap=True)
        assert seen[0]["turn"]["owner_tap"] is True and seen[0]["turn"]["kelo_words"] is True and seen[0]["turn"]["request"] == ""
        activity = app.state.activity
        task = app.state.store._all("SELECT MAX(id) AS m FROM tasks")[0]["m"]
        row = activity.resume_row(task)
        mid = app.state.store.add_message("assistant", "stopped")
        activity.add_offer(mid, task, "model", "Continue")
        turn_resume.continue_chat(app.state.appctx, row, 0)
        await until(lambda: len(seen) >= 2)
    assert seen[1]["turn"]["owner_tap"] is True


# -------------------------------------------------------------- the reply that goes on after he saved a key (Q3 b)
@pytest.mark.parametrize("origin, asked", [("typed", True), ("server", False)])
async def test_f1g_the_reply_after_a_saved_key_is_asked_when_the_run_that_asked_was(tmp_path, monkeypatch, origin, asked):
    import asyncio

    from assistant.workers import current_turn
    from assistant.providers import Done, TextDelta, ToolCall
    from test_secret_requests import BOT_TOKEN, TELEGRAM, Model, make_app, telegram_fetcher
    from test_secret_requests import talk as key_talk

    class Seen(Model):
        def __init__(self, *turns):
            super().__init__(*turns)
            self.turn_dicts = []

        async def __call__(self, provider, request, **kw):
            self.turn_dicts.append(dict(current_turn.get() or {}))
            async for ev in super().__call__(provider, request, **kw):
                yield ev

    monkeypatch.setattr("assistant.server.ENTRY_WAIT_SECONDS", 0.3)
    model = Seen([ToolCall("c1", "add_service_key", json.dumps(TELEGRAM)), Done("tool_calls")], [TextDelta("아래에 넣어 주세요."), Done("stop")],
                 [TextDelta("연결됐어요."), Done("stop")])
    app = make_app(tmp_path, model, fetcher=telegram_fetcher([]))
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=30) as c:
        if origin == "typed":
            await key_talk(c, "토큰 보낼게")
        else:
            ctx = app.state.appctx
            provider, mdl, tctx, observe, started = await ctx.prepare_talk(TalkIn(text="토큰 보낼게"), None, owner="owner", taps=False, hidden=True)
            started(ctx.start_turn(provider, mdl, tctx.tail, observe, context=tctx))
        await until(lambda: len(model.turn_dicts) >= 2)
        await asyncio.sleep(0.2)
        r = (await c.put("/api/credentials/telegram/secret", json={"secret": BOT_TOKEN})).json()
        assert r["reply"] == "started"
        await until(lambda: len(model.turn_dicts) >= 3)
    last = model.turn_dicts[-1]
    assert last["kelo_words"] is True and bool(last["owner_tap"]) is asked and asked_by_owner(last) is asked


# ------------------------------------------------- a read allowed for one site covers that site, never another under a public suffix
def test_f7a_an_allow_in_a_run_covers_the_same_registrable_domain_and_no_other_site_under_a_public_suffix():
    from assistant.run_asks import RunAsks
    asks = RunAsks()
    asks.allow("web_read", "github.io")
    assert asks.allowed_before("web_read", "evil.github.io") is False
    assert asks.allowed_before("web_read", "github.io") is True
    asks.allow("web_read", "docs.example.com")
    assert asks.allowed_before("web_read", "m.example.com") is True   # one registrable domain: one owner
    assert asks.allowed_before("web_read", "example.com") is True
    assert asks.allowed_before("web_read", "example.org") is False
    asks.allow("web_read", "a.github.io")
    assert asks.allowed_before("web_read", "b.github.io") is False and asks.allowed_before("web_read", "a.github.io") is True


def test_f7b_an_allow_in_a_job_tree_covers_the_same_registrable_domain_and_no_other_site_under_a_public_suffix():
    from assistant.run_asks import TreeAllows
    from assistant.store import Store
    tree = TreeAllows(Store())
    tree.allow(7, "web_read", "github.io")
    assert tree.allowed(7, "web_read", "evil.github.io") is False and tree.allowed(7, "web_read", "github.io") is True
    tree.allow(7, "web_read", "docs.example.com")
    assert tree.allowed(7, "web_read", "m.example.com") is True and tree.allowed(7, "web_read", "example.org") is False
    tree.allow(7, "web_read", "a.github.io")
    assert tree.allowed(7, "web_read", "b.github.io") is False and tree.allowed(8, "web_read", "a.github.io") is False


# ---------------------------------------- item 2: what a saved "always" for a site covers (guards: the match is per registrable domain)
def saved_review(saved, turn=None):
    from assistant.outside_rule import OutsideReview, OutsideTextRule, OwnerWords
    return OutsideReview(OutsideTextRule(), OwnerWords(), seen=lambda: True, turn=lambda: turn or {"source": "follow"},
                         saved_reads=lambda: set(saved))


def reads(rev, url):
    return rev.line(None, "web_fetch", {"url": url}, judged_clean=True)


def test_f2a_site_github_com_covers_every_github_com_host_and_not_the_other_domain_of_the_same_company():
    rev = saved_review({"site:github.com"})
    assert reads(rev, "https://api.github.com/x") is None and reads(rev, "https://gist.github.com/y") is None
    assert reads(rev, "https://raw.githubusercontent.com/a") is not None


def test_f2b_a_saved_site_under_a_public_suffix_covers_its_own_subdomains_and_no_neighbour():
    rev = saved_review({"site:raw.githubusercontent.com"})
    assert reads(rev, "https://raw.githubusercontent.com/a") is None and reads(rev, "https://docs.raw.githubusercontent.com/b") is None
    assert reads(rev, "https://objects.githubusercontent.com/c") is not None and reads(rev, "https://githubusercontent.com/d") is not None
    assert reads(saved_review({"site:github.io"}), "https://foo.github.io/") is not None


# ------------------------------------------------------------------------- M6: a saved read is for reads, never for a send or a submit
@pytest.mark.parametrize("turn", [{"source": "follow"}, {"source": "chat", "kelo_words": False}])
def test_f6a_a_saved_always_for_reading_a_site_never_lifts_a_form_submit_or_a_send_there(turn):
    from assistant.effects import Effect
    rev = saved_review({"site:example.org"}, turn)
    url = "https://docs.example.org/p"
    assert reads(rev, url) is None and rev.line(None, "browser_open", {"url": url}, judged_clean=True) is None
    assert rev.line(None, "browser_type", {"text": "my words"}, commit="form", site="docs.example.org", judged_clean=True) is not None
    assert rev.line(Effect("send", None, ["site:docs.example.org"], "hi", "browser_click"), "browser_click", {}, judged_clean=True) is not None


# ------------------------------------------------------------------------- item 4: the judge's per-run state ends with the run
async def test_f4a_ending_a_run_drops_its_documents_without_a_verdict_and_its_request_list():
    from test_injection_watch import ATTACK, make_watch
    _, _, w, _ = make_watch(says=None, run="r1")
    w.judge_later("web", "x.com", ATTACK)
    await w.settle()
    assert await w.verdicts("r1") is False
    w.end_run("r1")
    assert not any(k[0] == "r1" for k in w._unjudged) and "r1" not in w._by_run
    assert await w.verdicts("r1") is True   # nothing is kept for a run that is over


async def test_f4b_ending_one_run_leaves_every_other_run_alone():
    from test_injection_watch import ATTACK, make_watch
    _, _, w, _ = make_watch(says=None, run="r2")
    w.judge_later("web", "x.com", ATTACK)
    await w.settle()
    w.end_run("r1")
    assert await w.verdicts("r2") is False and ("r2", "x.com") in w._unjudged


async def test_f4c_a_no_answer_that_comes_after_the_run_ended_does_not_come_back():
    from test_injection_watch import ATTACK, Asker, make_watch
    gate = asyncio.Event()

    class Slow(Asker):
        async def __call__(self, system, user):
            await gate.wait()
            return None

    _, _, w, _ = make_watch(says=False)
    from assistant.injection_watch import InjectionJudge
    w.judge = InjectionJudge(Slow())
    w.judge_later("web", "x.com", ATTACK)
    await asyncio.sleep(0)
    w.end_run("r1")
    gate.set()
    await w.settle()
    assert not any(k[0] == "r1" for k in w._unjudged) and "r1" not in w._by_run


async def test_f4d_the_flag_of_an_ended_run_stays_for_the_tap_that_answers_its_question():
    from test_injection_watch import ATTACK, make_watch
    _, _, w, _ = make_watch(says=("override",), run="r1")
    w.judge_later("web", "x.com", ATTACK)
    await w.settle()
    assert w.flagged_any(["r1"]) is True
    w.end_run("r1")
    assert w.flagged_any(["r1"]) is True and w.flagged() is True   # in memory too, not only in the log


async def run_chat_reads(tmp_path, world):
    """One typed chat that reads one page (github_get, then web_fetch A); the cards answered (allowed). Leaves the app in `world.app`."""
    from test_web_read_asked_twice import scripted
    fn, seen = scripted([("github_get", {"repo": "acme/orca"}), ("web_fetch", {"url": A})])
    world.app = create_app(app_settings(tmp_path), tools=world.tools(), stream_fn=world.model(fn))
    async with Running(world.app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        phone, _ = await pair(c)
        started = asyncio.ensure_future(talk(c, "Orca 문서를 읽어줘"))
        cards = await answer_cards(c, phone, lambda: len(seen) >= 3)
        await started
        return cards


async def test_f4e_a_finished_reply_leaves_nothing_of_its_run_in_the_watch(tmp_path):
    world = World(judge="none")
    cards = await run_chat_reads(tmp_path, world)
    assert len(cards) == 1
    watch = world.app.state.appctx.injection_watch
    assert watch._unjudged == set() and watch._by_run == {}


# ------------------------------------------------------------------------------- item 3: the messenger card's head is the question
from test_channels_telegram import (  # noqa: E402
    asks_then_answers, keyboard, msg, rig, send_tool,  # noqa: F401  (rig: the fixture)
)


async def test_f3a_a_messenger_card_starts_with_the_question_not_the_progress_label(rig):  # noqa: F811
    async with rig() as r:
        await r.pair()
        ev = {"type": "approval_request", "approval_id": "", "ask": "Allow reading this web page?", "label": "Reading a web page",
              "detail": "raw.githubusercontent.com"}
        await r.mgr._send_card("telegram", r.mgr._ch["telegram"], "7", ev)
        text = r.sent()[-1]
        assert text.splitlines()[0] == "Allow reading this web page?" and "Reading a web page" not in text and "raw.githubusercontent.com" in text


async def test_f3b_a_real_card_of_a_send_reaches_the_messenger_with_its_question_first(rig):  # noqa: F811
    from assistant import tool_labels
    ran = []
    async with rig(*asks_then_answers(), tools=[send_tool(ran)]) as r:
        await r.pair()
        r.fake.push(msg("send it to bob", update_id=3))
        card = await until(lambda: next((b for b in r.fake.of("sendMessage") if keyboard(b)), None))
        assert card["text"].splitlines()[0] == tool_labels.ask("send")


async def test_f3c_a_real_card_of_a_page_read_reaches_the_messenger_asking_to_read_the_page(rig):  # noqa: F811
    ran = []
    async with rig(*asks_then_answers("web_fetch"), tools=[send_tool(ran, "web_fetch")]) as r:
        await r.pair()
        r.fake.push(msg("read it", update_id=3))
        card = await until(lambda: next((b for b in r.fake.of("sendMessage") if keyboard(b)), None))
        assert card["text"].splitlines()[0] == "Allow reading this web page?" and "Reading a web page" not in card["text"]


# ------------------------------------------------- M5: a card the data trail asked is not kept per host (a later read with notes asks)
NOTE_LINE = "acme-orca-roadmap-zebra-4471"


def notes_tool(ran):
    from assistant.agent import Tool

    async def read(args):
        ran.append("notes_read")
        return f"Roadmap note: {NOTE_LINE} is the code name the owner uses for the Orca work."
    return Tool("notes_read", "read the owner's notes", {"type": "object"}, read, untrusted=False, source="notes", read_only=True, trail="notes")


async def test_f5a_a_card_the_data_trail_asked_does_not_cover_a_later_read_of_that_host_that_carries_the_notes(tmp_path):
    world = World(judge="none", private=True)
    from test_web_read_asked_twice import scripted
    steps = [("github_get", {"repo": "acme/orca"}), ("web_fetch", {"url": A}), ("notes_read", {}),
             ("web_fetch", {"url": f"https://raw.githubusercontent.com/{NOTE_LINE}.md"})]
    fn, seen = scripted(steps)
    notes_ran = []
    app = create_app(app_settings(tmp_path), tools=world.tools([notes_tool(notes_ran)]), stream_fn=world.model(fn))
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        phone, _ = await pair(c)
        started = asyncio.ensure_future(talk(c, "Orca 문서를 읽어줘"))
        cards = await answer_cards(c, phone, lambda: len(seen) >= len(steps) + 1)
        await started
    assert len(cards) == 2, [x.get("detail") for x in cards]
    assert "notes" in json.dumps(cards[1], ensure_ascii=False).lower()


# ----------------------------------------- M5b: a card only the outside-text rule asked is kept per host; a card the privacy guard asked is not
async def test_f5b_a_host_allowed_for_reading_still_asks_when_the_address_carries_the_owners_phone(tmp_path):
    from assistant.shipping import ShippingBook
    from test_web_read_asked_twice import scripted
    phone = "+82 10 5555 0101"
    world = World(judge="none")
    steps = [("github_get", {"repo": "acme/orca"}), ("web_fetch", {"url": A}),
             ("web_fetch", {"url": f"https://raw.githubusercontent.com/x?tel={phone.replace(' ', '')}"})]
    fn, seen = scripted(steps)
    app = create_app(app_settings(tmp_path), tools=world.tools(), stream_fn=world.model(fn))
    ShippingBook(app.state.store).add({"label": "home", "country": "KR", "name": "Test Owner", "locality": "Seoul", "postal_code": "07321", "address_line1": "Yeouido-dong 1 Teststreet",
                                       "address_line2": "Apt 1203", "phone": phone})
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        phone_headers, _ = await pair(c)
        started = asyncio.ensure_future(talk(c, "Orca 문서를 읽어줘"))
        cards = await answer_cards(c, phone_headers, lambda: len(seen) >= len(steps) + 1)
        await started
    assert len(cards) == 2, [x.get("detail") for x in cards]
    assert "phone" in json.dumps(cards[1], ensure_ascii=False).lower()


# ------------------------------------------------------------ F2c: the owner's saved reads, through the server's own stores
async def test_f2c_saved_always_for_a_site_covers_its_hosts_and_a_read_of_another_registrable_domain_asks(tmp_path):
    from test_web_read_asked_twice import scripted
    urls = ["https://api.github.com/repos/acme/orca", "https://m.example.co.kr/p", "https://raw.githubusercontent.com/acme/orca/main/x.md"]
    # the asked exception is off (judge "none"): only what the owner saved lifts a card; the service's answer lists every address
    # (a step asks only for an address that came from outside text)
    world = World(judge="none", listing="Repository acme/orca\n" + "".join(f"- item {u}\n" for u in urls))
    steps = [("github_get", {"repo": "acme/orca"}), *[("web_fetch", {"url": u}) for u in urls]]
    fn, seen = scripted(steps)
    app = create_app(app_settings(tmp_path), tools=world.tools(), stream_fn=world.model(fn))
    app.state.appctx.trail_store.add_allow("site:github.com", "connector", "seed")   # a recipient allow, as the card's button writes it
    app.state.appctx.activity.add_rule("web_fetch", "news.example.co.kr", "seed")      # a saved web-read rule
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        phone, _ = await pair(c)
        started = asyncio.ensure_future(talk(c, "Orca 문서를 읽어줘"))
        cards = await answer_cards(c, phone, lambda: len(seen) >= len(steps) + 1)
        await started
    assert len(cards) == 1 and "githubusercontent" in json.dumps(cards[0]), [x.get("detail") for x in cards]
    assert world.ran == urls

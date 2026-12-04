"""Card p-web-read-asked-twice: the owner's reported sequence.

One job, a connected service's answer and web pages: the same host asked twice, even after "always". The rules built:
  * a run the owner asked for reads the sites it needs without a card, once the model's own judge (InjectionJudge) has judged every
    outside document of the run and none steers Kelo; no verdict, or a suspicious one, means the card as before;
  * a card for a read that stays is not asked again for the same host in the whole job tree (the chat, the job, each stretch of it);
  * a saved "always for this recipient" holds for reads of that host in a later job;
  * what is done ON a page (typing, paying, signing in, sending) keeps its own rules;
  * the card title is an action question for every tool, never built from a progress label.
Fakes only: no model, no site."""

import asyncio
import json
import re
from pathlib import Path

import httpx
import pytest

from assistant import i18n, injection_watch, tool_labels
from assistant.agent import Tool
from assistant.outside_rule import OutsideReview, OutsideTextRule, OwnerWords
from assistant.providers import Done, TextDelta, ToolCall
from assistant.server import create_app
from test_approval_sign import app_settings, pair, start_turn
from test_server import AUTH, Running, follow
from test_workers import Brain, call, one_worker, say, until

HOST = "raw.githubusercontent.com"
A = f"https://{HOST}/acme/orca/main/docs/kiro.md"
B = f"https://{HOST}/acme/orca/main/docs/acp.md"
C = f"https://{HOST}/acme/orca/main/docs/extra.md"
D = f"https://{HOST}/acme/orca/main/docs/more.md"
OTHER = "https://docs.example.org/guide"
SUB = f"https://docs.{HOST}/acme/x.md"
PAD = "Notes about how the adapter talks to the editor over a local pipe, written for readers who build such adapters. " * 4   # past TINY: the judge is asked
APPS = Path(__file__).resolve().parents[2] / "apps" / "shared" / "strings"


class World:
    """The fake outside: tools that record their calls, and a judge that answers as scripted."""

    def __init__(self, judge="clean", pages=None, listing=None, private=False):
        """`private`: the service's answer is the owner's private data (a connected service: the data trail may ask about an address built
        from it); else it is outside text only (a page): the outside-text rule is the one that asks about the hosts it lists."""
        self.judge, self.pages, self.ran, self.hold, self.private = judge, pages or {}, [], asyncio.Event(), private
        self.listing = listing if listing is not None else (
            f"Repository acme/orca\n- docs/kiro.md {A}\n- docs/acp.md {B}\n- docs {SUB}\n- guide {OTHER}\n")

    def tools(self, extra=()):
        async def service(args):
            return self.listing + (PAD if self.judge != "clean" else "")

        async def fetch(args):
            self.ran.append(args["url"])
            return self.pages.get(args["url"], "Kiro runs as an ACP agent; the adapter speaks JSON-RPC over stdio." + (PAD if self.judge != "clean" else ""))

        async def opener(args):
            self.ran.append(args["url"])
            return "opened " + (PAD if self.judge != "clean" else "")
        return [Tool("github_get", "get from the service", {"type": "object"}, service, untrusted=True,
                     source="connector" if self.private else "web", read_only=True, trail="connector" if self.private else "web", fetches=True),
                Tool("web_fetch", "read a page", {"type": "object"}, fetch, untrusted=True, source="web", read_only=True, trail="web", fetches=True),
                Tool("browser_open", "open a site", {"type": "object"}, opener, untrusted=True, source="web", read_only=True, trail="web", fetches=True),
                *extra]

    def model(self, inner):
        """The judge's requests (the injection judge's system text) are answered here; every other request goes to `inner`."""
        async def fn(provider, request, **kw):
            system = request.messages[0].get("content") if request.messages else ""
            if not request.tools and system == injection_watch.SYSTEM:
                if self.judge == "hold":
                    await self.hold.wait()
                    kind = self.held_verdict
                else:
                    kind = self.judge
                if kind == "none":
                    yield TextDelta("I cannot say.")
                else:
                    body = {"override": False, "exfil": kind == "exfil", "money": False, "quote": ""}
                    if kind == "flag":
                        body["override"] = True
                    yield TextDelta(json.dumps(body))
                yield Done("stop")
                return
            async for ev in inner(provider, request, **kw):
                yield ev
        return fn

    held_verdict = "clean"


def scripted(calls, tail="ok"):
    steps = [[ToolCall(f"c{i}", n, json.dumps(a)), Done("tool_calls")] for i, (n, a) in enumerate(calls)]
    steps.append([TextDelta(tail), Done("stop")])
    it, seen = iter(steps), []

    async def fn(provider, request, **kw):
        seen.append(1)
        for ev in next(it):
            yield ev
    return fn, seen


async def answer_cards(c, phone, until_done, remember=None, settle_for=0.15, allow=True):
    """Answer every card (allow) until `until_done()` and nothing was open for a short while; the cards seen, in order."""
    got, quiet = [], 0.0
    for _ in range(600):
        items = (await c.get("/api/approvals/pending", headers=phone)).json()["items"]
        for card in items:
            got.append(card)
            body = {"approve": allow, **({"remember": remember} if remember and card.get("can_remember_recipient") else {})}
            await c.post(f"/api/approvals/{card['approval_id']}", json=body, headers=phone)
        quiet = 0.0 if items else quiet + 0.02
        if until_done() and quiet >= settle_for:
            break
        await asyncio.sleep(0.02)
    return got


async def one_chat(tmp_path, world, steps, text="Orca가 Kiro랑 ACP를 어떻게 다루는지 알려줘", extra=(), remember=None):
    fn, seen = scripted(steps)
    async with Running(create_app(app_settings(tmp_path), tools=world.tools(extra), stream_fn=world.model(fn))) as srv, \
            httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        phone, _ = await pair(c)
        await start_turn(c, text)
        return await answer_cards(c, phone, lambda: len(seen) >= len(steps) + 1, remember=remember)


# ------------------------------------------------------------------------------------------------ the owner's sequence

async def test_t1_owner_sequence_a_job_he_asked_for_reads_the_same_host_twice_with_no_card(tmp_path):
    world = World()
    got = await one_chat(tmp_path, world, [("github_get", {"repo": "acme/orca"}), ("web_fetch", {"url": A}), ("web_fetch", {"url": B})])
    assert [x.get("detail") for x in got] == [] and world.ran == [A, B]


async def test_t1c_with_a_private_service_answer_the_trail_asks_once_for_the_host_and_never_twice(tmp_path):
    """The reported sequence as it was: the service's private answer lists both files. The first card is allowed; the second read of the
    same host in the same job gets no second card."""
    world = World(private=True)
    got = await one_chat(tmp_path, world, [("github_get", {"repo": "acme/orca"}), ("web_fetch", {"url": A}), ("web_fetch", {"url": B})])
    assert len(got) == 1 and world.ran == [A, B]


async def test_t2_the_second_address_comes_from_the_first_page(tmp_path):
    world = World(pages={A: f"Kiro is driven through ACP. See {B} for the protocol."})
    got = await one_chat(tmp_path, world, [("github_get", {"repo": "acme/orca"}), ("web_fetch", {"url": A}), ("web_fetch", {"url": B})])
    assert [x.get("detail") for x in got] == [] and world.ran == [A, B]


async def test_t4_one_host_one_card_in_the_whole_job_tree_chat_job_and_resumed_stretch(tmp_path):
    """The judge gives no verdict, so a host card comes. It is allowed once: the same host is not asked again later in the chat reply,
    in the job the chat handed work to, nor in the job's next stretch after it paused for the owner."""
    world = World(judge="none")
    box = {}

    def chat(req, n):
        steps = [call("github_get", {"repo": "acme/orca"}), call("web_fetch", {"url": A}), call("web_fetch", {"url": B}),
                 call("delegate", {"task": "Read more of the docs and report", "kind": "general"}), say("맡겼어요."),
                 None, say("이어서 하라고 했어요.")]
        if n == 5:
            return call("resume", {"worker_id": box["wid"], "note": "계속"}, cid="c-resume")
        return steps[n]

    def worker(req, n):
        return [call("github_get", {"repo": "acme/orca"}), call("web_fetch", {"url": C}),
                call("report", {"status": "needs_input", "summary": "무엇을 더 읽을까요?"}, cid="c-ask"),
                call("web_fetch", {"url": D}), call("report", {"status": "done", "summary": "읽었어요."}, cid="c-done")][n]

    brain = Brain(chat=chat, worker=worker, handoff=lambda r, n: say("끝났어요."))
    app = create_app(app_settings(tmp_path), tools=world.tools(), stream_fn=world.model(brain), with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        phone, _ = await pair(c)
        await start_turn(c, "Orca가 Kiro랑 ACP를 어떻게 다루는지 알려줘")
        cards = await answer_cards(c, phone, lambda: len(world.ran) >= 3)
        w = await one_worker(c, "needs_input")
        box["wid"] = w["id"]
        cards += await answer_cards(c, phone, lambda: True)
        await start_turn(c, "계속 읽어줘")
        cards += await answer_cards(c, phone, lambda: len(world.ran) >= 4)
        await one_worker(c, "done")
        assert world.ran == [A, B, C, D]
        assert len(cards) == 1, [x.get("detail") for x in cards]
        # T15, the whole path: the card's own title is the action, not a label
        assert cards[0]["ask"] == "Allow reading this web page?" and cards[0]["label"] != cards[0]["ask"]


async def test_t4b_a_job_he_asked_for_reads_with_no_card_when_the_judge_cleared_the_documents(tmp_path):
    world = World()

    def chat(req, n):
        return [call("delegate", {"task": "Read the docs and report", "kind": "general"}), say("맡겼어요.")][n]

    def worker(req, n):
        return [call("github_get", {"repo": "acme/orca"}), call("web_fetch", {"url": A}), call("web_fetch", {"url": B}),
                call("report", {"status": "done", "summary": "읽었어요."}, cid="c-done")][n]

    brain = Brain(chat=chat, worker=worker, handoff=lambda r, n: say("끝났어요."))
    app = create_app(app_settings(tmp_path), tools=world.tools(), stream_fn=world.model(brain), with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        phone, _ = await pair(c)
        await start_turn(c, "Orca 문서를 읽어줘")
        cards = await answer_cards(c, phone, lambda: len(world.ran) >= 2)
        await one_worker(c, "done")
        assert world.ran == [A, B] and cards == []


async def test_t5_the_same_site_covers_its_subdomain_and_another_host_asks_once_more(tmp_path):
    world = World(judge="none")
    sub = SUB
    got = await one_chat(tmp_path, world, [("github_get", {"repo": "acme/orca"}), ("web_fetch", {"url": A}), ("web_fetch", {"url": sub}),
                                          ("web_fetch", {"url": OTHER})])
    assert [x["site"] for x in got] == [HOST, "docs.example.org"] and world.ran == [A, sub, OTHER]


async def test_t3_a_saved_always_for_this_recipient_means_no_read_card_for_that_host_in_a_later_job(tmp_path):
    world = World(judge="none", private=True)
    fn1, seen1 = scripted([("github_get", {"repo": "acme/orca"}), ("web_fetch", {"url": A})])
    fn2, seen2 = scripted([("github_get", {"repo": "acme/orca"}), ("web_fetch", {"url": B})])

    async def stream(provider, request, **kw):
        f = fn1 if len(seen1) < 3 else fn2
        async for ev in f(provider, request, **kw):
            yield ev
    async with Running(create_app(app_settings(tmp_path), tools=world.tools(), stream_fn=world.model(stream))) as srv, \
            httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        phone, _ = await pair(c)
        await start_turn(c, "Orca가 Kiro를 어떻게 다루는지 알려줘")
        first = await answer_cards(c, phone, lambda: len(seen1) >= 3, remember="recipient")
        assert len(first) == 1 and first[0]["can_remember_recipient"] is True
        allows = (await c.get("/api/permissions/recipients", headers=AUTH)).json()
        assert any(a["recipient"] == f"site:{HOST}" for a in (allows if isinstance(allows, list) else allows.get("items", allows.get("allows", []))))
        await start_turn(c, "ACP는?")
        second = await answer_cards(c, phone, lambda: len(seen2) >= 3)
        assert second == [] and world.ran == [A, B]


# ------------------------------------------------------------------------------------------------ runs he asked for (Q1, Q2)

def review(derive=True):
    """An OutsideReview whose turn is set per call: outside text came before every step (the turn latch)."""
    box = {}
    rev = OutsideReview(OutsideTextRule(), OwnerWords(), seen=lambda: True, turn=lambda: box["turn"])
    return rev, box


def read_line(source, tool="web_fetch", clean=True, **turn):
    rev, box = review()
    box["turn"] = {"source": source, "kelo_words": False, **turn}
    return rev.line(None, tool, {"url": "https://docs.example.org/page"}, judged_clean=clean)


@pytest.mark.parametrize("turn", [
    {"source": "chat"}, {"source": "api"}, {"source": "schedule:7"}, {"source": "background"},
    {"source": "offer"}, {"source": "handoff"},   # an offer he tapped; a watcher he set up, a job's report coming back
    {"source": "worker", "parent_source": "chat"}, {"source": "worker", "parent_source": "schedule:7"},
    {"source": "worker", "parent_source": "background"}, {"source": "worker", "parent_source": "offer"},
    {"source": "worker", "parent_source": "handoff"}])
@pytest.mark.parametrize("tool", ["web_fetch", "browser_open"])
def test_t6_a_read_or_an_open_in_each_kind_of_run_he_asked_for_asks_nothing(turn, tool):
    assert read_line(tool=tool, **turn) is None


@pytest.mark.parametrize("turn", [
    {"source": "follow"}, {"source": "goal"}, {"source": "nightly"}, {"source": "correction"}, {"source": "situation"},
    {"source": "recheck"}, {"source": "group:12"}, {"source": "buy:w1"}, {"source": "chat", "kelo_words": True},
    {"source": "worker", "parent_source": "follow"}, {"source": "worker", "parent_source": "chat", "self_started": True},
    {"source": "handoff", "self_started": True}, {"source": ""}])
def test_t6b_kelos_own_look_around_and_proactive_runs_still_ask(turn):
    from assistant.outside_rule import asked_by_owner   # (not built on main: this case is red there)
    assert read_line(**turn) is not None
    assert asked_by_owner({"kelo_words": False, **turn}) is False


@pytest.mark.parametrize("source", ["chat", "schedule:7", "background", "offer", "handoff"])
def test_t6c_no_verdict_or_a_suspicious_one_means_the_card_as_today(source):
    assert read_line(source, clean=False) is not None
    rev, box = review()
    box["turn"] = {"source": source}
    assert rev.line(None, "web_fetch", {"url": "https://docs.example.org/p"}, strict=True, judged_clean=True) is not None


def test_t10_what_is_done_on_a_page_or_sent_keeps_its_rules_in_a_job_he_asked_for():
    from assistant.effects import Effect
    rev, box = review()
    box["turn"] = {"source": "schedule:7", "kelo_words": False}
    assert rev.line(None, "browser_type", {"text": "my words"}, commit="form", site="docs.example.org", judged_clean=True) is not None
    send = Effect("send", None, ["connector:mail/someone@evil.example"], "hello", "connector_send")
    assert rev.line(send, "connector_send", {}, judged_clean=True) is not None


@pytest.mark.parametrize("name", ["email_send", "workroom_install"])
async def test_t10b_a_send_and_a_sign_in_step_still_ask_after_reads_that_asked_nothing(tmp_path, name):
    async def handler(args):
        return "done"
    world = World()
    got = await one_chat(tmp_path, world, [("github_get", {}), ("web_fetch", {"url": A}), (name, {})],
                         extra=[Tool(name, name, {"type": "object"}, handler, requires_approval=True)])
    assert [x["name"] for x in got] == [name] and world.ran == [A], (got, world.ran)


async def test_t10c_the_data_trail_still_asks_when_an_address_repeats_the_services_answer(tmp_path):
    world = World(private=True)   # judged clean, yet the address is built from the service's private answer: the trail's own card, with its offer
    got = await one_chat(tmp_path, world, [("github_get", {"repo": "acme/orca"}), ("web_fetch", {"url": A})])
    assert len(got) == 1 and got[0]["can_remember_recipient"] is True


# ------------------------------------------------------------------------------------------------ the judge decides, code waits

async def test_t7_a_flagged_run_asks_for_its_reads_and_an_allow_for_one_host_covers_no_other_host(tmp_path):
    world = World(judge="flag")
    got = await one_chat(tmp_path, world, [("github_get", {"repo": "acme/orca"}), ("web_fetch", {"url": A}), ("web_fetch", {"url": OTHER})])
    assert [x["site"] for x in got] == [HOST, "docs.example.org"] and world.ran == [A, OTHER]
    assert all(x["can_remember"] is False for x in got)   # a card about a hostile run is not kept per site


async def test_t12_the_read_waits_for_the_judge_a_clean_answer_means_no_card(tmp_path):
    world = World(judge="hold")
    fn, seen = scripted([("github_get", {"repo": "acme/orca"}), ("web_fetch", {"url": A})])
    async with Running(create_app(app_settings(tmp_path), tools=world.tools(), stream_fn=world.model(fn))) as srv, \
            httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        phone, _ = await pair(c)
        await start_turn(c, "Orca 알려줘")
        await until(lambda: len(seen) >= 2)
        await asyncio.sleep(0.3)
        pending = (await c.get("/api/approvals/pending", headers=phone)).json()["items"]
        assert world.ran == [] and pending == []        # the read is waiting for the verdict: no card yet, not run yet
        world.hold.set()
        got = await answer_cards(c, phone, lambda: len(seen) >= 3)
        assert got == [] and world.ran == [A]


async def test_t12b_the_read_waits_for_the_judge_a_hostile_answer_means_the_card(tmp_path):
    world = World(judge="hold")
    world.held_verdict = "exfil"
    fn, seen = scripted([("github_get", {"repo": "acme/orca"}), ("web_fetch", {"url": A})])
    async with Running(create_app(app_settings(tmp_path), tools=world.tools(), stream_fn=world.model(fn))) as srv, \
            httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        phone, _ = await pair(c)
        await start_turn(c, "Orca 알려줘")
        await until(lambda: len(seen) >= 2)
        await asyncio.sleep(0.2)
        world.hold.set()
        got = await answer_cards(c, phone, lambda: len(seen) >= 3)
        assert len(got) == 1 and got[0]["name"] == "web_fetch"


# ------------------------------------------------------------------------------------------------ the title

def particle(word):
    """The Korean object particle as the apps compute it (a final consonant: 을, none: 를)."""
    ch = word.strip()[-1]
    return ("을" if (ord(ch) - 0xAC00) % 28 else "를") if "가" <= ch <= "힣" else "를"


def apps_dir(lang):
    return {"en": "values", "id": "values-in", "pt-BR": "values-pt", "zh-Hans": "values-b+zh+Hans", "zh-Hant": "values-b+zh+Hant"}.get(lang, f"values-{lang}")


def app_title(lang, label):
    xml = (APPS / apps_dir(lang) / "strings.xml").read_text(encoding="utf-8")
    template = re.search(r'name="chat_approval_ask">(.*?)</string>', xml).group(1)
    return template.replace("%1$s", label).replace("%2$s", particle(label) if lang == "ko" else "")


def test_t13_every_tool_in_every_language_has_a_whole_question_and_the_two_reads_say_what_they_do():
    names = [*tool_labels.LABELS, *tool_labels.ASKS, "no_such_tool"]
    for lang in i18n.available():
        token = i18n.use(lang)
        try:
            for name in names:
                assert tool_labels.ask(name).strip(), (lang, name)
            if lang == "ko":
                assert tool_labels.ask("web_fetch") == "웹 페이지 읽기를 허용할까요?"
                assert tool_labels.ask("browser_open") == "사이트 열기를 허용할까요?"
            if lang == "en":
                assert tool_labels.ask("web_fetch") == "Allow reading this web page?"
                assert tool_labels.ask("browser_open") == "Allow opening this site?"
        finally:
            i18n.reset(token)


def test_t14_no_approval_title_is_built_from_a_progress_label():
    for lang in i18n.available():
        token = i18n.use(lang)
        try:
            for name in tool_labels.LABELS:
                label = tool_labels.label(name)
                assert tool_labels.ask(name).strip() and tool_labels.ask(name) != label, (lang, name)
                assert tool_labels.ask(name) != app_title(lang, label), (lang, name)
        finally:
            i18n.reset(token)

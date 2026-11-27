"""A question about a route, a travel time or which line to take is answered from a map service's route planner read in the browser
(owner, 2026-11-26, item 23; the owner's Shanghai case of 2026-11-25: a browser job read nine travel articles and opened no map site).
The principle is one general sentence of the system prompt (no site names); the chat hands the look-up to a browser job as before; the
job's answer carries the values the planner page showed. Scripted fake models, a fake map page; no real model."""

import asyncio
import json
import random
import re
from pathlib import Path

import httpx
import pytest

from assistant import data_trail
from assistant.agent import Tool, ToolResult, run_agent
from assistant.agent.loop import AssistantText
from assistant.providers import Done, TextDelta, ToolCall
from assistant.server import create_app
from assistant.tools import humanize
from assistant.tools.browser import BrowserSession, browser_tools

from test_agent_profile import ShotPage, app_settings
from test_server import AUTH, Running, follow
from test_workers import Brain, call, one_worker, say, until

CONTENT = Path(__file__).resolve().parents[2] / "server" / "content"
PRINCIPLE = "comes from a map service's route planner read in the browser"


def lookup_paragraph() -> str:
    text = (CONTENT / "prompts" / "system.md").read_text(encoding="utf-8")
    return next(p for p in text.split("\n\n") if p.startswith("**Looking things up.**"))


# ------------------------------------------------------------------------------------------------ the prompt
def test_the_route_principle_is_one_general_sentence_of_the_lookup_rule():
    para = lookup_paragraph()
    assert PRINCIPLE in para                                                       # a route, time or line: a map planner in the browser
    assert "never from articles and never a distance or time you estimate" in para  # never an estimate
    assert "search for the map service people in that place use and open that result" in para   # chosen by search by default
    assert "or one you know serves the place" in para                             # or by knowledge
    assert "second source when one is at hand" in para                            # a cross-check when there is one
    assert "time, fare and stops as the site shows them" in para and "say when a value is not live" in para
    # the lookup rule and the browser exception still agree: reading pages is search + fetch and never a job; a site's own tool is
    # an action, which is what the browser is for
    assert "Use `web_search`, then `web_fetch`" in para and "A lookup that only reads pages is never a job." in para
    assert "a site's own tool working out the answer from what you enter" in para
    # general: no site, no address, no product name (the names below live only in this test)
    assert not re.search(r"\b[\w-]+\.(?:com|cn|kr|jp|net|org|io)\b", para)
    low = para.lower()
    assert not any(n in low for n in ("google", "apple", "naver", "kakao", "amap", "gaode", "baidu", "rome2rio", "citymapper", "waze"))
    trips = (CONTENT / "skills" / "trips" / "SKILL.md").read_text(encoding="utf-8")
    assert "Travel time between stops comes from a map service's route planner" in trips   # the trips skill does not contradict it


# ------------------------------------------------------------------------------------------------ the owner's case, chat + job
HOST = "https://www.mapsite.example"
CROSS = "https://www.routes.example/s/Hongqiao-Railway-Station/The-Bund"
RESULTS = (f"1. Map and route planner for the city\n{HOST}/\nPublic transport, driving and walking routes\n"
           f"2. Hongqiao Railway Station to The Bund: all ways to travel\n{CROSS}\nTrain, metro, taxi\n"
           "3. Ten ways to get around the city - travel blog\nhttps://blog.travel.example/getting-around\nOur tips")


def fake(name, out, **kw):
    async def handler(args):
        return out(args) if callable(out) else out
    return Tool(name, name, {"type": "object"}, handler, **kw)


def search(out):
    """A search tool as web_search is: it declares each result address it lists (data_trail.note_found), so a read or open of one of
    them, as listed, asks no card (p-search-result-fetch-no-card)."""
    async def handler(args):
        for url in re.findall(r"https?://[^\s]+", out):
            data_trail.note_found(url)
        return out
    return Tool("web_search", "web_search", {"type": "object"}, handler, untrusted=True, source="web")


def routes() -> list[str]:
    r = random.Random()
    return [f"Line {r.randint(1, 18)}: {r.randint(20, 70)} min, {r.randint(3, 9)} CNY, {r.randint(4, 16)} stops",
            f"Line {r.randint(1, 18)} then line {r.randint(1, 18)}: {r.randint(25, 80)} min, {r.randint(3, 9)} CNY, {r.randint(6, 20)} stops"]


def read_back(req) -> str:
    """The routes the last page reading showed, as the fake model copies them into its answer."""
    page = [m["content"] for m in req.messages if m.get("role") == "tool"][-1]
    return "; ".join(re.findall(r"Line [^\n]*stops", page))




def job_with_map_rule(req) -> bool:
    return PRINCIPLE in str(req.messages[0].get("content") or "")


async def test_a_route_question_is_read_from_a_map_planner_in_a_browser_job_not_from_articles(tmp_path):
    """The fake job does what its prompt says: with the route principle it opens the map site from the search results and types the
    owner's start and destination; without it (main before this card) it reads articles, as the job of 2026-11-25 did."""
    shown = routes()
    page = "Planner\n[ref=e5] textbox Start\n[ref=e6] textbox Destination\n[ref=e7] button Public transport\n" + "\n".join(shown)
    plan = [("web_search", {"query": "map service people in Shanghai use"}),
            ("browser_open", {"url": f"{HOST}/"}),
            ("browser_type", {"selector": "e5", "text": "上海虹桥站"}),
            ("browser_type", {"selector": "e6", "text": "外滩", "submit": True}),
            ("browser_click", {"selector": "e7"}),
            ("browser_read", {}),
            ("web_search", {"query": "Hongqiao Railway Station to The Bund routes"}),   # a second source to cross-check
            ("browser_open", {"url": CROSS}),
            ("browser_read", {})]
    articles = [("web_search", {"query": "Hongqiao to the Bund"})] + [("web_fetch", {"url": f"https://blog.travel.example/p{i}"}) for i in range(9)]

    def worker(req, n):
        steps = plan if job_with_map_rule(req) else articles
        if n < len(steps):
            return call(steps[n][0], steps[n][1], cid=f"w{n}")
        return call("report", {"status": "done", "summary": read_back(req) or "no route read"}, cid="wr")

    def chat(req, n):
        if req.messages[-1].get("role") == "tool":
            return say("지도 사이트에서 경로를 찾고 있어요.")
        return call("delegate", {"kind": "browser", "task": "Public transport from 上海虹桥站 to 外滩: routes with time, fare and stops"})

    brain = Brain(chat=chat, worker=worker, handoff=lambda r, n: say("경로를 찾았어요."))
    tools = [search(RESULTS),
             fake("web_fetch", "An article about getting around.", untrusted=True, source="web"),
             *(fake(n, page, untrusted=True, source="page") for n in ("browser_open", "browser_type", "browser_click", "browser_read"))]
    async def connect():                                                        # a copy with a browser (the fake tools stand in for its steps)
        return ShotPage(f"{HOST}/")
    app = create_app(app_settings(tmp_path, browser_worker=True, content_dir=str(CONTENT), home_dir=str(tmp_path / "home")), tools=tools, stream_fn=brain, with_worker_tools=True,
                     browser=BrowserSession(connect=connect))                   # the chat hands website work to a browser job (as today)
    cards: list[dict] = []
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await follow(c, (await c.post("/api/turns", json={"text": "상하이 홍차오역에서 와이탄까지 대중교통으로 어떻게 가?"})).json()["id"])

        async def finished():
            for item in (await c.get("/api/approvals/pending")).json()["items"]:   # the owner taps Allow on every card
                cards.append(item)
                await c.post(f"/api/approvals/{item['approval_id']}", json={"approve": True})
            w = await one_worker(c)
            return w if w["status"] in ("done", "failed", "blocked") else None
        done = await until(finished)
        detail = (await c.get(f"/api/workers/{done['id']}")).json()
    used = [tc["function"]["name"] for r in brain.calls["worker"] for m in r.messages if m.get("role") == "assistant"
            for tc in (m.get("tool_calls") or [])]
    assert job_with_map_rule(brain.calls["worker"][0]) and PRINCIPLE in str(brain.calls["chat"][0].messages[0]["content"])
    assert "web_fetch" not in used and "browser_open" in used                  # a map look-up, not article reads
    assert detail["report"]["summary"] == "; ".join(shown)                      # the values the planner page showed
    # cards: none. Opening an address from this run's search results asks nothing (p-search-result-fetch-no-card, owner items 22-23),
    # so the owner case is 0 cards.
    assert cards == [], cards


# ------------------------------------------------------------------------------------------------ a real browser on a fake planner page
def planner_html(shown: list[str]) -> str:
    rows = json.dumps(shown)
    return ("<!doctype html><meta charset=utf-8><title>Planner</title><h1>Planner</h1>"
            "<form role=search onsubmit='return false'><input id=from aria-label=Start><input id=to aria-label=Destination></form>"
            "<button id=transit>Public transport</button><div id=out></div><script>"
            f"const ROWS = {rows};"
            "transit.onclick = () => { if (!from.value || !to.value) { out.textContent = 'Enter both places'; return; }"
            " out.innerHTML = ROWS.map((r) => `<p>${from.value} to ${to.value}: ${r}</p>`).join(''); };</script>")


@pytest.fixture
async def planner():
    pw = pytest.importorskip("playwright.async_api")
    humanize.configure(enabled=False)
    shown = routes()
    async with pw.async_playwright() as p:
        try:
            b = await p.chromium.launch(headless=True)
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"no Playwright Chromium here ({type(e).__name__})")
        ctx = await b.new_context()

        async def serve(route):
            await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=planner_html(shown))
        await ctx.route("https://**/*", serve)
        yield await ctx.new_page(), shown
        await b.close()
    humanize.configure(reset=True)


async def test_the_answer_carries_the_routes_the_planner_page_showed(planner):
    page, shown = planner

    async def connect():
        return page
    s = BrowserSession(connect=connect, resolver=lambda h, p, *a, **k: [(2, 1, 6, "", ("93.184.216.34", p))])
    steps = [("browser_open", {"url": f"{HOST}/"}), ("browser_type", {"selector": "#from", "text": "上海虹桥站"}),
             ("browser_type", {"selector": "#to", "text": "外滩"}), ("browser_click", {"selector": "#transit"}), ("browser_read", {})]
    it = iter(steps)

    async def model(provider, request, **kw):
        step = next(it, None)
        events = [ToolCall(f"c{steps.index(step)}", step[0], json.dumps(step[1], ensure_ascii=False)), Done("tool_calls")] if step \
            else [TextDelta(read_back(request)), Done("stop")]
        for ev in events:
            yield ev

    asked: list[str] = []

    async def approve(req):
        asked.append(req.name)
        return True
    answer, results = [], []
    async for ev in run_agent("p", "m", [{"role": "user", "content": "route"}], browser_tools(s), approve=approve, max_steps=20,
                              stream_fn=model):
        if isinstance(ev, AssistantText):
            answer.append(ev.text)
        elif isinstance(ev, ToolResult):
            results.append(ev)
    assert not any(r.is_error for r in results), [(r.name, r.output[:200]) for r in results if r.is_error]
    assert "".join(answer) == "; ".join(shown) and asked == []                  # the page's values; typing and clicking ask nothing

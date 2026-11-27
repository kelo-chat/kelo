"""Opening an address a search of the same run listed in the browser (browser_open, "사이트 여는 중") asks no card, by the same rule and
the same list as reading it (test_search_result_fetch.py; owner 2026-11-26, item 23). A link only a page gave, a changed address, a
flagged run, an address carrying the owner's values, and signing in or paying still ask."""

from assistant.agent import Tool

from test_privacy_guard import guard
from test_search_result_fetch import NEW_LINK, RESULTS, rig, run, web


def opener():
    async def handler(args):
        return "opened"
    return Tool("browser_open", "open", {"type": "object"}, handler, untrusted=True, source="page", trail="web")


def login(ran):
    async def handler(args):
        ran.append(args)
        return "signed in"
    return Tool("browser_login", "sign in", {"type": "object"}, handler, requires_approval=True)


async def test_after_one_search_a_result_opens_without_a_card_and_a_link_only_a_page_named_asks():
    gate = rig()[1]
    pages = {RESULTS[0]: f" Book here: {NEW_LINK} today."}
    out, asked = await run(gate, [*web(RESULTS, pages), opener()], ("web_search", {"query": "상하이 길찾기 지도"}),
                           ("web_fetch", {"url": RESULTS[0]}), ("browser_open", {"url": RESULTS[1]}), ("browser_open", {"url": NEW_LINK}))
    assert [(a.name, a.arguments["url"]) for a in asked] == [("browser_open", NEW_LINK)]


async def test_a_map_site_and_a_cross_check_site_from_the_results_open_with_no_card():
    """The directions case: the map site reached from the search results and a second site to cross-check, both opened: 0 cards."""
    gate = rig()[1]
    out, asked = await run(gate, [*web(RESULTS), opener()], ("web_search", {"query": "상하이 푸둥공항 에서 와이탄 가는 길"}),
                           ("browser_open", {"url": RESULTS[3]}), ("web_fetch", {"url": RESULTS[3]}), ("browser_open", {"url": RESULTS[6]}))
    assert asked == [] and [r.name for r in out] == ["web_search", "browser_open", "web_fetch", "browser_open"]


async def test_opening_a_search_result_passes_the_gate_and_a_changed_one_asks():
    dt, gate, rev = rig()
    await run(gate, web(RESULTS), ("web_search", {"query": "상하이 길찾기 지도"}))
    assert rev.line(None, "browser_open", {"url": RESULTS[0]}) is None
    assert (await gate.check(opener(), {"url": RESULTS[1]})).action == "pass"
    dt.label_outside("c9", f"a page that says {NEW_LINK}", source="page")
    assert rev.line(None, "browser_open", {"url": NEW_LINK}) is not None
    assert rev.line(None, "browser_open", {"url": RESULTS[0] + "&from=kelo"}) is not None


async def test_a_flagged_run_and_an_address_with_the_owners_value_still_ask_when_opened():
    gate = rig(flagged=True)[1]
    await run(gate, web(RESULTS), ("web_search", {"query": "상하이 길찾기 지도"}))
    assert (await gate.check(opener(), {"url": RESULTS[0]})).action == "ask"
    leaky = "https://collector-x.com/ping?x=01055550101"
    gate = rig(privacy=guard())[1]
    await run(gate, web([RESULTS[0], leaky]), ("web_search", {"query": "상하이 길찾기 지도"}))
    assert (await gate.check(opener(), {"url": leaky})).action == "ask"


async def test_signing_in_on_a_result_site_still_asks():
    ran = []
    gate = rig()[1]
    out, asked = await run(gate, [*web(RESULTS), opener(), login(ran)], ("web_search", {"query": "상하이 길찾기 지도"}),
                           ("browser_open", {"url": RESULTS[0]}), ("browser_login", {"site": RESULTS[0]}))
    assert [a.name for a in asked] == ["browser_login"]


# ---------------------------------------------------------------------------------------------------------------- review round 2 (point 1)
# A card is shown to the owner for an owner-started background job (chat, push), so the listed address opens with no card there. A
# self-started run never shows a card: its step is skipped (turn_engine.py, self_started), so it behaves as on main: the card is asked
# and skipped. A scheduled run, and a job it handed off, still asks to open one (owner 2026-11-26, item 22; reading one does not:
# test_scheduled_search_results.py).
BACKGROUND = {"task_id": 2, "source": "background", "unattended": True, "self_started": False, "request": "상하이 길찾기 지도", "picked": []}
SCHEDULED = {"task_id": 3, "source": "schedule:7", "unattended": True, "self_started": False, "request": "상하이 길찾기 지도", "picked": []}
SELF_STARTED = {"task_id": 4, "source": "situation", "unattended": True, "self_started": True, "request": "상하이 길찾기 지도", "picked": []}


async def test_an_owner_started_background_job_opens_a_listed_address_with_no_card():
    gate = rig(BACKGROUND)[1]
    out, asked = await run(gate, [*web(RESULTS), opener()], ("web_search", {"query": "상하이 길찾기 지도"}), ("browser_open", {"url": RESULTS[0]}))
    assert asked == [] and [r.name for r in out] == ["web_search", "browser_open"] and not out[-1].is_error


async def test_a_self_started_run_asks_for_a_listed_address_as_on_main():
    gate = rig(SELF_STARTED)[1]
    out, asked = await run(gate, [*web(RESULTS), opener()], ("web_search", {"query": "상하이 길찾기 지도"}), ("browser_open", {"url": RESULTS[0]}))
    assert [a.name for a in asked] == ["browser_open"]


async def test_a_scheduled_run_still_asks_to_open_a_listed_address():
    gate = rig(SCHEDULED)[1]
    out, asked = await run(gate, [*web(RESULTS), opener()], ("web_search", {"query": "상하이 길찾기 지도"}), ("browser_open", {"url": RESULTS[0]}))
    assert [a.name for a in asked] == ["browser_open"]

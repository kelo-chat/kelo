"""A slider on a human check is one of the agent's own tries (owner decision on human checks: the agent tries at most CHECK_TRIES times
itself, then the user; no outside solving service). browser_human_check drags on the check itself only, like its click; the page
reading after a drag counts as one try. A fake page with a slider, against a fake mouse and in a real browser."""

import pytest

from assistant.tools import humanize
from assistant.tools.browser import BrowserSession
from assistant.tools.browser_more import BrowserExtras
from assistant.tools.challenge import CHECK_TRIES

from test_browser_more import TryPage, probe, session_for

# a slider check drawn into the page (a mark of a check vendor, shown at a usable size): picture 800 px wide, page 1280 px (scale 1.6)
SLIDER = probe(marks={"geetest": {"x": 100, "y": 200, "w": 320, "h": 160, "shown": True}})


class SliderPage(TryPage):
    """TryPage with a mouse that can press, move and let go (a drag)."""

    def __init__(self, probe_value):
        super().__init__(probe_value)
        self.drags, self.clears, page = [], False, self

        class Mouse:
            async def click(self, x, y, **kw): page.clicks.append((round(x), round(y)))
            async def move(self, x, y, **kw): page.drags.append(("move", round(x), round(y)))
            async def down(self, **kw): page.drags.append(("down",))
            async def up(self, **kw):
                page.drags.append(("up",))
                if page.clears:                                                 # the slider reached its end: the check goes away
                    page.probe_value = probe()

        self.mouse = Mouse()


@pytest.fixture
def plain_moves():
    humanize.configure(enabled=False)
    yield
    humanize.configure(reset=True)


def check_tool(s):
    return {x.name: x for x in BrowserExtras(s).tools()}["browser_human_check"]


async def test_the_agent_drags_a_slider_on_the_check_only_and_the_reading_after_counts_as_a_try(plain_moves):
    page = SliderPage(SLIDER)
    s = session_for(page)
    s.settle_seconds = 0
    t = check_tool(s)
    assert "drag" in t.parameters["properties"]["action"]["enum"] and "path" in t.parameters["properties"]
    assert not t.requires_approval                                               # the agent's own try: no card, as for its click
    assert "solving services" in t.description and "slider" in t.description
    path = [{"x": 70, "y": 200}, {"x": 240, "y": 200}]                          # picture px: 112..384 page px, inside the check
    assert f"{CHECK_TRIES} of {CHECK_TRIES} tries left" in await s.snapshot()   # the check is seen
    assert "look at the picture first" in await t.handler({"action": "drag", "path": path}) and page.drags == []
    shot = await t.handler({"action": "look"})
    assert "drag" in shot.head and "x 62-262, y 125-225" in shot.head
    out = await t.handler({"action": "drag", "path": [{"x": 70, "y": 200}, {"x": 700, "y": 450}]})
    assert "outside the human check" in out and page.drags == []               # never a drag across the rest of the page
    assert "path must list" in await t.handler({"action": "drag", "path": [{"x": 70, "y": 200}]})
    out = await t.handler({"action": "drag", "path": path})
    assert page.drags[0] == ("move", 112, 320) and ("down",) in page.drags and page.drags[-1] == ("up",)
    assert ("move", 384, 320) in page.drags and f"{CHECK_TRIES - 1} of {CHECK_TRIES} tries left" in out   # the drag used one try
    out = await t.handler({"action": "drag", "path": path})                    # still there: one more try used
    assert "It needs the user now" in out                                       # tries used up: the user, as for clicks


async def test_a_drag_that_clears_the_check_says_it_is_gone(plain_moves):
    page = SliderPage(SLIDER)
    s = session_for(page)
    s.settle_seconds = 0
    t = check_tool(s)
    assert "tries left" in await s.snapshot()                                   # the check is seen
    await t.handler({"action": "look"})
    page.clears = True                                                          # the drag below clears it
    out = await t.handler({"action": "drag", "path": [{"x": 70, "y": 200}, {"x": 240, "y": 200}]})
    assert "The human check is gone" in out


# ------------------------------------------------------------------------------------------------ a real browser, a fake slider page
SLIDER_HTML = """<!doctype html><meta charset=utf-8><title>Planner</title><body style="margin:0">
<h1>Planner</h1><p id=state>locked</p>
<div class="geetest_box" id=box style="position:absolute;left:100px;top:200px;width:320px;height:160px;background:#eee">
 <div id=track style="position:absolute;left:10px;top:60px;width:300px;height:40px;background:#ccc">
  <div id=knob style="position:absolute;left:0;top:0;width:40px;height:40px;background:#36c"></div></div></div>
<script>
let down = false, x0 = 0;
knob.addEventListener('mousedown', (e) => { down = true; x0 = e.clientX; });
addEventListener('mousemove', (e) => { if (down) knob.style.left = Math.max(0, Math.min(260, e.clientX - x0)) + 'px'; });
addEventListener('mouseup', () => { if (!down) return; down = false;
  if (parseInt(knob.style.left) >= 240) { box.remove(); state.textContent = 'open'; } else { knob.style.left = '0px'; } });
</script>"""


@pytest.fixture
async def slider_page():
    pw = pytest.importorskip("playwright.async_api")
    humanize.configure(enabled=False)
    async with pw.async_playwright() as p:
        try:
            b = await p.chromium.launch(headless=True)
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"no Playwright Chromium here ({type(e).__name__})")
        c = await b.new_context(viewport={"width": 1280, "height": 800})

        async def serve(route):
            await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=SLIDER_HTML)
        await c.route("https://**/*", serve)
        yield await c.new_page()
        await b.close()
    humanize.configure(reset=True)


async def test_a_slider_check_in_a_real_page_is_passed_by_the_agents_own_drag(slider_page):
    async def connect():
        return slider_page
    s = BrowserSession(connect=connect, resolver=lambda h, p, *a, **k: [(2, 1, 6, "", ("93.184.216.34", p))])
    s.settle_seconds = 0
    t = check_tool(s)
    first = await s.open("https://www.planner.example/")
    assert f"{CHECK_TRIES} of {CHECK_TRIES} tries left" in first
    shot = await t.handler({"action": "look"})
    w = int(shot.head.split("), ")[1].split("x")[0])                           # the picture's width
    k = w / 1280                                                                # page px -> picture px
    knob, end = (130 * k, 280 * k), (390 * k, 280 * k)                          # the knob's middle, and the track's end
    out = await t.handler({"action": "drag", "path": [{"x": knob[0], "y": knob[1]}, {"x": end[0], "y": end[1]}]})
    assert "The human check is gone" in out and "open" in out

"""One Allow for a repeated step of one task (tools/task_permission.py) and how it covers the browser's committing steps."""

import asyncio

import pytest

from assistant import tool_labels
from assistant.agent import current_approval
from assistant.tools.browser import BrowserSession, browser_tools
from assistant.tools.task_permission import TaskGrants, task_permission_tools
from assistant.workers import current_turn, current_worker


class Field:
    """A text field read by its structure (what TARGET_JS gives a plain input). A step on a field that cannot be read fails closed
    (hc-final-a: a typed value there is treated as a password), so the fake page must say what the field is."""

    def __init__(self, page, sel):
        self.page, self.sel = page, sel

    async def evaluate(self, js, timeout=None):
        if not self.sel.startswith("#"):
            raise LookupError(self.sel)   # buttons and links: unreadable here, judged by their words (the fake judge)
        return {"structure_read": True, "handler_src": "", "link_target": "", "secure_form": False, "in_form": False, "tag": "input",
                "type": "text", "role": "", "text": "", "words": self.sel, "attrs": "", "href": "", "editable": True, "autocomplete": "",
                "name": self.sel.lstrip("#"), "submits": False, "search_form": False, "form_personal": 0, "form_message": 0,
                "url": self.page.url, "title": "체험단"}


class Page:
    def __init__(self, url):
        self.url, self.calls = url, []

    def is_closed(self): return False
    async def title(self): return "체험단"
    async def evaluate(self, js): return "text"
    async def goto(self, url, **kw): self.url = url
    async def click(self, sel, **kw): self.calls.append(sel)
    async def wait_for_load_state(self, *a, **kw): pass
    def locator(self, sel): return Locator(self, sel)


class Locator:
    def __init__(self, page, sel):
        self.first = Field(page, sel)


async def setup(url="https://www.musinsa.com/campaign", alive=None):
    page = Page(url)

    async def connect(): return page
    sess = BrowserSession(connect=connect)
    await sess.page()
    live = {"turn:t1", "turn:t2", "job:w1"} if alive is None else alive
    grants = TaskGrants(alive=lambda s: s in live)
    tools = {t.name: t for t in browser_tools(sess, grants=grants)}
    return page, sess, grants, tools, live


@pytest.fixture
def in_turn():
    tok = current_turn.set({"task_id": 7, "turn_id": "t1", "source": "chat", "unattended": False})
    yield
    current_turn.reset(tok)


async def test_covered_steps_go_through_without_a_card_and_payments_still_ask(in_turn):
    page, sess, grants, tools, _ = await setup()
    click, type_ = tools["browser_click"].auto_approve, tools["browser_type"].auto_approve
    assert not await click({"selector": "text=신청하기"})                       # nothing allowed yet: a card
    used = []
    grants.on_use = lambda g, tool, kind, host: used.append((tool, kind, host))
    grants.add(site="musinsa.com", kind="apply", action="체험단 신청", max_count=30)
    assert await click({"selector": "text=신청하기"})
    assert await click({"selector": "text=제출"})                               # the form's own submit is part of applying
    assert await type_({"selector": "#phone", "text": "010-1234-5678"})        # the applicant's details
    assert used[0] == ("browser_click", "apply", "www.musinsa.com")
    # never covered: paying, signing up, account changes, deleting (a password field asks by its type: test_commits)
    assert not await click({"selector": "text=회원가입"})
    assert not await click({"selector": "text=비밀번호 변경"})
    assert not await click({"selector": "text=삭제"})
    assert grants.active()[0]["used"] == 1     # the apply click; a submit the judge says does nothing of the kinds needs no grant


async def test_a_reply_permission_has_no_count(in_turn):
    _, _, grants, tools, _ = await setup()
    g = grants.add(site="musinsa.com", kind="apply", action="체험단 신청", max_count=2)
    click = tools["browser_click"].auto_approve
    for _ in range(5):
        assert await click({"selector": "text=신청하기"})                       # past the 2 asked for: no count (owner 2026-11-22 21:16)
    assert await tools["browser_type"].auto_approve({"selector": "#name", "text": "a@b.co"})   # details still fill in
    assert g.used == 5 and grants.active()[0]["max_count"] == 5               # the Work page shows "5 of 5 done", never "5 of 2"


async def test_a_reply_permission_has_no_step_count(in_turn):
    _, _, grants, tools, _ = await setup()
    grants.add(site="musinsa.com", kind="apply", action="체험단 신청", max_count=1)
    type_ = tools["browser_type"].auto_approve
    for _ in range(11):                                                        # the old cap: 10 covered steps per item
        assert await type_({"selector": "#email", "text": "4111 1111 1111 1111"})


async def test_another_site_asks(in_turn):
    page, _, grants, tools, _ = await setup()
    grants.add(site="musinsa.com", kind="apply", action="체험단 신청", max_count=30)
    assert await tools["browser_click"].auto_approve({"selector": "text=신청하기"})
    page.url = "https://store.musinsa.com/x"                                   # the same registrable domain
    assert await tools["browser_click"].auto_approve({"selector": "text=신청하기"})
    page.url = "https://other-shop.example/campaign"
    assert not await tools["browser_click"].auto_approve({"selector": "text=신청하기"})


async def test_it_ends_with_its_task_and_does_not_reach_other_tasks(in_turn):
    _, _, grants, tools, live = await setup()
    grants.add(site="musinsa.com", kind="apply", action="체험단 신청", max_count=30)
    click = tools["browser_click"].auto_approve
    tok = current_turn.set({"task_id": 8, "turn_id": "t2"})
    try:
        assert not await click({"selector": "text=신청하기"})                   # another reply: not covered
    finally:
        current_turn.reset(tok)
    assert await click({"selector": "text=신청하기"})
    grants.end("turn:t1")                                                      # the reply is over
    assert grants.active() == []
    assert not await click({"selector": "text=신청하기"})


async def test_a_finished_task_is_noticed_without_being_told(in_turn):
    _, _, grants, tools, live = await setup()
    grants.add(site="musinsa.com", kind="apply", action="체험단 신청", max_count=30)
    live.discard("turn:t1")
    assert not await tools["browser_click"].auto_approve({"selector": "text=신청하기"})


async def test_a_job_started_by_the_task_inherits_it_and_keeps_it_after_the_reply_ends(in_turn):
    _, _, grants, tools, live = await setup()
    g = grants.add(site="musinsa.com", kind="apply", action="체험단 신청", max_count=3)
    assert grants.inherit("turn:t1", "job:w1") == 1
    grants.end("turn:t1")
    tok = current_worker.set("w1")
    try:
        assert await tools["browser_click"].auto_approve({"selector": "text=신청하기"})
        assert grants.active()[0]["jobs"] == ["w1"]
        live.discard("job:w1")                                                 # the job finished
        assert not await tools["browser_click"].auto_approve({"selector": "text=신청하기"})
    finally:
        current_worker.reset(tok)
    assert g.used == 1


async def test_revoking_stops_it_at_once(in_turn):
    _, _, grants, tools, _ = await setup()
    g = grants.add(site="musinsa.com", kind="apply", action="체험단 신청", max_count=30)
    assert grants.revoke(g.id) and not grants.revoke(g.id)
    assert not await tools["browser_click"].auto_approve({"selector": "text=신청하기"})


async def test_the_tool_asks_once_and_refuses_payments(in_turn):
    page, sess, grants, _, _ = await setup()
    tool = task_permission_tools(grants, sess.current_host, lambda: 7)[0]
    assert tool.requires_approval
    assert tool.auto_approve is None                              # no auto-approve: the card always shows, whatever the words
    ok = {"site": "musinsa.com", "kind": "apply", "action": "체험단 신청", "max_count": 30}
    assert tool.validate(ok) is None
    assert "checkout_review" in tool.validate({**ok, "kind": "pay"})
    assert "sign-ups and account changes always ask" in tool.validate({**ok, "kind": "account"})   # the kind is an enum: no word of the action decides
    assert "max_count" in tool.validate({**ok, "max_count": 0})
    assert "not on other-shop.example" in tool.validate({**ok, "site": "other-shop.example"})
    tok = current_approval.set(("", ""))
    try:
        out = await tool.handler(ok)
    finally:
        current_approval.reset(tok)
    assert "ALLOWED" in out and grants.active()[0]["task_id"] == 7
    assert "30" not in await tool.describe(ok) and "until this reply ends" in await tool.describe(ok)   # no number: no count


async def test_the_owners_words_never_skip_the_card_of_a_permission(in_turn):
    # 2026-11-11 "다 신청해" skipped the card; 2026-11-16 (docs/no-word-lists.md): the Allow is the owner's word, never their chat text
    page, sess, grants, _, _ = await setup()
    said = ["카카오체험단 처음 체험단 페이지에서 맨 아래 내리면 전체보기있어. 최신등록순으로 다 신청해"]
    tool = task_permission_tools(grants, sess.current_host, lambda: 7, owner_request=lambda: said[0])[0]
    assert tool.auto_approve is None
    ok = {"site": "musinsa.com", "kind": "apply", "action": "체험단 신청", "max_count": 471, "all": True, "targets": ["a"] * 471}
    assert "until this reply ends" in await tool.describe(ok)              # the card shows every item it covers, no count


def test_the_card_asks_a_whole_question_with_the_plan():
    from assistant import i18n
    args = {"site": "https://www.musinsa.com/", "kind": "apply", "action": "체험단 신청", "max_count": 30}
    tok = i18n.use("ko")
    try:
        assert tool_labels.ask("request_task_permission", args) == "이 답변을 마칠 때까지 musinsa.com에서 체험단 신청, 해도 될까요?"
    finally:
        i18n.reset(tok)
    assert tool_labels.ask("request_task_permission", args) == "Until this reply ends, 체험단 신청 on musinsa.com. Go ahead?"
    assert tool_labels.ask("request_task_permission") == tool_labels.ask("no_such_tool") != ""   # no plan to name: the common question, never ""
    assert tool_labels.ask("browser_click") == "Click this on the page?"


# ---- through the server: the card's question, the list, the end of the task
async def test_the_server_asks_the_plan_lists_it_while_the_reply_runs_and_drops_it_after(tmp_path):
    import httpx

    from assistant.agent import Tool
    from assistant.server import create_app
    from test_agent_profile import app_settings
    from test_handover import scripted, waiting_item
    from test_server import AUTH, Running, follow
    from test_workers import call, say

    holder, seen = {}, []

    async def allow(args):
        holder["app"].state.task_grants.add(site=args["site"], kind=args["kind"], action=args["action"], max_count=args["max_count"])
        return "ALLOWED"

    async def peek(args):
        seen.append(holder["app"].state.task_grants.active())
        return "ok"

    plan = {"site": "musinsa.com", "kind": "apply", "action": "체험단 신청", "max_count": 30}
    fn = scripted(call("request_task_permission", plan, cid="p1"), call("peek", {}, cid="k1"), say("신청할게요."))
    tools = [Tool("request_task_permission", "x", {"type": "object"}, allow, requires_approval=True),
             Tool("peek", "x", {"type": "object"}, peek)]
    app = holder["app"] = create_app(app_settings(tmp_path), tools=tools, stream_fn=fn)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        tid = (await c.post("/api/turns", json={"text": "무신사 체험단 다 신청해줘"})).json()["id"]
        item = await waiting_item(c)
        assert item["ask"] == "이 답변을 마칠 때까지 musinsa.com에서 체험단 신청, 해도 될까요?"
        await c.post(f"/api/approvals/{item['approval_id']}", json={"approve": True})
        await follow(c, tid)
        assert seen and seen[0][0]["site"] == "musinsa.com" and seen[0][0]["max_count"] == 30
        assert (await c.get("/api/task-permissions")).json() == {"items": []}      # the reply is over: so is its permission
        hist = (await c.get("/api/approvals/history")).json()["items"]
        assert any(h["tool"] == "request_task_permission" and h["decision"].startswith("allowed") for h in hist)
        assert (await c.delete("/api/task-permissions/tpnope")).status_code == 404
        g = app.state.task_grants.add(site="musinsa.com", kind="apply", action="x", max_count=1, scope="turn:gone")
        assert (await c.delete(f"/api/task-permissions/{g.id}")).json() == {"ok": True}


async def test_a_job_the_reply_hands_the_work_to_keeps_the_permission_after_the_reply_ends(tmp_path):
    import asyncio

    import httpx

    from assistant.agent import Tool
    from assistant.server import create_app
    from test_agent_profile import app_settings
    from test_server import AUTH, Running, follow
    from test_workers import Brain, call, one_worker, say

    holder, seen = {}, []

    async def allow(args):
        holder["app"].state.task_grants.add(site="musinsa.com", kind="apply", action="체험단 신청", max_count=30)
        return "ALLOWED"

    async def peek(args):
        seen.append(holder["app"].state.task_grants.active())
        return "ok"

    def chat(req, n):
        return [call("request_task_permission", {}, cid="p1"), call("delegate", {"task": "체험단 신청", "kind": "general"}, cid="d1"),
                say("맡겼어요.")][min(n, 2)]

    gate = asyncio.Event()

    async def worker(req, n):
        if n == 0:
            await gate.wait()
            return call("peek", {}, cid="k1")
        return call("report", {"status": "done", "summary": "다 했어요."})

    brain = Brain(chat=chat, worker=worker)
    tools = [Tool("request_task_permission", "x", {"type": "object"}, allow), Tool("peek", "x", {"type": "object"}, peek)]
    app = holder["app"] = create_app(app_settings(tmp_path), tools=tools, stream_fn=brain, with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await follow(c, (await c.post("/api/turns", json={"text": "체험단 다 신청해줘"})).json()["id"])
        w = await one_worker(c)
        gate.set()                                       # the chat reply is over; the job now works under the permission
        await one_worker(c, "done")
        assert seen and seen[0][0]["jobs"] == [w["id"]] and seen[0][0]["action"] == "체험단 신청"
        assert app.state.task_grants.active() == []      # the job is done: so is the permission


# ---- many items on many sites: one card with the real count and the list ("all of them" is never approved in chunks)
class ReadablePage(Page):
    """A page whose elements can be read (commits.TARGET_JS): selector -> what the element is."""

    def __init__(self, url, elements):
        super().__init__(url)
        self.elements = elements

    def locator(self, selector):
        page = self

        class First:
            async def evaluate(self, js, timeout=None):
                info = page.elements.get(selector)
                if info is None:
                    raise RuntimeError("no such element")
                return {"url": page.url, "title": "", "tag": "button", "type": "", "role": "", "words": "", "attrs": "", "href": "",
                        "in_form": False, "submits": False, **info}

        class Loc:
            first = First()
        return Loc()


async def readable_setup(url, elements):
    page = ReadablePage(url, elements)

    async def connect(): return page
    sess = BrowserSession(connect=connect)
    await sess.page()
    grants = TaskGrants(alive=lambda s: s in {"turn:t1", "job:w1"})
    return page, sess, grants, {t.name: t for t in browser_tools(sess, grants=grants)}


async def test_opting_out_is_its_own_low_risk_kind_judged_the_same_on_every_retry():
    from assistant.tools.commits import kind_of_verdict
    from fake_judge import verdict
    info = {"url": "https://news.example/email-preferences", "title": "", "text": "Submit", "tag": "button", "submits": True, "in_form": True}
    assert kind_of_verdict(verdict("opts_out"), info) == "optout"
    assert kind_of_verdict(verdict("deletes"), info) == "delete"                 # closing a paid plan stays a deletion
    assert kind_of_verdict(verdict("opts_out", "deletes"), info) == "delete"
    assert kind_of_verdict(verdict(), info) == ""                                # a button the judge says does nothing of the kinds goes on


async def test_one_permission_covers_the_same_step_across_many_sites_with_the_real_count(in_turn):
    page, sess, grants, tools = await readable_setup("https://a-news.example/unsubscribe", {"#go": {"text": "Unsubscribe"}})
    click = tools["browser_click"].auto_approve
    assert not await click({"selector": "#go"})                                    # nothing allowed: a card
    targets = [f"Sender {i} <news@site{i}.example>" for i in range(150)]
    sites = ["a-news.example", "b-news.example", *[f"site{i}.example" for i in range(148)]]
    g = grants.add(kind="optout", action="구독 취소", max_count=20, sites=sites, all_found=True, targets=targets, what="홍보 메일 보낸 곳")
    assert g.max_count == 150                                                      # all of them: the number found, not a cap of 20
    assert await click({"selector": "#go"}) and await click({"selector": "#go"})   # a confirm step on the same site
    assert g.used == 1                                                             # one item per site
    page.url = "https://b-news.example/optout"
    assert await click({"selector": "#go"}) and g.used == 2
    page.url = "https://unknown.example/unsubscribe"
    assert not await click({"selector": "#go"})                                    # a site that is not in the list asks
    assert grants.progress("turn:t1") == (2, 150)


async def test_another_kind_follows_the_same_flow_across_sites_with_no_count(in_turn):
    page, sess, grants, tools = await readable_setup("https://one.example/invite", {"#no": {"text": "Delete"}})
    click = tools["browser_click"].auto_approve
    g = grants.add(kind="delete", action="초대 삭제", max_count=2, sites=["one.example", "two.example", "three.example"],
                   targets=["one", "two", "three"])
    assert g.max_count == 2                                                        # not "all": the number asked for, shown as progress
    for host in ("one.example", "two.example", "three.example"):
        page.url = f"https://{host}/invite"
        assert await click({"selector": "#no"})                                    # the 3rd site too: no count in a reply
    assert g.used == 3
    assert not grants.add(kind="delete", action="x", max_count=5, sites=["one.example"], from_links=True, all_found=True,
                          targets=["a"]).from_links                                # links only for low-risk kinds


async def test_from_links_covers_sites_the_users_own_data_links_to_up_to_the_number_on_the_card(in_turn):
    page, sess, grants, tools = await readable_setup("https://c-news.example/u", {"#go": {"text": "Unsubscribe"}})
    click = tools["browser_click"].auto_approve
    g = grants.add(kind="optout", action="opt out", max_count=1, from_links=True, all_found=True, targets=["c"])
    assert not await click({"selector": "#go"})                                    # no link read leads there yet
    assert grants.note_links("From: x\n\nTo stop: https://c-news.example/u?id=1 or https://d-news.example/x") == 2
    assert await click({"selector": "#go"})
    page.url = "https://d-news.example/x"
    assert not await click({"selector": "#go"}) and g.max_count == 1               # one past the card's 1 linked site: asks (owner 20:06)
    grants.end("turn:t1")
    assert grants.active() == []


async def test_the_card_names_what_the_user_sees_never_the_selector_and_warns_by_kind(in_turn):
    from assistant import i18n
    page, sess, grants, tools = await readable_setup("https://deals.example/prefs", {
        "text=Unsubscribe from all deal emails": {"text": "Unsubscribe from all deal emails", "tag": "label"},
        "label:has-text('Unsubscribe from all deal emails')": {"text": "Unsubscribe from all deal emails", "tag": "label"},
    })
    click = tools["browser_click"]
    sel = "text=Unsubscribe from all deal emails"
    assert not await click.auto_approve({"selector": sel})
    tok = i18n.use("ko")
    try:
        text = await click.describe({"selector": sel})
    finally:
        i18n.reset(tok)
    assert "text=" not in text and "Unsubscribe from all deal emails" in text and "deals.example" in text
    assert "삭제" not in text and "보내거나" not in text                            # an opt-out, said as one
    first = await click.describe({"selector": sel})
    other = "label:has-text('Unsubscribe from all deal emails')"
    assert not await click.auto_approve({"selector": other})
    assert (await click.describe({"selector": other})) == first                   # the same words for the same element
    # a selector that cannot be read and quotes nothing from the page: "a button", never the selector itself
    soup = "button, input[type=submit], div > span:nth-child(2)"
    await click.auto_approve({"selector": soup})
    assert "nth-child" not in await click.describe({"selector": soup}) and "input[" not in await click.describe({"selector": soup})


async def test_a_failed_click_tried_again_with_another_selector_for_the_same_element_does_not_ask_again(in_turn):
    page, sess, grants, tools = await readable_setup("https://deals.example/prefs", {
        "text=Unsubscribe": {"text": "Unsubscribe"}, "button:has-text('Unsubscribe')": {"text": "Unsubscribe"},
        "text=Delete account": {"text": "Delete account"},
    })
    click = tools["browser_click"]
    assert not await click.auto_approve({"selector": "text=Unsubscribe"})          # the card: the user allows it

    async def fail(selector):
        raise RuntimeError("element is not visible")
    sess.click = fail
    try:
        await click.handler({"selector": "text=Unsubscribe"})
    except RuntimeError:
        pass
    assert await click.auto_approve({"selector": "button:has-text('Unsubscribe')"})   # the same button: no second card
    assert not await click.auto_approve({"selector": "text=Delete account"})          # another element still asks


def test_the_card_for_many_items_names_where_and_what_and_shows_the_list():
    from assistant import i18n
    args = {"kind": "optout", "action": "구독 취소", "max_count": 5, "sites": ["a.example", "b.example"], "all": True,
            "targets": [f"보낸 곳 {i}" for i in range(37)], "what": "홍보 메일 보낸 곳"}
    tok = i18n.use("ko")
    try:
        assert tool_labels.ask("request_task_permission", args) == "이 답변을 마칠 때까지 사이트 2곳에서 구독 취소, 해도 될까요?"
    finally:
        i18n.reset(tok)
    assert tool_labels.ask("request_task_permission", args) == "Until this reply ends, 구독 취소 on 2 sites. Go ahead?"   # no "37": not a limit
    grants = TaskGrants(scope=lambda: "turn:t1")
    tool = task_permission_tools(grants)[0]
    extra = tool.approval_extra("a1", args)
    assert len(extra["items"]) == 37 and extra["lines"][0]["value"].startswith("a.example")
    assert tool.validate(args) is None
    assert "targets" in tool.validate({**args, "targets": []})                     # "all" needs the list found first
    assert "from_links" in tool.validate({**args, "kind": "delete", "from_links": True})
    assert tool.validate({**args, "all": False, "max_count": 300}) is None         # no cap in a reply (owner 2026-11-22 21:16)


async def test_a_permission_for_many_items_gives_the_reply_more_steps(in_turn):
    grants = TaskGrants(alive=lambda s: True)
    assert grants.step_bonus() == 0
    grants.add(kind="optout", action="x", max_count=10, sites=["a.example"])
    assert grants.step_bonus() == 30


async def test_a_job_permission_lasts_until_the_job_ends_not_six_hours(in_turn):
    """Owner decision (2026-11-22): a task permission lasts until that job ends; the 6-hour expiry is for a chat reply's only."""
    now = [1_000.0]
    live = {"job:w1", "turn:t1"}
    _, _, grants, tools, _ = await setup(alive=live)
    grants._grants.clear()
    grants.clock = lambda: now[0]
    g = grants.add(site="musinsa.com", kind="apply", action="체험단 신청", max_count=500, scope="job:w1")
    now[0] += 7 * 3600                                                         # well past the old 6 hours
    tok = current_worker.set("w1")
    try:
        assert await tools["browser_click"].auto_approve({"selector": "text=신청하기"})
        assert grants.active()[0]["id"] == g.id
        live.discard("job:w1")                                                 # the job ends: it ends with it
        assert not await tools["browser_click"].auto_approve({"selector": "text=신청하기"})
    finally:
        current_worker.reset(tok)


async def test_a_reply_permission_lasts_until_the_reply_ends_not_six_hours(in_turn):
    now = [1_000.0]
    _, _, grants, tools, _ = await setup()
    grants._grants.clear()
    grants.clock = lambda: now[0]
    grants.add(site="musinsa.com", kind="apply", action="체험단 신청", max_count=500, scope="turn:t1")
    now[0] += 7 * 3600
    assert await tools["browser_click"].auto_approve({"selector": "text=신청하기"})   # no clock end (owner 2026-11-22 21:16)
    assert grants.active()[0]["expires_at"] is None
    grants.end("turn:t1")                                                      # the reply ends: so does its permission
    assert not await tools["browser_click"].auto_approve({"selector": "text=신청하기"})

# ---- a job's permission has no count (owner 2026-11-22 "작업이 끝날 때까지 안 물음")
@pytest.fixture
def in_job(in_turn):
    tok = current_worker.set("w1")
    yield
    current_worker.reset(tok)


async def test_a_job_permission_does_not_ask_again_at_the_101st_item(in_job):
    _, _, grants, tools, _ = await setup()
    g = grants.add(site="musinsa.com", kind="apply", action="체험단 신청", max_count=100)   # asked in the job running now
    click = tools["browser_click"].auto_approve
    for _ in range(101):
        assert await click({"selector": "text=신청하기"})
    assert g.used == 101 and grants.active()[0]["max_count"] == 101                         # shown as 101/101, never 101/100


async def test_a_job_permission_does_not_ask_again_at_the_11th_step_of_one_item(in_job):
    _, _, grants, tools, _ = await setup()
    grants.add(site="musinsa.com", kind="apply", action="체험단 신청", max_count=1)
    type_, click = tools["browser_type"].auto_approve, tools["browser_click"].auto_approve
    for _ in range(11):                                                   # the old cap: 10 covered steps per item
        assert await type_({"selector": "#email", "text": "a@b.co"})
    assert await click({"selector": "text=신청하기"}) and await click({"selector": "text=신청하기"})   # a second apply click of the one item


async def test_a_job_permission_for_many_sites_has_no_count_and_no_steps_per_site(in_job):
    page, sess, grants, tools = await readable_setup("https://one.example/invite", {"#no": {"text": "Delete"}})
    click = tools["browser_click"].auto_approve
    g = grants.add(kind="delete", action="초대 삭제", max_count=2, sites=["one.example", "two.example", "three.example"],
                   targets=["one", "two", "three"])
    for _ in range(11):                                                   # the old cap: 10 covered steps on one site
        assert await click({"selector": "#no"})
    for host in ("two.example", "three.example"):                         # the old count: 2 sites
        page.url = f"https://{host}/invite"
        assert await click({"selector": "#no"})
    assert g.used == 3 and grants.progress("job:w1") == (3, 3)
    page.url = "https://four.example/invite"
    assert not await click({"selector": "#no"})                           # a site that is not in the list still asks


async def test_a_job_permission_keeps_every_site_and_item_of_its_list(in_job):
    page, sess, grants, tools = await readable_setup("https://site240.example/u", {"#go": {"text": "Unsubscribe"}})
    sites = [f"site{i}.example" for i in range(250)]
    targets = [f"Sender {i}" for i in range(1200)]
    g = grants.add(kind="optout", action="구독 취소", max_count=1, sites=sites, all_found=True, targets=targets)
    assert len(g.sites) == 250 and len(g.targets) == 1200 and g.max_count == 1200
    assert await tools["browser_click"].auto_approve({"selector": "#go"})     # the 241st site of the list
    tool = task_permission_tools(grants, sess.current_host)[0]
    args = {"kind": "optout", "action": "구독 취소", "max_count": 1200, "sites": sites, "all": True, "targets": targets}
    assert len(tool.approval_extra("a1", args)["items"]) == 1200              # the card's list: every item found


async def test_a_reply_permission_keeps_its_whole_list_for_the_job_it_hands_over_to(in_turn):
    page, sess, grants, tools = await readable_setup("https://site240.example/u", {"#go": {"text": "Unsubscribe"}})
    sites = [f"site{i}.example" for i in range(250)]
    g = grants.add(kind="optout", action="구독 취소", max_count=250, sites=sites, all_found=True, targets=sites)
    assert len(g.sites) == 250
    grants.inherit("turn:t1", "job:w1")
    grants.end("turn:t1")
    tok = current_worker.set("w1")
    try:
        assert await tools["browser_click"].auto_approve({"selector": "#go"})
    finally:
        current_worker.reset(tok)


async def test_a_job_permission_still_asks_outside_its_site_and_kind(in_job):
    page, _, grants, tools, _ = await setup()
    grants.add(site="musinsa.com", kind="apply", action="체험단 신청", max_count=1)
    click = tools["browser_click"].auto_approve
    assert await click({"selector": "text=신청하기"})
    assert not await click({"selector": "text=삭제"})                      # another kind of step
    assert not await click({"selector": "text=회원가입"})                    # sign-ups never
    assert not await click({"selector": "text=비밀번호 변경"})                # account changes never
    tok = current_worker.set("w2")
    try:
        assert not await click({"selector": "text=신청하기"})               # another job
    finally:
        current_worker.reset(tok)
    page.url = "https://other-shop.example/campaign"
    assert not await click({"selector": "text=신청하기"})                   # another site


async def test_the_tool_takes_any_count_in_a_job_and_in_a_reply(in_job):
    page, sess, grants, _, _ = await setup()
    tool = task_permission_tools(grants, sess.current_host, lambda: 7)[0]
    assert "maximum" not in tool.parameters["properties"]["max_count"]
    one = {"site": "musinsa.com", "kind": "apply", "action": "체험단 신청", "max_count": 300}
    assert tool.validate(one) is None
    found = {"kind": "optout", "action": "구독 취소", "max_count": 1, "sites": ["a.example"], "all": True,
             "targets": [f"t{i}" for i in range(1500)]}
    assert tool.validate(found) is None
    assert "max_count" in tool.validate({**one, "max_count": 0})
    reply = task_permission_tools(TaskGrants(scope=lambda: "turn:t1"))[0]
    assert reply.validate({**found, "all": False, "max_count": 300}) is None   # no 100 in a reply any more
    assert reply.validate(found) is None                                  # nor 1000: no refusal, no delegate hint


async def test_the_card_of_a_job_permission_says_until_the_job_is_done(in_job):
    from assistant import i18n
    page, sess, grants, _, _ = await setup()
    tool = task_permission_tools(grants, sess.current_host, lambda: 7)[0]
    args = {"site": "https://www.musinsa.com/", "kind": "apply", "action": "체험단 신청", "max_count": 30}
    assert tool_labels.ask("request_task_permission", args) == "During this job, 체험단 신청 on musinsa.com, until it is done. Go ahead?"
    text = await tool.describe(args)
    assert "until this job is done" in text and "up to" not in text
    tok = i18n.use("ko")
    try:
        assert tool_labels.ask("request_task_permission", args) == "이 작업이 끝날 때까지 musinsa.com에서 체험단 신청, 해도 될까요?"
    finally:
        i18n.reset(tok)
    tok = current_approval.set(("", ""))
    try:
        out = await tool.handler({**args, "site": "musinsa.com"})
    finally:
        current_approval.reset(tok)
    assert "until the job ends" in out and "up to" not in out


# ---- a job's permission still asks outside what it allows (guards, review 2026-11-22)
async def test_a_job_permission_for_many_sites_still_asks_for_another_kind(in_job):
    page, sess, grants, tools = await readable_setup("https://one.example/prefs", {"#go": {"text": "Unsubscribe"}, "#no": {"text": "Delete"}})
    click = tools["browser_click"].auto_approve
    grants.add(kind="optout", action="구독 취소", max_count=2, sites=["one.example", "two.example"], targets=["one", "two"])
    assert await click({"selector": "#go"})                               # the kind it allows
    assert not await click({"selector": "#no"})                           # a deletion under an opt-out permission asks
    page.url = "https://two.example/prefs"
    assert not await click({"selector": "#no"})                           # on the other listed site too


async def test_a_job_permission_for_many_sites_still_asks_on_a_site_not_in_its_list(in_job):
    page, sess, grants, tools = await readable_setup("https://one.example/invite", {"#no": {"text": "Delete"}})
    click = tools["browser_click"].auto_approve
    grants.add(kind="delete", action="초대 삭제", max_count=2, sites=["one.example", "two.example"], targets=["one", "two"])
    assert await click({"selector": "#no"})
    for url in ("https://four.example/invite", "https://one.example.evil.test/invite", "https://example/invite"):
        page.url = url
        assert not await click({"selector": "#no"}), url                  # not one of the listed sites: asks


async def test_the_permission_of_a_job_that_ended_or_stopped_is_not_used_again(in_job):
    _, _, grants, tools, live = await setup()
    click = tools["browser_click"].auto_approve
    grants.add(site="musinsa.com", kind="apply", action="체험단 신청", max_count=1)
    assert await click({"selector": "text=신청하기"})
    grants.end("job:w1")                                                  # the job is done
    assert not await click({"selector": "text=신청하기"}) and grants.active() == []
    grants.add(site="musinsa.com", kind="apply", action="체험단 신청", max_count=1)
    assert await click({"selector": "text=신청하기"})
    live.discard("job:w1")                                                # the job was stopped (no longer alive) without end()
    assert not await click({"selector": "text=신청하기"})
    tok = current_worker.set("w2")
    try:
        assert not await click({"selector": "text=신청하기"})               # nor by the next job
    finally:
        current_worker.reset(tok)


async def test_a_from_links_job_permission_still_asks_on_a_site_no_link_led_to(in_job):
    page, sess, grants, tools = await readable_setup("https://a-news.example/u", {"#go": {"text": "Unsubscribe"}})
    click = tools["browser_click"].auto_approve
    grants.add(kind="optout", action="구독 취소", max_count=1, from_links=True)
    assert not await click({"selector": "#go"})                           # no link read yet in this job
    assert grants.note_links("mail: https://a-news.example/unsub?id=1") == 1
    assert await click({"selector": "#go"})
    page.url = "https://b-news.example/u"
    assert not await click({"selector": "#go"})                           # a site no link in what was read leads to
    assert grants.note_links("https://b-news.example/x", scope="job:w2") == 1   # read in another job: not this one's
    assert not await click({"selector": "#go"})


async def test_a_job_permission_never_covers_a_payment(in_job):
    page, sess, grants, tools, _ = await setup()
    tool = task_permission_tools(grants, sess.current_host, lambda: 7)[0]
    ok = {"site": "musinsa.com", "kind": "apply", "action": "체험단 신청", "max_count": 30}
    assert "checkout_review" in tool.validate({**ok, "kind": "pay"})      # a job cannot ask for a payment permission
    g = grants.add(site="musinsa.com", kind="apply", action="체험단 신청", max_count=30)
    many = grants.add(kind="optout", action="구독 취소", max_count=1, sites=["musinsa.com"], from_links=True)
    grants.note_links("https://musinsa.com/a")
    for _ in range(3):
        assert grants.covering("pay", "www.musinsa.com") is None
        assert not grants.use("pay", "www.musinsa.com")
    assert g.steps == 0 and many.steps == 0


# ---- a job's card says what it really allows: where, what, until the job is done; no number (review 2026-11-22)
JOB_SITES = [f"s{i}.example" for i in range(30)]


async def test_a_job_card_for_many_sites_names_every_site_and_states_no_number(in_job):
    from assistant import i18n
    page, sess, grants, tools = await readable_setup("https://s0.example/x", {"#no": {"text": "Delete"}})
    tool = task_permission_tools(grants, sess.current_host)[0]
    args = {"kind": "delete", "action": "remove", "max_count": 2, "sites": JOB_SITES, "targets": ["invite a", "invite b"]}
    assert tool_labels.ask("request_task_permission", args) == "During this job, remove on 30 sites, until it is done. Go ahead?"
    assert await tool.describe(args) == ("On 30 sites: remove, until this job is done. Payments, sign-ups and account changes still ask "
                                         "each time. Not only the listed items: every step of this kind on these sites.")
    extra = tool.approval_extra("a1", args)
    assert extra["lines"] == [{"label": "Site", "value": ", ".join(JOB_SITES), "full": True},
                              {"label": "Allowed steps",
                               "value": "Removing items Not only the listed items: every step of this kind on these sites.", "full": True}]
    assert extra["items"] == ["invite a", "invite b"]
    tok = i18n.use("ko")
    try:
        assert tool_labels.ask("request_task_permission", args) == "이 작업이 끝날 때까지 사이트 30곳에서 remove, 해도 될까요?"
    finally:
        i18n.reset(tok)
    grants.add(kind="delete", action="remove", max_count=2, sites=JOB_SITES, targets=["invite a", "invite b"])
    for s in JOB_SITES:                                                   # what the card says is what it allows: every site, no count
        page.url = f"https://{s}/x"
        assert await tools["browser_click"].auto_approve({"selector": "#no"}) and await tools["browser_click"].auto_approve({"selector": "#no"})


async def test_a_job_card_for_one_site_with_a_list_says_it_is_not_only_the_list(in_job):
    page, sess, grants, _, _ = await setup()
    tool = task_permission_tools(grants, sess.current_host)[0]
    args = {"site": "musinsa.com", "kind": "apply", "action": "체험단 신청", "max_count": 3, "targets": ["A", "B", "C"]}
    assert tool_labels.ask("request_task_permission", args) == "During this job, 체험단 신청 on musinsa.com, until it is done. Go ahead?"
    text = await tool.describe(args)
    assert text.startswith("On musinsa.com: 체험단 신청, until this job is done.") and text.endswith("every step of this kind on these sites.")
    assert "3" not in text and "of them" not in text
    lines = tool.approval_extra("a1", args)["lines"]
    assert lines[0] == {"label": "Site", "value": "musinsa.com"}
    assert lines[1] == {"label": "Allowed steps", "value": "Applying or entering: filling in forms with your details and sending them "
                                                           "Not only the listed items: every step of this kind on these sites.", "full": True}
    assert len(lines) == 2                                                # a job's card has no background-job line


async def test_every_language_keeps_a_job_card_within_the_card_detail(in_job):
    from assistant import i18n
    page, sess, grants, _, _ = await setup()
    tool = task_permission_tools(grants, sess.current_host)[0]
    longest = {"kind": "optout", "action": "x" * 20, "max_count": 1000, "sites": JOB_SITES, "from_links": True, "all": True,
               "targets": ["a"]}
    for lang in i18n.available():
        tok = i18n.use(lang)
        try:
            text = await tool.describe(longest)
        finally:
            i18n.reset(tok)
        assert len(text) <= 300, (lang, len(text))                        # agent/loop.py cuts a card's detail at 300 characters


async def test_a_from_links_job_card_says_up_to_how_many_linked_sites(in_job):
    from assistant import i18n
    page, sess, grants, tools = await readable_setup("https://a-news.example/u", {"#go": {"text": "Unsubscribe"}})
    tool = task_permission_tools(grants, sess.current_host)[0]
    only = {"kind": "optout", "action": "구독 취소", "max_count": 4, "from_links": True, "all": True, "targets": ["a", "b", "c", "d"]}
    assert tool_labels.ask("request_task_permission", only) == ("During this job, 구독 취소 on up to 4 sites the links in what was read "
                                                                "lead to, until it is done. Go ahead?")
    assert (await tool.describe(only)).startswith("On up to 4 sites the links in what was read lead to: 구독 취소, until this job is done.")
    plus = {**only, "sites": ["a-news.example"]}
    assert tool_labels.ask("request_task_permission", plus) == ("During this job, 구독 취소 on up to 4 sites, listed or reached by the links "
                                                                "in what was read, until it is done. Go ahead?")
    assert (await tool.describe(plus)).startswith("On up to 4 sites, listed or reached by the links in what was read: 구독 취소, until")
    assert tool.approval_extra("a1", plus)["lines"][0] == {"label": "Site", "value": "a-news.example · Sites the links in what was found lead to",
                                                           "full": True}
    tok = i18n.use("ko")
    try:
        assert tool_labels.ask("request_task_permission", only) == "이 작업이 끝날 때까지 읽은 내용의 링크로 찾은 사이트 최대 4곳에서 구독 취소, 해도 될까요?"
    finally:
        i18n.reset(tok)


async def test_a_reply_card_says_where_what_and_until_the_reply_or_its_job_ends(in_turn):
    from assistant import i18n
    page, sess, grants, tools = await readable_setup("https://s0.example/x", {"#no": {"text": "Delete"}})
    tool = task_permission_tools(grants, sess.current_host)[0]
    args = {"kind": "delete", "action": "remove", "max_count": 2, "sites": JOB_SITES, "targets": ["invite a", "invite b"]}
    assert tool_labels.ask("request_task_permission", args) == "Until this reply ends, remove on 30 sites. Go ahead?"   # no "2"
    assert await tool.describe(args) == ("On 30 sites: remove, until this reply ends. Payments, sign-ups and account changes still ask "
                                         "each time. Not only the listed items: every step of this kind on these sites. If this reply "
                                         "hands the work to a background job, the permission holds there until that job is done.")
    assert tool.approval_extra("a1", args)["lines"] == [
        {"label": "Site", "value": ", ".join(JOB_SITES), "full": True},                                      # no "+25"
        {"label": "Allowed steps", "value": "Removing items Not only the listed items: every step of this kind on these sites.", "full": True},
        {"label": "Background job", "value": "If this reply hands the work to a background job, the permission holds there until that job "
                                             "is done.", "full": True}]
    one = {"site": "musinsa.com", "kind": "apply", "action": "체험단 신청", "max_count": 30}
    page.url = "https://www.musinsa.com/x"
    tok = i18n.use("ko")
    try:
        assert tool_labels.ask("request_task_permission", one) == "이 답변을 마칠 때까지 musinsa.com에서 체험단 신청, 해도 될까요?"
        assert "30" not in await tool.describe(one)
    finally:
        i18n.reset(tok)


# ---- a job keeps the count of a permission the chat got (owner 2026-11-22 20:04, revision decision 2: option 2)
async def test_a_job_that_takes_over_a_chat_permission_for_2_does_not_ask_at_the_3rd_action(in_turn):
    _, _, grants, tools, _ = await setup()
    click = tools["browser_click"].auto_approve
    g = grants.add(site="musinsa.com", kind="apply", action="체험단 신청", max_count=2)   # asked in the chat reply
    assert grants.inherit("turn:t1", "job:w1") == 1
    grants.end("turn:t1")
    tok = current_worker.set("w1")
    try:
        for _ in range(5):
            assert await click({"selector": "text=신청하기"})               # the job takes it over with no count (owner 2026-11-22 21:16)
    finally:
        current_worker.reset(tok)
    assert g.used == 5


async def test_a_job_that_takes_over_a_chat_permission_for_2_sites_does_not_ask_on_the_3rd_site(in_turn):
    page, sess, grants, tools = await readable_setup("https://one.example/invite", {"#no": {"text": "Delete"}})
    click = tools["browser_click"].auto_approve
    g = grants.add(kind="delete", action="초대 삭제", max_count=2, sites=["one.example", "two.example", "three.example"])
    grants.inherit("turn:t1", "job:w1")
    grants.end("turn:t1")
    tok = current_worker.set("w1")
    try:
        for host in ("one.example", "two.example", "three.example"):
            page.url = f"https://{host}/invite"
            assert await click({"selector": "#no"})                       # the 3rd listed site too: no count
        page.url = "https://four.example/invite"
        assert not await click({"selector": "#no"})                       # a site that is not listed still asks
    finally:
        current_worker.reset(tok)
    assert g.used == 3


# ---- a job's permission over linked sites keeps the number found (owner 2026-11-22 20:06, revision decision 3: option 2)
async def test_a_job_permission_over_linked_sites_asks_again_one_past_the_number_found(in_job):
    page, sess, grants, tools = await readable_setup("https://n0.example/u", {"#go": {"text": "Unsubscribe"}})
    click = tools["browser_click"].auto_approve
    g = grants.add(kind="optout", action="구독 취소", max_count=2, from_links=True, all_found=True, targets=["n0", "n1"])
    assert grants.note_links(" ".join(f"https://n{i}.example/u" for i in range(3))) == 3   # three linked sites read, two found
    for i in range(2):
        page.url = f"https://n{i}.example/u"
        assert await click({"selector": "#go"}) and await click({"selector": "#go"})   # again on a site already done: no step count
    page.url = "https://n2.example/u"
    assert not await click({"selector": "#go"})                           # one past the 2 found: asks again in the middle of the job
    page.url = "https://n0.example/u"
    assert await click({"selector": "#go"})                               # a site already done still goes through
    assert g.used == 2 and g.max_count == 2                               # "all" does not raise the number in a job


# ---- review 2 (2026-11-22 20:51): the list sentence is a whole line in every language; the wording names the approved number; guards
async def test_every_language_shows_the_not_only_list_and_background_job_sentences_as_full_lines(in_job):
    from assistant import i18n
    from assistant.tools.task_permission import HANDED_TO_JOB, JOB_NOT_ONLY_LIST
    page, sess, grants, _, _ = await setup()
    job = task_permission_tools(grants, sess.current_host)[0]
    reply = task_permission_tools(TaskGrants(scope=lambda: "turn:t1"))[0]
    args = {"kind": "delete", "action": "x" * 20, "max_count": 2, "sites": JOB_SITES, "targets": ["a", "b"]}
    for lang in i18n.available():
        tok = i18n.use(lang)
        try:
            listed, handed = i18n.t(JOB_NOT_ONLY_LIST), i18n.t(HANDED_TO_JOB)
            job_lines, reply_lines = job.approval_extra("a1", args)["lines"], reply.approval_extra("a1", args)["lines"]
        finally:
            i18n.reset(tok)
        for lines in (job_lines, reply_lines):                    # the sentence is in a line drawn whole, not only inside the detail
            assert [x.get("full") for x in lines if listed in x["value"]] == [True], lang
            assert len(lines) <= 3, lang                          # room for the run's "Why" line (4 lines at most)
        assert [x.get("full") for x in reply_lines if x["value"] == handed] == [True], lang
        assert not any(handed in x["value"] for x in job_lines), lang


async def test_a_from_links_job_answer_names_the_number_on_the_card_not_the_number_found(in_job):
    page, sess, grants, tools = await readable_setup("https://a-news.example/u", {"#go": {"text": "Unsubscribe"}})
    tool = task_permission_tools(grants, sess.current_host)[0]
    args = {"kind": "optout", "action": "구독 취소", "max_count": 4, "from_links": True, "all": True, "targets": ["a", "b"],
            "sites": ["a-news.example"]}
    tok = current_approval.set(("", ""))
    try:
        out = await tool.handler(args)
    finally:
        current_approval.reset(tok)
    assert "the number found" not in out                              # nothing counts what was found: the number is the card's
    assert "(the number on the card the owner approved)" in out
    assert grants.active()[0]["max_count"] == 4


async def test_a_many_sites_job_permission_never_covers_a_sign_up_or_an_account_change(in_job):
    page, sess, grants, tools, _ = await setup("https://s0.example/x")
    g = grants.add(kind="apply", action="체험단 신청", max_count=2, sites=JOB_SITES, targets=["a", "b"])
    click = tools["browser_click"].auto_approve
    for s in JOB_SITES[:3]:
        page.url = f"https://{s}/x"
        assert not await click({"selector": "text=회원가입"})                 # a sign-up asks, on every listed site
        assert not await click({"selector": "text=비밀번호 변경"})            # an account change asks, on every listed site
        assert grants.covering("account", s) is None and grants.covering("security", s) is None
    assert g.used == 0


async def test_a_job_permission_never_covers_a_secret_field(in_job):
    page, sess, grants, tools, _ = await setup("https://s0.example/x")
    g = grants.add(kind="apply", action="체험단 신청", max_count=2, sites=JOB_SITES, targets=["a", "b"])
    assert grants.covering("apply", "s1.example", secret=True) is None      # a password or unreadable field asks, however many sites
    assert not grants.use("apply", "s1.example", secret=True)
    assert grants.covering("apply", "s1.example") is not None               # the same step on a plain field is covered
    assert g.used == 0


# ---- final rules (owner 2026-11-22 21:16): no count, step or time limit anywhere; a reply still asks outside its permission (guards)
async def test_a_reply_permission_for_many_sites_still_asks_for_another_kind_and_off_its_list(in_turn):
    page, sess, grants, tools = await readable_setup("https://one.example/prefs", {"#go": {"text": "Unsubscribe"}, "#no": {"text": "Delete"}})
    click = tools["browser_click"].auto_approve
    grants.add(kind="optout", action="구독 취소", max_count=2, sites=["one.example", "two.example"], targets=["one", "two"])
    assert await click({"selector": "#go"})
    assert not await click({"selector": "#no"})                           # a deletion under an opt-out permission asks
    for url in ("https://four.example/prefs", "https://one.example.evil.test/prefs"):
        page.url = url
        assert not await click({"selector": "#go"}), url                  # not one of the listed sites: asks


async def test_the_permission_of_a_reply_that_ended_or_stopped_is_not_used_again(in_turn):
    _, _, grants, tools, live = await setup()
    click = tools["browser_click"].auto_approve
    grants.add(site="musinsa.com", kind="apply", action="체험단 신청", max_count=1)
    assert await click({"selector": "text=신청하기"})
    grants.end("turn:t1")                                                 # the reply is done
    assert not await click({"selector": "text=신청하기"}) and grants.active() == []
    grants.add(site="musinsa.com", kind="apply", action="체험단 신청", max_count=1)
    live.discard("turn:t1")                                               # the reply stopped (no longer alive) without end()
    assert not await click({"selector": "text=신청하기"})
    tok = current_turn.set({"task_id": 8, "turn_id": "t2"})
    try:
        assert not await click({"selector": "text=신청하기"})               # nor by the next reply
    finally:
        current_turn.reset(tok)


async def test_a_reply_permission_never_covers_a_payment_a_sign_up_an_account_change_or_a_secret_field(in_turn):
    page, sess, grants, tools, _ = await setup("https://s0.example/x")
    tool = task_permission_tools(grants, sess.current_host, lambda: 7)[0]
    assert "checkout_review" in tool.validate({"site": "s0.example", "kind": "pay", "action": "결제", "max_count": 1})
    g = grants.add(kind="apply", action="체험단 신청", max_count=2, sites=JOB_SITES, targets=["a", "b"])
    click = tools["browser_click"].auto_approve
    for s in JOB_SITES[:3]:
        page.url = f"https://{s}/x"
        assert not await click({"selector": "text=회원가입"}) and not await click({"selector": "text=비밀번호 변경"})
        assert grants.covering("pay", s) is None and grants.covering("account", s) is None and grants.covering("security", s) is None
        assert grants.covering("apply", s, secret=True) is None           # a password or unreadable field asks
    assert grants.covering("apply", "s1.example") is not None             # the same step on a plain field is covered
    assert g.used == 0 and g.steps == 0


async def test_a_from_links_reply_permission_still_asks_on_a_site_no_link_led_to(in_turn):
    page, sess, grants, tools = await readable_setup("https://a-news.example/u", {"#go": {"text": "Unsubscribe"}})
    click = tools["browser_click"].auto_approve
    grants.add(kind="optout", action="구독 취소", max_count=5, from_links=True)
    assert not await click({"selector": "#go"})                           # no link read yet in this reply
    assert grants.note_links("mail: https://a-news.example/unsub?id=1") == 1
    assert await click({"selector": "#go"})
    page.url = "https://b-news.example/u"
    assert not await click({"selector": "#go"})                           # a site no link in what was read leads to
    assert grants.note_links("https://b-news.example/x", scope="turn:t2") == 1   # read in another reply: not this one's
    assert not await click({"selector": "#go"})


# ---- final rules: regressions (red on the branch head 4cd59373)
async def test_a_chat_permission_over_linked_sites_keeps_the_cards_number_in_the_job_it_is_handed_to(in_turn):
    page, sess, grants, tools = await readable_setup("https://n0.example/u", {"#go": {"text": "Unsubscribe"}})
    click = tools["browser_click"].auto_approve
    g = grants.add(kind="optout", action="구독 취소", max_count=2, from_links=True, all_found=True, targets=["n0", "n1"])
    assert grants.note_links(" ".join(f"https://n{i}.example/u" for i in range(3))) == 3
    grants.inherit("turn:t1", "job:w1")
    grants.end("turn:t1")
    tok = current_worker.set("w1")
    try:
        for i in range(2):
            page.url = f"https://n{i}.example/u"
            assert await click({"selector": "#go"}) and await click({"selector": "#go"})
        page.url = "https://n2.example/u"
        assert not await click({"selector": "#go"})                       # one past the card's 2: asks, in the job too
    finally:
        current_worker.reset(tok)
    assert g.used == 2 and g.max_count == 2


async def test_the_work_page_gets_progress_and_no_end_time_for_a_reply_permission(in_turn):
    _, _, grants, tools, _ = await setup()
    g = grants.add(site="musinsa.com", kind="apply", action="체험단 신청", max_count=3)
    shown = grants.active()[0]
    assert (shown["used"], shown["max_count"], shown["expires_at"]) == (0, 3, None)   # released apps: "0 of 3 done", no end time
    for _ in range(4):
        assert await tools["browser_click"].auto_approve({"selector": "text=신청하기"})
    shown = grants.active()[0]
    assert (shown["used"], shown["max_count"]) == (4, 4) and g.max_count == 3          # "4 of 4 done": never "4 of 3"
    assert grants.progress("turn:t1") == (4, 4)


# ---- follow-ups of the final review (2026-11-22): linked sites counted by every step, a job's permission ends with the job
async def test_a_linked_site_reached_by_a_typed_submit_counts_towards_the_number_on_the_card(in_job):
    page, sess, grants, tools = await readable_setup("https://n0.example/u", {"#mail": {"tag": "input", "in_form": True, "text": "Unsubscribe"},
                                                                              "#go": {"text": "Unsubscribe"}})
    type_, click = tools["browser_type"].auto_approve, tools["browser_click"].auto_approve
    g = grants.add(kind="optout", action="구독 취소", max_count=1, from_links=True, all_found=True, targets=["n0"])
    assert grants.note_links(" ".join(f"https://n{i}.example/u" for i in range(3))) == 3
    assert await type_({"selector": "#mail", "text": "me@example.com", "submit": True})   # Enter submits the opt-out form
    assert g.done_sites == {"n0.example"} and g.used == 1                                # the site counts like a click
    page.url = "https://n1.example/u"
    assert not await type_({"selector": "#mail", "text": "me@example.com", "submit": True})   # a 2nd linked site: past the card's 1
    assert not await click({"selector": "#go"})
    page.url = "https://n0.example/u"
    assert await click({"selector": "#go"})                                              # the site already counted goes on


async def test_every_covered_step_on_a_new_linked_site_counts_whatever_tool_took_it(in_job):
    _, _, grants, _, _ = await setup()
    g = grants.add(kind="optout", action="구독 취소", max_count=2, from_links=True)
    grants.note_links("https://a.example/x https://b.example/x https://c.example/x")
    assert grants.use("optout", "a.example", tool="browser_type")                       # a typed submit (browser or phone)
    assert grants.use("optout", "b.example", tool="browser_click")
    assert not grants.use("optout", "c.example", tool="browser_type")                   # a 3rd site: asks, whatever the tool
    assert grants.covering("optout", "c.example") is None
    assert g.done_sites == {"a.example", "b.example"} and g.used == 2


def test_the_tool_tells_the_model_that_with_from_links_its_count_is_the_most_sites():
    tool = task_permission_tools(TaskGrants(scope=lambda: "job:w1"))[0]
    text = tool.parameters["properties"]["from_links"]["description"]
    assert "max_count" in text and "most different sites" in text                       # the card's number is the sites' limit


async def test_a_permission_handed_to_a_job_still_asks_off_its_list_for_another_kind_a_payment_a_sign_up_or_a_secret_field(in_turn):
    page, sess, grants, tools = await readable_setup("https://one.example/prefs", {"#go": {"text": "Unsubscribe"}, "#no": {"text": "Delete"},
                                                                                   "#join": {"text": "Sign up"}})
    click = tools["browser_click"].auto_approve
    g = grants.add(kind="optout", action="구독 취소", max_count=2, sites=["one.example", "two.example"], targets=["one", "two"])
    grants.inherit("turn:t1", "job:w1")
    grants.end("turn:t1")
    tok = current_worker.set("w1")
    try:
        assert await click({"selector": "#go"})                                          # what it allows: no card in the job
        assert not await click({"selector": "#no"})                                      # another kind of step
        assert not await click({"selector": "#join"})                                    # a sign-up
        for url in ("https://four.example/prefs", "https://one.example.evil.test/prefs"):
            page.url = url
            assert not await click({"selector": "#go"}), url                             # not one of its sites
        for s in ("one.example", "two.example"):
            assert grants.covering("pay", s) is None and grants.covering("account", s) is None
            assert grants.covering("security", s) is None
            assert grants.covering("optout", s, secret=True) is None                     # a password or unreadable field
    finally:
        current_worker.reset(tok)
    assert g.used == 1 and g.steps == 1


def _job_app(tmp_path, worker, extra=()):
    """A chat that hands a job over; the job's own tools: `allow` (a permission asked in the job), `peek` (does it cover a step on
    musinsa.com now, and reads a link of the owner's data), `slow_read` (waits until the test lets it go)."""
    from assistant.agent import Tool
    from assistant.server import create_app
    from test_agent_profile import app_settings
    from test_workers import Brain, call, delegating
    holder, seen, gate, entered = {}, [], asyncio.Event(), asyncio.Event()

    async def allow(args):
        holder["app"].state.task_grants.add(site="musinsa.com", kind="apply", action="체험단 신청", max_count=2)
        return "ALLOWED"

    async def peek(args):
        grants = holder["app"].state.task_grants
        grants.note_links("https://news.example/u")
        seen.append(grants.covering("apply", "www.musinsa.com") is not None)
        return "ok"

    async def slow(args):
        entered.set()
        await gate.wait()
        return "x"
    tools = [Tool("allow_steps", "x", {"type": "object"}, allow), Tool("peek", "x", {"type": "object"}, peek),
             Tool("slow_read", "x", {"type": "object"}, slow), *extra]
    brain = Brain(chat=delegating({"task": "체험단 신청", "kind": "general"}), worker=worker)
    app = holder["app"] = create_app(app_settings(tmp_path), tools=tools, stream_fn=brain, with_worker_tools=True)
    return app, seen, entered


def _held(app, wid):
    """What of job `wid` the permissions still hold: a grant naming the job, the links read in it."""
    grants = app.state.task_grants
    return any(f"job:{wid}" in g.scopes for g in grants._grants.values()) or f"job:{wid}" in grants._links


async def test_stopping_a_job_ends_its_permission_at_once_and_a_resumed_job_asks_again(tmp_path):
    import httpx
    from test_server import AUTH, Running, follow
    from test_workers import call, one_worker, until
    items = [{"name": "a", "state": "open"}]                  # a job that keeps a list: its card's progress reads the list, not the grant
    steps = [call("allow_steps", {}, cid="a0"), call("peek", {}, cid="k0"), call("job_progress", {"total": 1, "items": items}, cid="j0"),
             call("slow_read", {}, cid="s0"), call("peek", {}, cid="k1"), call("report", {"status": "done", "summary": "끝"}, cid="r1")]
    app, seen, entered = _job_app(tmp_path, lambda req, n: steps[min(n, 5)])
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await follow(c, (await c.post("/api/turns", json={"text": "체험단 신청해줘"})).json()["id"])
        await until(lambda: entered.is_set())
        w = await one_worker(c)
        assert seen == [True] and _held(app, w["id"])
        assert (await c.post(f"/api/workers/{w['id']}/stop")).json()["worker"]["status"] == "stopped"
        assert not _held(app, w["id"])                        # ended the moment the job stopped, links too: not when next looked at
        assert (await c.post(f"/api/workers/{w['id']}/resume", json={})).json()["ok"]
        await until(lambda: len(seen) == 2)
        assert seen == [True, False]                          # the resumed job asks again (a stopped job's permission is not reused)


async def test_a_job_that_is_done_ends_its_permission_and_its_links_at_once(tmp_path):
    import httpx
    from test_server import AUTH, Running, follow
    from test_workers import call, one_worker
    steps = [call("allow_steps", {}, cid="a0"), call("peek", {}, cid="k0"), call("report", {"status": "done", "summary": "끝"}, cid="r0")]
    app, seen, _ = _job_app(tmp_path, lambda req, n: steps[min(n, 2)])
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await follow(c, (await c.post("/api/turns", json={"text": "체험단 신청해줘"})).json()["id"])
        w = await one_worker(c, "done")
        assert seen == [True] and not _held(app, w["id"])


async def test_a_job_waiting_for_the_owner_keeps_its_permission_for_itself_only_until_it_is_stopped(tmp_path):
    import httpx
    from test_server import AUTH, Running, follow
    from test_workers import call, one_worker
    steps = [call("allow_steps", {}, cid="a0"), call("peek", {}, cid="k0"),
             call("report", {"status": "needs_input", "summary": "어느 쪽으로 할까요?"}, cid="r0"),
             call("peek", {}, cid="k1"), call("report", {"status": "blocked", "summary": "사이트가 막았어요."}, cid="r1")]
    app, seen, _ = _job_app(tmp_path, lambda req, n: steps[min(n, 4)])
    grants = app.state.task_grants

    def covered_for(wid):
        tok = current_worker.set(wid)
        try:
            return grants.covering("apply", "www.musinsa.com") is not None
        finally:
            current_worker.reset(tok)

    def covered_in_a_reply():
        tok = current_turn.set({"task_id": 99, "turn_id": "t-other"})
        try:
            return grants.covering("apply", "www.musinsa.com") is not None
        finally:
            current_turn.reset(tok)

    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await follow(c, (await c.post("/api/turns", json={"text": "체험단 신청해줘"})).json()["id"])
        w = await one_worker(c, "needs_input")
        assert covered_for(w["id"]) and not covered_for("wother1") and not covered_in_a_reply()   # paused: its own, no one else's
        await c.post(f"/api/workers/{w['id']}/message", json={"text": "왼쪽"})
        w = await one_worker(c, "blocked")
        assert seen == [True, True]                           # the answered job went on under the same permission
        assert covered_for(w["id"]) and not covered_for("wother1") and not covered_in_a_reply()
        assert (await c.post(f"/api/workers/{w['id']}/stop")).json()["worker"]["status"] == "stopped"
        assert not _held(app, w["id"]) and not covered_for(w["id"])   # stopping a paused job ends it at once


async def test_the_approval_record_of_a_covered_step_names_the_step_and_no_number(tmp_path):
    import httpx
    from assistant import i18n
    from assistant.server import create_app
    from test_agent_profile import app_settings
    from test_server import AUTH, Running
    app = create_app(app_settings(tmp_path))
    grants = app.state.task_grants
    g = grants.add(site="musinsa.com", kind="apply", action="체험단 신청", max_count=3, scope="turn:t-x")
    g.used = 4
    grants.on_use(g, "browser_click", "apply", "www.musinsa.com")
    tok = i18n.use("ko")
    try:
        grants.on_use(g, "browser_click", "apply", "www.musinsa.com")
    finally:
        i18n.reset(tok)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        hist = [h for h in (await c.get("/api/approvals/history")).json()["items"] if h["decision"] == "allowed_by_rule"]
    assert sorted(h["detail"] for h in hist) == ["Allowed for this task: 체험단 신청", "이 작업에서 허용됨: 체험단 신청"]   # no "4/3"


async def test_a_one_site_card_says_sign_ups_still_ask_like_the_linked_site_cards(in_turn):
    from assistant import i18n
    from assistant.tools.task_permission import DESCRIBE_JOB, DESCRIBE_JOB_LINKS, DESCRIBE_REPLY, DESCRIBE_REPLY_LINKS
    page, sess, grants, _, _ = await setup()
    reply = task_permission_tools(grants, sess.current_host)[0]
    job = task_permission_tools(TaskGrants(scope=lambda: "job:w1"), sess.current_host)[0]
    one = {"site": "musinsa.com", "kind": "apply", "action": "체험단 신청", "max_count": 3}
    assert (await reply.describe(one)).startswith("On musinsa.com: 체험단 신청, until this reply ends. Payments, sign-ups and account "
                                                  "changes still ask each time.")
    assert (await job.describe(one)) == ("On musinsa.com: 체험단 신청, until this job is done. Payments, sign-ups and account changes still "
                                         "ask each time.")
    for lang in i18n.available():
        tok = i18n.use(lang)
        try:
            pairs = [(i18n.t(DESCRIBE_REPLY, site="S", action="A"), i18n.t(DESCRIBE_REPLY_LINKS, count=2, action="A")),
                     (i18n.t(DESCRIBE_JOB, site="S", action="A"), i18n.t(DESCRIBE_JOB_LINKS, count=2, action="A"))]
        finally:
            i18n.reset(tok)
        for one_site, linked in pairs:                        # the same "still ask" sentence as the linked-site card of that language
            assert one_site.endswith(linked[-12:]), (lang, one_site, linked)

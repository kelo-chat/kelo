"""2026-11-25 (owner chat): after its mail reads came back empty, Kelo said only "I'll check" and showed buttons, and a connect card stayed
grey. An empty mail read names the mailbox, folder and count. A closing call right after an unreported look-up is held once.
connect_service with a name or a wrong id is an error that names the ids. Fakes only; no network."""

from __future__ import annotations

import imaplib
import json

import pytest

from assistant.agent.fence import plain
from assistant.agent import AgentDone, AssistantText, Tool, ToolResult, ToolStarted, run_agent
from assistant.agent.loop import ToolStopped
from assistant.connect_ways import ways
from assistant.mail import Mail
from assistant.mailboxes import Mailboxes
from assistant.microsoft_mail import GraphMail
from assistant.netguard import Reply
from assistant.oauth_connect import DeviceFlows
from assistant.providers import Done, TextDelta, ToolCall
from assistant.store import Store
from assistant.tools.mail_tools import mail_tools, update_report
from assistant.tools.oauth_tools import oauth_tools

from test_agent_loop import scripted
from test_mail import ADDRESS, PASSWORD, message
from test_microsoft_mail import FakeGraph, outlook


class FakeBox:
    """An IMAP server whose INBOX holds `box`; a search with words (Gmail's X-GM-RAW) matches nothing."""

    def __init__(self, box: dict[str, bytes] | None = None):
        self.box = box or {}

    def imap(self, host):
        server = self

        class Conn:
            def login(self, user, pw):
                if pw != PASSWORD.replace(" ", ""):
                    raise imaplib.IMAP4.error("[AUTHENTICATIONFAILED]")
                return "OK", [b"ok"]

            def select(self, folder, readonly=False):
                return "OK", [str(len(server.box)).encode()]

            def uid(self, cmd, *args):
                if cmd == "SEARCH":
                    return "OK", [b"" if "X-GM-RAW" in args or not server.box else " ".join(server.box).encode()]
                which, _spec = args
                rows = []
                for u in which.split(","):
                    head = server.box[u].split(b"\n\n", 1)[0]
                    rows += [(f"{u} (UID {u} FLAGS () BODY[HEADER.FIELDS (FROM SUBJECT DATE)] {{1}}".encode(), head), b")"]
                return "OK", rows

            def logout(self):
                return "BYE", []
        return Conn()


async def gmail_with(tmp_path, box=None) -> Mail:
    mail = Mail(Store(tmp_path / "s.db"), imap=FakeBox(box).imap)
    await mail.connect("gmail", ADDRESS, PASSWORD)
    return mail


class EmptyGraph(FakeGraph):
    """Outlook with an empty Inbox: the list is [] and the folder says 0 messages."""

    async def __call__(self, method, url, **kw):
        path = url.split("?")[0].removeprefix("https://graph.microsoft.com/v1.0")
        if path == "/me/mailFolders/inbox/messages":
            self.calls.append((method, url, None))
            return Reply(200, {}, json.dumps({"value": []}).encode(), False)
        if path == "/me/mailFolders/inbox":
            self.calls.append((method, url, None))
            return Reply(200, {}, json.dumps({"displayName": "Inbox", "totalItemCount": 0}).encode(), False)
        return await super().__call__(method, url, **kw)


async def stopped(coro) -> str:
    """connect_service refuses with an error result (ToolStopped): its words."""
    with pytest.raises(ToolStopped) as e:
        await coro
    return e.value.text


def tools_by_name(tools):
    return {t.name: t for t in tools}


async def test_an_empty_imap_list_names_the_mailbox_the_folder_and_its_count(tmp_path):
    mail = await gmail_with(tmp_path)
    out = await tools_by_name(mail_tools(mail))["email_list"].handler({})
    assert "mail-gmail" in out and ADDRESS in out and "folder INBOX" in out and "holds 0 messages" in out
    assert out != "No messages matched."


async def test_a_filtered_imap_list_says_the_folder_has_mail_but_none_matched(tmp_path):
    box = {"1": message("1", "kim@example.com", "Hi", "x", "<m1@example.com>")}
    mail = await gmail_with(tmp_path, box)
    out = await tools_by_name(mail_tools(mail))["email_list"].handler({"query": "invoice", "unread": True})
    assert "holds 1 messages; none of them matched" in out
    assert "for the search 'invoice'" in out and "(unread only)" in out


async def test_an_empty_outlook_list_names_the_account_and_asks_the_folder_count(tmp_path):
    st, _g, _gm = outlook(tmp_path)
    g = EmptyGraph()
    boxes = Mailboxes(Mail(st), GraphMail(st, fetcher=g))
    out = await tools_by_name(mail_tools(boxes))["email_list"].handler({"account": "outlook"})
    assert "mailbox outlook (me@outlook.com), folder Inbox" in out and "holds 0 messages" in out
    counts = [c for c in g.calls if c[1].split("?")[0].endswith("/me/mailFolders/inbox")]
    assert len(counts) == 1


async def test_a_mailbox_with_mail_lists_as_before_and_asks_no_count(tmp_path):
    (tmp_path / "a").mkdir()
    mail = await gmail_with(tmp_path / "a", {"1": message("1", "kim@example.com", "회의", "x", "<m1@example.com>")})
    out = await tools_by_name(mail_tools(mail))["email_list"].handler({})
    assert plain(out).startswith("- uid 1") and "No messages matched" not in out   # the rows are marked as outside data; plain() takes the marks off

    (tmp_path / "b").mkdir()
    st, g, gm = outlook(tmp_path / "b")
    out = await tools_by_name(mail_tools(Mailboxes(Mail(st), gm)))["email_list"].handler({})
    assert plain(out).startswith("- uid")
    assert not any(c[1].split("?")[0].endswith("/me/mailFolders/inbox") for c in g.calls)


async def test_other_connected_mailboxes_are_named_as_not_searched(tmp_path):
    st, _, _ = outlook(tmp_path)
    imap = Mail(st, imap=FakeBox().imap)
    await imap.connect("gmail", ADDRESS, PASSWORD)
    boxes = Mailboxes(imap, GraphMail(st, fetcher=EmptyGraph()))
    out = await tools_by_name(mail_tools(boxes))["email_list"].handler({"account": "outlook"})
    assert f"Not searched: mail-gmail ({ADDRESS})" in out


def test_a_change_that_matched_nothing_names_the_folder():
    got = {"done": 0, "total": 0, "already": 0, "folder": "INBOX", "dest": "", "gmail": False, "labels_only": False, "stopped": ""}
    assert update_report("read", got) == "No messages matched in INBOX; nothing was changed."


async def test_a_reply_that_checked_an_empty_mailbox_says_what_it_found_before_its_buttons(tmp_path):
    from assistant.agent.loop import CLOSER_HELD_NOTE   # new constant: imported here so the other tests fail on their own without it

    mail = await gmail_with(tmp_path)
    shown = []

    async def buttons(args):
        shown.append(args)
        return "The buttons are attached."

    tools = [*mail_tools(mail), Tool("quick_replies", "buttons", {"type": "object"}, buttons, closes_reply=True)]
    fn = scripted(
        [TextDelta("I'll check your mail."), ToolCall("c1", "email_list", "{}"), Done("tool_calls")],
        [ToolCall("c2", "quick_replies", '{"q": 1}'), Done("tool_calls")],          # buttons, nothing said about what came back
        [TextDelta("Your Gmail inbox is empty (0 messages)."), ToolCall("c3", "quick_replies", '{"q": 2}'), Done("tool_calls")],
    )
    events = [e async for e in run_agent("p", "m", [{"role": "user", "content": "why is my mail not read?"}], tools, stream_fn=fn)]
    results = {e.id: e for e in events if isinstance(e, ToolResult)}
    listed = results["c1"].output
    assert "mail-gmail" in listed and "folder INBOX" in listed and "holds 0 messages" in listed
    held = [m["content"] for m in fn.seen[2].messages if m.get("role") == "tool" and m.get("tool_call_id") == "c2"]
    assert held == [CLOSER_HELD_NOTE.format(name="quick_replies")]
    assert "c2" not in {e.id for e in events if isinstance(e, (ToolStarted, ToolResult))}   # the held call reaches no app
    assert not results["c3"].is_error and shown == [{"q": 2}]                   # only the buttons after the facts were shown
    assert len(fn.seen) == 3 and isinstance(events[-1], AgentDone)
    assert "empty (0 messages)" in "".join(e.text for e in events if isinstance(e, AssistantText))


def _service_tool(tmp_path):
    st = Store(tmp_path / "s.db")
    mail = Mail(st)
    return st, mail, oauth_tools(lambda: ways(st, mail, browser=True), DeviceFlows(st), mail)[0]


async def test_connect_service_with_an_unknown_id_is_an_error_result_that_lists_the_ids(tmp_path):
    _st, _mail, tool = _service_tool(tmp_path)
    fn = scripted([ToolCall("c1", "connect_service", '{"service": "myspace"}'), Done("tool_calls")], [TextDelta("ok"), Done("stop")])
    events = [e async for e in run_agent("p", "m", [{"role": "user", "content": "x"}], [tool], stream_fn=fn)]
    result = next(e for e in events if isinstance(e, ToolResult))
    assert result.is_error and result.output.startswith("error: 'myspace' is not a connector id") and "github" in result.output


async def test_connect_service_with_a_declared_name_points_to_its_id(tmp_path):
    from assistant.connector_names import ConnectorNames

    st, mail, tool = _service_tool(tmp_path)
    assert "It names 'outlook_mail' (Outlook Mail)" in await stopped(tool.handler({"service": "Outlook Mail"}))
    assert "service='outlook_mail'" in await stopped(tool.handler({"service": "Outlook Mail"}))
    assert "It names 'outlook_mail' (Outlook Mail)" in await stopped(tool.handler({"service": "outlook-mail"}))
    may = await stopped(tool.handler({"service": "outlook"}))
    assert "It may mean:" in may and "outlook_mail (Outlook Mail)" in may and "outlook_calendar (Outlook Calendar)" in may
    assert "outlook_contacts (Outlook Contacts)" in may
    for said in ("Microsoft",):
        text = await stopped(tool.handler({"service": said}))
        assert "outlook_mail" in text and "outlook_calendar" in text and "outlook_contacts" in text
    assert "It names 'imap_email'" in await stopped(tool.handler({"service": "Naver Mail"}))
    assert "It names 'imap_email'" in await stopped(tool.handler({"service": "IMAP Email"}))
    assert ConnectorNames(ways(st, mail, browser=True)).match("outlook mail") == ["outlook_mail"]


async def test_connect_service_with_a_valid_id_works_as_before(tmp_path):
    from assistant.agent import facts as tool_facts

    _st, _mail, tool = _service_tool(tmp_path)
    assert "card" in await tool.handler({"service": "github"})
    assert "card" in await tool.handler({"service": "outlook_mail"})
    box = {}
    token = tool_facts.current.set(box)
    try:
        await tool.handler({"service": "outlook_mail"})          # not connected: the card is shown, no fact
        assert box == {}
    finally:
        tool_facts.current.reset(token)


class CountFails(EmptyGraph):
    """The list answers (empty); the folder-count request fails in a way that is not a MailError."""

    def __init__(self, how):
        super().__init__()
        self.how = how

    async def __call__(self, method, url, **kw):
        if url.split("?")[0].endswith("/me/mailFolders/inbox"):
            if self.how == "raise":
                raise RuntimeError("connection reset")
            return Reply(200, {}, b"not json", False)
        return await super().__call__(method, url, **kw)


@pytest.mark.parametrize("how", ["raise", "garbage"])
async def test_an_outlook_count_that_fails_leaves_the_empty_list_standing(tmp_path, how):
    st, _g, _gm = outlook(tmp_path)
    boxes = Mailboxes(Mail(st), GraphMail(st, fetcher=CountFails(how)))
    out = await tools_by_name(mail_tools(boxes))["email_list"].handler({"account": "outlook"})
    assert "No messages matched in the mailbox outlook (me@outlook.com), folder INBOX" in out
    assert "did not say how many" in out and not out.startswith("error")


async def test_a_closing_call_after_a_connect_card_is_not_held(tmp_path):
    """One line, connect_service (the card is on screen), then a question: the owner's flow; the card is not a look-up to report."""
    _st, _mail, connect = _service_tool(tmp_path)

    async def buttons(args):
        return "The buttons are attached."

    fn = scripted([TextDelta("Connect GitHub on the card below."), ToolCall("c1", "connect_service", '{"service": "github"}'), Done("tool_calls")],
                  [ToolCall("c2", "await_reply", '{"topic": "connect"}'), Done("tool_calls")])
    tools = [connect, Tool("await_reply", "wait", {"type": "object"}, buttons, closes_reply=True)]
    events = [e async for e in run_agent("p", "m", [{"role": "user", "content": "connect github"}], tools, stream_fn=fn)]
    results = {e.id: e for e in events if isinstance(e, ToolResult)}
    assert not results["c1"].is_error and not results["c2"].is_error and len(fn.seen) == 2 and isinstance(events[-1], AgentDone)


def test_only_tools_that_bring_back_facts_declare_fetches(tmp_path):
    from test_prompt import _test_app

    tools = {t.name: t for t in _test_app(tmp_path).state.tools}
    fetching = {n for n, t in tools.items() if t.fetches}
    assert {"email_list", "email_read", "connector_get", "web_search", "web_fetch", "weather", "calendar_events"} <= fetching
    assert not {"connect_service", "my_location", "memory_search", "find_tools", "vault_status"} & fetching
    for n in fetching:   # a fetching tool only reads, and never closes a reply or puts something in front of the owner itself
        assert tools[n].read_only and not tools[n].closes_reply and not tools[n].reaches_owner, n

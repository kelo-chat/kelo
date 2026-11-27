"""An approval card shows every line of what it asks to allow (approval_lines.py): the server cuts no card's lines, and an app released
before it drew every line (Android 0.10.7 / 0.10.8, desktop 1.0.14 / 1.0.15, iPhone 1.0.5 / 1.0.6: they keep the first four lines that
have a value) gets the lines folded so that none is lost. An app that draws every line says so (X-Kelo-App-Lines: all) and gets them
as they are. Checked with the headers those released apps really send (fixtures/app_requests)."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
import websockets

from assistant.agent import Tool
from assistant.providers import Done, TextDelta, ToolCall
from assistant.run_asks import purpose_lines
from assistant.server import arg_lines, create_app
from assistant.tools.mail_tools import card_extra, describe_text

from test_agent_profile import app_settings, approval_tool
from test_channels_telegram import rig  # noqa: F401  (the fixture)
from test_server import AUTH, Running, scripted

FIXTURES = Path(__file__).parent / "fixtures" / "app_requests"
RELEASED = ("android-0.10.7", "android-0.10.8", "desktop-1.0.14", "desktop-1.0.15", "ios-0.10.7", "ios-0.10.8")
EVERY_LINE = {"X-Kelo-App-Lines": "all"}

SENDER = "me@example.com"
DESIGNED = {"to": ["bob@example.com"], "cc": ["carol@example.com"], "subject": "Lunch on Friday",
            "body": "Shall we meet at noon?\nThe usual place.", "html": "<p>Shall we meet at noon?</p><p>The usual place.</p>"}


def released_headers(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))["headers"]


def drawn_by_released_app(lines):
    """What a released app draws of `lines`: the pairs with a non-empty text value, the first four of them (Kotlin ApprovalLine.parseList
    `.take(MAX)`, MAX = 4; Swift ApprovalLine.parseList `prefix(max)`, max = 4; both at tags android-0.10.8 / ios-1.0.6)."""
    return [x for x in lines if isinstance(x, dict) and isinstance(x.get("value"), str) and x["value"].strip()][:4]


def loses_nothing(built, sent):
    shown = "\n".join(x["value"] for x in drawn_by_released_app(sent))
    return [x["value"] for x in built if x["value"].strip() not in shown]


def mail_tool(ran):
    async def handler(args):
        ran.append(args)
        return "sent"

    async def describe(args):
        return describe_text(args, SENDER)

    return Tool("email_send", "email_send", {"type": "object"}, handler, requires_approval=True, describe=describe,
                approval_extra=lambda aid, a: card_extra(aid, a, sender=SENDER))


# ---- the rules, one by one ---------------------------------------------------------------------------------------------------

def test_a_runs_reason_is_added_to_the_cards_lines_and_none_is_dropped():
    lines = [{"label": str(i), "value": f"v{i}"} for i in range(4)]
    out = purpose_lines("the run's reason", lines)
    assert out == [{"label": "Why", "value": "the run's reason"}, *lines]


def test_every_labelled_argument_is_a_line():
    args = {"site": "shop.example", "to": "bob", "subject": "s", "amount": "3", "currency": "KRW", "text": "hello"}
    assert [x["label"] for x in arg_lines(args)] == ["Site", "To", "Subject", "Amount", "Currency", "Text to type"]


def test_the_fold_for_an_app_that_keeps_four_lines():
    from assistant.approval_lines import folded

    four = [{"label": "a", "value": "1"}, {"label": "b", "value": "2"}, {"label": "", "value": "3"}, {"label": "d", "value": "4"}]
    assert folded(four) is four                                             # nothing to fold: as it is
    with_empty = [*four, {"label": "e", "value": "  "}]
    assert folded(with_empty) is with_empty                                 # an empty value is not drawn, so it does not count
    six = [*four, {"label": "e", "value": "5\nmore"}, {"label": "", "value": "6"}]
    out = folded(six)
    assert out[:3] == six[:3]
    assert out[3] == {"label": "", "value": "d: 4\ne: 5\nmore\n6", "full": True}
    assert drawn_by_released_app(out) == out and loses_nothing(six, out) == []


# ---- the chat: a designed mail with Cc (From, To, Also to, Subject, Message) --------------------------------------------------

async def socket_card(url, headers):
    async with websockets.connect(url, additional_headers=headers) as ws:
        async for msg in ws:
            frame = json.loads(msg)
            if (frame.get("event") or {}).get("type") == "approval_request":
                return frame["event"]
    raise AssertionError("no card on the socket")


async def chat_mail_card(tmp_path, check):
    ran: list = []
    fn = scripted([ToolCall("c1", "email_send", json.dumps(DESIGNED)), Done("tool_calls")], [TextDelta("ok"), Done("stop")])
    async with Running(create_app(app_settings(tmp_path), tools=[mail_tool(ran)], stream_fn=fn)) as srv, \
            httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        tid = (await c.post("/api/turns", json={"text": "mail bob"})).json()["id"]
        for _ in range(300):
            items = (await c.get("/api/approvals/pending")).json()["items"]
            if items:
                break
            await asyncio.sleep(0.02)
        built = card_extra("x", DESIGNED, sender=SENDER)["lines"]
        assert [x["label"] for x in built] == ["From", "To", "Also to", "Subject", "Message"]

        async def sent(headers):
            pending = (await c.get("/api/approvals/pending", headers=headers)).json()["items"][0]["lines"]
            polled = next(e for e in (await c.get(f"/api/turns/{tid}", params={"after": 0, "wait": 0}, headers=headers)).json()["events"]
                          if e["type"] == "approval_request")["lines"]
            socket = (await socket_card(srv.url.replace("http://", "ws://") + f"/api/turns/{tid}/ws", {**AUTH, **headers}))["lines"]
            return {"pending": pending, "poll": polled, "socket": socket}

        await check(built, sent)
        await c.post(f"/api/approvals/{items[0]['approval_id']}", json={"approve": False})


@pytest.mark.parametrize("release", RELEASED)
async def test_a_released_app_sees_every_value_of_a_mail_card_with_cc(tmp_path, release):
    async def check(built, sent):
        for where, lines in (await sent(released_headers(release))).items():
            assert loses_nothing(built, lines) == [], (release, where, lines)
            assert drawn_by_released_app(lines)[:3] == built[:3], (release, where)   # From, To, Also to stay their own lines
    await chat_mail_card(tmp_path, check)


async def test_an_app_that_draws_every_line_gets_them_as_they_are(tmp_path):
    async def check(built, sent):
        for where, lines in (await sent({**released_headers("android-0.10.8"), **EVERY_LINE})).items():
            assert lines == built, where
    await chat_mail_card(tmp_path, check)


# ---- an unattended run outside its permission: "Why it asks" first, then the mail ---------------------------------------------

async def test_a_scheduled_runs_mail_card_keeps_its_subject(tmp_path, monkeypatch):
    from test_conditional_grants import Plan, _pending, server_model, start, until
    from assistant.schedule_grants import ConditionalGrants

    monkeypatch.setattr("assistant.server.UNATTENDED_APPROVAL_SECONDS", 3)
    plain = {"to": ["boss@example.com"], "cc": ["carol@example.com"], "subject": "Package", "body": "Your package arrived: a lamp"}
    ran: list = []
    tool = approval_tool("email_send", ran, approval_extra=lambda aid, a: card_extra(aid, a, sender=SENDER))
    app = create_app(app_settings(tmp_path), tools=[tool], stream_fn=server_model(Plan(("email_send", plain))))
    grants: ConditionalGrants = app.state.schedule_grants
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        scope, fire, _ = await start(c, app, "schedule")
        grants.add_action(scope, "send", "tell", ["wife@example.com"], max_count=1, once=True, template="Your package arrived: {item}")
        running = asyncio.ensure_future(fire())
        card = (await until(lambda: _pending(c), tries=400))[0]
        built = card_extra("x", plain, sender=SENDER)["lines"]
        assert [x["label"] for x in built] == ["From", "To", "Also to", "Subject"]

        new = (await c.get("/api/approvals/pending", headers={**released_headers("ios-0.10.8"), **EVERY_LINE})).json()["items"][0]["lines"]
        assert [x["label"] for x in new] == ["Why it asks", "From", "To", "Also to", "Subject"]
        assert new[1:] == built
        for release in RELEASED:
            old = (await c.get("/api/approvals/pending", headers=released_headers(release))).json()["items"][0]["lines"]
            assert loses_nothing(new, old) == [], (release, old)
        await c.post(f"/api/approvals/{card['approval_id']}", json={"approve": False})
        await running
        assert ran == []


# ---- a messenger card (Telegram): the server draws it itself, every line -------------------------------------------------------

async def test_a_messenger_card_has_every_line(rig):  # noqa: F811
    async with rig() as r:
        await r.pair()
        extra = card_extra("ap9", DESIGNED, sender=SENDER)
        ev = {"type": "approval_request", "approval_id": "", "ask": "Send this email?", "detail": describe_text(DESIGNED, SENDER),
              "lines": extra["lines"]}
        await r.mgr._send_card("telegram", r.mgr._ch["telegram"], "7", ev)
        text = r.sent()[-1]
        assert "Message: Shall we meet at noon?" in text and "The usual place." in text

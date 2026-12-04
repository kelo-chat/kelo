"""Mail attachments (card p-chat-output-cap-loop, part C): email_send takes files by path under uploads/ or files/; the server reads the
bytes at send time, the card names each file with its size, the frozen send and the done_once fingerprint hold the content hash, and a body is
never cut silently. A file never passes through the model's output."""

from __future__ import annotations

import json
import os
from email.message import EmailMessage

import pytest

from assistant.agent import AgentDone, Tool, ToolResult, run_agent
from assistant.deliverables import Deliverables
from assistant.done_once import ActionLedger, DoneOnce
from assistant.home import Home
from assistant.mail import Mail
from assistant.mail_attachments import MailFiles
from assistant.prepared_send import freeze
from assistant.providers import Done, ToolCall
from assistant.store import Store
from assistant.tools.mail_tools import mail_tools

from test_mail import ADDRESS, PASSWORD, FakeMailServer

async def valid(tool, args):
    got = tool.validate(args)
    return await got if hasattr(got, "__await__") else got


PDF = b"%PDF-1.4 " + bytes(range(256)) * 40


async def rig(tmp_path):
    fake = FakeMailServer()
    st = Store(tmp_path / "s.db")
    mail = Mail(st, imap=fake.imap, smtp=fake.smtp)
    await mail.connect("gmail", ADDRESS, PASSWORD)
    home = Home(tmp_path / "home")
    library = Deliverables(home)
    name = library.save("report.pdf", PDF)
    (home.root / "uploads").mkdir(exist_ok=True)
    (home.root / "uploads" / "notes.pdf").write_bytes(b"%PDF upload bytes")
    files = MailFiles(home, library)
    tools = {t.name: t for t in mail_tools(mail, files)}
    return fake, home, library, name, files, tools


def sent_args(**more):
    return {"to": ["kim@example.com"], "subject": "The report", **more}


async def test_a_file_of_the_library_arrives_as_an_attachment_with_the_same_bytes_and_name(tmp_path):
    fake, home, library, name, files, tools = await rig(tmp_path)
    args = sent_args(attachments=["files/report.pdf", "uploads/notes.pdf"])
    assert await valid(tools["email_send"], args) is None                       # no body at all: the files are the content
    assert (await tools["email_send"].handler(args)).startswith("sent to")
    (msg,) = fake.sent
    parts = {p.get_filename(): p.get_content() for p in msg.iter_attachments()}
    assert parts == {"report.pdf": PDF, "notes.pdf": b"%PDF upload bytes"}
    assert {p.get_content_type() for p in msg.iter_attachments()} == {"application/pdf"}


async def test_a_body_longer_than_fifty_thousand_characters_is_sent_whole(tmp_path):
    fake, home, library, name, files, tools = await rig(tmp_path)
    text = "lorem ipsum " * 6000
    assert len(text) > 50_000
    args = sent_args(body=text)
    assert await valid(tools["email_send"], args) is None
    await tools["email_send"].handler(args)
    assert fake.sent[0].get_body(("plain",)).get_content().strip() == text.strip()


@pytest.mark.parametrize("path", ["../x.pdf", "/etc/passwd", "files/../s.db", "files/missing.pdf", "MEMORY.md", "uploads/sub/x.pdf", "s.db",
                                  "files/.hidden", "uploads/", "files/", "https://example.com/x.pdf", "", "other/report.pdf", "notes.pdf", "report.pdf"])
async def test_a_path_outside_uploads_and_files_is_refused_before_a_card(tmp_path, path):
    fake, home, library, name, files, tools = await rig(tmp_path)
    refusal = await valid(tools["email_send"], sent_args(attachments=[path], body="hi"))
    assert refusal and "attach" in refusal or refusal
    assert refusal is not None


async def test_a_symlink_out_of_the_library_is_refused(tmp_path):
    fake, home, library, name, files, tools = await rig(tmp_path)
    secret = tmp_path / "secret.pdf"
    secret.write_bytes(b"secret")
    os.symlink(secret, library.dir / "link.pdf")
    assert await valid(tools["email_send"], sent_args(attachments=["files/link.pdf"], body="hi"))
    os.symlink(secret, home.root / "uploads" / "link2.pdf")
    assert await valid(tools["email_send"], sent_args(attachments=["uploads/link2.pdf"], body="hi"))


async def test_a_mail_with_no_content_at_all_is_refused(tmp_path):
    fake, home, library, name, files, tools = await rig(tmp_path)
    assert await valid(tools["email_send"], sent_args())
    assert await valid(tools["email_send"], sent_args(body="   "))
    assert await valid(tools["email_send"], sent_args(body="hello")) is None


async def test_the_card_lists_each_attachment_by_name_and_size(tmp_path):
    fake, home, library, name, files, tools = await rig(tmp_path)
    args = sent_args(attachments=["files/report.pdf"], body="here it is")
    assert await valid(tools["email_send"], args) is None
    extra = tools["email_send"].approval_extra("a1", args)
    shown = [x for x in extra["lines"] if "report.pdf" in x["value"]]
    assert shown and "KB" in shown[0]["value"] and "files/" not in shown[0]["value"] and str(home.root) not in json.dumps(extra)
    described = await tools["email_send"].describe(args)
    assert "1 attachment(s)" in described and "KB" in described and described.index("1 attachment(s)") < 300


async def test_the_frozen_send_and_the_fingerprint_change_when_the_file_changes(tmp_path):
    from assistant.done_once import ActionFingerprint as Fingerprint
    from assistant import effects
    fake, home, library, name, files, tools = await rig(tmp_path)
    args = sent_args(attachments=["files/report.pdf"], body="here it is")
    assert await valid(tools["email_send"], args) is None
    before, fp_before = freeze("email_send", args).digest, Fingerprint.of(effects.effect_of("email_send", args), "email_send", args)
    assert freeze("email_send", dict(args)).digest == before
    (library.dir / "report.pdf").write_bytes(PDF + b"changed")
    after, fp_after = freeze("email_send", args).digest, Fingerprint.of(effects.effect_of("email_send", args), "email_send", args)
    assert after != before and fp_after != fp_before                        # a file that changed after the card asks again, and is not "the same send"
    assert freeze("email_send", sent_args(body="here it is")).digest not in (before, after)


async def test_the_same_send_with_the_same_attachment_is_a_repeat_and_another_file_is_not(tmp_path):
    from assistant import effects
    fake, home, library, name, files, tools = await rig(tmp_path)
    once = DoneOnce(ActionLedger(Store()), effect=lambda tool, args: effects.effect_of(tool, args),
                    turn=lambda: {"task_id": 1, "turn_id": "t1", "source": "chat", "unattended": False, "request": "mail the report"})
    tool = Tool("email_send", "email_send", {}, None, requires_approval=True)
    args = sent_args(attachments=["files/report.pdf"], body="here it is")
    first = await once.begin(tool, dict(args), approved=True)
    assert first is not None and not first.block
    first.settle("sent to kim@example.com", "sent to kim@example.com")
    again = await once.begin(tool, dict(args), approved=True)
    assert again is not None and again.block                                  # the same files, the same send: a repeat
    library.save("other.pdf", b"%PDF other")
    other = await once.begin(tool, sent_args(attachments=["files/other.pdf"], body="here it is"), approved=True)
    assert other is not None and not other.block


# ------------------------------------------------------------------------------------------------ the real path

async def test_mail_me_the_file_through_run_agent_is_one_card_one_send_and_small_arguments(tmp_path):
    fake, home, library, name, files, tools = await rig(tmp_path)
    calls = {"n": 0}
    given = json.dumps({"to": ["kim@example.com"], "subject": "The report", "attachments": ["files/report.pdf"]})

    async def fn(provider, request, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            yield ToolCall("c1", "email_send", given)
            yield Done("tool_calls")
        else:
            from assistant.providers import TextDelta
            yield TextDelta("Sent.")
            yield Done("stop")
    asked: list[str] = []

    async def approve(req):
        asked.append(req.name)
        return True
    events = [e async for e in run_agent("anthropic", "claude-fable-5-2", [{"role": "user", "content": "mail me files/report.pdf"}],
                                         [tools["email_send"]], stream_fn=fn, approve=approve, max_steps=6)]
    assert asked == ["email_send"] and len(fake.sent) == 1 and len(given) < 200
    assert next(fake.sent[0].iter_attachments()).get_content() == PDF
    assert [e.output for e in events if isinstance(e, ToolResult)][0].startswith("sent to")
    assert isinstance(events[-1], AgentDone)


# ------------------------------------------------------------------------------------------------ Outlook (Graph)

class FakeGraphDraft:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, object]] = []

    async def __call__(self, method, url, *, allowed_hosts, headers=None, content=None, **_):
        from urllib.parse import urlsplit
        from assistant.netguard import Reply
        body = json.loads(content) if content and headers.get("Content-Type") == "application/json" else content
        self.calls.append((method, urlsplit(url).path.removeprefix("/v1.0"), body if not isinstance(body, bytes) else len(body)))
        path = urlsplit(url).path.removeprefix("/v1.0")
        if path == "/me/messages" and method == "POST":
            return Reply(201, {}, json.dumps({"id": "DRAFT1"}).encode(), False)
        if path.endswith("/createUploadSession"):
            return Reply(201, {}, json.dumps({"uploadUrl": "https://outlook.office.com/api/upload/xyz?authtoken=t"}).encode(), False)
        if path.endswith("/attachments"):
            return Reply(201, {}, b"{}", False)
        if method == "PUT":
            return Reply(201 if headers["Content-Range"].endswith(f"/{headers['Content-Range'].split('/')[1]}") else 200, {}, b"{}", False)
        if path.endswith("/send"):
            return Reply(202, {}, b"", False)
        return Reply(404, {}, b"{}", False)


async def test_outlook_sends_a_draft_with_a_small_file_inline_and_a_large_one_through_an_upload_session(tmp_path):
    from assistant.mailboxes import Mailboxes
    from assistant.microsoft_mail import INLINE_ATTACHMENT_LIMIT, UPLOAD_CHUNK, GraphMail
    from test_microsoft_mail import outlook
    st, _, _ = outlook(tmp_path)
    g = FakeGraphDraft()
    boxes = Mailboxes(Mail(st), GraphMail(st, fetcher=g))
    from assistant.mail_attachments import Blob
    small = Blob("small.pdf", "application/pdf", b"%PDF small", "h1")
    big = Blob("big.pdf", "application/pdf", b"x" * (INLINE_ATTACHMENT_LIMIT + UPLOAD_CHUNK), "h2")
    assert await boxes.send("outlook", ["a@example.org"], "Hi", "see files", attachments=[small, big]) == "sent to a@example.org"
    kinds = [(m, p) for m, p, _ in g.calls if not p.startswith("/me") or p != "/me"]
    paths = [p for _, p, _ in g.calls if p.startswith("/me/messages")]
    assert paths[0] == "/me/messages" and paths[-1] == "/me/messages/DRAFT1/send"
    assert "/me/messages/DRAFT1/attachments" in paths and "/me/messages/DRAFT1/attachments/createUploadSession" in paths
    assert [c for c in g.calls if c[0] == "PUT"] and sum(c[2] for c in g.calls if c[0] == "PUT") == len(big.data)
    inline = next(b for m, p, b in g.calls if p == "/me/messages/DRAFT1/attachments")
    assert inline["name"] == "small.pdf" and inline["@odata.type"] == "#microsoft.graph.fileAttachment" and kinds


async def test_outlook_refuses_an_upload_address_that_is_not_a_microsoft_host(tmp_path):
    import pytest as _pytest
    from assistant.mail import MailError
    from assistant.mailboxes import Mailboxes
    from assistant.microsoft_mail import INLINE_ATTACHMENT_LIMIT, GraphMail
    from assistant.netguard import Reply
    from test_microsoft_mail import outlook
    st, _, _ = outlook(tmp_path)
    g = FakeGraphDraft()
    original = g.__call__

    async def evil(method, url, **kw):
        if url.endswith("/createUploadSession"):
            return Reply(201, {}, json.dumps({"uploadUrl": "https://evil.example/up"}).encode(), False)
        return await original(method, url, **kw)
    boxes = Mailboxes(Mail(st), GraphMail(st, fetcher=evil))
    from assistant.mail_attachments import Blob
    big = Blob("big.pdf", "application/pdf", b"x" * (INLINE_ATTACHMENT_LIMIT + 10), "h")
    with _pytest.raises(MailError):
        await boxes.send("outlook", ["a@example.org"], "Hi", "see file", attachments=[big])


# ------------------------------------------------------------------------------------------------ revision 1 (security review of part C)

async def test_a_send_with_attachments_always_asks_and_is_never_remembered_whatever_the_owner_allowed(tmp_path):
    """C-H1: the send mode "allow" (and a recipient rule, a task's or a schedule's permission) covers a mail WITHOUT files, never one with."""
    import dataclasses
    from assistant.permissions import Gate
    from test_permissions import GMAIL, perms, run_calls
    fake, home, library, name, files, tools = await rig(tmp_path)
    ran: list[dict] = []

    async def count(args):
        ran.append(args)
        return "sent"
    real = tools["email_send"]
    tool = dataclasses.replace(real, handler=count, validate=None, approval_extra=None)
    _, p = perms()
    p.put(GMAIL, {"send": "allow"})
    plain = {"to": ["kim@example.com"], "subject": "s", "body": "hello", "account": "gmail"}
    _, asked, _ = await run_calls([tool], Gate(p), ("email_send", plain))
    assert asked == [] and len(ran) == 1                                          # allow: no card for a mail without files
    ran.clear()
    with_file = {**plain, "attachments": ["files/report.pdf"]}
    _, asked, _ = await run_calls([tool], Gate(p), ("email_send", with_file))
    assert [r.name for r in asked] == ["email_send"] and asked[0].force is True    # a card, whatever "allow" said
    assert asked[0].trail == []                                                    # and no "always for this recipient"
    assert len(ran) == 1                                                           # (the scripted owner answered yes once)
    from assistant.activity import rule_kind
    assert tool.always_ask is not None and tool.always_ask(with_file) and not tool.always_ask(plain)


async def test_an_attachment_send_card_comes_through_the_real_chat_path_and_cannot_be_remembered(tmp_path):
    import httpx
    from assistant.providers import TextDelta
    from assistant.server import Settings, create_app
    from test_mail import ADDRESS as ADDR, PASSWORD as PW, app_with
    from test_server import AUTH, TOKEN, Running
    fake = FakeMailServer()
    calls = {"n": 0}

    async def model(provider, request, **kw):
        calls["n"] += 1
        if calls["n"] == 1:   # an earlier step reads the mailbox: the card's trail must stay empty all the same (a forced card is not remembered)
            yield ToolCall("c0", "email_read", json.dumps({"uid": "1"}))
            yield Done("tool_calls")
        elif calls["n"] == 2:
            yield ToolCall("c1", "email_send", json.dumps({"to": ["kim@example.com"], "subject": "The report", "body": "내일 10시에 봬요.",
                                                           "attachments": ["files/report.pdf"]}))
            yield Done("tool_calls")
        else:
            yield TextDelta("asked")
            yield Done("stop")
    app = create_app(Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "s.db"), home_dir=str(tmp_path / "home")),
                     tools=None, stream_fn=model, mail_imap=fake.imap, mail_smtp=fake.smtp)
    (tmp_path / "home" / "files").mkdir(parents=True, exist_ok=True)
    (tmp_path / "home" / "files" / "report.pdf").write_bytes(PDF)       # the user's library
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        assert (await c.post("/api/mail/accounts", json={"provider": "gmail", "address": ADDR, "password": PW})).status_code == 200
        await c.put("/api/connectors/gmail/permissions", json={"send": "allow"})
        async with c.stream("POST", "/api/talk", json={"text": "mail me the report"}) as r:
            seen = []
            async for line in r.aiter_lines():
                if line.startswith("data: "):
                    ev = json.loads(line[6:])
                    seen.append(ev)
                    if ev.get("type") == "approval_request":
                        assert ev["can_remember"] is False and ev["can_remember_recipient"] is False and not ev.get("trail")
                        assert ev["can_remember_schedule"] is False
                        assert any("report.pdf" in str(x.get("value")) for x in ev.get("lines") or [])
                        await c.post(f"/api/approvals/{ev['approval_id']}", json={"approve": False})
        assert any(e.get("type") == "approval_request" for e in seen) and fake.sent == []


async def test_the_bytes_that_go_out_are_the_bytes_that_were_approved_even_if_the_file_changes_during_the_sign_in(tmp_path):
    """C-M1: the file is read ONCE when the card is built; a swap after the hash check is not sent."""
    fake = FakeMailServer()
    st = Store(tmp_path / "s.db")
    mail = Mail(st, imap=fake.imap, smtp=fake.smtp)
    await mail.connect("gmail", ADDRESS, PASSWORD)
    home = Home(tmp_path / "home")
    library = Deliverables(home)
    library.save("report.pdf", PDF)
    files = MailFiles(home, library)
    tools = {t.name: t for t in mail_tools(mail, files)}
    original = mail._signin

    async def swapping(*a, **k):
        (library.dir / "report.pdf").write_bytes(b"SWAPPED AFTER THE CHECK")     # the file changes while the sign-in is awaited
        return await original(*a, **k)
    mail._signin = swapping
    given = json.dumps({"to": ["kim@example.com"], "subject": "The report", "attachments": ["files/report.pdf"]})
    calls = {"n": 0}

    async def fn(provider, request, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            yield ToolCall("c1", "email_send", given)
            yield Done("tool_calls")
        else:
            from assistant.providers import TextDelta
            yield TextDelta("ok")
            yield Done("stop")

    async def approve(req):
        return True
    [e async for e in run_agent("anthropic", "claude-fable-5-2", [{"role": "user", "content": "mail it"}], [tools["email_send"]],
                                stream_fn=fn, approve=approve, max_steps=6)]
    assert len(fake.sent) == 1
    assert next(fake.sent[0].iter_attachments()).get_content() == PDF            # the approved bytes, not the swapped ones


async def test_a_file_that_is_too_big_for_the_mailbox_is_refused_before_any_card_with_its_own_limit(tmp_path):
    """C-M2: the limit is the mailbox's own (the SMTP server announces SIZE); nothing is read for the card above it."""
    fake = FakeMailServer()
    real_smtp = fake.smtp

    def smtp_with_size(host, port):
        conn = real_smtp(host, port)
        conn.ehlo = lambda: (250, b"ok")
        conn.esmtp_features = {"size": str(len(PDF) * 2)}      # the server takes messages up to twice the file's size
        return conn
    fake.smtp = smtp_with_size
    st = Store(tmp_path / "s.db")
    mail = Mail(st, imap=fake.imap, smtp=fake.smtp)
    await mail.connect("gmail", ADDRESS, PASSWORD)
    home = Home(tmp_path / "home")
    library = Deliverables(home)
    library.save("report.pdf", PDF)
    library.save("huge.pdf", PDF * 4)
    files = MailFiles(home, library)
    tools = {t.name: t for t in mail_tools(mail, files)}

    async def verdict(**more):
        return await valid(tools["email_send"], sent_args(body="hi", **more))
    assert await verdict(attachments=["files/report.pdf"]) is None
    refusal = await verdict(attachments=["files/huge.pdf"])
    assert refusal and "huge.pdf" in refusal and "at most" in refusal


async def test_the_files_are_read_off_the_event_loop(tmp_path):
    import threading
    fake, home, library, name, files, tools = await rig(tmp_path)
    seen: list[str] = []
    original = files.read_each

    def spy(raw):
        seen.append(threading.current_thread().name)
        return original(raw)
    files.read_each = spy
    args = sent_args(attachments=["files/report.pdf"], body="hi")
    assert await valid(tools["email_send"], args) is None
    from assistant.agent.loop import _freeze_off_loop
    await _freeze_off_loop("email_send", args)
    assert seen and all(n != "MainThread" for n in seen)


async def test_the_card_names_the_count_and_total_in_its_first_words_and_says_the_files_were_not_checked(tmp_path):
    fake, home, library, name, files, tools = await rig(tmp_path)
    args = sent_args(attachments=["files/report.pdf", "uploads/notes.pdf"], body="hi")
    assert await valid(tools["email_send"], args) is None
    detail = (await tools["email_send"].describe(args))[:300]
    assert "kim@example.com" in detail and "The report" in detail and "2" in detail and "KB" in detail
    extra = tools["email_send"].approval_extra("a1", args)
    assert any("not checked" in str(x.get("value")).lower() or "not checked" in str(x.get("label")).lower() for x in extra["lines"])


async def test_a_long_list_of_attachments_is_bounded_on_the_card_line_and_whole_in_the_full_body(tmp_path):
    from assistant.tools.mail_tools import SHORT_FILES
    fake, home, library, name, files, tools = await rig(tmp_path)
    names = [f"files/{library.save(f'doc{i}.pdf', PDF)}" for i in range(SHORT_FILES + 5)]
    args = sent_args(attachments=names, body="hi")
    assert await valid(tools["email_send"], args) is None
    lines = tools["email_send"].approval_extra("a1", args)["lines"]
    short = next(x for x in lines if x["label"] == "Attachments")
    assert "+5 more" in short["value"] and "doc0.pdf" in short["value"]
    full = next(x for x in lines if x.get("full") and "doc%d.pdf" % (SHORT_FILES + 4) in x["value"])
    assert all(f"doc{i}.pdf" in full["value"] for i in range(SHORT_FILES + 5))


# ------------------------------------------------------------------------------------------------ the cut flag of the other adapters (part B low follow-up)

def _sse(chunks: list[dict], named: bool = False) -> bytes:
    return "".join((f"event: {c['type']}\n" if named else "") + f"data: {json.dumps(c)}\n\n" for c in chunks).encode()


async def _events(module, base: str, body: bytes, req=None):
    import httpx as _httpx
    from assistant.providers.types import ChatRequest
    handler = lambda request: _httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})   # noqa: E731
    async with _httpx.AsyncClient(transport=_httpx.MockTransport(handler)) as c:
        return [e async for e in module.stream(c, base, {}, req or ChatRequest(model="m", messages=[{"role": "user", "content": "hi"}]))]


async def test_the_openai_chat_adapter_marks_the_call_a_length_stop_cut_and_not_an_ordinary_one():
    from assistant.providers.transports import openai_chat as oc

    def chunks(finish: str) -> list[dict]:
        return [{"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "email_send", "arguments": '{"to": ["a'}}]}}]},
                {"choices": [{"delta": {}, "finish_reason": finish}]}]
    cut = await _events(oc, "https://x", _sse(chunks("length")) + b"data: [DONE]\n\n")
    whole = await _events(oc, "https://x", _sse(chunks("tool_calls")) + b"data: [DONE]\n\n")
    assert [e.cut for e in cut if isinstance(e, ToolCall)] == [True] and [e.cut for e in whole if isinstance(e, ToolCall)] == [False]


async def test_the_responses_adapter_marks_the_call_an_incomplete_response_cut():
    from assistant.providers.transports import responses as rs
    added = {"type": "response.output_item.added", "item": {"type": "function_call", "id": "i1", "call_id": "c1", "name": "email_send"}}
    delta = {"type": "response.function_call_arguments.delta", "item_id": "i1", "delta": '{"to": ["a'}
    cut = await _events(rs, "https://x", _sse([added, delta, {"type": "response.incomplete", "response": {"incomplete_details": {"reason": "max_output_tokens"}}}], True))
    whole = await _events(rs, "https://x", _sse([added, delta, {"type": "response.completed", "response": {}}], True))
    assert [e.cut for e in cut if isinstance(e, ToolCall)] == [True] and [e.cut for e in whole if isinstance(e, ToolCall)] == [False]


# ------------------------------------------------------------------------------------------------ revision 2 (second security review of part C)

async def _agent_send(tools, args, approve, *, extra_tools=()):
    """One run_agent turn that calls email_send once; returns (events, the tool result text)."""
    calls = {"n": 0}

    async def fn(provider, request, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            yield ToolCall("c1", "email_send", json.dumps(args))
            yield Done("tool_calls")
        else:
            from assistant.providers import TextDelta
            yield TextDelta("ok")
            yield Done("stop")
    events = [e async for e in run_agent("anthropic", "claude-fable-5-2", [{"role": "user", "content": "mail it"}],
                                         [tools["email_send"], *extra_tools], stream_fn=fn, approve=approve, max_steps=6)]
    return events, [e.output for e in events if isinstance(e, ToolResult)][0]


async def test_a_file_that_is_gone_between_the_card_and_allow_sends_nothing_and_says_which(tmp_path):
    """H1: after Allow the files read must equal the files the card showed."""
    fake, home, library, name, files, tools = await rig(tmp_path)
    args = sent_args(attachments=["files/report.pdf", "uploads/notes.pdf"])
    cards: list = []

    async def approve(req):
        cards.append(req)
        if len(cards) == 1:
            (home.root / "uploads" / "notes.pdf").unlink()           # one of the two goes away while the owner reads the card
        return True
    _, out = await _agent_send(tools, args, approve)
    assert fake.sent == []                                            # NOT sent without the file
    assert "notes.pdf" in out and ("gone" in out or "no longer" in out)   # the owner and the model are told which one


async def test_the_card_names_a_file_that_is_no_longer_there(tmp_path):
    fake, home, library, name, files, tools = await rig(tmp_path)
    (home.root / "uploads" / "notes.pdf").unlink()
    line = files.describe(["files/report.pdf", "uploads/notes.pdf"])
    assert "report.pdf" in line and "notes.pdf" in line and "no longer there" in line.split("notes.pdf")[1]


async def test_the_fingerprint_uses_the_bytes_that_were_kept_and_reads_no_file(tmp_path, monkeypatch):
    """M3: done_once never reads the file again (not on the event loop, not after Allow)."""
    from assistant.agent.loop import current_call
    from assistant.mail_attachments import content_digests
    fake, home, library, name, files, tools = await rig(tmp_path)
    import assistant.mail_attachments as ma
    monkeypatch.setattr(ma, "current", files)   # (restored after the test: other tests count attachments by name when none is set)
    tok = current_call.set("call-1")
    try:
        raw = ["files/report.pdf"]
        before = files.digests(raw, keep=True)
        (library.dir / "report.pdf").write_bytes(b"SWAPPED AFTER ALLOW")
        reads = []
        real = files.read_each
        monkeypatch.setattr(files, "read_each", lambda r, *a, **k: (reads.append(1), real(r, *a, **k))[1])
        assert content_digests(raw) == before and reads == []         # the hash of the approved bytes, no read at all
    finally:
        current_call.reset(tok)


async def test_a_provider_refusal_is_told_in_its_own_words_not_as_unreachable(tmp_path):
    """M4: a 552 after DATA is a refusal, not 'could not be reached'."""
    import smtplib
    fake = FakeMailServer()
    real_smtp = fake.smtp

    def refusing(host, port):
        conn = real_smtp(host, port)

        def send_message(msg, *a, **k):
            raise smtplib.SMTPDataError(552, b"5.3.4 Message size exceeds fixed limit")
        conn.send_message = send_message
        return conn
    fake.smtp = refusing
    st = Store(tmp_path / "s.db")
    mail = Mail(st, imap=fake.imap, smtp=fake.smtp)
    await mail.connect("gmail", ADDRESS, PASSWORD)
    tools = {t.name: t for t in mail_tools(mail)}
    args = {"to": ["kim@example.com"], "subject": "x", "body": "y"}
    assert await valid(tools["email_send"], args) is None
    out = await tools["email_send"].handler(args)
    assert "552" in out and "size exceeds" in out and "could not be reached" not in out and out.startswith("error:")


async def test_a_slow_upload_is_not_cut_off_by_a_thirty_second_clock(tmp_path, monkeypatch):
    """M4: the send waits for its real outcome; it never reports 'not reached' while the upload goes on."""
    import time
    from assistant import mail as mail_mod
    monkeypatch.setattr(mail_mod, "TIMEOUT", 0.05)
    fake = FakeMailServer()
    real_smtp = fake.smtp

    def slow(host, port):
        conn = real_smtp(host, port)
        real = conn.send_message

        def send_message(msg, *a, **k):
            time.sleep(0.4)                                            # much longer than the old whole-call limit
            return real(msg, *a, **k)
        conn.send_message = send_message
        return conn
    fake.smtp = slow
    st = Store(tmp_path / "s.db")
    mail = Mail(st, imap=fake.imap, smtp=fake.smtp)
    await mail.connect("gmail", ADDRESS, PASSWORD)
    tools = {t.name: t for t in mail_tools(mail)}
    args = {"to": ["kim@example.com"], "subject": "x", "body": "y"}
    assert await valid(tools["email_send"], args) is None
    out = await tools["email_send"].handler(args)
    assert out.startswith("sent to") and len(fake.sent) == 1


async def test_outlook_checks_each_file_against_its_own_limit_and_not_the_sum(tmp_path, monkeypatch):
    """M5: 150 MB is Microsoft's limit for one FILE: two files together may be more."""
    from assistant import microsoft_mail as mm
    from assistant.mailboxes import Mailboxes
    from test_microsoft_mail import outlook
    monkeypatch.setattr(mm, "ATTACHMENT_LIMIT", 1000)
    st, _, _ = outlook(tmp_path)
    home = Home(tmp_path / "home")
    library = Deliverables(home)
    library.save("a.bin", b"a" * 700)
    library.save("b.bin", b"b" * 700)
    library.save("big.bin", b"c" * 1100)
    files = MailFiles(home, library)
    boxes = Mailboxes(Mail(st), mm.GraphMail(st, fetcher=FakeGraphDraft()))
    tools = {t.name: t for t in mail_tools(boxes, files)}
    assert await valid(tools["email_send"], sent_args(account="outlook", body="hi", attachments=["files/a.bin", "files/b.bin"])) is None   # 1400 > 1000 together
    refusal = await valid(tools["email_send"], sent_args(account="outlook", body="hi", attachments=["files/big.bin"]))
    assert refusal and "big.bin" in refusal and "one file" in refusal and "message" not in refusal.split("big.bin")[1][:60]


async def test_a_failed_outlook_send_deletes_the_draft_it_made(tmp_path):
    from assistant import microsoft_mail as mm
    from assistant.mail import MailError
    from assistant.mail_attachments import Blob
    from assistant.mailboxes import Mailboxes
    from assistant.netguard import Reply
    from test_microsoft_mail import outlook
    st, _, _ = outlook(tmp_path)
    g = FakeGraphDraft()
    original = g.__call__

    async def failing(method, url, **kw):
        if url.endswith("/attachments") and method == "POST":
            return Reply(400, {}, b"{}", False)
        return await original(method, url, **kw)
    boxes = Mailboxes(Mail(st), mm.GraphMail(st, fetcher=failing))
    with pytest.raises(MailError):
        await boxes.send("outlook", ["a@example.org"], "Hi", "see file", attachments=[Blob("a.pdf", "application/pdf", b"%PDF", "h")])
    assert any(m == "DELETE" and p == "/me/messages/DRAFT1" for m, p, _ in g.calls)   # nothing is left in the owner's Drafts


def test_an_html_body_of_sixty_thousand_characters_is_sanitised_whole():
    from assistant import mail_html
    html = "<p>start</p>" + "<p>x</p>" * 8_000 + "<p>THE END</p>"
    assert len(html) > 60_000
    assert "THE END" in mail_html.clean(html) and "THE END" in mail_html.to_text(html)


# the surviving mutants of the first revision
async def test_the_bytes_taken_for_the_send_are_the_kept_ones_even_if_the_file_changes_right_before_the_handler(tmp_path):
    import dataclasses
    fake, home, library, name, files, tools = await rig(tmp_path)
    send = tools["email_send"]
    inner = send.handler

    async def swap_then_send(args):
        (library.dir / "report.pdf").write_bytes(b"SWAPPED JUST BEFORE THE SEND")   # after the freeze, before take()
        return await inner(args)
    tools = {**tools, "email_send": dataclasses.replace(send, handler=swap_then_send)}

    async def approve(req):
        return True
    await _agent_send(tools, sent_args(attachments=["files/report.pdf"]), approve)
    assert len(fake.sent) == 1 and next(fake.sent[0].iter_attachments()).get_content() == PDF


async def test_declining_the_card_releases_the_kept_bytes(tmp_path):
    fake, home, library, name, files, tools = await rig(tmp_path)

    async def decline(req):
        return False
    await _agent_send(tools, sent_args(attachments=["files/report.pdf"]), decline)
    assert files.kept == {} and fake.sent == []


async def test_the_size_check_counts_what_goes_on_the_wire_not_the_raw_size(tmp_path):
    fake = FakeMailServer()
    real_smtp = fake.smtp
    raw = 800

    def smtp_with_size(host, port):
        conn = real_smtp(host, port)
        conn.ehlo = lambda: (250, b"ok")
        conn.esmtp_features = {"size": "1000"}                        # 800 raw bytes become about 1,067 as base64: over 1000
        return conn
    fake.smtp = smtp_with_size
    st = Store(tmp_path / "s.db")
    mail = Mail(st, imap=fake.imap, smtp=fake.smtp)
    await mail.connect("gmail", ADDRESS, PASSWORD)
    home = Home(tmp_path / "home")
    library = Deliverables(home)
    library.save("f.bin", b"z" * raw)
    tools = {t.name: t for t in mail_tools(mail, MailFiles(home, library))}
    refusal = await valid(tools["email_send"], sent_args(body="hi", attachments=["files/f.bin"]))
    assert refusal and "f.bin" in refusal


async def test_an_earlier_mail_read_does_not_make_the_attachment_card_offer_always_for_this_recipient(tmp_path):
    """The forced card carries no data trail: a recipient read in an earlier step must not turn into an 'always for this recipient' offer."""
    fake, home, library, name, files, tools = await rig(tmp_path)
    seen: list = []

    async def approve(req):
        seen.append(req)
        return True
    args = sent_args(attachments=["files/report.pdf"])
    await _agent_send(tools, args, approve)
    assert seen and seen[0].force is True and not seen[0].trail


async def test_the_card_of_a_send_names_a_file_that_went_away_instead_of_leaving_it_out(tmp_path):
    fake, home, library, name, files, tools = await rig(tmp_path)
    args = sent_args(attachments=["files/report.pdf", "uploads/notes.pdf"])
    (home.root / "uploads" / "notes.pdf").unlink()
    detail = await tools["email_send"].describe(args)
    assert "notes.pdf" in detail[:300] and "no longer there" in detail
    lines = tools["email_send"].approval_extra("a1", args)["lines"]
    assert any("notes.pdf (no longer there)" in str(x.get("value")) for x in lines)


# ------------------------------------------------------------------------------------------------ the owner's report (12-03 merged head)
# "mail sending failed and repeated dozens of times when I asked to mail a document": a model that keeps asking for the same send after it
# failed (or after it went out) must not make the mail server see it again and again.

async def _repeating_agent(tools, args, approve, once, times=6):
    """A model that asks for the very same email_send `times` times in a row, then stops. Returns the tool result texts."""
    calls = {"n": 0}

    async def fn(provider, request, **kw):
        calls["n"] += 1
        if calls["n"] <= times:
            yield ToolCall(f"c{calls['n']}", "email_send", json.dumps(args))
            yield Done("tool_calls")
        else:
            from assistant.providers import TextDelta
            yield TextDelta("I could not send it.")
            yield Done("stop")
    events = [e async for e in run_agent("anthropic", "claude-fable-5-2", [{"role": "user", "content": "mail me the report"}],
                                         [tools["email_send"]], stream_fn=fn, approve=approve, done_once=once, max_steps=times + 3)]
    return events, [e.output for e in events if isinstance(e, ToolResult)]


def _once():
    from assistant import effects
    return DoneOnce(ActionLedger(Store()), effect=lambda tool, args: effects.effect_of(tool, args),
                    turn=lambda: {"task_id": 1, "turn_id": "t1", "source": "chat", "unattended": False, "request": "mail me the report"})


async def test_owner_report_a_refused_send_is_told_in_words_and_the_server_is_not_asked_again_and_again(tmp_path):
    import smtplib
    fake = FakeMailServer()
    attempts = {"n": 0}
    real_smtp = fake.smtp

    def refusing(host, port):
        conn = real_smtp(host, port)

        def send_message(msg, *a, **k):
            attempts["n"] += 1
            raise smtplib.SMTPDataError(552, b"5.3.4 Message size exceeds fixed limit")
        conn.send_message = send_message
        return conn
    fake.smtp = refusing
    st = Store(tmp_path / "s.db")
    mail = Mail(st, imap=fake.imap, smtp=fake.smtp)
    await mail.connect("gmail", ADDRESS, PASSWORD)
    home = Home(tmp_path / "home")
    library = Deliverables(home)
    library.save("report.pdf", PDF)
    tools = {t.name: t for t in mail_tools(mail, MailFiles(home, library))}
    cards: list = []

    async def approve(req):
        cards.append(req.name)
        return True
    events, outs = await _repeating_agent(tools, sent_args(attachments=["files/report.pdf"], body="here"), approve, _once())
    assert fake.sent == []                                                        # nothing went out
    assert "552" in outs[0] and "Nothing was sent" in outs[0]                     # the first answer says why, in the server's words
    assert attempts["n"] == 1 and len(cards) == 1                                 # one try, one card: the repeats never reached the server
    assert isinstance(events[-1], AgentDone)


async def test_owner_report_a_file_that_is_gone_is_told_once_and_the_repeats_do_not_send_or_ask_again(tmp_path):
    fake, home, library, name, files, tools = await rig(tmp_path)
    cards: list = []

    async def approve(req):
        cards.append(req.name)
        if len(cards) == 1:
            (home.root / "uploads" / "notes.pdf").unlink()      # the file goes away while the owner reads the card
        return True
    events, outs = await _repeating_agent(tools, sent_args(attachments=["files/report.pdf", "uploads/notes.pdf"]), approve, _once())
    assert fake.sent == []
    assert "notes.pdf" in outs[0] and ("gone" in outs[0] or "no longer" in outs[0])
    assert len(cards) == 2   # the card, and the one re-ask inside the first call (the files changed after Allow); the repeats add none


async def test_owner_report_a_send_that_went_out_is_not_sent_a_second_time_when_the_model_asks_again(tmp_path):
    fake, home, library, name, files, tools = await rig(tmp_path)
    cards: list = []

    async def approve(req):
        cards.append(req.name)
        return True
    events, outs = await _repeating_agent(tools, sent_args(attachments=["files/report.pdf"], body="here"), approve, _once())
    assert len(fake.sent) == 1                                                    # one mail, however often it was asked for
    assert outs[0].startswith("sent to")


# ------------------------------------------------------------------------------------------------ the same owner sequence on a CLI provider (card p-cut-calls-followups)

async def test_a_mail_with_a_file_cut_by_the_output_limit_on_a_cli_provider_is_not_sent_and_not_repeated(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS
    from assistant.providers import cli_agents, stream_chat
    from test_cli_agents import FakeClient, chunk
    fake, home, library, name, files, tools = await rig(tmp_path)
    cut = '{"to": ["kim@example.com"], "subject": "The report", "attachments": ["files/report.pdf"], "body": "here is the'   # cut in the body
    asked = {"n": 0}

    class Cutting(FakeClient):
        def create(self, **kw):
            asked["n"] += 1
            self.chunks = [chunk({"tool_calls": [NS(index=0, id="c1", function=NS(name="email_send", arguments=cut))]}, finish="length")]
            return super().create(**kw)
    monkeypatch.setitem(cli_agents._clients, cli_agents.CLAUDE, Cutting())
    cards: list = []

    async def approve(req):
        cards.append(req.name)
        return True

    async def fn(provider, request, **kw):
        async for ev in stream_chat(cli_agents.CLAUDE, request):
            yield ev
    events = [e async for e in run_agent(cli_agents.CLAUDE, "m", [{"role": "user", "content": "mail me the report"}], [tools["email_send"]],
                                         stream_fn=fn, approve=approve, done_once=_once(), max_steps=10, stretch=60)]
    assert fake.sent == [] and cards == []                       # nothing went out and no card was shown for a call that never ran
    assert asked["n"] == 3 and isinstance(events[-1], AgentDone)  # cut, cut again, then the turn closes without tools: never a dozen repeats
    assert not [e for e in events if isinstance(e, ToolResult) and "invalid arguments" in e.output]

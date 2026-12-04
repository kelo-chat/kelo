"""Several Microsoft (Outlook) accounts: each address is its own vault item (microsoft-api, microsoft-api-2, ...), and mail, calendar,
sign-in codes, the briefing, the permission choice, the mail card and disconnecting use the right account's token, ids and state.
Owner decisions W3-W7: accounts are named by their address, the sending account is asked for and shown on the card, a new account is
read at once (each can be turned off), one permission setting per service, disconnect one account at a time.
Fake Graph and fake Microsoft sign-in only: no network. Tokens are fake ("token-1" and so on)."""

from __future__ import annotations

import asyncio
import json
import time
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import pytest

from assistant import i18n
from assistant.mail import Mail, MailError, Selection
from assistant.mailboxes import Mailboxes
from assistant.microsoft_mail import READ_ONLY, GraphMail
from assistant.netguard import Reply
from assistant.oauth_connect import DeviceFlows
from assistant.store import Store

from test_server import AUTH, Running

HOST = "graph.microsoft.com"
ONE, TWO = "one@outlook.test", "two@outlook.test"


async def vd(tool, args):
    """A tool's validate may be async (email_send checks the files' size against the mailbox first)."""
    got = tool.validate(args)
    return await got if hasattr(got, "__await__") else got


@pytest.fixture(autouse=True)
def quick_polling(monkeypatch):
    import assistant.oauth_connect as oauth
    monkeypatch.setattr(oauth, "MIN_INTERVAL", 0.0)


def ok(body) -> Reply:
    return Reply(200, {"content-type": "application/json"}, json.dumps(body).encode(), False)


def mail_rows(prefix: str, n: int) -> list[dict]:
    return [{"id": f"{prefix}-{i}", "subject": f"{prefix} mail {i}", "from": {"emailAddress": {"name": "Minji", "address": f"m{i}@example.org"}},
             "receivedDateTime": f"2026-11-10T00:0{i}:00Z", "isRead": False, "inferenceClassification": "focused",
             "internetMessageHeaders": [], "bodyPreview": "code 123456"} for i in range(1, n + 1)]


class FakeMicrosoft:
    """The device flow and whoami: the next sign-in's device code gives `next_token`; whoami answers `who[token]` ("" = nothing)."""

    def __init__(self) -> None:
        self.next_token = ""
        self.who: dict[str, str] = {}
        self.device: dict[str, str] = {}
        self.n = 0
        self.scopes: list[str] = []
        self.profiles: dict[str, dict] = {}   # token -> the whoami answer, when a test needs ids other than the default

    async def post(self, url, data):
        if url.endswith("/devicecode"):
            self.n += 1
            code = f"dev-{self.n}"
            self.device[code] = self.next_token
            self.scopes.append(data["scope"])
            return {"device_code": code, "user_code": "ABCD1234", "verification_uri": "https://microsoft.com/devicelogin",
                    "expires_in": 900, "interval": 0.01}
        tok = self.device[data["device_code"]]
        return {"access_token": tok, "refresh_token": "rt-" + tok, "expires_in": 3600, "token_type": "Bearer"}

    async def get(self, url, token):
        if token in self.profiles:
            return self.profiles[token]
        addr = self.who.get(token, "")
        return {"id": "uid-" + addr.casefold(), "userPrincipalName": addr} if addr else {}   # one id per account, as Microsoft gives


async def finish(flow, tries: int = 300):
    for _ in range(tries):
        if flow.status != "pending":
            break
        await asyncio.sleep(0.01)
    return flow


async def sign_in(flows: DeviceFlows, fake: FakeMicrosoft, address: str, token: str, *, scope: str = "all", item: str | None = None):
    fake.next_token = token
    fake.who[token] = address
    kw = {} if item is None else {"item": item}
    return await finish(await flows.start("microsoft", scope, **kw))


async def api_sign_in(c, fake: FakeMicrosoft, address: str, token: str, *, scope: str = "all", item: str | None = None) -> dict:
    fake.next_token = token
    fake.who[token] = address
    body = {"scope": scope, **({"item": item} if item else {})}
    started = (await c.post("/api/oauth/microsoft/start", json=body)).json()
    for _ in range(300):
        got = (await c.get(f"/api/oauth/flows/{started['id']}")).json()
        if got["status"] != "pending":
            return got
        await asyncio.sleep(0.01)
    raise AssertionError("the sign-in never finished")


class FakeOutlook:
    """Graph keyed by the token: rows[token] is that account's mail (its messages), events[token] its calendar. An unknown token gets 401.
    Records every Graph call as (token, method, url); renewals as the form sent to the token endpoint."""

    def __init__(self, rows: dict[str, list[dict]] | None = None, events: dict[str, list[dict]] | None = None) -> None:
        self.rows = rows if rows is not None else {"token-1": mail_rows("A", 3), "token-2": mail_rows("B", 3)}
        self.events = events if events is not None else {t: [event("ev-1")] for t in ("token-1", "token-2", "renewed-2")}
        self.calls: list[tuple[str, str, str]] = []
        self.sent: list[dict] = []
        self.renewed: list[dict] = []
        self.profiles = {"token-1": {"id": "u-1", "userPrincipalName": ONE}, "token-2": {"id": "u-2", "userPrincipalName": TWO},
                         "renewed-2": {"id": "u-2", "userPrincipalName": TWO}}

    async def __call__(self, method, url, *, allowed_hosts, headers=None, content=None, **_):
        if "login.microsoftonline.com" in url:
            self.renewed.append(parse_qs(content.decode()))
            return ok({"access_token": "renewed-2", "expires_in": 3600})
        assert allowed_hosts == [HOST]
        token = (headers or {}).get("Authorization", "").removeprefix("Bearer ")
        self.calls.append((token, method, url))
        if token not in self.rows:
            return Reply(401, {}, b"{}", False)
        body = json.loads(content) if content else None
        path = urlsplit(url).path.removeprefix("/v1.0")
        if path == "/me":
            return ok(self.profiles[token]) if token in self.profiles else Reply(404, {}, b"{}", False)
        if path == "/me/mailFolders/inbox/messages":
            return ok({"value": self.rows[token]})
        if path.startswith("/me/messages/") and method == "GET" and not path.endswith("/attachments"):
            mid = unquote(path.split("/")[3])
            r = next(r for r in self.rows[token] if r["id"] == mid)
            return ok({**r, "toRecipients": [], "ccRecipients": [], "body": {"contentType": "text", "content": "hello"},
                       "internetMessageId": "<m@example.org>", "hasAttachments": False})
        if path == "/$batch":
            return ok({"responses": [{"id": r["id"], "status": 200, "body": {}} for r in body["requests"]]})
        if path == "/me/sendMail":
            self.sent.append(body)
            return Reply(202, {}, b"", False)
        if path == "/me/calendarView":
            return ok({"value": self.events.get(token, [])})
        return Reply(404, {}, b"{}", False)


def event(eid: str) -> dict:
    return {"id": eid, "subject": "Standup", "start": {"dateTime": "2026-11-26T01:00:00.0000000"},
            "end": {"dateTime": "2026-11-26T01:30:00.0000000"}, "isAllDay": False, "isCancelled": False, "location": {}, "bodyPreview": ""}


def add_library_file_and_alerts(tmp_path, st: Store) -> None:
    """One library file saved from account 2, and alert rows of both Outlook accounts (proactive_log)."""
    from assistant.deliverables import Deliverables
    from assistant.home import Home
    lib = Deliverables(Home(tmp_path / "home"))
    lib.dir.mkdir(parents=True, exist_ok=True)
    (lib.dir / "report.txt").write_text("x", encoding="utf-8")
    lib._save_origins({"report.txt": "microsoft-api-2"})
    from assistant.proactive import SCHEMA
    st._db.executescript(SCHEMA)
    for key in ("mail:outlook-2:1", "mail:outlook:1"):
        st._run("INSERT INTO proactive_log(key, source, status, decided_at, expires_at, day) VALUES(?,?,?,?,?,?)",
                (key, "mail", "sent", time.time(), time.time() + 999, "2026-11-20"))


def add_account(st: Store, item: str, address: str, token: str) -> None:
    st.save_credential(item, f"Microsoft · {address}", [HOST], {"type": "bearer_header"}, "", kind="api")
    st.set_credential_secret(item, token)


def two_accounts(tmp_path, *, scope_first: str = "all") -> Store:
    st = Store(tmp_path / "s.db")
    add_account(st, "microsoft-api", ONE, "token-1")
    add_account(st, "microsoft-api-2", TWO, "token-2")
    st.set_meta("oauth_scope.microsoft", scope_first)
    return st


def boxes_for(st: Store, fake) -> Mailboxes:
    return Mailboxes(Mail(st), GraphMail(st, fetcher=fake))


def app_with(tmp_path, fake: FakeMicrosoft):
    from assistant.server import Settings, create_app
    from test_server import TOKEN, scripted
    return create_app(Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "s.db"), home_dir=str(tmp_path / "home")),
                      tools=[], stream_fn=scripted(), device_post=fake.post, device_get=fake.get)


# ----------------------------------------------------------------------------------------------------------------- naming and sign-in

async def test_the_first_account_keeps_its_old_names_and_a_second_address_gets_the_next_ones(tmp_path):
    from assistant.microsoft_accounts import MicrosoftAccounts
    st = Store(tmp_path / "s.db")
    add_account(st, "microsoft-api", ONE, "token-1")
    st.set_meta("oauth_scope.microsoft", "read")
    accts = MicrosoftAccounts(st)
    assert [(a.item, a.name, a.address) for a in accts.all()] == [("microsoft-api", "outlook", ONE)]
    assert accts.scope("microsoft-api") == "read"                       # the pre-multi key is the first account's choice
    fake = FakeMicrosoft()
    flow = await sign_in(DeviceFlows(st, post_form=fake.post, get_json=fake.get), fake, TWO, "token-2")
    assert flow.status == "connected" and flow.item == "microsoft-api-2"
    assert [(a.item, a.name) for a in MicrosoftAccounts(st).all()] == [("microsoft-api", "outlook"), ("microsoft-api-2", "outlook-2")]
    assert MicrosoftAccounts(st).scope("microsoft-api") == "read"
    assert MicrosoftAccounts(st).scope("microsoft-api-2") == "all"


async def test_signing_in_again_with_the_same_address_replaces_only_that_account(tmp_path):
    from assistant.microsoft_accounts import MicrosoftAccounts
    st = two_accounts(tmp_path)
    st.set_meta("mail-uids:outlook", json.dumps({"n": 5, "ids": {"5": "A-5"}}))
    before_mail = st.meta("mail-uids:outlook")
    fake = FakeMicrosoft()
    flows = DeviceFlows(st, post_form=fake.post, get_json=fake.get)
    flow = await sign_in(flows, fake, ONE.upper(), "token-3")         # the same address in other letters
    assert flow.status == "connected" and flow.item == "microsoft-api" and flow.public()["added"] is False
    assert len(MicrosoftAccounts(st).all()) == 2
    assert "token-3" in st.credential("microsoft-api")["secret"] and "token-2" in st.credential("microsoft-api-2")["secret"]
    assert st.meta("mail-uids:outlook") == before_mail
    flow = await sign_in(flows, fake, ONE, "token-4", item="microsoft-api-2")   # named account 2, but signed in with account 1's address
    pub = flow.public()
    assert pub["item"] == "microsoft-api" and pub["other_account"] is True and pub["added"] is False


async def test_a_sign_in_that_names_no_account_saves_nothing(tmp_path):
    from assistant.i18n import t
    from assistant.oauth_connect import NO_ACCOUNT
    st = Store(tmp_path / "s.db")
    fake = FakeMicrosoft()
    flow = await sign_in(DeviceFlows(st, post_form=fake.post, get_json=fake.get), fake, "", "token-9")
    assert flow.status == "error" and flow.message == t(NO_ACCOUNT)
    assert [c["name"] for c in st.credentials()] == []


async def test_a_first_sign_in_through_the_app_says_which_item_it_wrote(tmp_path):
    fake = FakeMicrosoft()
    st = Store(tmp_path / "s.db")
    add_account(st, "microsoft-api", ONE, "token-1")
    async with Running(app_with(tmp_path, fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        got = await api_sign_in(c, fake, TWO, "token-2")
        assert got["status"] == "connected" and got["item"] == "microsoft-api-2" and got["added"] is True and got["other_account"] is False
        providers = {p["id"]: p for p in (await c.get("/api/oauth/providers")).json()}
        assert providers["microsoft"]["multi"] is True and providers["github"]["multi"] is False


# ----------------------------------------------------------------------------------------------------------------- each account its own token

async def test_each_account_is_read_and_changed_with_its_own_token_only(tmp_path):
    st = two_accounts(tmp_path)
    g = FakeOutlook()
    boxes = boxes_for(st, g)
    got = await boxes.list("outlook-2", unread=True)
    assert got and {tok for tok, _, _ in g.calls} == {"token-2"}
    uid = got[0]["uid"]
    g.calls.clear()
    await boxes.read("outlook-2", uid)
    await boxes.update("outlook-2", "read", Selection.of("INBOX", [uid]))
    plan = await boxes.plan("outlook-2", "archive", Selection.of("INBOX", [uid]))
    assert plan["account"] == "outlook-2"
    await boxes.send("outlook-2", ["x@example.com"], "hi", "body")
    assert g.calls and {tok for tok, _, _ in g.calls} == {"token-2"} and g.sent
    g.calls.clear()
    await boxes.list("outlook", unread=True)
    assert g.calls and {tok for tok, _, _ in g.calls} == {"token-1"}


async def test_a_message_number_from_one_account_is_refused_on_the_other(tmp_path):
    st = two_accounts(tmp_path)
    g = FakeOutlook(rows={"token-1": mail_rows("A", 3), "token-2": mail_rows("B", 1)})
    boxes = boxes_for(st, g)
    first = await boxes.list("outlook")
    assert [m["uid"] for m in first] == ["1", "2", "3"]
    second = await boxes.list("outlook-2")
    assert len(second) == 1
    g.calls.clear()
    with pytest.raises(MailError):
        await boxes.read("outlook-2", "2")                      # account 1's message 2: account 2 never gave that number
    assert not any("/me/messages/" in url for _, _, url in g.calls)


async def test_an_expired_token_is_renewed_into_its_own_account_only(tmp_path):
    from assistant.mcp_oauth import bundle
    st = two_accounts(tmp_path)
    b = bundle({"token_endpoint": "https://login.microsoftonline.com/common/oauth2/v2.0/token", "client_id": "cid-1", "resource": ""},
               {"access_token": "token-2", "refresh_token": "rt-2", "expires_in": 3600, "token_type": "Bearer"})
    b["expires_at"] = time.time() - 1
    st.set_credential_secret("microsoft-api-2", json.dumps(b))
    first_secret = st.credential("microsoft-api")["secret"]
    g = FakeOutlook(rows={"token-1": mail_rows("A", 3), "renewed-2": mail_rows("B", 3)})
    got = await boxes_for(st, g).list("outlook-2")
    assert got and g.renewed and g.renewed[0]["refresh_token"] == ["rt-2"]
    assert st.credential("microsoft-api")["secret"] == first_secret
    assert "renewed-2" in st.credential("microsoft-api-2")["secret"]
    assert {tok for tok, _, _ in g.calls} == {"renewed-2"}


async def test_each_outlook_calendar_is_read_with_its_own_token_and_its_events_never_share_an_id(tmp_path):
    from assistant.calendars import Calendars
    from assistant.microsoft_calendar import MicrosoftCalendar
    st = two_accounts(tmp_path)

    class Empty:
        def rows(self):
            return []

        def accounts(self):
            return []

        def connected(self):
            return False

    g = FakeOutlook()
    cal = Calendars(st, mail=Empty(), phone=Empty(), google=Empty(), outlook=MicrosoftCalendar(st, fetcher=g))
    accts = {a.id: a for a in cal.accounts() if a.provider == "outlook"}
    assert set(accts) == {"outlook:microsoft-api", "outlook:microsoft-api-2"}
    from datetime import datetime, timedelta, timezone
    start = datetime(2026, 11, 26, tzinfo=timezone.utc)
    evs1 = await cal.events_of(accts["outlook:microsoft-api"], start, start + timedelta(days=1))
    evs2 = await cal.events_of(accts["outlook:microsoft-api-2"], start, start + timedelta(days=1))
    assert [e["id"] for e in evs1] == ["outlook:ev-1"]
    assert [e["id"] for e in evs2] == ["outlook:microsoft-api-2:ev-1"]
    assert {tok for tok, _, _ in g.calls} == {"token-1", "token-2"}
    assert [tok for tok, _, url in g.calls if "calendarView" in url] == ["token-1", "token-2"]


async def test_sign_in_code_mail_names_the_account_it_came_from(tmp_path):
    st = two_accounts(tmp_path)
    g = FakeOutlook()
    boxes = boxes_for(st, g)
    out = await boxes.recent(15)
    assert {m["account"] for m in out} == {"outlook", "outlook-2"}
    g.rows.pop("token-1")                                   # the first account now answers 401
    out = await boxes.recent(15)
    assert out and {m["account"] for m in out} == {"outlook-2"}


# ----------------------------------------------------------------------------------------------------------------- permissions, effects

def test_every_microsoft_account_is_under_the_outlook_permissions():
    from assistant.effects import credential_connector, effect_of, mail_connector
    assert credential_connector("microsoft-api-2") == "outlook_mail"
    assert mail_connector("outlook-2") == "outlook_mail"
    assert mail_connector("two@outlook.test", lambda: [{"name": "outlook-2", "provider": "outlook", "address": TWO}]) == "outlook_mail"
    e = effect_of("connector_send", {"name": "microsoft-api-2", "url": "https://graph.microsoft.com/v1.0/me/sendMail", "method": "POST"})
    assert e is not None and e.connector == "outlook_mail"


def test_a_mailbox_typed_as_its_address_gets_the_same_target_as_its_name():
    from assistant.effects import effect_of
    accts = lambda: [{"name": "outlook", "provider": "outlook", "address": ONE}, {"name": "outlook-2", "provider": "outlook", "address": TWO}]  # noqa: E731
    by_address = effect_of("email_update", {"action": "trash", "account": TWO, "uids": ["1"]}, accounts=accts)
    by_name = effect_of("email_update", {"action": "trash", "account": "outlook-2", "uids": ["1"]}, accounts=accts)
    assert by_address.targets == by_name.targets == ["connector:outlook-2"]


def mail_tool(boxes, name: str):
    from assistant.tools.mail_tools import mail_tools
    return next(t for t in mail_tools(boxes) if t.name == name)


async def test_the_mail_card_says_which_account_sends(tmp_path):
    st = two_accounts(tmp_path)
    boxes = boxes_for(st, FakeOutlook())
    send = mail_tool(boxes, "email_send")
    args = {"account": "outlook-2", "to": ["x@example.com"], "subject": "s", "body": "b"}
    lines = send.approval_extra("ap-1", args)["lines"]
    assert lines[0] == {"label": "From", "value": TWO}
    tok = i18n.use("ko")
    try:
        assert send.approval_extra("ap-1", args)["lines"][0] == {"label": "보낸 사람", "value": TWO}
    finally:
        i18n.reset(tok)


async def test_a_reply_without_its_account_is_stopped_before_any_card(tmp_path):
    st = two_accounts(tmp_path)
    boxes = boxes_for(st, FakeOutlook())
    await boxes.list("outlook")                              # uid 1 belongs to account "outlook"
    send = mail_tool(boxes, "email_send")
    assert send.validate is not None
    base = {"to": ["x@example.com"], "subject": "s", "body": "b", "reply_to_uid": "1"}
    refusal = await vd(send, dict(base))
    assert refusal and "reply_to_uid" in refusal
    assert await vd(send, {**base, "account": "outlook"}) is None


async def test_a_named_account_is_made_canonical_before_the_card(tmp_path):
    st = two_accounts(tmp_path)
    boxes = boxes_for(st, FakeOutlook())
    listing = mail_tool(boxes, "email_list")
    args = {"account": TWO.upper()}
    assert listing.validate(args) is None and args["account"] == "outlook-2"
    refused = listing.validate({"account": "outlook-9"})
    assert refused and "outlook-2" in refused


async def test_disconnecting_an_account_clears_its_own_state_only(tmp_path):
    st = two_accounts(tmp_path)
    st.set_meta("mail-uids:outlook-2", json.dumps({"n": 7, "ids": {"7": "B-7"}}))
    st.set_meta("mail-uids:outlook", json.dumps({"n": 3, "ids": {"3": "A-3"}}))
    st.set_meta("proactive:mail:outlook-2", json.dumps({"t": "2026-11-20T00:00:00Z"}))
    st.set_meta("proactive:mail:outlook", json.dumps({"t": "2026-11-20T00:00:00Z"}))
    st.set_meta("oauth_scope.microsoft:microsoft-api-2", "read")
    st.set_meta("briefing:sources", json.dumps({"mail": {"off": ["mail:outlook", "mail:outlook-2"]}, "calendar": {"off": ["outlook:microsoft-api-2"]}}))
    fake = FakeMicrosoft()
    async with Running(app_with(tmp_path, fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        r = await c.delete("/api/credentials/microsoft-api-2")
        assert r.status_code == 200
    assert st.meta("proactive:mail:outlook-2") == "" and st.meta("oauth_scope.microsoft:microsoft-api-2") == ""
    assert json.loads(st.meta("mail-uids:outlook-2")) == {"n": 7, "ids": {}}
    assert json.loads(st.meta("mail-uids:outlook")) == {"n": 3, "ids": {"3": "A-3"}}
    assert st.meta("proactive:mail:outlook") != ""
    cfg = json.loads(st.meta("briefing:sources"))
    assert cfg["mail"]["off"] == ["mail:outlook"] and cfg["calendar"]["off"] == []
    assert st.credential("microsoft-api") is not None


async def test_a_new_account_on_a_freed_name_never_reuses_old_message_numbers(tmp_path):
    from assistant.microsoft_accounts import MicrosoftAccounts
    st = two_accounts(tmp_path)
    st.set_meta("mail-uids:outlook-2", json.dumps({"n": 7, "ids": {"7": "B-7"}}))
    st.delete_credential("microsoft-api-2")
    MicrosoftAccounts(st).forget_state("microsoft-api-2")
    fake = FakeMicrosoft()
    flows = DeviceFlows(st, post_form=fake.post, get_json=fake.get)
    flow = await sign_in(flows, fake, "new@outlook.test", "token-3")
    assert flow.item == "microsoft-api-2"
    g = FakeOutlook(rows={"token-1": mail_rows("A", 3), "token-3": mail_rows("C", 2)})
    got = await boxes_for(st, g).list("outlook-2")
    assert got and min(int(m["uid"]) for m in got) > 7


async def test_each_account_keeps_its_own_permission_choice(tmp_path):
    from assistant.oauth_connect import grant_label
    st = Store(tmp_path / "s.db")
    fake = FakeMicrosoft()
    flows = DeviceFlows(st, post_form=fake.post, get_json=fake.get)
    await sign_in(flows, fake, ONE, "token-1", scope="all")
    await sign_in(flows, fake, TWO, "token-2", scope="read")
    g = FakeOutlook()
    boxes = boxes_for(st, g)
    with pytest.raises(MailError) as e:
        await boxes.plan("outlook-2", "archive", Selection.of("INBOX", ["1"]))
    assert str(e.value) == READ_ONLY
    plan = await boxes.plan("outlook", "archive", Selection.of("INBOX", [], "", False, True))
    assert plan["account"] == "outlook"
    accts = DeviceFlows(st).describe("microsoft")["accounts"]
    assert [a["granted_scope"] for a in accts] == ["all", "read"]
    assert grant_label(st, "microsoft-api-2") == "Read only"


async def test_the_provider_list_and_connector_rows_list_every_account(tmp_path):
    st = two_accounts(tmp_path)
    fake = FakeMicrosoft()
    async with Running(app_with(tmp_path, fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        providers = {p["id"]: p for p in (await c.get("/api/oauth/providers")).json()}
        ms = providers["microsoft"]
        assert ms["multi"] is True and ms["connected"] is True and ms["item"] == "microsoft-api"
        assert [a["item"] for a in ms["accounts"]] == ["microsoft-api", "microsoft-api-2"]
        assert [a["address"] for a in ms["accounts"]] == [ONE, TWO] and all(set(a) >= {"item", "name", "address", "granted_scope", "problem"} for a in ms["accounts"])
        assert providers["github"]["multi"] is False
        rows = {r["id"]: r for r in (await c.get("/api/connectors")).json()}
        assert rows["outlook_mail"]["status"] == "connected" and rows["outlook_mail"]["account"] == f"{ONE}, {TWO}"


def test_briefing_switches_are_kept_for_any_number_of_accounts(tmp_path):
    from assistant.briefing_sources import Sources
    st = Store(tmp_path / "s.db")
    off = [f"mail:x{i}" for i in range(150)]
    st.set_meta("briefing:sources", json.dumps({"mail": {"off": off}}))
    assert Sources(st, None, None).config()["mail"]["off"] == off


async def test_connect_service_offers_a_card_to_add_another_microsoft_account(tmp_path):
    from assistant.agent import facts as tool_facts
    from assistant.connect_ways import ways
    from assistant.tools.oauth_tools import oauth_tools
    st = two_accounts(tmp_path)
    mail = Mail(st)
    flows = DeviceFlows(st)
    tool = oauth_tools(lambda: ways(st, mail, browser=False), flows, mail)[0]
    box: dict = {}
    token = tool_facts.current.set(box)
    try:
        text = await tool.handler({"service": "outlook_mail", "add_account": True})
        assert box.get("add_account") is True and "already" not in box
        assert "card" in text
        box.clear()
        listed = await tool.handler({"service": "outlook_mail"})
        assert "already" in box and "microsoft-api-2" in listed and ONE in listed and TWO in listed
    finally:
        tool_facts.current.reset(token)


# ----------------------------------------------------------------------------------------------------------------- owner decisions W3-W7

async def test_every_account_is_named_to_the_model_by_its_address(tmp_path):
    from assistant.briefing_sources import Sources
    from assistant.connect_ways import ways
    from assistant.oauth_connect import DeviceFlows as DF
    from assistant.tools.oauth_tools import oauth_tools
    st = two_accounts(tmp_path)
    boxes = boxes_for(st, FakeOutlook())
    text = await oauth_tools(lambda: ways(st, Mail(st), browser=False), DF(st), Mail(st))[0].handler({"service": "outlook_mail"})
    assert ONE in text and TWO in text and "outlook-2" in text and "outlook" in text
    with pytest.raises(MailError) as e:
        await boxes.graph.list("")
    assert ONE in str(e.value) and TWO in str(e.value)
    labels = Sources(st, None, boxes).labels("mail")
    assert set(labels.values()) == {ONE, TWO}
    accts = DF(st).describe("microsoft")["accounts"]
    assert all(set(a) == {"item", "name", "address", "granted_scope", "problem"} for a in accts)


async def test_a_send_naming_no_account_with_two_connected_asks_which_before_any_card(tmp_path):
    from assistant.tools.mail_tools import mail_tools
    from test_permissions import run_calls
    st = two_accounts(tmp_path)
    g = FakeOutlook()
    boxes = boxes_for(st, g)
    send = mail_tool(boxes, "email_send")
    args = {"to": ["x@example.com"], "subject": "s", "body": "b"}
    refusal = await vd(send, args)
    assert refusal and ONE in refusal and TWO in refusal and "ask the user" in refusal
    assert args.get("account", "") == ""
    # through the agent loop: the model's send is refused before any approval card, and Graph sees no send
    out, asked, _seen = await run_calls(mail_tools(boxes), None, ("email_send", {"to": ["x@example.com"], "subject": "s", "body": "b"}))
    assert asked == [] and g.sent == []
    assert out and "ask the user which one to send from" in out[0].output and out[0].is_error


async def test_with_one_mailbox_the_send_names_it_and_the_card_shows_it(tmp_path):
    st = Store(tmp_path / "s.db")
    add_account(st, "microsoft-api", ONE, "token-1")
    st.set_meta("oauth_scope.microsoft", "all")
    boxes = boxes_for(st, FakeOutlook())
    send = mail_tool(boxes, "email_send")
    args = {"to": ["x@example.com"], "subject": "s", "body": "b"}
    assert await vd(send, args) is None and args["account"] == "outlook"
    assert send.approval_extra("ap-1", args)["lines"][0] == {"label": "From", "value": ONE}
    assert (await send.describe(args)).startswith(f"From: {ONE} · ")
    tok = i18n.use("ko")
    try:
        assert (await send.describe(args)).startswith(f"보낸 사람: {ONE} · ")
    finally:
        i18n.reset(tok)


async def test_a_reply_uid_from_another_account_is_refused_before_any_card(tmp_path):
    st = two_accounts(tmp_path)
    g = FakeOutlook(rows={"token-1": mail_rows("A", 3), "token-2": mail_rows("B", 3)})
    boxes = boxes_for(st, g)
    one = await boxes.list("outlook")
    two = await boxes.list("outlook-2")
    assert [m["uid"] for m in one] and [m["uid"] for m in two]
    n1 = one[0]["uid"]
    n2 = two[0]["uid"]
    assert n1 != n2                                           # numbers are never shared between Outlook accounts
    send = mail_tool(boxes, "email_send")
    base = {"to": ["x@example.com"], "subject": "s", "body": "b", "account": "outlook-2"}
    refused = await vd(send, {**base, "reply_to_uid": n1})
    assert refused and "outlook-2" in refused
    g.sent.clear()
    assert await vd(send, {**base, "reply_to_uid": n2}) is None


def test_outlook_message_numbers_are_never_shared_between_accounts(tmp_path):
    from assistant.microsoft_mail import UidMap
    st = two_accounts(tmp_path)
    st.set_meta("mail-uids:outlook", json.dumps({"n": 40, "ids": {}}))
    a = UidMap(st, "outlook", shared="mail-uids-next:outlook").numbers(["A-1", "A-2"])
    b = UidMap(st, "outlook-2", shared="mail-uids-next:outlook").numbers(["B-1"])
    assert set(a).isdisjoint(b) and int(b[0]) >= 41


async def test_a_new_microsoft_account_is_read_at_once_by_the_briefing_and_the_hourly_check(tmp_path):
    from assistant.briefing_sources import Sources
    from assistant.calendars import Calendars
    from assistant.microsoft_calendar import MicrosoftCalendar
    st = two_accounts(tmp_path)
    fake = FakeMicrosoft()
    flows = DeviceFlows(st, post_form=fake.post, get_json=fake.get)

    class Empty:
        def rows(self):
            return []

        def accounts(self):
            return []

    g = FakeOutlook()
    boxes = boxes_for(st, g)
    cal = Calendars(st, mail=boxes, phone=Empty(), google=Empty(), outlook=MicrosoftCalendar(st, fetcher=g))
    sources = Sources(st, cal, boxes)
    assert "mail:outlook-2" in [a.id for a in sources.selected("mail")]
    assert "outlook:microsoft-api-2" in [a.id for a in sources.selected("calendar")]
    third = await sign_in(flows, fake, "new@outlook.test", "token-3")
    assert third.item == "microsoft-api-3"
    got = await boxes.arrivals("outlook-3", None)
    assert got and got["rows"] == [] and got["cursor"]


async def test_one_account_can_be_turned_off_and_the_other_is_still_read(tmp_path):
    from assistant.briefing_sources import Sources
    from assistant.calendars import Calendars
    from assistant.microsoft_calendar import MicrosoftCalendar
    st = two_accounts(tmp_path)

    class Empty:
        def rows(self):
            return []

        def accounts(self):
            return []

    g = FakeOutlook()
    boxes = boxes_for(st, g)
    cal = Calendars(st, mail=boxes, phone=Empty(), google=Empty(), outlook=MicrosoftCalendar(st, fetcher=g))
    sources = Sources(st, cal, boxes)
    sources.set_group("mail", {"mail:outlook-2": False})
    assert [a["name"] for a in sources.mail_view().accounts()] == ["outlook"]
    sources.set_group("calendar", {"outlook:microsoft-api-2": False})
    assert [a.id for a in sources.selected("calendar")] == ["outlook:microsoft-api"]


async def test_the_outlook_setting_applies_to_every_account_alike(tmp_path):
    from assistant.calendars import Calendars
    from assistant.effects import effect_of
    from assistant.microsoft_calendar import MicrosoftCalendar
    from assistant.permissions import Gate, Info, Permissions
    from assistant.tools.mail_tools import mail_tools
    from test_permissions import run_calls
    st = two_accounts(tmp_path)
    g = FakeOutlook()
    boxes = boxes_for(st, g)
    p = Permissions(st, tools=lambda: mail_tools(boxes), connected=lambda: {"mail": ["outlook_mail"], "calendar": ["outlook_calendar"]})
    p.put(Info("outlook_mail", "Outlook", "mail"), {"actions": {"email_send": "off"}})
    send = lambda acct: ("email_send", {"account": acct, "to": ["x@example.com"], "subject": "s", "body": "b"})  # noqa: E731
    out, asked, _ = await run_calls(mail_tools(boxes), Gate(p), send("outlook"), send("outlook-2"))
    assert asked == [] and g.sent == [] and all(r.is_error for r in out) and len(out) == 2
    p.put(Info("outlook_mail", "Outlook", "mail"), {"actions": {"email_send": None}})
    out, asked, _ = await run_calls(mail_tools(boxes), Gate(p), send("outlook"), send("outlook-2"))
    assert len(asked) == 2 and len(g.sent) == 2                 # both allowed to the card again
    p.put(Info("outlook_calendar", "Outlook Calendar", "calendar"), {"read": "off"})
    assert p.mode_of("outlook_calendar", "read", "calendar_events") == "off"

    class Empty:
        def rows(self):
            return []

        def accounts(self):
            return []

    g = FakeOutlook()
    cal = Calendars(st, mail=Empty(), phone=Empty(), google=Empty(), outlook=MicrosoftCalendar(st, fetcher=g))
    outlook_rows = [a for a in cal.accounts() if a.provider == "outlook"]
    assert len(outlook_rows) == 2
    accts = lambda: [{"name": "outlook", "provider": "outlook", "address": ONE}, {"name": "outlook-2", "provider": "outlook", "address": TWO}]  # noqa: E731
    for name in ("outlook", "outlook-2"):
        e = effect_of("email_send", {"account": name, "to": ["x@example.com"], "subject": "s", "body": "b"}, accounts=accts)
        assert e is not None and e.connector == "outlook_mail"


async def test_disconnecting_one_of_two_accounts_asks_nothing_and_keeps_the_data(tmp_path):
    st = two_accounts(tmp_path)
    add_library_file_and_alerts(tmp_path, st)
    fake = FakeMicrosoft()
    async with Running(app_with(tmp_path, fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        r = (await c.delete("/api/credentials/microsoft-api-2")).json()
        assert r["data"] == {"files": 0, "notes": 0, "items": 0}
    assert (tmp_path / "home" / "files" / "report.txt").is_file()
    assert st._all("SELECT COUNT(*) AS n FROM proactive_log WHERE key LIKE 'mail:outlook%'")[0]["n"] == 2
    assert st.credential("microsoft-api") is not None


async def test_disconnecting_the_last_account_offers_what_every_account_left(tmp_path):
    st = two_accounts(tmp_path)
    add_library_file_and_alerts(tmp_path, st)
    fake = FakeMicrosoft()
    async with Running(app_with(tmp_path, fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        assert (await c.delete("/api/credentials/microsoft-api-2")).json()["data"] == {"files": 0, "notes": 0, "items": 0}
        r = (await c.delete("/api/credentials/microsoft-api")).json()
        assert r["data"] == {"files": 1, "notes": 0, "items": 2}
        forgot = (await c.post("/api/connectors/microsoft-api/forget")).json()
        assert forgot == {"files": 1, "notes": 0, "items": 2}
        assert not (tmp_path / "home" / "files" / "report.txt").exists()
        assert st._all("SELECT COUNT(*) AS n FROM proactive_log WHERE key LIKE 'mail:outlook%'")[0]["n"] == 0


def test_a_single_outlook_account_counts_its_alert_items(tmp_path):
    from assistant.connector_data import ConnectorData
    st = Store(tmp_path / "s.db")
    add_account(st, "microsoft-api", ONE, "token-1")
    from assistant.proactive import SCHEMA
    st._db.executescript(SCHEMA)
    st._run("INSERT INTO proactive_log(key, source, status, decided_at, expires_at, day) VALUES(?,?,?,?,?,?)",
            ("mail:outlook:7", "mail", "sent", time.time(), time.time() + 999, "2026-11-20"))
    st.delete_credential("microsoft-api")
    assert ConnectorData(st, None).summary("microsoft-api")["items"] == 1


# ----------------------------------------------------------------------------------------------- revision 2026-11-25 (review fixes R1-R8)
# R4: what identifies an account (the Microsoft user id, the address, the mail alias)

async def test_a_first_account_saved_without_an_address_is_reconnected_not_duplicated(tmp_path):
    from assistant.microsoft_accounts import MicrosoftAccounts
    st = Store(tmp_path / "s.db")
    st.save_credential("microsoft-api", "Microsoft", [HOST], {"type": "bearer_header"}, "", kind="api")   # whoami failed when it was saved
    st.set_credential_secret("microsoft-api", "token-0")
    fake = FakeMicrosoft()
    fake.next_token = "token-1"
    fake.profiles["token-1"] = {"id": "u1", "userPrincipalName": ONE}
    flows = DeviceFlows(st, post_form=fake.post, get_json=fake.get)
    flow = await finish(await flows.start("microsoft", "all", item="microsoft-api"))
    assert flow.status == "connected" and flow.item == "microsoft-api" and flow.added is False
    assert [a.item for a in MicrosoftAccounts(st).all()] == ["microsoft-api"]
    assert MicrosoftAccounts(st).identity("microsoft-api")["id"] == "u1"
    assert MicrosoftAccounts(st).all()[0].address == ONE


async def test_a_long_address_is_kept_whole(tmp_path):
    from assistant.microsoft_accounts import MicrosoftAccounts
    long = "a-very-long-first-part-of-an-address-that-goes-on-and-on@outlook-example.test"
    assert len(long) > 60
    st = Store(tmp_path / "s.db")
    fake = FakeMicrosoft()
    flow = await sign_in(DeviceFlows(st, post_form=fake.post, get_json=fake.get), fake, long, "token-1")
    assert flow.status == "connected" and flow.account == long
    label = [c["label"] for c in st.credentials() if c["name"] == "microsoft-api"][0]
    assert label == f"Microsoft · {long}"
    acct = MicrosoftAccounts(st).all()[0]
    assert acct.address == long and MicrosoftAccounts(st).find(long).item == "microsoft-api"


async def test_a_changed_address_of_the_same_account_is_the_same_account(tmp_path):
    from assistant.microsoft_accounts import MicrosoftAccounts
    st = two_accounts(tmp_path)
    MicrosoftAccounts(st).set_identity("microsoft-api-2", {"id": "u2", "userPrincipalName": "old@x.test"})
    fake = FakeMicrosoft()
    fake.next_token = "token-3"
    fake.profiles["token-3"] = {"id": "U2", "userPrincipalName": "new@x.test"}
    flow = await finish(await DeviceFlows(st, post_form=fake.post, get_json=fake.get).start("microsoft", "all"))
    assert flow.status == "connected" and flow.item == "microsoft-api-2" and flow.added is False
    accts = MicrosoftAccounts(st).all()
    assert [a.item for a in accts] == ["microsoft-api", "microsoft-api-2"]
    assert accts[1].address == "new@x.test"
    assert MicrosoftAccounts(st).find("new@x.test").item == "microsoft-api-2"
    assert MicrosoftAccounts(st).find("old@x.test") is None


async def test_a_different_id_with_a_known_address_is_a_new_account(tmp_path):
    from assistant.microsoft_accounts import MicrosoftAccounts
    st = two_accounts(tmp_path)
    MicrosoftAccounts(st).set_identity("microsoft-api", {"id": "u1", "userPrincipalName": ONE})
    fake = FakeMicrosoft()
    fake.next_token = "token-9"
    fake.profiles["token-9"] = {"id": "u9", "userPrincipalName": ONE}
    flow = await finish(await DeviceFlows(st, post_form=fake.post, get_json=fake.get).start("microsoft", "all"))
    assert flow.status == "connected" and flow.item == "microsoft-api-3" and flow.added is True
    assert MicrosoftAccounts(st).identity("microsoft-api")["id"] == "u1"
    assert st.credential("microsoft-api")["secret"] == "token-1"


async def test_an_existing_account_gets_its_id_on_its_next_read(tmp_path):
    from urllib.parse import urlsplit as _split
    from assistant.microsoft_accounts import MicrosoftAccounts
    st = two_accounts(tmp_path)
    assert not MicrosoftAccounts(st).identity("microsoft-api")["id"]
    g = FakeOutlook()
    await GraphMail(st, fetcher=g).list("outlook")
    assert MicrosoftAccounts(st).identity("microsoft-api")["id"] == "u-1"
    me = lambda: sum(1 for _, _, url in g.calls if _split(url).path == "/v1.0/me")  # noqa: E731
    assert me() == 1
    await GraphMail(st, fetcher=g).list("outlook")
    assert me() == 1                                   # once an id is stored, no more /me calls for that account


async def test_the_mail_alias_names_the_account(tmp_path):
    from assistant.microsoft_accounts import MicrosoftAccounts
    st = two_accounts(tmp_path)
    MicrosoftAccounts(st).set_identity("microsoft-api", {"id": "u1", "userPrincipalName": ONE, "mail": "alias@outlook.test"})
    boxes = boxes_for(st, FakeOutlook())
    assert boxes.resolve("ALIAS@outlook.test") == "outlook"


# R1: the card's sender is pinned when the card is made and checked again before the send

async def refused_text(send, args) -> str:
    """A send that is refused ends as a stopped call (ToolStopped): its text, as the model is told it."""
    from assistant.agent.loop import ToolStopped
    try:
        await send.handler(args)
    except ToolStopped as e:
        return e.text
    raise AssertionError("the send was not refused")

async def test_a_send_whose_account_was_swapped_while_the_card_waited_is_refused(tmp_path):
    from assistant.microsoft_accounts import MicrosoftAccounts
    st = two_accounts(tmp_path)
    MicrosoftAccounts(st).set_identity("microsoft-api-2", {"id": "u2", "userPrincipalName": TWO})
    g = FakeOutlook()
    boxes = boxes_for(st, g)
    send = mail_tool(boxes, "email_send")
    args = {"account": "outlook-2", "to": ["x@example.com"], "subject": "s", "body": "b"}
    assert await vd(send, args) is None
    assert send.approval_extra("ap-1", args)["lines"][0] == {"label": "From", "value": TWO}
    # while the card waits: account 2 is disconnected and another address is connected, which gets the freed name
    st.delete_credential("microsoft-api-2")
    MicrosoftAccounts(st).forget_state("microsoft-api-2")
    fake = FakeMicrosoft()
    flow = await sign_in(DeviceFlows(st, post_form=fake.post, get_json=fake.get), fake, "c@x.test", "token-3")
    assert flow.item == "microsoft-api-2"
    out = await refused_text(send, args)
    assert "no longer" in out and TWO in out and "nothing was sent" in out
    assert g.sent == []


async def test_a_forged_pin_from_the_model_is_replaced(tmp_path):
    from assistant.tools.mail_tools import SenderPin   # (review 2: the pin lives on the server; the check is that the model's value is not used)
    st = two_accounts(tmp_path)
    send = mail_tool(boxes_for(st, FakeOutlook()), "email_send")
    args = {"account": "outlook-2", "to": ["x@example.com"], "subject": "s", "body": "b",
            "sender_pin": "graph\x1fmicrosoft-api\x1f\x1fa@x.test"}
    assert await vd(send, args) is None
    # the pin is kept on the server for this call, not in the arguments: the card names the account the name means
    assert "sender_pin" not in args and not isinstance(args.get("sender_pin"), SenderPin)
    assert send.approval_extra("ap-1", args)["lines"][0] == {"label": "From", "value": TWO}


async def test_an_edit_in_the_card_keeps_the_first_pin(tmp_path):
    from assistant.microsoft_accounts import MicrosoftAccounts
    st = two_accounts(tmp_path)
    MicrosoftAccounts(st).set_identity("microsoft-api-2", {"id": "u2", "userPrincipalName": TWO})
    g = FakeOutlook()
    send = mail_tool(boxes_for(st, g), "email_send")
    args = {"account": "outlook-2", "to": ["x@example.com"], "subject": "s", "body": "b"}
    assert await vd(send, args) is None
    st.delete_credential("microsoft-api-2")
    MicrosoftAccounts(st).forget_state("microsoft-api-2")
    fake = FakeMicrosoft()
    await sign_in(DeviceFlows(st, post_form=fake.post, get_json=fake.get), fake, "c@x.test", "token-3")
    assert await vd(send, args) is None                 # the edit path: judged again, the first pin stays
    out = await refused_text(send, args)
    assert "no longer" in out and g.sent == []


async def test_a_legacy_account_that_got_its_id_during_the_wait_still_sends(tmp_path):
    from assistant.microsoft_accounts import MicrosoftAccounts
    st = two_accounts(tmp_path)                        # account 2 has no stored id yet
    g = FakeOutlook()
    send = mail_tool(boxes_for(st, g), "email_send")
    args = {"account": "outlook-2", "to": ["x@example.com"], "subject": "s", "body": "b"}
    assert await vd(send, args) is None
    MicrosoftAccounts(st).set_identity("microsoft-api-2", {"id": "u-2", "userPrincipalName": TWO})
    out = await send.handler(args)
    assert out.startswith("sent to") and len(g.sent) == 1


# R2: every "say which" error lists the addresses

async def test_every_say_which_error_lists_the_addresses(tmp_path):
    st = two_accounts(tmp_path)
    boxes = boxes_for(st, FakeOutlook())
    calls = (lambda: boxes.list(""), lambda: boxes.read("", "1"), lambda: boxes.update("", "read", Selection.of("INBOX", ["1"])))
    for call in calls:
        with pytest.raises(MailError) as e:
            await call()
        assert f"outlook ({ONE})" in str(e.value) and f"outlook-2 ({TWO})" in str(e.value)


# R3: the From line for every mailbox kind, named by its provider, its address or any case

def imap_box(st: Store, item: str, address: str, label: str) -> None:
    st.save_credential(item, label, ["imap.example.test", "smtp.example.test"], {"type": "mailbox"}, "", kind="email")
    st.set_credential_secret(item, json.dumps({"u": address, "p": "app-password"}))


async def test_a_gmail_box_named_by_its_provider_gets_the_from_line(tmp_path):
    st = Store(tmp_path / "s.db")
    imap_box(st, "mail-gmail", "g@x.test", "Gmail · g@x.test")
    send = mail_tool(Mailboxes(Mail(st)), "email_send")
    args = {"account": "gmail", "to": ["x@example.com"], "subject": "s", "body": "b"}
    assert await vd(send, args) is None and args["account"] == "mail-gmail"
    assert send.approval_extra("ap-1", args)["lines"][0] == {"label": "From", "value": "g@x.test"}
    assert (await send.describe(args)).startswith("From: g@x.test · ")


async def test_an_imap_box_named_by_its_address_in_capitals_gets_the_from_line(tmp_path):
    st = Store(tmp_path / "s.db")
    imap_box(st, "mail-naver", "n@x.test", "Naver · n@x.test")
    send = mail_tool(Mailboxes(Mail(st)), "email_send")
    args = {"account": "N@X.TEST", "to": ["x@example.com"], "subject": "s", "body": "b"}
    assert await vd(send, args) is None and args["account"] == "mail-naver"
    assert send.approval_extra("ap-1", args)["lines"][0] == {"label": "From", "value": "n@x.test"}
    assert (await send.describe(args)).startswith("From: n@x.test · ")


async def test_an_unknown_mailbox_name_is_refused_before_any_card(tmp_path):
    st = Store(tmp_path / "s.db")
    imap_box(st, "mail-gmail", "g@x.test", "Gmail · g@x.test")
    send = mail_tool(Mailboxes(Mail(st)), "email_send")
    refused = await vd(send, {"account": "yahoo", "to": ["x@example.com"], "subject": "s", "body": "b"})
    assert refused and "yahoo" in refused and "mail-gmail (g@x.test)" in refused


# R5: sign-in codes newest first across accounts

async def test_outlook_sign_in_mail_of_two_accounts_comes_newest_first(tmp_path):
    from assistant.microsoft_mail import GraphMail as GM
    st = two_accounts(tmp_path)

    def row(i: int, stamp: str) -> dict:
        return {**mail_rows("X", 1)[0], "id": f"x-{i}", "receivedDateTime": stamp, "body": {"contentType": "text", "content": "code 1"}}

    t1, t2, t3 = ("2026-11-20T00:00:0%dZ" % i for i in (1, 2, 3))
    g = FakeOutlook(rows={"token-1": [row(1, t1), row(3, t3)], "token-2": [row(2, t2)]})
    out = await GM(st, fetcher=g).recent()
    times = [m["at"] for m in out]
    assert len(times) == 3 and times == sorted(times, reverse=True)


# R6: the forbidden rules see every Microsoft account

def test_a_forbidden_rule_for_outlook_applies_to_the_second_account(tmp_path, monkeypatch):
    import re

    from assistant import forbidden
    rule = forbidden.Rule(methods=frozenset({"GET"}), path=re.compile(r"^/v1\.0/me/messages"), why="data", mode="never")
    monkeypatch.setattr(forbidden, "RULES", {"outlook_mail": (rule,)})
    hit = forbidden.classify("connector_get", {"name": "microsoft-api-2", "url": "https://graph.microsoft.com/v1.0/me/messages"})
    assert hit is not None and hit.preset == "outlook_mail"
    assert forbidden.classify("connector_get", {"name": "microsoft-api-2", "url": "https://graph.microsoft.com/v1.0/me/calendar"}) is None


# R7: a batch of new message numbers reads the counters once

def test_a_batch_of_new_ids_reads_the_counters_once(tmp_path):
    from assistant.microsoft_mail import UidMap
    st = two_accounts(tmp_path)
    st.set_meta("mail-uids:outlook", json.dumps({"n": 5, "ids": {}}))
    calls = {"n": 0}
    real = st.meta_prefix

    def counting(prefix: str):
        calls["n"] += 1
        return real(prefix)

    st.meta_prefix = counting
    out = UidMap(st, "outlook-2", shared="mail-uids-next:outlook").numbers([f"B-{i}" for i in range(50)])
    assert len(out) == 50 and len(set(out)) == 50 and min(int(x) for x in out) == 6
    assert calls["n"] == 1


# R8: small fixes

async def test_add_account_is_not_offered_for_a_service_that_is_not_connected(tmp_path):
    from assistant.agent import facts as tool_facts
    from assistant.connect_ways import ways
    from assistant.tools.oauth_tools import oauth_tools
    st = Store(tmp_path / "s.db")
    mail = Mail(st)
    tool = oauth_tools(lambda: ways(st, mail, browser=False), DeviceFlows(st), mail)[0]
    box: dict = {}
    token = tool_facts.current.set(box)
    try:
        await tool.handler({"service": "outlook_mail", "add_account": True})
    finally:
        tool_facts.current.reset(token)
    assert "add_account" not in box and "already" not in box


async def test_the_not_connected_text_has_a_sentence_break_before_the_usage(tmp_path):
    from assistant.connect_ways import ways
    from assistant.tools.oauth_tools import oauth_tools
    st = Store(tmp_path / "s.db")
    mail = Mail(st)
    text = await oauth_tools(lambda: ways(st, mail, browser=False), DeviceFlows(st), mail)[0].handler({"service": "outlook_mail"})
    assert "Microsoft For" not in text and "For mail use" in text
    assert "Microsoft. For mail use" in text


async def test_the_first_accounts_permission_is_written_under_both_keys(tmp_path):
    st = Store(tmp_path / "s.db")
    fake = FakeMicrosoft()
    flows = DeviceFlows(st, post_form=fake.post, get_json=fake.get)
    await sign_in(flows, fake, ONE, "token-1", scope="read")
    await sign_in(flows, fake, ONE, "token-2", scope="all")
    assert st.meta("oauth_scope.microsoft:microsoft-api") == "all"
    assert st.meta("oauth_scope.microsoft") == "all"    # a rollback to a server before several accounts reads the right choice


async def test_a_wrong_calendar_item_gets_no_events_in_the_briefing(tmp_path):
    from assistant.calendars import CalAccount, Calendars
    from assistant.microsoft_calendar import MicrosoftCalendar
    st = two_accounts(tmp_path)
    g = FakeOutlook()

    class Empty:
        def rows(self):
            return []

        def accounts(self):
            return []

        def connected(self):
            return False

    cal = Calendars(st, mail=Empty(), phone=Empty(), google=Empty(), outlook=MicrosoftCalendar(st, fetcher=g))
    from datetime import datetime, timedelta, timezone
    start = datetime(2026, 11, 26, tzinfo=timezone.utc)
    accts = {a.id: a for a in cal.accounts() if a.provider == "outlook"}
    assert [e["id"] for e in await cal.events_of(accts["outlook:microsoft-api"], start, start + timedelta(days=1))] == ["outlook:ev-1"]
    ghost = CalAccount(id="outlook:microsoft-api-9", provider="outlook", name="Outlook Calendar", item="microsoft-api-9")
    assert await cal.events_of(ghost, start, start + timedelta(days=1)) == []


async def test_the_provider_list_and_connector_rows_list_every_account(tmp_path):
    st = two_accounts(tmp_path)
    fake = FakeMicrosoft()
    async with Running(app_with(tmp_path, fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        providers = {p["id"]: p for p in (await c.get("/api/oauth/providers")).json()}
        ms = providers["microsoft"]
        assert [(a["item"], a["name"], a["address"]) for a in ms["accounts"]] == [("microsoft-api", "outlook", ONE), ("microsoft-api-2", "outlook-2", TWO)]
        assert all(set(a) == {"item", "name", "address", "granted_scope", "problem"} for a in ms["accounts"])


# W5a: the hourly pass itself reads a new account at once

async def test_the_hourly_pass_reads_a_new_account_at_once(tmp_path):
    from datetime import datetime, timedelta, timezone

    from test_proactive import all_as, setup
    from assistant.microsoft_mail import GraphMail as GM
    from assistant.mailboxes import Mailboxes as MB
    store, home, clock, p, sent = setup(tmp_path, all_as("보통"))
    add_account(store, "microsoft-api", ONE, "token-1")
    add_account(store, "microsoft-api-2", TWO, "token-2")
    g = FakeOutlook(rows={"token-1": [], "token-2": []})
    p.mail = MB(Mail(store), GM(store, fetcher=g))
    await p.gather_mail(clock())                       # the first look: no backlog, a cursor at now
    p.commit_mail()
    assert store.meta("proactive:mail:outlook-2") != ""
    later = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    g.rows["token-2"] = [{**mail_rows("B", 1)[0], "id": "B-new", "receivedDateTime": later}]
    cands, _note = await p.gather_mail(clock())         # the hourly pass again: the new mail of account 2 is a candidate
    assert [c.extra.get("account") for c in cands] == ["outlook-2"] and cands[0].outside_title == "B mail 1"


# ----------------------------------------------------------------------- review 2 (coordinator 2026-11-25 20:20), points 1-4

# P1: the sender pin stays on the server: never in the call arguments (so never in the approval event, the chat, a messenger's card text,
# a saved rule). The card shows what the pin says, and the send checks the pin again.

async def test_the_card_arguments_carry_no_pin_and_no_id(tmp_path):
    from assistant.microsoft_accounts import MicrosoftAccounts
    from assistant.tools.mail_tools import mail_tools
    from test_permissions import run_calls
    st = two_accounts(tmp_path)
    MicrosoftAccounts(st).set_identity("microsoft-api-2", {"id": "u-2", "userPrincipalName": TWO})
    g = FakeOutlook()
    args = {"account": "outlook-2", "to": ["x@example.com"], "subject": "s", "body": "b"}
    at_card: list[str] = []

    async def look_then_yes(req):   # what the approval event is built from: the arguments as the owner's card gets them
        at_card.append(json.dumps(req.arguments, sort_keys=True))
        return True

    out, asked, _ = await run_calls(mail_tools(boxes_for(st, g)), None, ("email_send", args), approve=look_then_yes)
    assert asked == [] and len(at_card) == 1 and len(g.sent) == 1 and out[0].output.startswith("sent to")
    assert at_card == [json.dumps({"account": "outlook-2", "to": ["x@example.com"], "subject": "s", "body": "b"}, sort_keys=True)]
    assert "u-2" not in at_card[0] and "\x1f" not in at_card[0] and "sender_pin" not in at_card[0]


async def test_a_pin_the_model_writes_never_reaches_the_card(tmp_path):
    from assistant.tools.mail_tools import mail_tools
    from test_permissions import run_calls
    st = two_accounts(tmp_path)
    g = FakeOutlook()
    args = {"account": "outlook-2", "to": ["x@example.com"], "subject": "s", "body": "b",
            "sender_pin": "graph\x1fmicrosoft-api\x1f\x1fa@x.test"}
    at_card: list[str] = []

    async def look_then_yes(req):
        at_card.append(json.dumps(req.arguments, sort_keys=True))
        return True

    out, asked, _ = await run_calls(mail_tools(boxes_for(st, g)), None, ("email_send", args), approve=look_then_yes)
    assert asked == [] and len(at_card) == 1 and "sender_pin" not in at_card[0] and "graph" not in at_card[0]
    assert len(g.sent) == 1 and any(c[0] == "token-2" and c[2].endswith("/me/sendMail") for c in g.calls)


async def test_a_send_whose_account_was_swapped_while_the_card_waited_is_refused_in_the_loop(tmp_path):
    from assistant.microsoft_accounts import MicrosoftAccounts
    from assistant.oauth_connect import DeviceFlows
    from assistant.tools.mail_tools import mail_tools
    from test_permissions import run_calls
    st = two_accounts(tmp_path)
    MicrosoftAccounts(st).set_identity("microsoft-api-2", {"id": "u-2", "userPrincipalName": TWO})
    g = FakeOutlook()
    fake = FakeMicrosoft()
    fake.profiles["token-3"] = {"id": "u-3", "userPrincipalName": "c@x.test"}
    g.rows["token-3"] = mail_rows("C", 1)

    async def swap_then_yes(req):   # while the card waits: account 2 is disconnected, another address gets its name, the owner says yes
        st.delete_credential("microsoft-api-2")
        MicrosoftAccounts(st).forget_state("microsoft-api-2")
        flow = await sign_in(DeviceFlows(st, post_form=fake.post, get_json=fake.get), fake, "c@x.test", "token-3")
        assert flow.item == "microsoft-api-2"
        return True

    args = {"account": "outlook-2", "to": ["x@example.com"], "subject": "s", "body": "b"}
    out, asked, _ = await run_calls(mail_tools(boxes_for(st, g)), None, ("email_send", args), approve=swap_then_yes)
    assert asked == [] and g.sent == []
    assert out[0].is_error and "no longer" in out[0].output and TWO in out[0].output and "nothing was sent" in out[0].output


async def test_a_send_without_a_checked_pin_is_refused_before_any_send(tmp_path):
    from assistant.agent.loop import ToolStopped
    from assistant.tools.mail_tools import SENDER_NO_PIN
    st = two_accounts(tmp_path)
    g = FakeOutlook()
    send = mail_tool(boxes_for(st, g), "email_send")
    with pytest.raises(ToolStopped) as stopped:
        await send.handler({"account": "outlook-2", "to": ["x@example.com"], "subject": "s", "body": "b"})
    assert stopped.value.text == SENDER_NO_PIN and g.sent == []


async def test_the_same_microsoft_id_reconnected_with_new_tokens_still_sends(tmp_path):
    from assistant.microsoft_accounts import MicrosoftAccounts
    from assistant.oauth_connect import DeviceFlows
    st = two_accounts(tmp_path)
    MicrosoftAccounts(st).set_identity("microsoft-api-2", {"id": "u-2", "userPrincipalName": TWO})
    g = FakeOutlook()
    send = mail_tool(boxes_for(st, g), "email_send")
    args = {"account": "outlook-2", "to": ["x@example.com"], "subject": "s", "body": "b"}
    assert await vd(send, args) is None
    fake = FakeMicrosoft()
    fake.profiles["token-5"] = {"id": "u-2", "userPrincipalName": TWO}
    g.rows["token-5"] = g.rows["token-2"]
    flow = await sign_in(DeviceFlows(st, post_form=fake.post, get_json=fake.get), fake, TWO, "token-5", item="microsoft-api-2")
    assert flow.item == "microsoft-api-2"
    out = await send.handler(args)
    assert out.startswith("sent to") and len(g.sent) == 1
    assert any(c[0] == "token-5" and c[2].endswith("/me/sendMail") for c in g.calls)


async def test_an_imap_pin_is_refused_when_its_box_is_replaced_or_disconnected(tmp_path):
    st = Store(tmp_path / "s.db")
    imap_box(st, "mail-gmail", "g@x.test", "Gmail · g@x.test")
    send = mail_tool(Mailboxes(Mail(st)), "email_send")
    args = {"account": "gmail", "to": ["x@example.com"], "subject": "s", "body": "b"}
    assert await vd(send, args) is None
    st.delete_credential("mail-gmail")
    imap_box(st, "mail-gmail", "other@x.test", "Gmail · other@x.test")
    assert await vd(send, args) is None                 # judged again on the edit path: the first pin stays
    out = await refused_text(send, args)
    assert "no longer" in out and "g@x.test" in out and "nothing was sent" in out
    st.delete_credential("mail-gmail")
    assert await vd(send, dict(args)) is not None         # disconnected: refused before any card


# P2: the card shows the address that really sends: the login in the secret (read on the server), never the editable label.

async def test_the_imap_card_shows_the_login_that_sends_not_the_label(tmp_path):
    st = Store(tmp_path / "s.db")
    imap_box(st, "mail-gmail", "g@x.test", "Work · someone@else.test")
    assert Mail(st).accounts()[0]["address"] == "g@x.test"
    send = mail_tool(Mailboxes(Mail(st)), "email_send")
    args = {"account": "gmail", "to": ["x@example.com"], "subject": "s", "body": "b"}
    assert await vd(send, args) is None
    lines = send.approval_extra("ap-1", args)["lines"]
    assert lines[0] == {"label": "From", "value": "g@x.test"} and "app-password" not in json.dumps(lines)
    st.set_credential_label("mail-gmail", "Gmail")          # a label without " · " is never the address either
    assert Mail(st).accounts()[0]["address"] == "g@x.test"
    assert send.approval_extra("ap-1", args)["lines"][0] == {"label": "From", "value": "g@x.test"}


# P3: a calendar that could not be read, or is left out, is named with its address too (two Outlook calendars are both "Outlook Calendar").

async def test_a_failed_or_left_out_outlook_calendar_is_named_with_its_address(tmp_path, monkeypatch):
    from assistant.briefing_sources import Chosen, Sources
    from assistant.calendars import CalAccount
    st = two_accounts(tmp_path)
    src = Sources(st, None, None)
    one = CalAccount(id="outlook:microsoft-api", provider="outlook", name="Outlook Calendar", address=ONE, item="microsoft-api")
    two = CalAccount(id="outlook:microsoft-api-2", provider="outlook", name="Outlook Calendar", address=TWO, item="microsoft-api-2")

    async def read_one(*_a, **_k):   # the real shape events_and_total returns (briefing_sources.Chosen)
        return Chosen([], [one], [two], [two], [], True, None)

    monkeypatch.setattr(src, "events_and_total", read_one)
    tool = src.calendar_tool(lambda: "UTC")
    out = await tool.handler({"start": "2026-11-26", "end": "2026-11-26"})
    text = out if isinstance(out, str) else str(out)
    assert f"Could not read now: Outlook Calendar ({TWO})" in text
    assert f"Left out by the user's choice: Outlook Calendar ({TWO})." in text


# ----------------------------------------------------------------------------------------- follow-ups 2026-11-26 (F1 /me retry, F2 shown address)
# F1: a legacy account whose /me fill-in fails asks /me once per token, not on every Graph call; the next token (renewal, sign-in) asks again.

def me_calls(g, token: str) -> int:
    return sum(1 for tok, _, url in g.calls if tok == token and urlsplit(url).path == "/v1.0/me")


async def test_a_failing_id_fill_in_is_asked_once_per_token_not_on_every_call(tmp_path):
    from assistant.microsoft_accounts import MicrosoftAccounts
    st = two_accounts(tmp_path)                        # account 2 has no stored id (connected before ids were kept)
    g = FakeOutlook()
    del g.profiles["token-2"]                          # Graph's /me fails for this token (404)
    mail = GraphMail(st, fetcher=g)
    for _ in range(3):
        await mail.list("outlook-2")
    assert me_calls(g, "token-2") == 1                 # base: 3 (one per call)
    assert not MicrosoftAccounts(st).identity("microsoft-api-2")["id"]
    st.set_credential_secret("microsoft-api-2", "token-2b")   # the next token (an hourly renewal or a new sign-in)
    g.rows["token-2b"] = g.rows["token-2"]
    g.profiles["token-2b"] = {"id": "u-2", "userPrincipalName": TWO}
    await mail.list("outlook-2")
    await mail.list("outlook-2")
    assert me_calls(g, "token-2b") == 1
    assert MicrosoftAccounts(st).identity("microsoft-api-2")["id"] == "u-2"


async def test_a_failing_id_fill_in_from_the_calendar_is_asked_once_per_token(tmp_path):
    from datetime import datetime, timedelta, timezone
    from assistant.microsoft_calendar import MicrosoftCalendar
    st = two_accounts(tmp_path)
    g = FakeOutlook()
    del g.profiles["token-2"]
    cal = MicrosoftCalendar(st, fetcher=g)
    start = datetime(2026, 11, 26, tzinfo=timezone.utc)
    for _ in range(3):
        await cal.between(start, start + timedelta(days=1), item="microsoft-api-2")
    assert me_calls(g, "token-2") == 1                 # base: 3


async def test_a_network_error_on_the_fill_in_is_not_asked_again_with_the_same_token(tmp_path):
    from assistant.netguard import NetGuardError
    st = two_accounts(tmp_path)
    g = FakeOutlook()
    tried: list[str] = []

    async def me_breaks(method, url, **kw):
        if urlsplit(url).path == "/v1.0/me":
            tried.append(url)
            raise NetGuardError("unreachable")
        return await g(method, url, **kw)

    mail = GraphMail(st, fetcher=me_breaks)
    for _ in range(3):
        await mail.list("outlook-2")
    assert len(tried) == 1                             # base: 3


# F2: the address shown for a Microsoft account is the one recipients see: `mail` when Graph gives one, else userPrincipalName
# (Microsoft's own rule: "For Work/school accounts, email is in mail property; Personal accounts, email is in userPrincipalName").

WORK_UPN, WORK_MAIL = "jkim@contoso.onmicrosoft.com", "jane.kim@contoso.test"


async def test_a_work_account_is_shown_by_its_mail_address(tmp_path):
    from assistant.microsoft_accounts import MicrosoftAccounts
    st = Store(tmp_path / "s.db")
    fake = FakeMicrosoft()
    fake.profiles["token-1"] = {"id": "u-w", "userPrincipalName": WORK_UPN, "mail": WORK_MAIL}
    fake.next_token = "token-1"
    flow = await finish(await DeviceFlows(st, post_form=fake.post, get_json=fake.get).start("microsoft", "all"))
    assert flow.status == "connected" and flow.account == WORK_MAIL
    acct = MicrosoftAccounts(st).all()[0]
    assert acct.address == WORK_MAIL
    assert [c["label"] for c in st.credentials() if c["name"] == "microsoft-api"] == [f"Microsoft · {WORK_MAIL}"]
    assert MicrosoftAccounts(st).find(WORK_UPN).item == "microsoft-api"     # the sign-in name still names the account
    assert MicrosoftAccounts(st).identity("microsoft-api") == {"id": "u-w", "upn": WORK_UPN, "mail": WORK_MAIL}


async def test_a_personal_account_without_mail_is_shown_by_its_sign_in_name(tmp_path):
    from assistant.microsoft_accounts import MicrosoftAccounts
    st = Store(tmp_path / "s.db")
    fake = FakeMicrosoft()
    fake.profiles["token-1"] = {"id": "u-p", "userPrincipalName": ONE, "mail": None}
    fake.next_token = "token-1"
    flow = await finish(await DeviceFlows(st, post_form=fake.post, get_json=fake.get).start("microsoft", "all"))
    assert flow.status == "connected" and flow.account == ONE and MicrosoftAccounts(st).all()[0].address == ONE


async def test_the_apps_get_the_mail_address_in_the_same_fields(tmp_path):
    from assistant.microsoft_accounts import MicrosoftAccounts
    st = two_accounts(tmp_path)
    MicrosoftAccounts(st).set_identity("microsoft-api-2", {"id": "u-2", "userPrincipalName": WORK_UPN, "mail": WORK_MAIL})
    ms = DeviceFlows(st).describe("microsoft")            # what GET /api/oauth/providers sends for Microsoft (api/connections.py)
    assert [(a["item"], a["address"]) for a in ms["accounts"]] == [("microsoft-api", ONE), ("microsoft-api-2", WORK_MAIL)]
    assert all(set(a) == {"item", "name", "address", "granted_scope", "problem"} for a in ms["accounts"])
    boxes = boxes_for(st, FakeOutlook())
    assert [m["address"] for m in boxes.accounts()] == [ONE, WORK_MAIL]
    assert [m["label"] for m in boxes.accounts()] == [f"Outlook · {ONE}", f"Outlook · {WORK_MAIL}"]


async def test_the_send_card_shows_the_mail_address_and_still_sends(tmp_path):
    from assistant.microsoft_accounts import MicrosoftAccounts
    st = two_accounts(tmp_path)
    MicrosoftAccounts(st).set_identity("microsoft-api-2", {"id": "u-2", "userPrincipalName": WORK_UPN, "mail": WORK_MAIL})
    g = FakeOutlook()
    send = mail_tool(boxes_for(st, g), "email_send")
    args = {"account": WORK_UPN, "to": ["x@example.com"], "subject": "s", "body": "b"}
    assert await vd(send, args) is None and args["account"] == "outlook-2"
    assert send.approval_extra("ap-1", args)["lines"][0] == {"label": "From", "value": WORK_MAIL}
    out = await send.handler(args)
    assert out.startswith("sent to") and len(g.sent) == 1


async def test_a_legacy_work_account_whose_mail_arrives_during_the_wait_still_sends(tmp_path):
    """Guard (passes on the base on purpose): the pin made while the account showed its sign-in name holds when the fill-in brings a
    different mail address; it fails if F2 changes the shown address without keeping the pin on the sign-in name."""
    from assistant.microsoft_accounts import MicrosoftAccounts
    st = Store(tmp_path / "s.db")
    add_account(st, "microsoft-api", ONE, "token-1")
    add_account(st, "microsoft-api-2", WORK_UPN, "token-2")   # legacy: label "Microsoft · <upn>", no stored id
    g = FakeOutlook()
    send = mail_tool(boxes_for(st, g), "email_send")
    args = {"account": "outlook-2", "to": ["x@example.com"], "subject": "s", "body": "b"}
    assert await vd(send, args) is None
    MicrosoftAccounts(st).set_identity("microsoft-api-2", {"id": "u-2", "userPrincipalName": WORK_UPN, "mail": WORK_MAIL})
    out = await send.handler(args)
    assert out.startswith("sent to") and len(g.sent) == 1


def test_the_owners_own_addresses_include_both_outlook_addresses(tmp_path):
    from assistant.microsoft_accounts import MicrosoftAccounts
    st = two_accounts(tmp_path)
    MicrosoftAccounts(st).set_identity("microsoft-api-2", {"id": "u-2", "userPrincipalName": WORK_UPN, "mail": WORK_MAIL})
    own = {a.casefold() for a in boxes_for(st, FakeOutlook()).own_addresses()}
    assert {ONE, WORK_UPN, WORK_MAIL} <= own

"""Every connected mailbox behind one interface, whatever the connection: what the chat's email tools (tools/mail_tools.py), the morning
briefing and the heads-ups (through briefing_sources.Sources), and sign-in codes (tools/login_code.py) read.

    IMAP          mail.Mail          app passwords (Gmail, Naver, Daum, iCloud, Yahoo) and Gmail by Google sign-in (XOAUTH2)
    Graph         microsoft_mail     Outlook.com, Hotmail, Live and Microsoft 365, with the Outlook connector's sign-in (one mailbox per
                                       Microsoft account: "outlook", "outlook-2", ... named by microsoft_accounts)
    Nest          nest_sources       a connector from Kelo Nest whose manifest provides mail (nest_manifest.parse_provides)

Accounts are named "mail-<provider>" (IMAP), "outlook", "outlook-2", ... (Graph) and "nest-<package id>"; each backend answers in the IMAP backend's
shapes (list rows {"uid", "from", "subject", "date", "unread", "bulk"}, read, plan / update, send, recent). look() is list() plus the
account, the folder and its count (what email_list says when nothing matched).

COVERAGE says, for every connector in the catalog that holds a mailbox or a calendar, which of the two Kelo reads through it, and for
the ones that look like mail or calendar but hold neither (or reach the same mailbox through another connector), why. server/tests/
test_mail_coverage.py fails when a connector is added that looks like mail or a calendar and is in neither table, and checks that
every connector in COVERAGE really shows up in the briefing's accounts and in the email tools once connected; installed Nest
connectors are covered by their `provides`.
"""

from __future__ import annotations

from typing import Any

from .i18n import N_
from .mail import Mail, MailError, Selection
from .microsoft_accounts import is_name, norm

# catalog id -> what Kelo reads through it (the briefing, the heads-ups, calendar_events, email_list / email_read / email_update)
COVERAGE: dict[str, tuple[str, ...]] = {
    "gmail": ("mail",),                       # IMAP with an app password, or the Google sign-in (XOAUTH2)
    "imap_email": ("mail", "calendar"),       # Naver, Daum, iCloud, Yahoo by IMAP; the iCloud, Yahoo and Naver calendars by CalDAV
    "outlook_mail": ("mail",),                # Microsoft Graph (microsoft_mail.py)
    "outlook_calendar": ("calendar",),        # Microsoft Graph (microsoft_calendar.py)
    "google_calendar": ("calendar",),         # Google sign-in or a service account (google_calendar.py)
    "caldav_calendar": ("calendar",),         # any CalDAV server with an app password (calendars.py)
}
# connectors whose name or description reads like mail or a calendar but that hold no mailbox or calendar of the owner's to read, or
# reach one that another connector reads; each with the reason
NOT_A_SOURCE: dict[str, str] = {
    "outlook_contacts": "an address book, not a mailbox or a calendar",
    "superhuman_mail": "a mail app on top of a Gmail or Outlook mailbox: that mailbox is read through the Gmail or Outlook connector",
    "calendly": "booking pages: the meetings it books land in the owner's Google or Outlook calendar, which is read there",
    "zoom": "video meetings: the meetings are on the owner's calendar, which is read there",
    "naver": "the Naver site in the browser: Naver Mail and Naver Calendar are read through IMAP Email (IMAP and CalDAV)",
    "close": "a sales CRM's outgoing email, not the owner's mailbox",
    "resend": "sends transactional email; it has no inbox",
    "mailerlite": "newsletter campaigns, not a mailbox",
    "kit": "newsletter campaigns, not a mailbox",
    "customer_io": "automated customer messages, not a mailbox",
    "fathom": "meeting recordings and notes, not a calendar",
    "fireflies": "meeting transcripts, not a calendar",
    "krisp": "meeting notes, not a calendar",
    "tldv": "meeting recordings, not a calendar",
    "read_ai": "meeting summaries, not a calendar",
    "typefully": "schedules social posts, not a calendar",
    "metricool": "schedules social posts, not a calendar",
    "mixpanel": "product analytics events, not calendar events",
    "otter": "conversation transcripts, not a calendar",
}

OUTLOOK_MAIL = N_("Outlook Mail")


def listed(accounts: list[dict[str, Any]]) -> str:
    """The mailboxes as the "say which" errors name them: "outlook (a@x.test), outlook-2 (b@x.test)"; a name alone when it has no address.
    Used by every error that asks which mailbox (here, in mail.py's _open, and in the send check of tools/mail_tools.py)."""
    return ", ".join(f"{m['name']} ({m['address']})" if m.get("address") else str(m["name"]) for m in accounts)


class Mailboxes:
    def __init__(self, imap: Mail, graph: Any = None, nest: Any = None):
        self.imap, self.graph, self.nest = imap, graph, nest

    def own_addresses(self) -> list[str]:
        """Every address of the owner's own mailboxes (privacy_guard's "own" recipients): each shown address and, for Outlook, every
        address the account is known by (its mail address and its sign-in name)."""
        out = [str(m.get("address") or "") for m in self.accounts()]
        if self.graph is not None:
            out += [x for a in self.graph.accts.all() for x in a.aliases]
        return [x for x in dict.fromkeys(out) if x]

    def _backends(self) -> list[Any]:
        return [b for b in (self.imap, self.graph, self.nest) if b is not None]

    def accounts(self) -> list[dict[str, Any]]:
        """Every connected mailbox: [{"name", "provider", "label", "address"}] (+ "title": the name to show, when not an IMAP provider's)."""
        out = list(self.imap.accounts())
        if self.graph is not None:
            out += [{**a, "title": OUTLOOK_MAIL} for a in self.graph.accounts()]
        if self.nest is not None:
            out += self.nest.accounts()
        return out

    def _entry(self, name: str) -> dict[str, Any]:
        """The connected mailbox called `name` (a resolved name)."""
        return next((m for m in self.accounts() if m["name"] == name), {"name": name})

    def _backend(self, name: str) -> Any:
        """The backend that serves a resolved name: Nest "nest-x", Graph "outlook", "outlook-2", ..., else IMAP ("mail-gmail")."""
        if name.startswith("nest-") and self.nest is not None:
            return self.nest
        if is_name(name) and self.graph is not None:
            return self.graph
        return self.imap

    def _match(self, text: str, mine: list[dict[str, Any]]) -> str:
        """The name of the connected mailbox an account text stands for, or MailError. In order (every comparison normalised): the exact
        name; an address (or a mail alias of an Outlook account); "mail-" + text (a provider id like "gmail" for its IMAP box); a provider
        id that is one mailbox's provider; "nest-" + text. An Outlook name that is not connected says which Outlook accounts are."""
        low = norm(text)
        names = {norm(m["name"]): m["name"] for m in mine}
        if low in names:
            return names[low]
        aliases = {a.name: a.aliases for a in self.graph.accts.all()} if self.graph is not None else {}   # the Outlook mail aliases
        by_address = [m["name"] for m in mine if low and low in ({norm(m.get("address"))} | set(aliases.get(m["name"], ())))]
        if len(by_address) == 1:
            return by_address[0]
        if "mail-" + low in names:
            return names["mail-" + low]
        by_provider = [m["name"] for m in mine if norm(m.get("provider")) == low]
        if len(by_provider) == 1:
            return by_provider[0]
        if len(by_provider) > 1:
            raise MailError(f"several mailboxes are {low}; say which with account: " + listed([m for m in mine if m["name"] in by_provider]))
        if "nest-" + low in names:
            return names["nest-" + low]
        if is_name(low) and self.graph is not None:   # an Outlook name that is not connected: the Graph side says which are
            connected = [m for m in mine if is_name(m["name"])]
            raise MailError(f"no connected Outlook account is called {text.strip()!r}; connected: " + (listed(connected) or "none"))
        raise MailError(f"no connected mailbox is called {text.strip()!r}; connected: " + listed(mine))

    def _pick(self, account: str) -> tuple[Any, str]:
        """(the backend, the account's name) for what the model or a card said ("", "gmail", "mail-naver", "outlook", "outlook-2", an address,
        "nest-x"). With one mailbox connected, "" is that one; with several, "" is MailError (the connected ones are listed, with addresses)."""
        a = (account or "").strip()
        mine = self.accounts()
        if not mine:
            raise MailError("no mailbox is connected. Ask the user to connect one with connect_service (Gmail, Outlook, or another "
                            "mailbox with IMAP Email).")
        if not a:
            if len(mine) > 1:
                raise MailError("several mailboxes are connected; say which with account: " + listed(mine))
            a = mine[0]["name"]
        name = self._match(a, mine)
        return self._backend(name), name

    def resolve(self, account: str) -> str:
        """The name of the connected mailbox an account text stands for ("gmail", "mail-naver", "outlook-2", "nest-x"; an address counts too).
        Raises MailError when none is connected by that text, with the connected ones listed."""
        return self._pick(account)[1]

    def identity(self, account: str) -> tuple[str, str, str, str]:
        """What a send from this mailbox is pinned to (tools/mail_tools.py): (kind, item, Microsoft's user id, address), every part
        normalised. Graph: the account's item, its id and its address; IMAP: the vault item and the address the login uses (IMAP has no
        provider user id); Nest: the package and its address (""). Raises MailError when it is not connected."""
        name = self.resolve(account)
        if self.graph is not None and self._backend(name) is self.graph:
            a = self.graph.accts.find(name)
            if a is None:
                raise MailError(f"no connected Outlook account is called {name!r}")
            return ("graph", norm(a.item), norm(a.id), norm(a.signin))   # the sign-in name: a fill-in that brings `mail` keeps the pin
        kind = "nest" if self._backend(name) is self.nest else "imap"
        return (kind, norm(name), "", norm(self._entry(name).get("address")))

    def shown(self, account: str) -> str:
        """The sender as a card shows it: the address that really sends (IMAP: the login; Outlook: its address). A Nest package with no
        address shows its name instead; a label is never shown as an address (the owner can edit it)."""
        name = self.resolve(account)
        m = self._entry(name)
        return str(m.get("address") or (m.get("label") if name.startswith("nest-") else "") or "")

    def knows(self, account: str, uid: str) -> bool:
        """Whether the message `uid` was listed from this mailbox (a reply goes from the mailbox the message came to). Outlook: that
        account's own numbers, no network. The other mailboxes' uids are the server's, so they count as known."""
        b, name = self._pick(account)
        if b is not None and b is self.graph:
            return self.graph.knows(name, uid)
        return True

    async def list(self, account: str = "", folder: str = "INBOX", query: str = "", limit: int = 10, unread: bool = False,
                   skip_bulk: bool = False) -> list[dict[str, Any]]:
        b, name = self._pick(account)
        return await b.list(name, folder, query, limit, unread, skip_bulk=skip_bulk)

    async def look(self, account: str = "", folder: str = "INBOX", query: str = "", limit: int = 10, unread: bool = False,
                   offset: int = 0) -> dict[str, Any]:
        """list() and where it looked: {"rows", "account", "address", "folder", "total"} ("total": the folder's message count when the
        backend says it, else None). email_list names these when nothing matched."""
        b, name = self._pick(account)
        if hasattr(b, "look"):
            got = await b.look(name, folder, query, limit, unread, **({"offset": offset} if offset else {}))
        else:   # a backend without look() (a test double): the rows, and no count
            got = {"rows": await b.list(name, folder, query, limit, unread), "folder": folder or "INBOX", "total": None}
        mine = next((a for a in self.accounts() if a["name"] == got.get("account", name)), {})
        return {"account": name, "address": mine.get("address", ""), **got}

    async def arrivals(self, account: str, cursor: dict[str, Any] | None, kind: str = "inbox") -> dict[str, Any] | None:
        """Everything that came in after `cursor` in one mailbox (see Mail.arrivals / GraphMail.arrivals), oldest first, with the new
        cursor; None when this kind (spam folder, promotions) does not exist there."""
        b, name = self._pick(account)
        return await b.arrivals(name, cursor, kind)

    def cursor_at(self, account: str, ts: float) -> dict[str, Any]:
        """A cursor at a moment for this mailbox's arrivals() (each backend has its own form)."""
        b, _name = self._pick(account)
        return b.cursor_at(ts)

    async def read(self, account: str, uid: str, folder: str = "INBOX") -> dict[str, Any]:
        b, name = self._pick(account)
        return await b.read(name, uid, folder)

    async def plan(self, account: str, action: str, sel: Selection, to: str = "") -> dict[str, Any]:
        b, name = self._pick(account)
        return await b.plan(name, action, sel, to)

    async def update(self, account: str, action: str, sel: Selection, to: str = "", approved: list[int] | None = None) -> dict[str, Any]:
        b, name = self._pick(account)
        return await b.update(name, action, sel, to, approved)

    async def file_limit(self, account: str) -> int | None:
        """The most ONE file may be for this mailbox (its provider's own documented number), or None when it gives none."""
        b, name = self._pick(account)
        got = getattr(b, "file_limit", None)
        return await got(name) if got is not None else None

    async def attachment_limit(self, account: str) -> int | None:
        """The most one message may hold for this mailbox, in bytes (its provider's own number), or None when it gives none."""
        b, name = self._pick(account)
        got = getattr(b, "attachment_limit", None)
        return await got(name) if got is not None else None

    async def send(self, account: str, to: list[str], subject: str, body: str, cc: list[str] | None = None, reply_to_uid: str = "",
                   folder: str = "INBOX", reply_to: str = "", bcc: list[str] | None = None, html: str = "",
                   attachments: list[Any] | None = None) -> str:
        b, name = self._pick(account)
        extra = {"attachments": attachments} if attachments else {}
        return await b.send(name, to, subject, body, cc, reply_to_uid, folder, reply_to, bcc=bcc, html=html, **extra)

    async def recent(self, minutes: float = 15, limit: int = 12, tool: str = "find_login_code") -> list[dict[str, Any]]:
        """The last minutes of mail from every connected mailbox, newest first (sign-in codes)."""
        out: list[dict[str, Any]] = []
        if self.imap.accounts():
            out += await self.imap.recent(minutes, limit, tool)
        for b in (self.graph, self.nest):
            if b is not None and b.accounts():
                try:
                    out += await b.recent(minutes, limit, tool)
                except MailError:
                    continue
        return sorted(out, key=lambda m: -(m.get("arrived") or m.get("at") or 0))


__all__ = ["COVERAGE", "Mailboxes", "NOT_A_SOURCE"]

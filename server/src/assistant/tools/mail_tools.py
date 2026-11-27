"""The assistant's tools for every mailbox the user connected (mailboxes.py: Gmail, Naver, Daum, iCloud, Yahoo by IMAP; Outlook, Hotmail
and Microsoft 365 by Microsoft Graph; mail connectors from Kelo Nest). Reading is free; sending
asks the user every time and shows who it goes to. Changing messages (read/unread, flags, archive, move) is easy to undo and needs no
card; moving to the trash asks once for the whole batch, with its count. The password never reaches the model."""

from __future__ import annotations

import json
from email.utils import parseaddr
from typing import Any

from ..agent import Ours, Tool, current_call
from ..agent.loop import ToolStopped
from ..agent.fence import data
from ..code_shelf import SHELF
from .. import mail_html
from ..data_trail import USES_PARAM, note_item
from ..i18n import N_, t
from ..mail import ACTIONS, Mail, MailError, Selection
from ..mailboxes import listed
from ..microsoft_accounts import norm
from ..netguard import NetGuardError
from ..vault import VaultError


READ_MAX = 10   # messages email_read reads in one call
TRASH_ONE = N_("1 message in {folder}")
TRASH_MANY = N_("{count} messages in {folder}")
TRASH_SEARCH = N_("Search: {query}")
TRASH_UNREAD = N_("unread only")
# the approval card's words for the actions that stay in the mailbox (no count: they are never held; trash has its own, with the count)
MAIL_WORDS = {"read": N_("Mark messages in {folder} as read"), "unread": N_("Mark messages in {folder} as unread"),
              "flag": N_("Flag messages in {folder}"), "unflag": N_("Unflag messages in {folder}"),
              "archive": N_("Archive messages in {folder}"), "move": N_("Move messages in {folder}"),
              "trash": N_("Move messages in {folder} to the trash")}
DONE_WORDS = {"read": "Marked {n} as read", "unread": "Marked {n} as unread", "flag": "Flagged {n}", "unflag": "Unflagged {n}",
              "archive": "Archived {n}", "move": "Moved {n}", "trash": "Moved {n}"}
STATE_WORDS = {"read": "read", "unread": "unread", "flag": "flagged", "unflag": "unflagged", "archive": "archived"}
SENDER_MOVED = ("Error: nothing was sent: the mailbox {account} is no longer {shown}, the one the approval card showed (it was disconnected "
                "or connected again with another account). Ask the user again which mailbox to send from.")
SENDER_NO_PIN = "Error: nothing was sent: the sending mailbox was not checked against the approval card. Ask the user again which mailbox to send from."
SEP = "\x1f"


class SenderPin(str):
    """The sending mailbox as the approval card showed it: the identity of mailboxes.Mailboxes.identity joined with \x1f, and `shown`, the
    address the card names. The pin is kept on the server, per tool call (mail_tools keeps a dict for it), never in the call's arguments:
    the card, the chat and the messenger get those. The send checks the pin again and refuses when the account behind the name is no
    longer that one."""
    shown: str = ""

    @classmethod
    def of(cls, identity: tuple[str, ...], shown: str) -> "SenderPin":
        pin = cls(SEP.join(identity))
        pin.shown = shown
        return pin


def _address(sender: str) -> str:
    """The plain address of a "Name <address>" sender (what a reply's recipient is compared with)."""
    return parseaddr(sender)[1].strip().casefold()


def _action(args: dict[str, Any]) -> str:
    return str(args.get("action") or "").strip().lower()


def _n(k: int) -> str:
    return f"{k:,} message" + ("" if k == 1 else "s")


def empty_report(got: dict[str, Any], query: str, unread: bool, others: list[str]) -> str:
    """email_list found nothing: the mailbox and folder it searched, how many messages that folder holds, and the connected
    mailboxes it did not search, so the answer can say the facts instead of guessing at a connection problem."""
    who = str(got.get("account") or "") + (f" ({got['address']})" if got.get("address") else "")
    search = (f" for the search {query!r}" if query else "") + (" (unread only)" if unread else "")
    total = got.get("total")
    if total is None:
        count = "The mail service did not say how many messages that folder holds."
    elif total == 0:
        count = "That folder holds 0 messages: the mailbox answered normally and the folder is empty."
    elif query or unread:
        count = f"That folder holds {total:,} messages; none of them matched."
    else:
        count = f"That folder holds {total:,} messages, but none came back in this list."
    rest = f" Not searched: {', '.join(others)}." if others else ""
    return f"No messages matched in the mailbox {who}, folder {got.get('folder') or 'INBOX'}{search}. {count}{rest}"


def update_report(action: str, got: dict[str, Any]) -> str:
    """The model's words for what email_update did: what, how many, from where to where."""
    where = f" in {got['folder']}"
    if action == "trash":
        where = f" from {got['folder']} to the trash ({got['dest']})"
    elif action == "move" or (action == "archive" and got["dest"]):
        where = f" from {got['folder']} to {got['dest']}" if not got.get("labels_only") else f" (label {got['dest']} added; All Mail keeps every message)"
    elif action == "archive" and got.get("gmail"):
        where = f" (the Inbox label taken off{'' if got['folder'].upper() == 'INBOX' else ' in ' + got['folder']}; they stay in All Mail)"
    state = STATE_WORDS.get(action, "that way")
    if not got["total"]:
        if got["already"] == 1:
            return f"That message was already {state}; nothing was changed."
        if got["already"]:
            return f"All {_n(got['already'])} were already {state}; nothing was changed."
        return f"No messages matched in {got['folder']}; nothing was changed."
    line = DONE_WORDS[action].format(n=_n(got["done"])) + where + "."
    if got["already"]:
        line += f" {got['already']:,} {'was' if got['already'] == 1 else 'were'} already {state}."
    if action == "trash" and got["done"]:
        line += " They can be restored from there."
    if got["stopped"]:
        line += f" The mail server stopped after {got['done']:,} of {got['total']:,} ({got['stopped']}); the rest were not changed."
    return line


def _addresses(value: Any) -> list[str]:
    return [str(x) for x in ([value] if isinstance(value, str) else (value or []))]


def describe_text(args: dict[str, Any], sender: str = "") -> str:
    """The one-line summary of a mail: who sends it (when several mailboxes are connected), who gets it, the subject, and that a designed
    version comes along (the card, the history, the messenger)."""
    return (t("From: {sender}", sender=sender) + " · " if sender else "") + \
        t("To: {to}", to=", ".join(_addresses(args.get("to")))) + \
        (" · " + t("Cc: {cc}", cc=", ".join(_addresses(args.get("cc")))) if args.get("cc") else "") + \
        (" · " + t("Bcc: {bcc}", bcc=", ".join(_addresses(args.get("bcc")))) if args.get("bcc") else "") + \
        " · " + t("Subject: {subject}", subject=str(args.get("subject", ""))[:80]) + \
        (" · " + t("Includes a designed (HTML) version") if args.get("html") else "")


def card_extra(approval_id: str, args: dict[str, Any], sender: str = "") -> dict[str, Any]:
    """The card of a mail: which mailbox sends it (`sender`, first, when given), who gets it, the subject and the whole plain text (for a
    designed mail, the words of the designed version when the plain text is empty). A designed mail also gets where its preview is; the
    HTML itself never goes into the event, the apps fetch the sanitized preview from that route (api/approvals.py)."""
    to, cc, bcc = _addresses(args.get("to")), _addresses(args.get("cc")), _addresses(args.get("bcc"))
    html = str(args.get("html") or "")
    lines = ([{"label": t("From"), "value": sender}] if sender else []) + [{"label": t("To"), "value": ", ".join(to)}]
    also = [t("Cc: {cc}", cc=", ".join(cc))] if cc else []
    if bcc:
        also.append(t("Bcc: {bcc}", bcc=", ".join(bcc)))
    if also:
        lines.append({"label": t("Also to"), "value": " · ".join(also)})
    lines.append({"label": t("Subject"), "value": str(args.get("subject", ""))})
    text = str(args.get("body") or "").strip() or (mail_html.to_text(mail_html.clean(html)) if html else "")
    if html and text:
        lines.append({"label": t("Message"), "value": text, "full": True})
    extra: dict[str, Any] = {"lines": lines}
    preview = mail_html.preview(html) if html else None
    if preview is not None:
        extra["mail"] = {"designed": True, "preview": f"/api/approvals/{approval_id}/mail-preview",
                         "pictures": preview.pictures, "links": preview.links}
        flat = " ".join(text.split())   # the notification: the mail's words, cut, and where the design is
        snippet = flat[:200] + ("…" if len(flat) > 200 else "")
        extra["notice_body"] = "\n".join(part for part in (describe_text(args, sender), snippet, t("You can see the design in the Kelo app."))
                                         if part)[:400]
    return extra


def mail_tools(mail: Mail) -> list[Tool]:
    def _entry(name: str) -> dict[str, Any]:
        return next((m for m in mail.accounts() if m["name"] == name), {"name": name})

    def _identity(name: str) -> tuple[str, ...]:
        """What a send from this mailbox is pinned to (mailboxes.Mailboxes.identity); a plain IMAP object has no such method: its login."""
        if hasattr(mail, "identity"):
            return tuple(mail.identity(name))
        return ("imap", norm(name), "", norm(_entry(name).get("address")))

    def _shown(name: str) -> str:
        if hasattr(mail, "shown"):
            return str(mail.shown(name))
        m = _entry(name)
        return str(m.get("address") or m.get("label") or "")

    def _sender(args: dict[str, Any]) -> str:
        """The sending mailbox's address as the card shows it: the one the check before the card pinned. Without a pin (words said about a
        mail that was not checked yet) the named mailbox, or the only one, is named; "" when neither is known."""
        pin = pins.get(current_call.get())
        if pin is not None:
            return pin.shown
        name = str(args.get("account") or "").strip()
        try:
            boxes = mail.accounts() if hasattr(mail, "accounts") else []
            if not name and len(boxes) == 1:
                name = boxes[0]["name"]
            return _shown(name) if name else ""
        except (MailError, VaultError):
            return ""

    def _pin(args: dict[str, Any]) -> str | None:
        """Before the card: the sending mailbox is pinned for this tool call (the first pin is kept: an edit in the card does not move it).
        Refused, with the reason the model is told, when nothing can be shown as the sender."""
        name = str(args.get("account") or "")
        key = current_call.get()
        if not name or key in pins:
            return None
        shown = _shown(name)
        if not shown:
            return "this mailbox has nothing to show as the sender; nothing was sent"
        if len(pins) > 50:   # calls whose card never came back: bounded
            pins.clear()
        pins[key] = SenderPin.of(_identity(name), shown)
        return None

    def canonical(tool_name: str):
        """Before any card or permission check: a named account becomes the mailbox's canonical name ("outlook-2", whatever was typed: the
        name, the address, any case); a send with several mailboxes names one (asked, never guessed); a reply must come from the mailbox
        its message was listed from; a send pins its sending mailbox for the card. A refusal is returned as the text the model is told."""
        def check(args: dict[str, Any]) -> str | None:
            args.pop("sender_pin", None)   # a pin written by the model is never used: the server makes its own (below)
            if not hasattr(mail, "resolve"):   # a single mailbox object (tests, the plain IMAP case): nothing to canonicalise
                boxes = mail.accounts() if hasattr(mail, "accounts") else []
                if tool_name == "email_send" and not str(args.get("account") or "").strip() and len(boxes) == 1:
                    args["account"] = boxes[0]["name"]
                try:
                    return _pin(args) if tool_name == "email_send" else None
                except (MailError, VaultError) as e:
                    return str(e)
            account = str(args.get("account") or "").strip()
            try:
                if account:
                    args["account"] = mail.resolve(account)
                elif tool_name == "email_send":
                    boxes = mail.accounts()
                    if len(boxes) > 1:
                        if str(args.get("reply_to_uid") or "").strip():
                            return f"reply_to_uid belongs to one mailbox: pass the account it was listed from ({listed(boxes)}), then call email_send again"
                        return ("several mailboxes are connected and none was named: ask the user which one to send from (" + listed(boxes) +
                                "), then call email_send again with account")
                    if len(boxes) == 1:
                        args["account"] = boxes[0]["name"]
                uid = str(args.get("reply_to_uid") or "").strip()
                if tool_name == "email_send" and uid and not mail.knows(str(args.get("account") or ""), uid):
                    return (f"uid {uid} was not listed from {args.get('account') or 'that mailbox'}: a reply goes from the mailbox the message "
                            "came to; list that mailbox again")
                if tool_name == "email_send":
                    return _pin(args)
            except (MailError, VaultError) as e:
                return str(e)
            return None
        return check

    async def email_list(args: dict[str, Any]) -> str:
        query, unread = str(args.get("query") or ""), bool(args.get("unread"))
        try:
            got = await mail.look(str(args.get("account", "")), str(args.get("folder") or "INBOX"), query, int(args.get("limit") or 10),
                                  unread)
        except (MailError, NetGuardError, ValueError) as e:
            return Ours(f"error: {e}")
        rows = got["rows"]
        if not rows:
            others = [a["name"] + (f" ({a['address']})" if a.get("address") else "") for a in mail.accounts() if a["name"] != got.get("account")]
            return Ours(empty_report(got, query, unread, others))
        # senders and subjects are other people's words: the list is fenced as external data
        for m in rows:   # one label per message (data_trail.py): its uid is what `uses` and the owner's picks name
            line = f"{m['from']} {m['subject']}"
            note_item(str(m["uid"]), party=_address(str(m["from"])), title=str(m["subject"]), text=line)
        # a one-time code in a subject is held back: the model reads "[verification code #N]" (code_shelf.py); one judge request for all
        subjects = await SHELF.mask_many([(str(m["subject"]), str(m["from"]), str(m["subject"])) for m in rows], channel="mail")
        return "\n".join(f"- uid {m['uid']}{' (unread)' if m['unread'] else ''} · {m['date']} · from {m['from']} · {sub}"
                         for m, sub in zip(rows, subjects))

    async def read_one(account: str, uid: str, folder: str, room: int) -> str:
        try:
            m = await mail.read(account, uid, folder)
        except (MailError, NetGuardError) as e:
            return Ours(f"error: uid {uid}: {e}")
        # codes become "[verification code #N]" first: subject and body in one judge request
        subject, text = await SHELF.mask_many([(str(m["subject"]), str(m["from"]), str(m["subject"])), (m["text"], str(m["from"]), str(m["subject"]))],
                                              channel="mail", key=f"{account}|{folder}|{uid}")
        text = text[:room]
        cut = f"\n[Cut: showed the first {room:,} of {len(m['text']):,} characters of this message.]" if len(m["text"]) > room else ""
        files = f"\nAttachments: {', '.join(m['attachments'])}" if m["attachments"] else ""
        note_item(uid, party=_address(str(m["from"])), title=str(m["subject"]), text=f"{m['subject']}\n{m['text']}")
        # the whole message (headers too) is the sender's: marked as external data; the cut note is ours, outside
        return data(f"From: {m['from']}\nTo: {m['to']}\n{('Cc: ' + m['cc'] + chr(10)) if m['cc'] else ''}Date: {m['date']}\n"
                    f"Subject: {subject}{files}\n\n{text}") + cut

    async def email_read(args: dict[str, Any]) -> str:
        account, folder = str(args.get("account", "")), str(args.get("folder") or "INBOX")
        uids = args.get("uids") if isinstance(args.get("uids"), list) else []
        uids = [str(u).strip() for u in uids if str(u).strip()][:READ_MAX] or [str(args.get("uid", ""))]
        if len(uids) == 1:
            return await read_one(account, uids[0], folder, 12_000)
        # several at once: one step instead of one per message, each message a little shorter
        room = max(2_000, 24_000 // len(uids))
        parts = []
        for uid in uids:
            got = await read_one(account, uid, folder, room)
            parts.append(got if isinstance(got, Ours) else f"--- message uid {uid} ---\n{got}")
        if all(isinstance(p, Ours) for p in parts):
            return Ours("\n".join(parts))
        return "\n\n".join(parts)

    def _moved(args: dict[str, Any]) -> str | None:
        """The check right before the send: the pinned mailbox is still the account behind the name (kind, item and address; the Microsoft
        id too, when the pin had one: a legacy pin without an id still decides by the rest). Nothing else is ever sent instead."""
        pin = pins.pop(current_call.get(), None)
        account = str(args.get("account") or "")
        if not isinstance(pin, SenderPin) or not account:
            return SENDER_NO_PIN
        try:
            now = _identity(account)
        except (MailError, VaultError):
            return SENDER_MOVED.format(account=account, shown=pin.shown)
        kind, item, pid, addr = (str(pin).split(SEP) + ["", "", "", ""])[:4]
        if (kind, item, addr) != (now[0], now[1], now[3]) or (pid and pid != now[2]):
            return SENDER_MOVED.format(account=account, shown=pin.shown)
        return None

    async def email_send(args: dict[str, Any]) -> str:
        moved = _moved(args)
        if moved:
            raise ToolStopped(moved)   # the call ends as an error result: nothing was sent
        to, cc, bcc = args.get("to") or [], args.get("cc") or [], args.get("bcc") or []
        to, cc, bcc = ([x] if isinstance(x, str) else x for x in (to, cc, bcc))
        try:
            return await mail.send(str(args.get("account", "")), [str(x) for x in to], str(args.get("subject", "")), str(args.get("body", "")),
                                   [str(x) for x in cc], str(args.get("reply_to_uid") or ""), str(args.get("folder") or "INBOX"),
                                   bcc=[str(x) for x in bcc], html=str(args.get("html") or ""))
        except (MailError, NetGuardError) as e:
            return f"error: {e}"

    def selection(args: dict[str, Any]) -> Selection:
        return Selection.of(str(args.get("folder") or "INBOX"), args.get("uids") or ([args["uid"]] if args.get("uid") else []),
                            str(args.get("query") or ""), bool(args.get("unread")), bool(args.get("all")))

    trash_batches: dict[str, dict[str, Any]] = {}   # tool call id -> the batch its trash card showed
    pins: dict[str, SenderPin] = {}                 # tool call id -> the sending mailbox its card showed (never in the call's arguments)

    async def update_hold(args: dict[str, Any]) -> str | None:
        """Before a trash card: find the batch once (count, a few subjects). Nothing matched or a refusal: said without a card."""
        if _action(args) != "trash":
            return None
        try:
            plan = await mail.plan(str(args.get("account", "")), "trash", selection(args))
        except (MailError, NetGuardError, VaultError, ValueError) as e:
            return f"error: {e}"
        if not plan["uids"]:
            return f"No messages matched in the mailbox {plan.get('account') or ''}, folder {plan['folder']}; nothing was moved to the trash."
        if not str(args.get("account") or "").strip():
            args["account"] = plan["account"].removeprefix("mail-")   # so a task's permission for this mailbox can be checked
        if len(trash_batches) > 50:
            trash_batches.clear()
        trash_batches[current_call.get()] = plan
        return None

    async def update_describe(args: dict[str, Any]) -> str:
        plan = trash_batches.get(current_call.get())
        folder = str(args.get("folder") or "INBOX")
        if plan is None:   # not held (another action, or no batch found yet): the action's own words, no count
            line = t(MAIL_WORDS.get(_action(args), MAIL_WORDS["trash"]), folder=folder)
        else:
            n = len(plan["uids"])
            line = t(TRASH_ONE, folder=plan["folder"]) if n == 1 else t(TRASH_MANY, count=f"{n:,}", folder=plan["folder"])
            if plan["subjects"]:
                line += ": " + " · ".join(plan["subjects"])
        if args.get("query"):
            line += " · " + t(TRASH_SEARCH, query=str(args["query"])[:80])
        if args.get("unread"):
            line += " · " + t(TRASH_UNREAD)
        return line

    def update_declined(args: dict[str, Any]) -> str:
        trash_batches.pop(current_call.get(), None)
        return "The user declined moving these messages to the trash. Nothing was moved; do not retry it, ask what they would like instead."

    async def email_update(args: dict[str, Any]) -> str:
        action = _action(args)
        if action not in ACTIONS:
            return f"error: action must be one of {', '.join(ACTIONS)}"
        plan = trash_batches.pop(current_call.get(), None) if action == "trash" else None
        try:
            got = await mail.update(str(args.get("account", "")), action, selection(args), str(args.get("to") or ""),
                                    plan["uids"] if plan else None)
        except (MailError, NetGuardError, VaultError, ValueError) as e:
            return f"error: {e}"
        return update_report(action, got)

    async def describe(args: dict[str, Any]) -> str:
        return describe_text(args, _sender(args))

    account = {"type": "string", "description": "which connected mailbox when there are several: its name or address (e.g. gmail, outlook-2)"}
    return [
        Tool("email_list", "List messages in one of the user's connected mailboxes, newest first.",
             {"type": "object", "properties": {"account": account, "folder": {"type": "string"},
                                               "query": {"type": "string", "description": "the mailbox's own search syntax if it has one, else words"},
                                               "limit": {"type": "integer"}, "unread": {"type": "boolean"}}},
             email_list, read_only=True, untrusted=True, source="email", trail="mail", fetches=True, validate=canonical("email_list")),
        Tool("email_read", "Read messages by their uid from email_list (not marked as read). To read several, pass them all in uids "
             "in one call instead of one call each. One-time codes in a message appear as '[verification code #N]': you never see the code; "
             "a browser sign-in uses it with find_login_code code_ref N.",
             {"type": "object", "properties": {"account": account, "uid": {"type": "string"},
                                               "uids": {"type": "array", "items": {"type": "string"}, "maxItems": READ_MAX,
                                                        "description": f"several uids at once (up to {READ_MAX})"},
                                               "folder": {"type": "string"}}},
             email_read, read_only=True, untrusted=True, source="email", trail="mail", fetches=True, validate=canonical("email_read")),
        Tool("email_send", "Send an email from the user's connected mailbox; the user approves each one. For a styled mail, also pass html.",
             {"type": "object", "properties": {"account": account, "to": {"type": "array", "items": {"type": "string"}},
                                               "cc": {"type": "array", "items": {"type": "string"}},
                                               "bcc": {"type": "array", "items": {"type": "string"}}, "subject": {"type": "string"},
                                               "body": {"type": "string", "description": "the whole message, plain text (always, also with html)"},
                                               "html": {"type": "string", "description": "optional designed version of the same mail: simple "
                                                        "table-based HTML with inline CSS (no <style> block, no scripts, no forms); "
                                                        "scripts, forms and remote images are removed"},
                                               "reply_to_uid": {"type": "string", "description": "answer this message in its thread"},
                                               "uses": USES_PARAM},
              "required": ["to", "subject", "body"]},
             email_send, requires_approval=True, describe=describe, validate=canonical("email_send"),
             approval_extra=lambda aid, a: card_extra(aid, a, sender=_sender(a))),
        Tool("email_update", "Change messages in the user's connected mailbox: mark read or unread, flag (star) or unflag, archive, "
             "move to a folder or label, or move to the trash (restorable; the user approves that once per batch). Pick them by uids "
             "from email_list, or by a search like email_list's (folder, query, unread): a search covers every match, thousands too.",
             {"type": "object", "properties": {"account": account,
                                               "action": {"type": "string", "enum": list(ACTIONS)},
                                               "uids": {"type": "array", "items": {"type": "string"}, "description": "uids from email_list"},
                                               "folder": {"type": "string", "description": "where the messages are (default INBOX)"},
                                               "query": {"type": "string", "description": "same as email_list's query"},
                                               "unread": {"type": "boolean", "description": "only unread messages"},
                                               "all": {"type": "boolean", "description": "every message in the folder"},
                                               "to": {"type": "string", "description": "for move: the folder or label"}},
              "required": ["action"]},
             email_update, requires_approval=True, auto_approve=lambda a: _action(a) != "trash", hold=update_hold,
             describe=update_describe, declined=update_declined, validate=canonical("email_update")),
    ]

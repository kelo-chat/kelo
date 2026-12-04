"""The Outlook mailboxes (Outlook.com, Hotmail, Live, Microsoft 365) through Microsoft Graph, with the Outlook connector's sign-in: one
Graph mailbox per connected Microsoft account, named by microsoft_accounts ("outlook", "outlook-2", ...). Each account has its own vault
item, its own token, its own message numbers and its own permission choice (microsoft_accounts.py).

It is one more mailbox behind mailboxes.Mailboxes, in the same shape as an IMAP one (mail.Mail), so the chat's email tools, the morning
briefing and the heads-ups read it like any other:
  list     GET  /v1.0/me/mailFolders/{folder}/messages   (unread: isRead eq false; skip_bulk: Outlook's own "Other" inbox left out with
                                                         inferenceClassification eq 'focused', and list/bulk headers: mail.is_bulk)
  read     GET  /v1.0/me/messages/{id}                   (the text body: Prefer outlook.body-content-type="text"; attachment names)
  update   PATCH /v1.0/me/messages/{id} isRead / flag; POST /v1.0/me/messages/{id}/move to "archive", "deleteditems" or a folder,
           20 at a time through /v1.0/$batch. Nothing is ever deleted for good: "trash" moves to Deleted Items.
  send     POST /v1.0/me/sendMail, or /v1.0/me/messages/{id}/reply for an answer in its thread
  arrivals what was received after a cursor time (proactive.py): inbox / Other inbox / Junk Email, every page
  recent   the newest inbox messages of the last minutes with their text and sender headers (a sign-in code: tools/login_code.py)
Graph names a message by a long id; the tools speak in short numbers like IMAP's uids, so each id gets a number (UidMap, kept in the
store, the newest MAX_UIDS per mailbox). The numbers are shared out across the Outlook accounts, so a number means one message only.

The permission the owner chose when connecting decides what works: "Mail, calendar and contacts" (Mail.ReadWrite, Mail.Send) reads,
changes and sends; "Read only" (Mail.Read) only reads, and a change or a send says to connect Outlook again with the wider choice.
"""

from __future__ import annotations

import logging
import asyncio
import base64
import email
import email.policy
import json
import mimetypes
import re
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode as _urlencode, urlsplit

from . import mail_html
from .mail import MailError, Selection, _sender_headers, is_bulk
from .mcp_oauth import open_token
from .microsoft_accounts import FIRST_ITEM, FIRST_NAME, HOST, MicrosoftAccounts, MsAccount, fill_identity, is_name
from .netguard import NetGuardError, fetch
from .store import Store
from .vault import VaultError, use_credential

def urlencode(q: dict[str, str]) -> str:
    return _urlencode(q, quote_via=quote)   # spaces as %20: Graph reads a "+" in $filter / $search as a plus


ITEM = FIRST_ITEM      # the first account's vault item (the others: microsoft_accounts.item_of)
ACCOUNT = FIRST_NAME   # the first account's mailbox name
API = f"https://{HOST}/v1.0"
# Graph's own documented numbers for a file on a draft: below 3 MB it goes inline in the attachment call; a larger one through an upload
# session, in pieces that are a multiple of 320 KiB (the documented chunk step: 10 x 320 KiB). The session's address must be a Microsoft host.
log = logging.getLogger(__name__)
INLINE_ATTACHMENT_LIMIT = 3 * 1024 * 1024
ATTACHMENT_LIMIT = 150 * 1024 * 1024   # one file on a message through an upload session (documented by Microsoft)
UPLOAD_CHUNK = 10 * 320 * 1024
UPLOAD_HOSTS = (".microsoft.com", ".office.com", ".office365.com", ".outlook.com", ".live.com", ".sharepoint.com")
MAX_UIDS = 3000
MAX_MATCHES = 5000          # messages one change may cover (a search over a whole folder)
BATCH = 20                  # Graph's limit of requests in one $batch
WELL_KNOWN = {"inbox": "inbox", "archive": "archive", "deleted items": "deleteditems", "deleteditems": "deleteditems", "trash": "deleteditems",
              "drafts": "drafts", "sent items": "sentitems", "sent": "sentitems", "sentitems": "sentitems", "junk email": "junkemail",
              "junk": "junkemail", "junkemail": "junkemail", "spam": "junkemail", "outbox": "outbox"}
READ_ONLY = ("Outlook was connected with \"Read only\", so mail can be read but not changed or sent. Ask the user to connect Outlook again "
             "in the Connectors tab and choose \"Mail, calendar and contacts\".")
ARRIVAL_PAGE = 50           # messages per request when reading what arrived since the last look
ARRIVAL_MARGIN = 120        # seconds the next look starts before this one did
SELECT = "id,subject,from,receivedDateTime,isRead,inferenceClassification,internetMessageHeaders"


class UidMap:
    """Short numbers for Graph's long message ids, per mailbox, kept in the store (the newest MAX_UIDS). With `shared` (the name of a
    counter meta), a new number is one above every number any Outlook account has handed out, so the same number never names messages of
    two accounts: a number given with the wrong account points at nothing."""

    def __init__(self, store: Store, account: str, shared: str = ""):
        self.store, self.key, self.shared = store, f"mail-uids:{account}", shared

    def _load(self) -> dict[str, Any]:
        try:
            v = json.loads(self.store.meta(self.key) or "{}")
        except ValueError:
            v = {}
        return v if isinstance(v, dict) and isinstance(v.get("ids"), dict) else {"n": 0, "ids": {}}

    def _base(self, data: dict[str, Any]) -> int:
        """The number the next new ids go after: this mailbox's own counter, or with `shared` the highest any Outlook account handed out
        (every counter is read once per call, not once per new id)."""
        seen = [int(data.get("n") or 0)]
        if self.shared:
            seen.append(int(self.store.meta(self.shared) or 0))
            for name, raw in self.store.meta_prefix("mail-uids:").items():   # every other Outlook account's counter
                if is_name(name):
                    try:
                        seen.append(int(json.loads(raw).get("n") or 0))
                    except (ValueError, AttributeError):
                        continue
        return max(seen)

    def numbers(self, ids: list[str]) -> list[str]:
        data = self._load()
        rev = {v: k for k, v in data["ids"].items()}
        fresh = [i for i in dict.fromkeys(ids) if i not in rev]
        if fresh:   # the whole batch is numbered in one pass: base+1, base+2, ... in the order the ids came
            n = self._base(data)
            for i in fresh:
                n += 1
                rev[i] = str(n)
                data["ids"][str(n)] = i
            data["n"] = n
            if self.shared:
                self.store.set_meta(self.shared, str(n))
        out = [rev[i] for i in ids]
        if len(data["ids"]) > MAX_UIDS:
            keep = sorted(data["ids"], key=int)[-MAX_UIDS:]
            data["ids"] = {k: data["ids"][k] for k in keep}
        self.store.set_meta(self.key, json.dumps(data))
        return out

    def ids(self, numbers: list[str] | tuple[str, ...]) -> list[str]:
        known = self._load()["ids"]
        missing = [n for n in numbers if n not in known]
        if missing:
            raise MailError(f"uid {missing[0]} is not one email_list gave for this mailbox; list the messages again")
        return [known[n] for n in numbers]

    def knows(self, number: str) -> bool:
        """Whether this mailbox's listing gave that number (no network)."""
        return str(number) in self._load()["ids"]


def _iso(v: Any) -> float:
    try:
        return datetime.fromisoformat(str(v or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _who(r: Any) -> str:
    e = (r or {}).get("emailAddress") or {}
    name, addr = str(e.get("name") or ""), str(e.get("address") or "")
    return f"{name} <{addr}>" if name and addr and name != addr else addr or name


def _headers(row: dict[str, Any]) -> email.message.Message:
    msg = email.message.Message()
    for h in row.get("internetMessageHeaders") or []:
        if isinstance(h, dict) and h.get("name"):
            try:
                msg[str(h["name"])] = str(h.get("value") or "")
            except Exception:  # noqa: BLE001 - a header that can not be kept is left out
                continue
    return msg


def _shown(a: MsAccount) -> str:
    return f"{a.name} ({a.address})" if a.address else a.name


class GraphMail:
    def __init__(self, store: Store, *, fetcher: Callable[..., Any] = fetch):
        self.store, self.fetcher = store, fetcher
        self.accts = MicrosoftAccounts(store)

    def knows(self, account: str, uid: str) -> bool:
        """Whether the listing of this Outlook account gave the number `uid` (no network)."""
        return self._uids(self._account(account)).knows(uid)

    def _uids(self, a: MsAccount) -> UidMap:
        return UidMap(self.store, a.name, shared=f"mail-uids-next:{FIRST_NAME}")

    # ---- the accounts
    def connected(self) -> bool:
        return bool(self.accts.all())

    def read_only(self, a: MsAccount) -> bool:
        return self.accts.scope(a.item) == "read"

    def accounts(self) -> list[dict[str, Any]]:
        return [{"name": a.name, "provider": "outlook", "label": f"Outlook · {a.address}" if a.address else "Outlook", "address": a.address}
                for a in self.accts.all()]

    def _account(self, account: str) -> MsAccount:
        """The account a tool named: "" when there is exactly one; else its name, item or address."""
        mine = self.accts.all()
        if not mine:
            raise MailError("Outlook is not connected; ask the user to connect it in the Connectors tab")
        want = (account or "").strip()
        if not want:
            if len(mine) == 1:
                return mine[0]
            raise MailError("several Outlook accounts are connected; say which with account: " + ", ".join(_shown(a) for a in mine))
        a = self.accts.find(want)
        if a is None:
            raise MailError(f"no connected Outlook account is called {want!r}; connected: " + ", ".join(_shown(x) for x in mine))
        return a

    # ---- one request
    async def _call(self, a: MsAccount, method: str, url: str, tool: str, detail: str, body: Any = None,
                    headers: dict[str, str] | None = None) -> tuple[int, Any]:
        who = f"Outlook ({a.address})" if a.address else "Outlook"
        try:
            cred = await open_token(self.store, use_credential(self.store, a.item, tool=tool, kind="api", detail=detail), self.fetcher)
            reply = await self.fetcher(method, url if url.startswith("https://") else API + url, allowed_hosts=[HOST],
                                       headers={"Authorization": f"Bearer {cred['secret']}", "Accept": "application/json",
                                                **({"Content-Type": "application/json"} if body is not None else {}), **(headers or {})},
                                       content=json.dumps(body).encode() if body is not None else None)
            if reply.status == 200 and not a.id:   # connected before ids were kept: its id is asked once, with this token
                await fill_identity(self.store, a.item, self.fetcher, cred["secret"])
        except VaultError as e:
            raise MailError(str(e)) from None
        except NetGuardError as e:
            raise MailError(f"{who} could not be reached ({str(e)[:120]}); nothing was repeated") from None
        try:
            data = json.loads(reply.body) if reply.body else {}
        except ValueError:
            data = {}
        if reply.status in (401,):
            raise MailError(f"{who} refused the sign-in; ask the user to connect Outlook again in the Connectors tab")
        if reply.status == 403:
            raise MailError(READ_ONLY if self.read_only(a) else f"{who} did not allow this (HTTP 403); ask the user to connect Outlook again")
        return reply.status, data

    async def _folder(self, a: MsAccount, name: str, tool: str) -> tuple[str, str]:
        """(the folder's id or well-known name for a URL, its readable name)."""
        n = (name or "INBOX").strip()
        known = WELL_KNOWN.get(n.casefold())
        if known:
            return known, n
        st, data = await self._call(a, "GET", "/me/mailFolders?" + urlencode({"$filter": f"displayName eq '{n.replace(chr(39), chr(39) * 2)}'",
                                                                              "$top": "1", "$select": "id,displayName"}), tool, f"folder {n}")
        rows = data.get("value") if isinstance(data, dict) else None
        if st != 200 or not rows:
            raise MailError(f"there is no folder {n!r} in Outlook (none is created)")
        return str(rows[0]["id"]), str(rows[0].get("displayName") or n)

    def _query(self, query: str, unread: bool, skip_bulk: bool, top: int, select: str = SELECT) -> dict[str, str]:
        q: dict[str, str] = {"$top": str(top), "$select": select}
        if query:   # Graph's search (KQL); it can not be combined with $filter or $orderby, so "unread" goes into it
            q["$search"] = '"' + (query + (" isread:false" if unread else "")).replace('"', "") + '"'
            return q
        cond = ["receivedDateTime ge 1900-01-01T00:00:00Z"]   # $orderby needs its property first in $filter
        if unread:
            cond.append("isRead eq false")
        if skip_bulk:
            cond.append("inferenceClassification eq 'focused'")
        q["$filter"] = " and ".join(cond)
        q["$orderby"] = "receivedDateTime desc"
        return q

    def _row(self, r: dict[str, Any], uid: str) -> dict[str, Any]:
        return {"uid": uid, "from": _who(r.get("from")), "subject": str(r.get("subject") or ""), "date": str(r.get("receivedDateTime") or ""),
                "unread": not r.get("isRead", True),
                "bulk": str(r.get("inferenceClassification") or "").lower() == "other" or is_bulk(_headers(r))}

    # ---- reading
    async def list(self, account: str = "", folder: str = "INBOX", query: str = "", limit: int = 10, unread: bool = False,
                   skip_bulk: bool = False) -> list[dict[str, Any]]:
        rows, _fid, _fname = await self._list_rows(self._account(account), folder, query, limit, unread, skip_bulk)
        return rows

    async def _list_rows(self, a: MsAccount, folder: str, query: str, limit: int, unread: bool, skip_bulk: bool) -> tuple[list[dict[str, Any]], str, str]:
        """The rows of list() and the folder's id and readable name (for look())."""
        limit = max(1, min(int(limit or 10), 30))
        fid, fname = await self._folder(a, folder, "email_list")
        want = limit
        top = min(30, limit * 3) if skip_bulk else limit
        st, data = await self._call(a, "GET", f"/me/mailFolders/{quote(fid)}/messages?" + urlencode(self._query(query, unread, skip_bulk, top)),
                                    "email_list", f"{fname} {query}".strip())
        if st != 200:
            raise MailError(f"Outlook answered HTTP {st} for the message list")
        rows = [r for r in data.get("value") or [] if isinstance(r, dict) and r.get("id")]
        nums = self._uids(a).numbers([str(r["id"]) for r in rows])
        out = [self._row(r, n) for r, n in zip(rows, nums)]
        return ([m for m in out if not m["bulk"]][:want] if skip_bulk else out), fid, fname

    async def _folder_size(self, a: MsAccount, fid: str, fname: str) -> tuple[int | None, str]:
        """The folder's message count and display name (one request; None when Graph does not give a count)."""
        try:
            st, data = await self._call(a, "GET", f"/me/mailFolders/{quote(fid)}?" + urlencode({"$select": "displayName,totalItemCount"}),
                                        "email_list", f"{fname} (count)")
        except Exception:  # noqa: BLE001 - the count is extra: any failure leaves it unknown, never the empty listing
            return None, fname
        if st != 200 or not isinstance(data, dict) or not isinstance(data.get("totalItemCount"), int):
            return None, fname
        return int(data["totalItemCount"]), str(data.get("displayName") or fname)

    async def look(self, account: str = "", folder: str = "INBOX", query: str = "", limit: int = 10, unread: bool = False,
                   offset: int = 0) -> dict[str, Any]:
        """list() and where it looked. The folder's count is asked only when nothing came back (a list with mail costs no extra request)."""
        if offset:
            raise MailError("paging by offset is not supported for Outlook mailboxes yet: narrow the search instead")
        a = self._account(account)
        rows, fid, fname = await self._list_rows(a, folder, query, limit, unread, False)
        total = None
        if not rows:
            total, fname = await self._folder_size(a, fid, fname)
        return {"rows": rows, "folder": fname, "total": total, "account": a.name, "address": a.address}

    # ---- what arrived since the last look (proactive.py)
    @staticmethod
    def cursor_at(ts: float) -> dict[str, Any]:
        """A cursor at a moment: arrivals() then reads what was received after it."""
        return {"t": datetime.fromtimestamp(float(ts), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}

    async def arrivals(self, account: str, cursor: dict[str, Any] | None, kind: str = "inbox") -> dict[str, Any] | None:
        """{"rows": [...oldest first], "cursor": {"t": ISO time}} of what was received after the cursor, paged through Graph's $skip, every
        page of it. kind "inbox": unread, Outlook's Focused inbox, no bulk headers; "promo": the Other inbox, unread; "junk": Junk Email,
        read or not. No cursor (first time): nothing, and a cursor at now. The cursor is the time this look started minus a safety margin
        (mail Graph shows a little late); the margin's overlap is left to the ledger. Raises MailError when Outlook can not be read."""
        a = self._account(account)
        start = datetime.now(timezone.utc)
        fresh = {"t": (start - timedelta(seconds=ARRIVAL_MARGIN)).strftime("%Y-%m-%dT%H:%M:%SZ")}
        if cursor is None or not str(cursor.get("t") or ""):
            return {"rows": [], "cursor": fresh}
        folder = "junkemail" if kind == "junk" else "inbox"
        cond = [f"receivedDateTime gt {cursor['t']}"]
        if kind not in ("junk", "all"):
            cond.append("isRead eq false")
            cond.append("inferenceClassification eq '%s'" % ("other" if kind == "promo" else "focused"))
        rows: list[dict[str, Any]] = []
        skip = 0
        while True:
            st, data = await self._call(a, "GET", f"/me/mailFolders/{folder}/messages?" + urlencode({
                "$filter": " and ".join(cond), "$orderby": "receivedDateTime asc", "$top": str(ARRIVAL_PAGE), "$skip": str(skip),
                "$select": SELECT + ",bodyPreview"}), "proactive", f"new mail ({kind})")
            if st != 200:
                raise MailError(f"Outlook answered HTTP {st} for the new messages")
            page = [r for r in data.get("value") or [] if isinstance(r, dict) and r.get("id")]
            rows += page
            if len(page) < ARRIVAL_PAGE:
                break
            skip += ARRIVAL_PAGE
        nums = self._uids(a).numbers([str(r["id"]) for r in rows])
        out = []
        for r, n in zip(rows, nums):
            row = self._row(r, n)
            if kind == "inbox" and row["bulk"]:
                continue
            out.append({**row, "arrived": _iso(r.get("receivedDateTime")), "snippet": " ".join(str(r.get("bodyPreview") or "").split())[:300]})
        return {"rows": out, "cursor": fresh}

    async def read(self, account: str, uid: str, folder: str = "INBOX") -> dict[str, Any]:
        if not re.fullmatch(r"\d{1,12}", uid or ""):
            raise MailError("uid must be the number email_list gave")
        a = self._account(account)
        mid = self._uids(a).ids([uid])[0]
        st, r = await self._call(a, "GET", f"/me/messages/{quote(mid)}?" + urlencode(
            {"$select": "subject,from,toRecipients,ccRecipients,receivedDateTime,body,internetMessageId,hasAttachments,conversationId"}),
            "email_read", f"{folder} {uid}", headers={"Prefer": 'outlook.body-content-type="text"'})
        if st != 200:
            raise MailError(f"no message with uid {uid} in Outlook (HTTP {st})")
        body = r.get("body") or {}
        text = str(body.get("content") or "")
        if str(body.get("contentType") or "").lower() == "html":
            text = unescape(re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(script|style).*?</\1>", " ", text)))
        files: list[str] = []
        if r.get("hasAttachments"):
            st2, att = await self._call(a, "GET", f"/me/messages/{quote(mid)}/attachments?$select=name", "email_read", f"attachments {uid}")
            files = [str(x.get("name")) for x in (att.get("value") or []) if st2 == 200 and isinstance(x, dict) and x.get("name")]
        return {"uid": uid, "from": _who(r.get("from")), "to": ", ".join(_who(x) for x in r.get("toRecipients") or []),
                "cc": ", ".join(_who(x) for x in r.get("ccRecipients") or []), "subject": str(r.get("subject") or ""),
                "date": str(r.get("receivedDateTime") or ""), "message_id": str(r.get("internetMessageId") or ""), "references": "",
                "text": re.sub(r"\n{3,}", "\n\n", text).strip(), "attachments": files}

    async def recent(self, minutes: float = 15, limit: int = 12, tool: str = "find_login_code") -> list[dict[str, Any]]:
        """The newest inbox messages of the last minutes, of every connected Outlook account (each message names its own account). An
        account that can not be read is left out; the others still count."""
        out: list[dict[str, Any]] = []
        for a in self.accts.all():
            try:
                out += await self._recent_of(a, minutes, limit, tool)
            except MailError:
                continue
        return sorted(out, key=lambda m: -(m.get("arrived") or m.get("at") or 0))   # newest first across the accounts, as Mailboxes.recent

    async def _recent_of(self, a: MsAccount, minutes: float, limit: int, tool: str) -> list[dict[str, Any]]:
        since = datetime.now(timezone.utc) - timedelta(minutes=minutes)
        st, data = await self._call(a, "GET", "/me/mailFolders/inbox/messages?" + urlencode({
            "$filter": f"receivedDateTime ge {since.strftime('%Y-%m-%dT%H:%M:%SZ')}", "$orderby": "receivedDateTime desc",
            "$top": str(max(1, min(limit, 30))), "$select": "subject,from,receivedDateTime,body,internetMessageHeaders"}),
            tool, f"messages of the last {int(minutes)} minutes", headers={"Prefer": 'outlook.body-content-type="text"'})
        if st != 200:
            return []
        out = []
        for r in data.get("value") or []:
            try:
                at = datetime.fromisoformat(str(r.get("receivedDateTime") or "").replace("Z", "+00:00")).timestamp()
            except ValueError:
                at = 0.0
            out.append({"from": _who(r.get("from")), "subject": str(r.get("subject") or ""), "at": at, "arrived": at,
                        "text": str((r.get("body") or {}).get("content") or ""), **_sender_headers(_headers(r)), "account": a.name})
        return out

    # ---- changing messages
    async def _matches(self, a: MsAccount, sel: Selection, tool: str) -> tuple[list[tuple[str, str, str]], str]:
        """[(number, Graph id, subject)] of the chosen messages, and the folder's name."""
        fid, fname = await self._folder(a, sel.folder, tool)
        if sel.uids:
            return [(n, i, "") for n, i in zip(sel.uids, self._uids(a).ids(list(sel.uids)))], fname
        url = f"/me/mailFolders/{quote(fid)}/messages?" + urlencode(self._query(sel.query, sel.unread, False, 100, "id,subject"))
        found: list[dict[str, Any]] = []
        while url and len(found) < MAX_MATCHES:
            st, data = await self._call(a, "GET", url, tool, f"{fname} {sel.query}".strip())
            if st != 200:
                raise MailError(f"Outlook answered HTTP {st} for the search")
            found += [r for r in data.get("value") or [] if isinstance(r, dict) and r.get("id")]
            nxt = str(data.get("@odata.nextLink") or "")
            url = nxt if nxt.startswith(API + "/") else ""
        found = found[:MAX_MATCHES]
        nums = self._uids(a).numbers([str(r["id"]) for r in found])
        return [(n, str(r["id"]), str(r.get("subject") or "")) for n, r in zip(nums, found)], fname

    async def _dest(self, a: MsAccount, action: str, to: str, tool: str) -> tuple[str, str]:
        if action == "archive":
            return "archive", "Archive"
        if action == "trash":
            return "deleteditems", "Deleted Items"
        if action == "move":
            if not to.strip():
                raise MailError("say which folder to move them to")
            return await self._folder(a, to, tool)
        return "", ""

    async def plan(self, account: str, action: str, sel: Selection, to: str = "") -> dict[str, Any]:
        a = self._account(account)
        if self.read_only(a):
            raise MailError(READ_ONLY)
        todo, fname = await self._matches(a, sel, "email_update")
        _dest_id, dest = await self._dest(a, action, to, "email_update")
        subjects = [" ".join(s.split())[:60] for _, _, s in todo if s][:5] if len(todo) <= 5 else []
        return {"uids": [int(n) for n, _, _ in todo], "folder": fname, "dest": dest, "subjects": subjects, "account": a.name}

    async def update(self, account: str, action: str, sel: Selection, to: str = "", approved: list[int] | None = None) -> dict[str, Any]:
        a = self._account(account)
        if self.read_only(a):
            raise MailError(READ_ONLY)
        todo, fname = await self._matches(a, sel, "email_update")
        if approved is not None:   # the trash card showed these: never more than the user saw
            keep = {str(x) for x in approved}
            todo = [x for x in todo if x[0] in keep]
        dest_id, dest = await self._dest(a, action, to, "email_update")
        patch = {"read": {"isRead": True}, "unread": {"isRead": False}, "flag": {"flag": {"flagStatus": "flagged"}},
                 "unflag": {"flag": {"flagStatus": "notFlagged"}}}.get(action)
        if patch is None and not dest_id:
            raise MailError(f"unknown action {action!r}")
        done, stopped = 0, ""
        for i in range(0, len(todo), BATCH):
            part = todo[i:i + BATCH]
            reqs = [{"id": str(k), "method": "PATCH" if patch else "POST",
                     "url": f"/me/messages/{quote(mid)}" + ("" if patch else "/move"), "headers": {"Content-Type": "application/json"},
                     "body": patch if patch else {"destinationId": dest_id}} for k, (_, mid, _) in enumerate(part)]
            st, data = await self._call(a, "POST", f"{API}/$batch", "email_update", f"{action} {len(part)} message(s)", body={"requests": reqs})
            if st != 200:
                stopped = f"HTTP {st}"
                break
            answers = [r for r in data.get("responses") or [] if isinstance(r, dict)]
            ok = sum(1 for r in answers if 200 <= int(r.get("status") or 0) < 300)
            done += ok
            if ok < len(part):
                bad = next((r for r in answers if not 200 <= int(r.get("status") or 0) < 300), {})
                if int(bad.get("status") or 0) == 403:
                    raise MailError(READ_ONLY if self.read_only(a) else "Outlook did not allow this change (HTTP 403)")
                stopped = str(((bad.get("body") or {}).get("error") or {}).get("message") or f"HTTP {bad.get('status')}")[:160]
                break
        if done:
            self.store.add_vault_log(a.item, "used", f"{action}: {done} message(s)")
        return {"done": done, "total": len(todo), "already": 0, "folder": fname, "dest": dest, "gmail": False, "labels_only": False,
                "stopped": stopped}

    # ---- sending
    async def send(self, account: str, to: list[str], subject: str, body: str, cc: list[str] | None = None, reply_to_uid: str = "",
                   folder: str = "INBOX", reply_to: str = "", bcc: list[str] | None = None, html: str = "",
                   attachments: list[Any] | None = None) -> str:
        """`attachments`: paths of files to attach; the bytes are read here, at send time. With files the mail is a draft that gets each
        file (a small one inline, a larger one through an upload session: Graph's own documented limits) and is then sent.
        `html`: the designed version (mail_html.clean). Graph holds one body per message, so the HTML replaces the plain text
        (contentType HTML); a reply with HTML is a draft reply that is given that body and then sent."""
        a = self._account(account)
        if self.read_only(a):
            raise MailError(READ_ONLY)
        people = [x.strip() for x in [*to, *(cc or []), *(bcc or [])] if x.strip()]
        if not to or not all(re.fullmatch(r"[^@\s,<>]+@[^@\s,<>]+\.[^@\s,<>]+", x) for x in people):
            raise MailError("every recipient must be a plain email address")
        designed = mail_html.clean(html) if html.strip() else ""
        if html.strip() and not designed:
            raise MailError("the designed (HTML) version has nothing left to send once its unsafe parts are removed")
        content = {"contentType": "HTML", "content": designed} if designed else {"contentType": "Text", "content": body}
        msg: dict[str, Any] = {"toRecipients": [{"emailAddress": {"address": x}} for x in to],
                               "ccRecipients": [{"emailAddress": {"address": x}} for x in cc or []],
                               "bccRecipients": [{"emailAddress": {"address": x}} for x in bcc or []]}
        if reply_to and re.fullmatch(r"[^@\s,<>]+@[^@\s,<>]+\.[^@\s,<>]+", reply_to):
            msg["replyTo"] = [{"emailAddress": {"address": reply_to}}]
        if attachments:   # a draft, its files, then the send
            return await self._send_with_files(a, msg, content, subject, body, list(attachments), reply_to_uid, people)
        if reply_to_uid:
            mid = quote(self._uids(a).ids([reply_to_uid])[0])
            if designed:
                st, draft = await self._call(a, "POST", f"/me/messages/{mid}/createReply", "email_send", f"reply to {len(people)} recipient(s)")
                did = quote(str((draft or {}).get("id") or "")) if isinstance(draft, dict) else ""
                if st not in (200, 201) or not did:
                    raise MailError(f"Outlook did not start the reply (HTTP {st}); nothing was sent")
                await self._call(a, "PATCH", f"/me/messages/{did}", "email_send", f"reply to {len(people)} recipient(s)",
                                 body={**msg, "body": content})
                st, _ = await self._call(a, "POST", f"/me/messages/{did}/send", "email_send", f"reply to {len(people)} recipient(s)")
            else:
                st, _ = await self._call(a, "POST", f"/me/messages/{mid}/reply", "email_send", f"reply to {len(people)} recipient(s)",
                                         body={"message": msg, "comment": body})
        else:
            msg.update({"subject": subject[:300], "body": content})
            st, _ = await self._call(a, "POST", "/me/sendMail", "email_send", f"to {len(people)} recipient(s)",
                                     body={"message": msg, "saveToSentItems": True})
        if st not in (200, 202):
            raise MailError(f"Outlook did not send it (HTTP {st}); nothing was repeated")
        self.store.add_vault_log(a.item, "used", f"email sent to {len(people)} recipient(s)")
        return f"sent to {', '.join(people)}"

    async def file_limit(self, account: str) -> int | None:
        """The most ONE file on a message may be: Microsoft's documented limit for a file attachment (150 MB, through an upload session;
        learn.microsoft.com, "Attach large files to Outlook messages by using the Microsoft Graph API"). Larger is refused before any card."""
        return ATTACHMENT_LIMIT

    async def attachment_limit(self, account: str) -> int | None:
        """The most one MESSAGE may hold: Microsoft does not state a figure we could read from the service, so none is checked here; a
        message the mailbox refuses is told as its refusal."""
        return None

    async def _send_with_files(self, a: MsAccount, msg: dict[str, Any], content: dict[str, Any], subject: str, body: str, blobs: list[Any],
                               reply_to_uid: str, people: list[str]) -> str:
        detail = f"to {len(people)} recipient(s), {len(blobs)} file(s)"
        if reply_to_uid:
            mid = quote(self._uids(a).ids([reply_to_uid])[0])
            st, draft = await self._call(a, "POST", f"/me/messages/{mid}/createReply", "email_send", detail)
            did = quote(str((draft or {}).get("id") or "")) if isinstance(draft, dict) else ""
            if st not in (200, 201) or not did:
                raise MailError(f"Outlook did not start the reply (HTTP {st}); nothing was sent")
            await self._call(a, "PATCH", f"/me/messages/{did}", "email_send", detail, body={**msg, "body": content})
        else:
            st, draft = await self._call(a, "POST", "/me/messages", "email_send", detail, body={**msg, "subject": subject[:300], "body": content})
            did = quote(str((draft or {}).get("id") or "")) if isinstance(draft, dict) else ""
            if st not in (200, 201) or not did:
                raise MailError(f"Outlook did not make the draft (HTTP {st}); nothing was sent")
        try:
            for blob in blobs:
                await self._attach(a, did, blob, detail)
            st, _ = await self._call(a, "POST", f"/me/messages/{did}/send", "email_send", detail)
            if st not in (200, 202):
                raise MailError(f"Outlook did not send it (HTTP {st}); nothing was repeated")
        except BaseException:   # a failed send leaves no draft with the owner's files in their Drafts
            try:
                await asyncio.shield(self._call(a, "DELETE", f"/me/messages/{did}", "email_send", detail))
            except Exception:  # noqa: BLE001 - best effort: the original failure is what is told
                log.warning("the draft of a failed Outlook send could not be deleted")
            raise
        self.store.add_vault_log(a.item, "used", f"email sent to {len(people)} recipient(s)")
        return f"sent to {', '.join(people)}"

    async def _attach(self, a: MsAccount, did: str, blob: Any, detail: str) -> None:
        """One approved file onto the draft: inline when it is below Graph's documented limit for that (3 MB), else through an upload session."""
        data, ctype = blob.data, blob.content_type
        path = Path(blob.name)
        if len(data) < INLINE_ATTACHMENT_LIMIT:
            encoded = await asyncio.to_thread(lambda: base64.b64encode(data).decode())   # off the event loop
            st, _ = await self._call(a, "POST", f"/me/messages/{did}/attachments", "email_send", detail,
                                     body={"@odata.type": "#microsoft.graph.fileAttachment", "name": path.name, "contentType": ctype,
                                           "contentBytes": encoded})
            if st not in (200, 201):
                raise MailError(f"Outlook did not take the file {path.name} (HTTP {st}); nothing was sent")
            return
        st, session = await self._call(a, "POST", f"/me/messages/{did}/attachments/createUploadSession", "email_send", detail,
                                       body={"AttachmentItem": {"attachmentType": "file", "name": path.name, "size": len(data), "contentType": ctype}})
        url = str((session or {}).get("uploadUrl") or "") if isinstance(session, dict) else ""
        host = (urlsplit(url).hostname or "").lower()
        if st not in (200, 201) or urlsplit(url).scheme != "https" or not host.endswith(UPLOAD_HOSTS):
            raise MailError(f"Outlook did not open an upload for {path.name} (HTTP {st}); nothing was sent")
        for start in range(0, len(data), UPLOAD_CHUNK):
            chunk = data[start:start + UPLOAD_CHUNK]
            try:
                reply = await self.fetcher("PUT", url, allowed_hosts=[host], headers={"Content-Length": str(len(chunk)), "Content-Type": "application/octet-stream",
                                                                                      "Content-Range": f"bytes {start}-{start + len(chunk) - 1}/{len(data)}"},
                                           content=chunk)
            except NetGuardError as e:
                raise MailError(f"the upload of {path.name} could not be reached ({str(e)[:120]}); nothing was sent") from None
            if reply.status not in (200, 201, 202):
                raise MailError(f"Outlook refused the upload of {path.name} (HTTP {reply.status}); nothing was sent")


__all__ = ["ACCOUNT", "ITEM", "GraphMail", "READ_ONLY", "UidMap"]

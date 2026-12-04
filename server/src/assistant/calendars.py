"""Every calendar the owner connected, behind one interface, for the morning briefing and the proactive pass.

An account is one place events come from: the phones' calendars (phone_calendar.py), a Google account (google_calendar.py), the Outlook
calendar (microsoft_calendar.py), a CalDAV calendar, or a Kelo Nest connector that provides a calendar (nest_sources.py). `Calendars.accounts()` lists them, `Calendars.upcoming(hours)` reads the next
`hours` of the ones asked for: [{"id", "title", "start": unix, "end": unix, "where", "source": the account's label, "source_id"}], all-day
events left out (they have no time to say). One account failing is reported to `report` and skipped; the others still count.

CalDAV (RFC 4791) is read only, with the password the owner already gave for the mailbox of the same provider (an app password; the
vault item "mail-<provider>" is opened for each use and the use is logged) or with a "CalDAV account" the owner added (own address,
user name and app password: vault item "caldav-<name>", kind "email"). Which providers offer CalDAV (CALDAV below):
  iCloud   caldav.icloud.com. Apple: app-specific passwords let third-party apps reach the mail, contacts and calendars of an iCloud
           account (support.apple.com/102654). Calendars live on pNN-caldav.icloud.com hosts that the principal answer names.
  Yahoo    caldav.calendar.yahoo.com. Yahoo's help (help.yahoo.com/kb/SLN4707.html): enter that address, the Yahoo ID and an app password.
  Naver    caldav.calendar.naver.com. Naver's help pages are not reachable from here and the guides that describe it (user name = Naver ID,
           an application password when 2-step verification is on) call it unofficial, so it is tried and a refusal is explained, never
           assumed to work.
  Daum / Kakao Mail: no CalDAV service is documented (Kakao's calendar has a REST API with Kakao Login only), so no calendar is read.
  Gmail    Google offers CalDAV only with OAuth: the Google Calendar connector covers it.
Requests go through netguard.fetch: https only, one host pinned per request (the provider's, or the one the user typed), the address
checked to be public, no redirects. Discovery: the principal (current-user-principal), its calendar-home-set, then the calendars
(resourcetype calendar, VEVENT); then one calendar-query REPORT with a time range per calendar. Events are expanded with
recurring-ical-events (RRULE, EXDATE, RECURRENCE-ID, time zones, X-WR-TIMEZONE); a time without a zone is the owner's local time.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import hashlib
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote, urljoin, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import icalendar
import recurring_ical_events

from .event_search import matches
from .i18n import N_, t
from .netguard import NetGuardError, fetch, valid_host
from .vault import VaultError, use_credential

log = logging.getLogger(__name__)

DAV = "DAV:"
NS_CALDAV = "urn:ietf:params:xml:ns:caldav"
# source: protection: the most bytes of one server answer Kelo reads at once (memory); an answer past it is reported as too large for that
# calendar (CalDavError "too_large"), never read as a part of the calendar
MAX_BODY = 4_000_000
HOME_TTL = 3600.0
ACCOUNT_TIMEOUT = 45.0   # one account's whole read (discovery included); longer is reported as "slow" and skipped this time
GENERIC_PREFIX = "caldav-"

Fetcher = Callable[..., Awaitable[Any]]

# One time limit per account's read (review M4-a). The first caller of an account's read arms one timer for the whole read (account_time);
# every provider request inside it runs through within_time, which cuts a request in flight when the limit passes and raises OutOfTime, so
# the loop that made the request keeps the pages it has read; a step with no request of its own (a provider that blocks) is cut by the
# timer itself and the account is AccountTimeUp. Nested readers share the enclosing limit (no second timer).
_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar("kelo_account_deadline", default=None)


def title_digest(text: str) -> str:
    """A title's identity inside an event key or id: the digest's first 10 hex characters (as CalDAV's ids), never the words (a key is printed)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:10]


def merged_own(a: Any, b: Any) -> bool | None:
    """What two copies of one event say together about whether it is the owner's own (the `own` value of each copy's event dict: True =
    proof it is, False = proof it is not (only a reader that knows the organizer says that: Google, Outlook), None or absent = not
    known (a phone without proof, CalDAV, Nest)). False when either copy says False; else True when either says True; else None."""
    if a is False or b is False:
        return False
    if a is True or b is True:
        return True
    return None


class OutOfTime(Exception):
    """The account's time limit passed while a provider request was in flight (the request is cut). A reader catches it, keeps the
    events it has read, and stops; it is never shown to anyone."""


@contextlib.asynccontextmanager
async def account_time(seconds: float):
    """The account's time limit: `seconds` from now (one timer), or the enclosing read's limit when that ends sooner (no second timer)."""
    deadline = time.monotonic() + seconds
    enclosing = _DEADLINE.get()
    if enclosing is not None and enclosing <= deadline:
        yield   # the enclosing read's timer ends this one too (and _DEADLINE already holds its deadline)
        return
    token = _DEADLINE.set(deadline)
    try:
        cm = asyncio.timeout(seconds)
        try:
            async with cm:
                yield
        except TimeoutError:
            if cm.expired():
                raise AccountTimeUp() from None
            raise
    finally:
        _DEADLINE.reset(token)


def out_of_time() -> bool:
    """True once the account's time limit (see account_time) has passed."""
    deadline = _DEADLINE.get()
    return deadline is not None and time.monotonic() > deadline


async def within_time(request: Awaitable[Any]) -> Any:
    """One provider request (or one step that waits on the network) under the account's limit: when the limit passes while it is in
    flight, it is cut and OutOfTime is raised. Outside an account read, or for any other cancel, nothing changes."""
    try:
        return await request
    except asyncio.CancelledError:
        deadline = _DEADLINE.get()
        if deadline is not None and time.monotonic() >= deadline:
            raise OutOfTime() from None
        raise


def account_deadline() -> float | None:
    """The monotonic deadline of the account's read in progress, None outside one."""
    return _DEADLINE.get()


class PartialRead(Exception):
    """Part of an account was read: `events` are what was read; the message says what was not read and why (it is reported as "partial")."""

    def __init__(self, message: str, events: list[dict[str, Any]]):
        super().__init__(message)
        self.events = events


class AccountTimeUp(PartialRead):
    """The account's time limit passed during a step that had no request in flight (a provider that blocks by itself): the step is cut
    and nothing it held is kept. The account is reported as slow."""

    def __init__(self):
        super().__init__(f"did not answer within {int(ACCOUNT_TIMEOUT)} seconds", [])


class CalDavError(Exception):
    """A CalDAV account that could not be read. `code`: auth (refused the sign-in), host (an address outside the allowed hosts), off (no calendar offered over CalDAV, or CalDAV
    not turned on), unreachable, other. The message is safe to show."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


class CalDavPartial(CalDavError):
    """Some calendars of an account were read (`events`); the others could not be (their reasons are in the message)."""

    def __init__(self, message: str, events: list[dict[str, Any]]):
        super().__init__("partial", message)
        self.events = events


@dataclass(frozen=True)
class CalDavProvider:
    id: str                              # the mail provider it belongs to
    name: str                            # N_: the calendar's name
    url: str                             # where discovery starts
    hosts: tuple[str, ...]               # regular expressions of the hosts its answers may name (matched whole)
    howto: str                           # N_: what to do when it can not be read
    starts: tuple[str, ...] = ()         # other paths to try for the principal ({user} = the user name)


CALDAV: dict[str, CalDavProvider] = {p.id: p for p in [
    CalDavProvider("icloud", N_("iCloud Calendar"), "https://caldav.icloud.com/", (r"caldav\.icloud\.com", r"p\d{1,3}-caldav\.icloud\.com"),
                   N_("Connect iCloud Mail again with an app-specific password from account.apple.com → Sign-In and Security → App-Specific Passwords.")),
    CalDavProvider("yahoo", N_("Yahoo Calendar"), "https://caldav.calendar.yahoo.com/", (r"caldav\.calendar\.yahoo\.com",),
                   N_("Connect Yahoo Mail again with a new app password (Yahoo account security → Generate app password)."),
                   ("/dav/{user}/Calendar/",)),
    CalDavProvider("naver", N_("Naver Calendar"), "https://caldav.calendar.naver.com/", (r"caldav\.calendar\.naver\.com",),
                   N_("Naver does not document CalDAV and may not offer it. Turn on 2-step verification, connect Naver Mail again with an application password, or leave the Naver calendar out."),
                   ("/principals/users/{user}/",)),
]}
# Mail services whose calendar can not be read, and why (shown nowhere as an error: there is nothing to turn on)
NO_CALDAV = {"daum": "Daum Mail has no CalDAV calendar service.", "gmail": "Gmail's calendar is read through Google Calendar."}


def _zone(name: str | None) -> Any:
    try:
        return ZoneInfo(name) if name else timezone.utc
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


# ---------------------------------------------------------------------------------------------------------------- CalDAV client
def _q(ns: str, name: str) -> str:
    return f"{{{ns}}}{name}"


def multistatus(body: bytes) -> list[dict[str, Any]]:
    """The responses of a 207 answer: [{"href", "props": {tag: Element}}], only the properties the server answered 2xx for."""
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        raise CalDavError("other", "the calendar server's answer could not be read") from None
    out = []
    for r in root.iter(_q(DAV, "response")):
        href = (r.findtext(_q(DAV, "href")) or "").strip()
        props: dict[str, ET.Element] = {}
        for ps in r.findall(_q(DAV, "propstat")):
            m = re.search(r"\s(\d{3})\b", ps.findtext(_q(DAV, "status")) or "")
            if m and not m.group(1).startswith("2"):
                continue
            for prop in ps.findall(_q(DAV, "prop")):
                for el in prop:
                    props[el.tag] = el
        out.append({"href": href, "props": props})
    return out


def _href_of(el: ET.Element | None) -> str:
    if el is None:
        return ""
    h = el.find(_q(DAV, "href"))
    return (h.text or "").strip() if h is not None and h.text else ""


_PRINCIPAL = (b'<?xml version="1.0" encoding="utf-8"?><d:propfind xmlns:d="DAV:"><d:prop><d:current-user-principal/></d:prop></d:propfind>')
_HOME = (b'<?xml version="1.0" encoding="utf-8"?><d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop>'
         b"<c:calendar-home-set/></d:prop></d:propfind>")
_CALENDARS = (b'<?xml version="1.0" encoding="utf-8"?><d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop>'
              b"<d:resourcetype/><d:displayname/><c:supported-calendar-component-set/></d:prop></d:propfind>")


def _report(start: datetime, end: datetime) -> bytes:
    a, b = (x.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ") for x in (start, end))
    return ('<?xml version="1.0" encoding="utf-8"?><c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
            "<d:prop><c:calendar-data/></d:prop><c:filter><c:comp-filter name=\"VCALENDAR\"><c:comp-filter name=\"VEVENT\">"
            f'<c:time-range start="{a}" end="{b}"/></c:comp-filter></c:comp-filter></c:filter></c:calendar-query>').encode()


class CalDavClient:
    """One CalDAV account, read only. `host_ok(host)` says which hosts its answers may point to; every request is pinned to one."""

    def __init__(self, url: str, user: str, password: str, *, host_ok: Callable[[str], bool], fetcher: Fetcher = fetch,
                 starts: tuple[str, ...] = (), now: Callable[[], float] = time.time):
        self.url, self.user, self.fetcher, self.host_ok, self.starts, self.now = url, user, fetcher, host_ok, starts, now
        raw = base64.b64encode(f"{user}:{password}".encode()).decode()
        self._auth = f"Basic {raw}"

    def _check(self, url: str) -> str:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if parts.scheme != "https" or not self.host_ok(host) or parts.port not in (None, 443):
            raise CalDavError("host", f"the calendar server named an address that is not allowed ({host or '?'})")
        return host

    async def _send(self, method: str, url: str, body: bytes, depth: str | None = None) -> Any:
        host = self._check(url)
        headers = {"Authorization": self._auth, "Content-Type": "application/xml; charset=utf-8", "Accept": "application/xml, text/xml, */*",
                   "User-Agent": "Kelo-CalDAV/1"}
        if depth is not None:
            headers["Depth"] = depth
        try:
            reply = await within_time(self.fetcher(method, url, allowed_hosts=[host], headers=headers, content=body, max_body=MAX_BODY))
        except NetGuardError as e:
            msg = str(e)
            code = "unreachable" if ("timed out" in msg or "did not complete" in msg or "could not resolve" in msg) else "other"
            raise CalDavError(code, msg) from None
        if reply.truncated:
            raise CalDavError("too_large", "the calendar's answer was larger than the server reads at once; ask for a shorter span")
        if reply.status == 401:
            raise CalDavError("auth", "the calendar server refused the sign-in")
        if reply.status in (403, 404, 405, 501):
            raise CalDavError("off", f"the calendar server answered HTTP {reply.status}")
        if reply.status >= 500:
            raise CalDavError("unreachable", f"the calendar server answered HTTP {reply.status}")
        if reply.status not in (200, 207):
            raise CalDavError("other", f"the calendar server answered HTTP {reply.status}")
        return reply

    async def calendars(self) -> list[dict[str, str]]:
        """[{"url", "name"}] of the calendars that hold events."""
        starts = [self.url] + [urljoin(self.url, s.replace("{user}", quote(self.user, safe="@"))) for s in self.starts]
        principal, last = "", None
        for start in starts:
            try:
                reply = await self._send("PROPFIND", start, _PRINCIPAL, "0")
            except CalDavError as e:
                if e.code in ("auth", "unreachable", "host"):
                    raise
                last = e
                continue
            for r in multistatus(reply.body):
                p = _href_of(r["props"].get(_q(DAV, "current-user-principal")))
                if p:
                    principal = urljoin(start, p)
                    break
            if principal:
                break
            principal = ""
        homes: list[str] = []
        if principal:
            reply = await self._send("PROPFIND", principal, _HOME, "0")
            for r in multistatus(reply.body):
                h = _href_of(r["props"].get(_q(NS_CALDAV, "calendar-home-set")))
                if h:
                    homes.append(urljoin(principal, h))
            homes = homes or [principal]
        else:
            homes = starts   # no principal answered: the address may itself be the calendar home or a calendar
        found: list[dict[str, str]] = []
        for home in homes:
            try:
                reply = await self._send("PROPFIND", home, _CALENDARS, "1")
            except CalDavError as e:
                if e.code in ("auth", "unreachable", "host"):
                    raise
                last = e
                continue
            for r in multistatus(reply.body):
                rt = r["props"].get(_q(DAV, "resourcetype"))
                if rt is None or rt.find(_q(NS_CALDAV, "calendar")) is None:
                    continue
                comps = r["props"].get(_q(NS_CALDAV, "supported-calendar-component-set"))
                if comps is not None and len(comps) and not any(c.get("name", "").upper() == "VEVENT" for c in comps):
                    continue   # a task list or a journal
                url = urljoin(home, r["href"])
                name = (r["props"][_q(DAV, "displayname")].text or "").strip() if _q(DAV, "displayname") in r["props"] else ""
                if url not in {c["url"] for c in found}:
                    found.append({"url": url, "name": name})
            if found:
                break
        if not found:
            raise CalDavError("off", str(last) if last else "the account offers no calendar over CalDAV")
        return found

    async def raw_events(self, calendar_url: str, start: datetime, end: datetime) -> list[str]:
        reply = await self._send("REPORT", calendar_url, _report(start, end), "1")
        texts = []
        for r in multistatus(reply.body):
            el = r["props"].get(_q(NS_CALDAV, "calendar-data"))
            if el is not None and (el.text or "").strip():
                texts.append(el.text)
        return texts


def _months(start: datetime, end: datetime):
    """[start, end) cut at the calendar months of start's zone: the spans expand() asks between() for, in order."""
    cur = start
    while cur < end:
        following = datetime(cur.year + cur.month // 12, cur.month % 12 + 1, 1, tzinfo=cur.tzinfo)
        stop = min(following, end)
        yield cur, stop
        cur = stop


def _uid_digest(acct_id: str, uid: str) -> str:
    return hashlib.sha256(f"{acct_id}|{uid}".encode()).hexdigest()[:10]


def caldav_series(acct_id: str, uid: str) -> str:
    """The series id of a repeating CalDAV entry: its UID's digest under the account (the digest of the event id), no title words."""
    return f"caldav:s:{_uid_digest(acct_id, uid)}"


def _repeating_uids(cal: Any) -> set[str]:
    """The UIDs of the entries that repeat: a rule or dates to repeat on, or an occurrence changed on its own (RECURRENCE-ID)."""
    return {str(c.get("UID", "")) for c in cal.walk("VEVENT") if any(p in c for p in ("RRULE", "RDATE", "RECURRENCE-ID"))}


def _entry_name(text: str) -> str:
    """An entry's summary as its text gives it, for the report of an entry that could not be read."""
    m = re.search(r"SUMMARY[^:\r\n]*:([^\r\n]*)", text)
    return m.group(1).strip() if m and m.group(1).strip() else "(no title)"


def expand(texts: list[str], start: datetime, end: datetime, tz: Any, unread: list[str] | None = None, *, limit: int | None = None,
           keep: Callable[[dict[str, Any]], bool] | None = None, deadline: float | None = None) -> list[dict[str, Any]]:
    """The occurrences between `start` and `end` of iCalendar texts: [{"uid", "title", "start", "end" (unix), "where", "all_day", "notes",
    "day"? and "last_day"? (an all-day event's own first and last date), "zone"? (a timed event's own IANA zone, when its text names one)}].
    Repeats (RRULE/RDATE), skipped days (EXDATE), moved or changed single occurrences (RECURRENCE-ID) and time zones are applied.
    Occurrences come in start order and are expanded lazily (recurring_ical_events.after): with `limit`, a text stops once `limit`
    occurrences are kept (the first `limit` by start), so a repeating event over a long span costs what is shown. `keep` (a predicate on
    an occurrence) decides which are kept. An entry (or one occurrence) that cannot be read is left out and named in `unread` when one
    is given; an entry that fails part way is left out whole. `deadline` (time.monotonic) stops the expansion: CalDavError "slow" is
    raised at the first occurrence after it, so the thread ends with the read that asked for it."""
    out: list[dict[str, Any]] = []
    for text in texts:
        got: list[dict[str, Any]] = []
        try:
            cal = icalendar.Calendar.from_ical(text)
            rule = recurring_ical_events.of(cal)
            repeating = _repeating_uids(cal)
            # a plain list that stops at its limit reads in start order (after, lazily); a filtered or whole read asks between() once per
            # calendar month of the span (between() computes its list eagerly, so a month is the most one call costs before the deadline is
            # checked again), and an occurrence that overlaps two months is kept once
            pieces: list[tuple[datetime, datetime] | None] = [None] if limit is not None and keep is None else list(_months(start, end))
            seen_occ: set[tuple[str, float]] = set()
            done = False
            for piece in pieces:
                if deadline is not None and time.monotonic() > deadline:
                    raise CalDavError("slow", f"no answer within {int(ACCOUNT_TIMEOUT)} seconds")
                occurrences = rule.after(start) if piece is None else rule.between(*piece)
                for ev in occurrences:
                    if deadline is not None and time.monotonic() > deadline:
                        raise CalDavError("slow", f"no answer within {int(ACCOUNT_TIMEOUT)} seconds")
                    if str(ev.get("STATUS", "")).upper() == "CANCELLED":
                        continue
                    try:
                        a, b = ev.start, ev.end
                    except Exception:  # noqa: BLE001
                        if unread is not None:
                            unread.append(str(ev.get("SUMMARY", "")).strip() or "(no title)")
                        continue
                    all_day = not isinstance(a, datetime)
                    own: dict[str, str] = {}
                    if all_day:   # the event's own dates, taken before any zone is put on them
                        own = {"day": a.isoformat(), "last_day": (b - timedelta(days=1) if b > a else a).isoformat()}
                        a, b = datetime(a.year, a.month, a.day, tzinfo=tz), datetime(b.year, b.month, b.day, tzinfo=tz)
                    else:
                        key = getattr(a.tzinfo, "key", None)   # the zone the event was written in (a floating time or a fixed offset has none)
                        if key:
                            own = {"zone": str(key)}
                        a = a if a.tzinfo else a.replace(tzinfo=tz)   # a time without a zone is the owner's local time
                        b = b if b.tzinfo else b.replace(tzinfo=tz)
                    if a.timestamp() >= end.timestamp():
                        break   # the occurrences come in start order: nothing further is in the span
                    item = {"uid": str(ev.get("UID", "")), "title": re.sub(r"\s+", " ", str(ev.get("SUMMARY", ""))).strip(),
                            "start": a.timestamp(), "end": max(b.timestamp(), a.timestamp()),
                            "where": re.sub(r"\s+", " ", str(ev.get("LOCATION", ""))).strip(), "all_day": all_day,
                            "notes": re.sub(r"\s+", " ", str(ev.get("DESCRIPTION", ""))).strip(), **own,
                            "repeats": str(ev.get("UID", "")) in repeating}
                    if (item["uid"], item["start"]) in seen_occ:
                        continue
                    seen_occ.add((item["uid"], item["start"]))
                    if keep is not None and not keep(item):
                        continue
                    got.append(item)
                    if limit is not None and len(got) >= limit:
                        done = True
                        break
                if done:
                    break
        except CalDavError:
            raise   # the deadline: the read is over, not one entry
        except Exception as e:  # noqa: BLE001 - one broken resource never hides the others
            log.info("caldav: an event could not be read (%s)", str(e)[:100])
            if unread is not None:
                unread.append(_entry_name(text))
            continue
        out += got
    return sorted(out, key=lambda e: e["start"])


# ---------------------------------------------------------------------------------------------------------------- accounts
@dataclass(frozen=True)
class CalAccount:
    id: str                 # phone | google:<item> | outlook:<item> (one per Microsoft account) | caldav:<item>
    provider: str           # phone | google | outlook | icloud | yahoo | naver | caldav
    name: str               # N_: the provider's calendar name
    address: str = ""
    item: str = ""          # the vault item it uses
    url: str = ""           # a CalDAV account's own server address
    extra: dict[str, Any] = field(default_factory=dict, compare=False)


PHONE_NAME, GOOGLE_NAME, OUTLOOK_NAME, CALDAV_NAME = N_("Phone calendar"), N_("Google Calendar"), N_("Outlook Calendar"), N_("CalDAV calendar")


def generic_accounts(store: Any) -> list[dict[str, str]]:
    """The CalDAV accounts the owner added with their own address: [{"name": vault item, "address": user name, "url"}]."""
    return [{"name": c["name"], "address": str(c["label"] or "").split(" · ")[-1], "url": str(c["placement"].get("url") or "")}
            for c in store.credentials()
            if c["name"].startswith(GENERIC_PREFIX) and c["kind"] == "email" and c["has_secret"] and c["placement"].get("type") == "caldav"]


def _keeper(terms: list[str] | None) -> Callable[[dict[str, Any]], bool] | None:
    """The predicate of a search: an event (title, where, notes) with any of the words; None when there is no search."""
    if not terms:
        return None
    return lambda e: matches(terms, e.get("title", ""), e.get("where", ""), e.get("notes", ""))


def _host_checker(patterns: tuple[str, ...]) -> Callable[[str], bool]:
    rx = [re.compile(p) for p in patterns]
    return lambda host: any(r.fullmatch(host) for r in rx)


class Calendars:
    def __init__(self, store: Any, mail: Any, phone: Any, google: Any, outlook: Any, *, fetcher: Fetcher = fetch,
                 timezone_name: Callable[[], str | None] | None = None, clock: Callable[[], float] = time.time, nest: Any = None):
        self.store, self.mail, self.phone, self.google, self.outlook, self.fetcher, self.clock = store, mail, phone, google, outlook, fetcher, clock
        self.nest = nest   # nest_sources.NestCalendars: calendars that installed Nest connectors provide
        self.timezone_name = timezone_name or (lambda: store.profile().get("timezone"))
        self._homes: dict[str, tuple[float, list[dict[str, str]]]] = {}

    def tz(self) -> Any:
        return _zone(self.timezone_name())

    # ---- which accounts exist
    def accounts(self) -> list[CalAccount]:
        out: list[CalAccount] = []
        if self.phone.rows():
            out.append(CalAccount("phone", "phone", PHONE_NAME))
        for a in self.google.accounts():
            out.append(CalAccount(f"google:{a['name']}", "google", GOOGLE_NAME, a.get("address", ""), a["name"]))
        for a in self.outlook.accounts():   # one calendar per connected Microsoft account
            out.append(CalAccount(f"outlook:{a['item']}", "outlook", OUTLOOK_NAME, a["address"], a["item"]))
        for a in self.mail.accounts():
            p = CALDAV.get(a["provider"])
            if p is not None and not self._is_oauth(a["name"]):
                out.append(CalAccount(f"caldav:{a['name']}", p.id, p.name, a["address"], a["name"]))
        for g in generic_accounts(self.store):
            out.append(CalAccount(f"caldav:{g['name']}", "caldav", CALDAV_NAME, g["address"], g["name"], g["url"]))
        for p in (self.nest.accounts() if self.nest is not None else []):
            out.append(CalAccount(f"nest:{p.id}", "nest", p.text("name"), "", p.id))
        return out

    def _is_oauth(self, item: str) -> bool:
        c = next((c for c in self.store.credentials() if c["name"] == item), None)
        return bool(c and c["placement"].get("via") == "oauth")

    # ---- reading
    async def upcoming_of(self, acct: CalAccount, hours: float = 24) -> list[dict[str, Any]]:
        """The next `hours` of one account, timed events only (its own errors propagate; see `upcoming` for the isolated version)."""
        now = datetime.fromtimestamp(self.clock(), timezone.utc)
        return await self.events_of(acct, now, now + timedelta(hours=hours))

    async def events_of(self, acct: CalAccount, start: datetime, end: datetime, *, all_day: bool = False,
                        tool: str = "proactive", terms: list[str] | None = None, limit: int | None = None,
                        capped: set[str] | None = None) -> list[dict[str, Any]]:
        """One account's events overlapping [start, end): [{"id", "title", "start", "end"?, "where", "all_day", "day"? and "last_day"? (an all-day
        event's own first and last date: they decide its days, whatever zone its start and end were built in), "zone"? (a timed event's own
        zone, when its source gives one), "legacy_id"? (all-day phone, CalDAV and Nest events only: the id this event had when it was made
        from its start time, kept so stored rows still match), "source_id", "notes"}]; all-day events only with `all_day`. `terms` (words) keep the events whose title,
        place or notes contain one; `limit` stops a reader that pages once it has that many kept events, and `capped` gets the account id
        then (the list is then the first part of the account's events, by start). A partial read raises PartialRead or CalDavPartial with
        its events in the same shape. "own": True = proof the owner's own words (Google, Outlook or a phone that proved it), False = proof
        they are not (Google or Outlook only), absent = not known (a phone without proof, CalDAV, Nest); see merged_own."""
        keep = _keeper(terms)
        flag: list[str] = []
        try:
            async with account_time(ACCOUNT_TIMEOUT):   # the account's one time limit (shared with the readers inside, see account_time)
                evs = await self._events_of(acct, start, end, all_day=all_day, tool=tool, limit=limit, keep=keep, capped=flag)
        except (PartialRead, CalDavPartial) as e:
            e.events = [{**x, "source_id": acct.id} for x in e.events]
            if flag and capped is not None:
                capped.add(acct.id)
            raise
        if flag and capped is not None:
            capped.add(acct.id)
        return [{**e, "source_id": acct.id} for e in evs]

    async def _events_of(self, acct: CalAccount, start: datetime, end: datetime, *, all_day: bool, tool: str, limit: int | None,
                         keep: Callable[[dict[str, Any]], bool] | None, capped: list[str]) -> list[dict[str, Any]]:
        evs: list[dict[str, Any]] = []
        if acct.provider == "phone":
            rows, _ = self.phone.events(start.timestamp(), end.timestamp())
            for e in rows:
                if e["all_day"] and not all_day:
                    continue
                digest = title_digest(e["title"][:40])
                own_day = bool(e["all_day"] and e.get("day"))   # an all-day event is named by its own day: its start moves with the phone's zone
                evs.append({"id": f"phone:{e['day']}:{digest}" if own_day else f"phone:{int(e['start'])}:{digest}", "title": e["title"],
                            "start": e["start"], "end": e["end"],
                            **({"legacy_id": f"phone:{int(e['start'])}:{digest}"} if own_day else {}),
                            "where": e["location"], "all_day": bool(e["all_day"]), **({"day": e["day"]} if e["all_day"] and e.get("day") else {}),
                            **({"last_day": e["last_day"]} if e["all_day"] and e.get("last_day") else {}),
                            **({"zone": e["zone"]} if not e["all_day"] and e.get("zone") else {}),
                            "notes": e.get("notes", ""), "account": e.get("account", ""), "account_type": e.get("account_type", ""),
                            **({"own": True} if e.get("own") is True else {}),   # a phone never says "not own": no flag = not known
                            **({"series": e["series"]} if e.get("series") else {})})
        elif acct.provider == "google":
            gkeep = (lambda r: keep({"title": r["title"], "where": r["location"], "notes": r["notes"]})) if keep else None  # noqa: E731
            try:
                rows = await self.google.events(acct.item, start, end, tool=tool, limit=limit, keep=gkeep, capped=capped)
            except PartialRead as e:
                raise PartialRead(str(e), self._google_shaped(acct, e.events, all_day)) from None
            evs = self._google_shaped(acct, rows, all_day)
        elif acct.provider == "outlook":
            evs = await self.outlook.between(start, end, item=acct.item, all_day=all_day, tool=tool, limit=limit, keep=keep, capped=capped)
        elif acct.provider == "nest":
            evs = await self.nest.events(acct.item, start, end, all_day=all_day, tz=self.tz())
        else:
            evs = await self._caldav(acct, start, end, all_day=all_day, tool=tool, limit=limit, keep=keep, capped=capped)
        if keep is not None:   # every reader keeps its own; this also covers the ones that do not page
            evs = [e for e in evs if keep(e)]
        return evs

    @staticmethod
    def _google_shaped(acct: CalAccount, rows: list[dict[str, Any]], all_day: bool) -> list[dict[str, Any]]:
        out = []
        for ev in rows:
            if ev["start"] is None or (ev["all_day"] and not all_day):
                continue
            stop = ev.get("end")
            out.append({"id": f"gcal:{ev['id']}", "title": ev["title"], "start": ev["start"].timestamp(), "where": ev["location"],
                        "all_day": bool(ev["all_day"]), **({"end": stop.timestamp()} if stop is not None else {}),
                        **({"day": ev["start"].date().isoformat(),
                            "last_day": (stop.date() - timedelta(days=1) if stop is not None and stop.date() > ev["start"].date()
                                         else ev["start"].date()).isoformat()} if ev["all_day"] else {}),
                        **({"zone": ev["zone"]} if not ev["all_day"] and ev.get("zone") else {}),
                        "notes": ev.get("notes", ""), "people": ev.get("people", ""), "account": acct.address, "own": bool(ev.get("own")),
                        **({"series": f"gcal:s:{ev['series']}"} if ev.get("series") else {})})
        return out

    def _client(self, acct: CalAccount, tool: str = "proactive") -> CalDavClient:
        cred = use_credential(self.store, acct.item, tool=tool, kind="email", detail="calendar events")
        data = json.loads(cred["secret"])
        if acct.provider == "caldav":
            host = (urlsplit(acct.url).hostname or "").lower()
            return CalDavClient(acct.url, data["u"], data["p"], host_ok=lambda h, host=host: h == host, fetcher=self.fetcher)
        p = CALDAV[acct.provider]
        return CalDavClient(p.url, data["u"], data["p"], host_ok=_host_checker(p.hosts), fetcher=self.fetcher, starts=p.starts)

    async def _caldav(self, acct: CalAccount, start: datetime, end: datetime, *, all_day: bool = False,
                      tool: str = "proactive", limit: int | None = None, keep: Callable[[dict[str, Any]], bool] | None = None,
                      capped: list[str] | None = None) -> list[dict[str, Any]]:
        try:
            client = self._client(acct, tool)
        except VaultError as e:
            raise CalDavError("other", str(e)) from None
        except (ValueError, KeyError):
            raise CalDavError("auth", "the saved sign-in could not be read") from None
        try:
            cached = self._homes.get(acct.id)
            if cached and self.clock() - cached[0] < HOME_TTL:
                cals = cached[1]
            else:
                try:
                    cals = await client.calendars()
                except OutOfTime:   # the discovery was cut at the account's limit: nothing was read
                    raise CalDavError("slow", f"no answer within {int(ACCOUNT_TIMEOUT)} seconds") from None
                self._homes[acct.id] = (self.clock(), cals)
            tz = self.tz()
            seen: set[tuple[str, float]] = set()
            out: list[dict[str, Any]] = []
            skipped: list[str] = []
            unread: list[str] = []   # entries (or occurrences) that could not be read, by name
            read_any = False
            for cal in cals:
                if out_of_time():   # the account's time is up: the calendars read are kept, the rest is told
                    skipped.append(f"{cal.get('name') or 'a calendar'}: no answer within {int(ACCOUNT_TIMEOUT)} seconds")
                    break
                try:
                    texts = await client.raw_events(cal["url"], start, end)
                except OutOfTime:   # the account's limit: the calendars read are kept, this one and the rest are told
                    skipped.append(f"{cal.get('name') or 'a calendar'}: no answer within {int(ACCOUNT_TIMEOUT)} seconds")
                    break
                except CalDavError as e:
                    # a calendar that cannot be read after another one was read is told, and the events read are kept (review M3);
                    # when nothing was read at all, the account is an error as before
                    if e.code != "too_large" and not read_any:
                        raise
                    skipped.append(f"{cal.get('name') or 'a calendar'}: {e}")
                    continue
                read_any = True
                # the expansion runs off the event loop; with a limit it stops once the first `limit` occurrences are kept
                try:
                    got = await within_time(asyncio.to_thread(expand, texts, start, end, tz, unread, limit=limit, keep=keep,
                                                              deadline=account_deadline()))
                except CalDavError as e:   # "slow": the account's time is up; the calendars before it are kept
                    skipped.append(f"{cal.get('name') or 'a calendar'}: {e}")
                    break
                except OutOfTime:   # cut in flight at the account's limit (the expansion thread ends by its own deadline check)
                    skipped.append(f"{cal.get('name') or 'a calendar'}: no answer within {int(ACCOUNT_TIMEOUT)} seconds")
                    break
                if limit is not None and len(got) >= limit and capped is not None:
                    capped.append(str(cal.get("name") or cal["url"]))
                for e in got:
                    key = (e["uid"] or e["title"], e["start"])
                    if (e["all_day"] and not all_day) or key in seen or e["end"] < start.timestamp():
                        continue
                    seen.add(key)
                    digest = _uid_digest(acct.id, e["uid"])
                    day = e.get("day", "") if e["all_day"] else ""
                    old_id = f"caldav:{digest}:{int(e['start'])}"
                    out.append({"id": f"caldav:{digest}:{day}" if day else old_id, "title": e["title"], "start": e["start"], "end": e["end"],
                                "where": e["where"], "all_day": e["all_day"], **({"legacy_id": old_id} if day else {}),
                                **({"day": day, "last_day": e.get("last_day") or day} if day else {}),
                                **({"zone": e["zone"]} if not e["all_day"] and e.get("zone") else {}), "notes": e.get("notes", ""),
                                **({"series": caldav_series(acct.id, e["uid"])} if e.get("repeats") else {})})
            problems = list(skipped)
            if unread:
                problems.append(f"{len(unread)} calendar {'entry' if len(unread) == 1 else 'entries'} could not be read: {'; '.join(unread)}")
            if skipped:
                raise CalDavPartial("; ".join(problems), out)
            if unread:
                raise PartialRead("; ".join(problems), out)
            return out
        except CalDavError as e:
            if e.code in ("auth", "off"):
                self._homes.pop(acct.id, None)
            raise
        except VaultError as e:
            raise CalDavError("other", str(e)) from None

    async def upcoming(self, hours: float = 24, *, wanted: Callable[[CalAccount], bool] | None = None,
                       report: Callable[[CalAccount, str, str], None] | None = None, all_day: bool = False) -> list[dict[str, Any]]:
        """Timed events (all-day ones too with `all_day`) of every wanted account in the next `hours`, by start time (see `read`)."""
        now = datetime.fromtimestamp(self.clock(), timezone.utc)
        return await self.read(now, now + timedelta(hours=hours), wanted=wanted, report=report, all_day=all_day)

    async def read(self, start: datetime, end: datetime, *, all_day: bool = False, wanted: Callable[[CalAccount], bool] | None = None,
                   report: Callable[[CalAccount, str, str], None] | None = None, tool: str = "proactive", terms: list[str] | None = None,
                   limit: int | None = None, capped: set[str] | None = None) -> list[dict[str, Any]]:
        """Events of every wanted account overlapping [start, end), by start time, each with "source_id" (`terms`, `limit` and `capped`:
        see events_of). The accounts are read at the same time, each within ACCOUNT_TIMEOUT. One that fails or takes too long is reported
        (account, code, detail; code "slow" for the time limit) and skipped; `report(account, "ok", "")` after one that worked. An account
        with some of its events not read reports "partial" with the reason in full and keeps the events it did read."""
        accts = [a for a in self.accounts() if wanted is None or wanted(a)]

        async def one(acct: CalAccount) -> list[dict[str, Any]]:
            try:
                async with account_time(ACCOUNT_TIMEOUT):   # one limit for the account; its loops keep what they read (review M4-a)
                    got = await self.events_of(acct, start, end, all_day=all_day, tool=tool, terms=terms, limit=limit, capped=capped)
            except AccountTimeUp:   # a provider blocked with no request in flight: nothing it held is kept
                code, detail = "slow", f"no answer within {int(ACCOUNT_TIMEOUT)} seconds"
            except (CalDavPartial, PartialRead) as e:
                log.info("calendar %s partly read (%s)", acct.id, str(e)[:120])
                if report is not None:
                    report(acct, "partial", str(e))
                return e.events
            except CalDavError as e:
                code, detail = e.code, str(e)
            except Exception as e:  # noqa: BLE001 - one calendar failing never stops the others
                code, detail = classify(e), str(e)
            else:
                if report is not None:
                    report(acct, "ok", "")
                return got
            log.info("calendar %s failed (%s)", acct.id, detail[:120])
            if report is not None:
                report(acct, code, detail)
            return []

        out = [e for evs in await asyncio.gather(*(one(a) for a in accts)) for e in evs]
        return sorted(out, key=lambda e: e["start"])

    # ---- adding a CalDAV account of your own
    async def connect(self, url: str, user: str, password: str) -> dict[str, Any]:
        """A CalDAV account with its own address (Fastmail, Zoho, Nextcloud ...): signed in once to check it, only then saved."""
        url, user = (url or "").strip(), (user or "").strip()
        if "://" not in url:
            url = "https://" + url
        parts = urlsplit(url)
        try:
            host = valid_host(parts.hostname or "")
        except NetGuardError:
            raise CalDavError("other", t("Please check the server address.")) from None
        if parts.scheme != "https" or parts.port not in (None, 443) or parts.username or parts.password or len(url) > 300:
            raise CalDavError("other", t("Please check the server address."))
        if not user or len(user) > 200 or any(c in user for c in "\r\n\x00"):
            raise CalDavError("other", t("Please check the user name."))
        if not password or len(password) > 200 or any(c in password for c in "\r\n\x00"):
            raise CalDavError("other", t("Please check the password."))
        client = CalDavClient(url, user, password, host_ok=lambda h: h == host, fetcher=self.fetcher)
        try:
            await client.calendars()
        except CalDavError as e:
            if e.code == "auth":
                raise CalDavError("auth", t("The sign-in was refused. Nothing was saved.") + " " + t("Please check the user name and whether an app password is needed.")) from None
            if e.code == "off":
                raise CalDavError("off", t("This address offers no calendar over CalDAV. Nothing was saved.")) from None
            raise CalDavError(e.code, t("Could not reach the {name} server. Please try again in a moment.", name=host)) from None
        slug = re.sub(r"[^a-z0-9]+", "-", f"{host}-{user}".lower()).strip("-")[:40]
        name = f"{GENERIC_PREFIX}{slug}-{hashlib.sha256(f'{url}|{user}'.encode()).hexdigest()[:6]}"
        self.store.delete_credential(name)
        self.store.save_credential(name, f"{t(CALDAV_NAME)} · {user}", [host], {"type": "caldav", "url": url}, "", kind="email")
        self.store.set_credential_secret(name, json.dumps({"u": user, "p": password}))
        self.store.set_credential_result(name, "ok", "signed in when it was added")
        self.store.add_vault_log(name, "saved", "CalDAV calendar, checked with a sign-in")
        self._homes.pop(f"caldav:{name}", None)
        return {"name": name, "label": f"{t(CALDAV_NAME)} · {user}", "address": user}


def classify(e: Exception) -> str:
    """auth | off | unreachable | other for an error from a provider that has no codes of its own (mail, Google, Outlook)."""
    msg = str(e).lower()
    if isinstance(e, VaultError):
        return "other"
    if any(w in msg for w in ("refused the sign-in", "ran out", "did not renew", "http 401", "http 403", "sign-in")):
        return "auth"
    if any(w in msg for w in ("could not be reached", "timed out", "did not complete", "could not resolve", "http 5")):
        return "unreachable"
    return "other"


__all__ = ["CALDAV", "CalAccount", "CalDavClient", "CalDavError", "Calendars", "NO_CALDAV", "classify", "expand", "generic_accounts", "multistatus"]

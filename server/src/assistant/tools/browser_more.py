"""More of the browser: files in and out of pages, PDFs, private tabs, a site's sign-in state, one-time codes from the user's mail, the
pictures of unattended runs and what the user does by hand. The pieces live in browser.py (BrowserSession), downloads.py, challenge.py,
takeover.py, login_code.py and ../browser_history.py; this module turns them into the agent's tools and wires them to the app.

Tools (all act on the device's own tab; short labels in tool_labels.py):
  browser_downloads()                          what the pages of this tab downloaded: name, size, state, site
  browser_save_download(name, save_as?)        copy one finished download into the user's library; programs never
  browser_upload(selector, files)              put the user's files (uploads/... or files/...) into a file input — an approval card naming
                                               the files and the site, every time (never remembered)
  browser_save_pdf(name?)                      the page as a PDF in the library
  browser_private(on, use_login_of?)           private browsing for a sensitive one-off visit: a context of its own, nothing kept
  browser_site_state(action, site)             save / load / forget / list a site's sign-in state (cookies + local storage, memory only)
  find_login_code(site, selector?, submit?)    a code the site mailed in the last 15 minutes: shown to the user on an approval card and typed
                                               only after Allow; the model sees "Found the code (6 digits)", never the code. During a
                                               sign-in the agent started on that site, a code from that site's own mail is typed without
                                               the card (auto_code below; the owner's setting, default on)
  browser_look()                               a picture of the visible page with a box and its ref (e12) on every control
  browser_human_check(action, x?, y?, path?, text?)   the agent's own try at a human check on its page (challenge.py): a picture, a
                                               click, a drag or keys on the check itself, or hand it to the user now
"""

from __future__ import annotations

import asyncio
import base64
import mimetypes
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from ..agent import Ours, OursError, Tool, ToolOutput, current_call, emit_ui, handover
from ..agent.fence import data
from ..code_shelf import SHELF
from ..browser_history import FRAME_BYTES, FRAME_WIDTH, ActionArchive
from ..deliverables import LibraryFileError
from ..home import HomeError
from ..data_trail import USES_PARAM
from ..i18n import t
from .browser import (DRAG_POINTS, tabs_block, BrowserPolicyError, BrowserSession, UploadFile, browser_owner, code_mask, one_run_tab, ref_check, site_of,
                      step_points)
from .sites import registrable
from .challenge import CHECK_TRIES, Challenge
from .downloads import DownloadArea, DownloadError, blocked_name, clean_name
from .login_code import AUTO_WINDOW_SECONDS, FoundCode, find_code, pick_auto_code
from .takeover import TakeoverJournal
from ..tool_error import ToolError

NO_VISION_LOOK = "This model can't see pictures: use browser_read (only: controls)"
LOOK_HEAD = ("A picture of the visible part of the page, {w}x{h} pixels. Boxes carry refs (e12): click those with browser_click "
             "selector e12. For a point or a drag on this picture (things without a ref), load browser_click_at / browser_drag with find_tools.")
NO_VISION_CHECK = ("[The model you are running on cannot look at pictures, so the picture was not seen. Try the check from the page "
                   "text with your browser steps, or hand it to the user with action hand_over.]")
CODE_MINUTES = 15          # how far back find_login_code looks
CODE_HOLD_SECONDS = 600    # a found code waits this long for the user's answer, in memory only
AUTO_CODE_WAIT_SECONDS = 40.0   # after a sign-in asks for a code, the site's own mail is waited for this long before asking the user
AUTO_CODE_FIND_WAIT_SECONDS = 15.0   # ...and this long when the agent calls find_login_code later in that sign-in
AUTO_CODE_POLL_SECONDS = 8.0    # the mailbox is looked at this often meanwhile
ARCHIVED_TOOLS = ("browser_", "confirm_purchase", "checkout_review", "checkout_submit", "purchase_result", "find_login_code")


class BrowserExtras:
    def __init__(self, session: BrowserSession, *, home: Any = None, files: Any = None, mail: Any = None, archive: ActionArchive | None = None,
                 notify: Callable[[str, str, int | None, bool], Any] | None = None, timezone: Callable[[], str] | None = None,
                 locale: str = "", language: Callable[[], str] | None = None, download_dir: str | None = None,
                 clock: Callable[[], float] = time.monotonic, auto_codes: Callable[[], bool] | None = None,
                 vault_log: Callable[..., Any] | None = None, profiles: Any = None):
        """`auto_codes`: the owner's "Use codes from my mail automatically" (default on); `vault_log(item, action, detail)`: where a code
        typed without asking is recorded for the owner (never the code itself)."""
        self.session, self.home, self.files, self.mail, self.archive, self.notify = session, home, files, mail, archive, notify
        self.clock = clock
        self.wall: Callable[[], float] = time.time           # mail times are wall-clock times
        self.auto_codes = auto_codes or (lambda: True)
        self.vault_log = vault_log
        self.profiles = profiles   # the store: named browser profiles (brief C2)
        self.code_judge: Any = None   # code_judge.CodeJudge; None = the shared shelf's judge (no judge: no code is typed unasked)
        self.code_wait, self.find_wait, self.code_poll = AUTO_CODE_WAIT_SECONDS, AUTO_CODE_FIND_WAIT_SECONDS, AUTO_CODE_POLL_SECONDS
        session.timezone = timezone or (lambda: "")
        session.locale = locale
        session.user_language = language or (lambda: "")
        session.downloads = DownloadArea(download_dir or None)
        session.journal = TakeoverJournal(session.cdp_session)
        session.has_mailbox = self.has_mailbox
        session.auto_code = self.auto_code
        session.check_listeners.append(self._on_check)
        self._codes: dict[str, tuple[FoundCode, float]] = {}   # tool call id -> the code found for it (until typed or declined)

    def has_mailbox(self) -> bool:
        try:
            return bool(self.mail is not None and self.mail.accounts())
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------------ a code the model read as "[verification code #N]" (code_shelf.py)
    def hold_ref(self, args: dict[str, Any], ref: Any, site: str) -> str | None:
        """Put the held code `ref` up for the owner's approval, or say why not (the answer is the model's). The code may only go to the page
        of the site that sent it (a phone number has no site: the owner's approval names the sender), on https, once, within its ttl."""
        from ..wallet import site_key

        try:
            held = SHELF.get(int(ref))
        except (TypeError, ValueError):
            held = None
        if held is None:
            return (ToolError("error: there is no held verification code with that number (it was used, or it expired after 10 minutes). Read the "
                    "message again for a new handle, or ask the user to type the code in the live browser. Never ask for the code in chat."))
        if urlsplit(self.session.current_url()).scheme != "https":
            return ToolError("error: a code is typed only into an https page")
        if held.site and site_key(site) != held.site:
            return (ToolError(f"error: verification code #{held.ref} came from {held.site} and can be typed only into a page of that site; this page is "
                    f"{site_key(site) or site}."))
        self._codes[current_call.get()] = (FoundCode(held.code, held.sender or "your phone", "", held.at, ref=held.ref), self.clock())
        return None

    def sign_in_for(self, host: str) -> dict[str, Any] | None:
        """The sign-in the agent itself started on this tab, in this task, on the site of `host` (same registrable domain), while it is
        fresh enough for a code to be typed without asking."""
        from ..wallet import site_key
        from ..workers import current_turn

        rec = self.session.sign_ins.get(browser_owner.get())
        if not rec or not host or rec.get("site") != site_key(host):
            return None
        if rec.get("task") != (current_turn.get() or {}).get("task_id") or self.wall() - float(rec.get("at") or 0) > AUTO_WINDOW_SECONDS:
            return None
        return rec

    async def auto_code(self, host: str, wait: float | None = None) -> str | None:
        """During a sign-in the agent started on `host`'s site, find the code that site mailed (login_code.pick_auto_code: the right
        time, the site's own sender, one clear code) and type it into the code box of that site's page, without asking, when the owner
        allows it. Returns what the agent is told (who sent it, never the code), or None: the normal flow (find_login_code's card, or
        asking the user) takes over. Nothing about the code is logged or kept."""
        from ..wallet import site_key

        if self.mail is None or not self.auto_codes() or not self.has_mailbox():
            return None
        rec = self.sign_in_for(host)
        if rec is None:
            return None
        deadline = self.wall() + (self.code_wait if wait is None else wait)
        while True:
            try:
                msgs = await self.mail.recent(AUTO_WINDOW_SECONDS / 60 + 2)
            except Exception:  # noqa: BLE001 - a mailbox problem: the normal flow
                return None
            from .. import code_shelf
            found, why = await pick_auto_code(msgs, rec["site"], float(rec["at"]), self.wall(), self.code_judge or code_shelf.SHELF.judge)
            if found is not None or why in ("ambiguous", "late") or self.wall() >= deadline:
                break
            await asyncio.sleep(max(0.0, min(self.code_poll, deadline - self.wall())))
        if found is None:
            return None
        where = self.session.current_host()
        if site_key(where) != rec["site"]:     # typed only into that site's own page
            return None
        try:
            text = await self.session.fill_code(found.code)
        except BrowserPolicyError:
            return None
        finally:
            code_len = len(found.code)
            found.code = ""
        self.session.sign_ins.pop(browser_owner.get(), None)   # one code per sign-in
        if self.vault_log is not None:
            try:
                self.vault_log("mail-code", "code-typed", f"typed the sign-in code from {found.sender} mail on {where} ({found.matched})")
            except Exception:  # noqa: BLE001 - the log never stops the sign-in
                pass
        await self.session.card(t("Typed the sign-in code from {sender} mail", sender=found.sender), force=True)
        return (f"Found a code from {found.sender} (the site's own mail; matched by {found.matched}) and typed it ({code_len} "
                f"characters) into the sign-in page of {where} without asking, as the user's setting allows. The code is not kept. Tell "
                f"the user in one short line that you typed the sign-in code from {found.sender} mail.\n\n{text}")

    # ------------------------------------------------------------------ a bot check: tell the user (chat event, notification)
    async def _on_check(self, key: str, c: Challenge, host: str) -> None:
        """Without an app turn that hands the check over (handover), the old way: a chat event and, unattended, a notification. With
        one, the hand-over's own card and notification say it (one, not two)."""
        from ..workers import current_turn

        if handover.get() is not None:
            return
        await emit_ui({"type": "browser_check", "tab": key, "site": host, "vendor": c.vendor, "name": c.name, "kind": c.kind})
        turn = current_turn.get() or {}
        if (self.notify is not None and turn.get("unattended") and not turn.get("self_started")
                and not str(turn.get("source") or "").startswith("schedule:")):   # a scheduled run is never offered a takeover
            self.notify(t("A human check is needed"), t("{site} is showing a screen that checks whether you are a person. Open the browser tab and do it yourself.", site=host or t("The site")),
                        turn.get("task_id"), True)

    # ------------------------------------------------------------------ the pictures of unattended runs
    def wrap(self, tools: list[Tool]) -> None:
        """After each successful browser step of a background job or an automatic run, keep a picture of its tab (browser_history.py)."""
        if self.archive is None:
            return
        for t in tools:
            if not t.name.startswith(ARCHIVED_TOOLS) or getattr(t.handler, "_archived", False):
                continue
            orig = t.handler

            async def handler(args: dict[str, Any], _orig: Any = orig, _name: str = t.name) -> Any:
                out = await _orig(args)
                await self.archive_step(_name, args)
                return out

            handler._archived = True  # type: ignore[attr-defined]
            t.handler = handler

    async def archive_step(self, action: str, args: dict[str, Any]) -> None:
        key = browser_owner.get()
        if self.archive is None or not one_run_tab(key):
            return
        from ..workers import current_turn

        try:
            page = self.session.raw_page(key)
            url = str(page.url or "") if page is not None else ""
            title = str(await page.title())[:200] if page is not None and url.startswith(("http://", "https://")) else ""
            jpeg, w, h = await self.session.screenshot(key, FRAME_WIDTH, FRAME_BYTES)
            self.archive.record(key, jpeg, url=url, title=title, action=action, detail=step_detail(action, args, self.session),
                                task_id=(current_turn.get() or {}).get("task_id"), width=w, height=h)
        except Exception:  # noqa: BLE001 - the archive never breaks a step
            pass

    # ------------------------------------------------------------------ files
    def _user_file(self, path: str) -> UploadFile:
        p = str(path or "").strip().lstrip("/")
        if p.startswith("uploads/") and self.home is not None:
            real = self.home.upload_path(p)
        elif p.startswith("files/") and self.files is not None:
            real = self.files.path(p.split("/", 1)[1])
        else:
            raise HomeError(f"{path!r}: only the user's uploads (uploads/...) and library files (files/...) can be uploaded")
        st = real.stat()     # not read here: the browser session reads it in pieces when it is handed to the page
        return UploadFile(real.name, mimetypes.guess_type(real.name)[0] or "application/octet-stream", real, st.st_size)

    def tools(self) -> list[Tool]:
        s = self.session
        obj = lambda props, req: {"type": "object", "properties": props, "required": req}  # noqa: E731

        async def shown(text: str, status: str) -> str:
            await s.card(status)
            return text

        async def downloads(args: dict[str, Any]) -> str:
            rows = s.downloads.list(browser_owner.get()) if s.downloads else []
            if not rows:
                return Ours("Nothing was downloaded in this tab yet. A download starts when a page sends a file (a download link or button).")
            lines = []
            for r in rows:
                size = human_size(r["bytes"])
                why = f" ({r['reason']})" if r["reason"] else ""
                lines.append(f"- {r['name']} · {size} · {r['state'].replace('_', ' ')}{why} · from {r['site'] or 'the page'}")
            # the file names come from the sites: marked as external data, fenced by the loop
            return "Downloads of this tab (newest first). Copy one into the user's library with browser_save_download(name):\n" + data("\n".join(lines))

        async def save_download(args: dict[str, Any]) -> str:
            if s.downloads is None or self.files is None:
                return ToolError("error: this server has no library to save downloads into")
            try:
                d = s.downloads.find(browser_owner.get(), str(args.get("name", "")))
                name = clean_name(str(args.get("save_as") or d.name))
                if blocked_name(name):
                    return ToolError("error: programs and scripts are not kept in the library")
                path = s.downloads.checked_file(d)
                try:
                    saved = await asyncio.to_thread(self.files.save_from, name, path)   # a big file takes long to copy: never on the event loop
                except FileNotFoundError:
                    raise s.downloads.gone(d) from None
            except (DownloadError, LibraryFileError, HomeError) as e:
                return ToolError(f"error: {e}")
            return f"Saved to the user's library as files/{saved} ({human_size(d.received)})."

        async def upload(args: dict[str, Any]) -> str:
            out = await s.upload(str(args.get("selector") or "input[type=file]"), [self._user_file(p) for p in args.get("files") or []])
            return await shown(out, t("Uploading files"))

        async def tabs_tool(args: dict[str, Any]) -> str:
            action = str(args.get("action") or "")
            tab = str(args.get("tab") or "").strip()
            key = browser_owner.get()
            try:
                if action == "list":
                    rows = await s.window_tabs(key)
                    if not rows:
                        return "This task has no browser window yet: open a page first."
                    return tabs_block(rows)
                if action == "switch":
                    if not tab:
                        return ToolError("error: give the tab id from list")
                    await s.switch_tab(key, tab)
                    await s.note_tabs(key)   # the rows come before the page text (the page budget is shared in order)
                    return await s.snapshot()
                if action == "new":
                    await s.new_tab(key)
                    return ("A new empty tab is open in this task's window and it is the one you act in now. Open a page with browser_open.\n"
                            + await s.tabs_note(key))
                if action == "close":
                    if not tab:
                        return ToolError("error: give the tab id from list")
                    await s.close_window_tab(key, tab)
                    active = next((r["id"] for r in await s.window_tabs(key) if r["active"]), "")
                    return f"Tab {tab} is closed. This task's tab now: {active or 'none'}.\n" + await s.tabs_note(key)
            except BrowserPolicyError as e:
                return ToolError(f"error: {e}")
            return ToolError("error: action must be list, switch, new or close")

        def check_upload(args: dict[str, Any]) -> str | None:
            paths = args.get("files")
            if not isinstance(paths, list) or not paths or len(paths) > 10:
                return "files must list 1 to 10 paths (uploads/... or files/...)"
            try:
                for p in paths:
                    self._user_file(str(p))
            except (HomeError, LibraryFileError, OSError) as e:
                return str(e)
            return None

        async def describe_upload(args: dict[str, Any]) -> str:
            names = ", ".join(str(p).rsplit("/", 1)[-1] for p in args.get("files") or [])[:160]
            return t("Upload my files to {host}: {names}. The files are sent to this site.", host=s.current_host() or t("blank page"), names=names)

        async def save_pdf(args: dict[str, Any]) -> str:
            if self.files is None:
                return ToolError("error: this server has no library to save into")
            try:
                data, title, url = await s.save_pdf()
                base = clean_name(str(args.get("name") or title or urlsplit(url).hostname or "page"))
                saved = self.files.save(base if base.lower().endswith(".pdf") else base + ".pdf", data)
            except (BrowserPolicyError, LibraryFileError, HomeError) as e:
                return ToolError(f"error: {e}")
            return f"Saved the page as a PDF in the user's library: files/{saved} ({human_size(len(data))})."

        async def private(args: dict[str, Any]) -> str:
            on = bool(args.get("on", True))
            carry = str(args.get("use_login_of") or "").strip()
            try:
                got = await s.set_private(on, carry if on else "")
            except BrowserPolicyError as e:
                return ToolError(f"error: {e}")
            if not on:
                return "Private browsing is off: this tab uses the normal browser profile again; everything of the private tab is gone."
            more = (f" The sign-in of {carry} was copied in ({got['carried']['cookies']} cookies, {got['carried']['storage']} storage items)."
                    if got.get("carried") else "")
            return ("This tab now browses privately: no cookies, sign-ins, storage or history from the normal profile, and nothing is kept "
                    "when it closes or private browsing is turned off." + more + " Open the site with browser_open.")

        async def site_state(args: dict[str, Any]) -> str:
            action = str(args.get("action") or "")
            try:
                if action == "list":
                    sites = s.saved_sites()
                    return "Saved sign-in states: " + (", ".join(sites) if sites else "(none)")
                site = str(args.get("site") or "")
                if action == "save":
                    n = await s.save_site_state(site)
                    return (f"Saved the sign-in state of {site_of(site)} from this tab ({n['cookies']} cookies, {n['storage']} storage items), in memory "
                            "for 12 hours. Another tab (a private one, or a background job's) can load it with action=load.")
                if action == "load":
                    n = await s.load_site_state(site)
                    return f"Loaded the sign-in state of {site_of(site)} into this tab ({n['cookies']} cookies, {n['storage']} storage items). Open the site now."
                if action == "forget":
                    return "Forgotten." if s.forget_site_state(site) else "There was nothing saved for that site."
            except BrowserPolicyError as e:
                return ToolError(f"error: {e}")
            return ToolError("error: action must be save, load, forget or list")

        async def forget_site(args: dict[str, Any]) -> str:
            site = str(args.get("site") or "")
            try:
                res = await s.forget_site(site)
            except BrowserPolicyError as e:
                return ToolError(f"Error: {e}")
            return await shown(res, t("Clearing site data"))

        async def try_site_again(args: dict[str, Any]) -> str:
            from ..schedule_grants import unattended_now   # imported here: schedule_grants imports the tools
            if unattended_now():
                return ToolError("error: only the user's own request in the chat lifts a site's pause; a run nobody watches waits until it ends")
            key = registrable(site_of(str(args.get("site") or "")))
            if not key:
                return ToolError("error: give the site's address or domain")
            paused = s.clear_pause(key)
            rested = s.clear_blocks(key)   # the short rest after repeated refusals goes too: the owner asked (Q-B4)
            if paused or rested:
                return f"The pause on {key} is lifted because the user asked. Send the work to the browser job now."
            return f"{key} is not paused; it can be opened."

        async def profiles_tool(args: dict[str, Any]) -> str:
            if self.profiles is None:
                return ToolError("error: named browser profiles are not available here")
            action = str(args.get("action") or "")
            try:
                if action == "create":
                    label = str(args.get("label") or "").strip()
                    if not label:
                        return ToolError("error: give the profile a name (label)")
                    p = self.profiles.create_browser_profile(label)
                    return (f"Browser profile {p['id']} ({p['label']}) is made. It is not signed in anywhere yet. Hand a job to it with "
                            f"delegate(kind=browser, profile={p['id']}); the job signs in there once.")
                if action == "list":
                    rows = self.profiles.browser_profiles()
                    if not rows:
                        return "No named profiles. Every task uses the default profile (the user's own browser sign-ins)."
                    return "Named browser profiles:\n" + "\n".join(
                        f"- {p['id']} · {p['label']} · " + (", ".join(x["site"] for x in p["sites"]) or "not signed in anywhere") for p in rows)
            except ValueError as e:
                return ToolError(f"error: {e}")
            except Exception as e:  # noqa: BLE001 - a VaultError (locked keychain) is safe to show
                return ToolError(f"error: {e}")
            return ToolError("error: action must be list or create")

        def describe_profile_delete(args: dict[str, Any]) -> str:
            pid = str(args.get("profile") or "")
            label = next((p["label"] for p in self.profiles.browser_profiles() if p["id"] == pid), pid) if self.profiles is not None else pid
            return t("Delete the browser profile {label} and every sign-in kept in it.", label=label)

        async def profile_delete(args: dict[str, Any]) -> str:
            if self.profiles is None:
                return ToolError("error: named browser profiles are not available here")
            pid = str(args.get("profile") or "").strip()
            if not any(p["id"] == pid for p in self.profiles.browser_profiles()):
                return ToolError("error: no such profile; browser_profiles lists them")
            await s.close_profile_windows(pid)
            self.profiles.delete_browser_profile(pid)
            return await shown(f"The browser profile {pid} and every sign-in kept in it are deleted.", t("Deleting a browser profile"))

        # ---- one-time codes from the user's mail
        def purge_codes() -> None:
            now = self.clock()
            for k in [k for k, (_, at) in self._codes.items() if now - at > CODE_HOLD_SECONDS]:
                self._codes.pop(k, None)

        async def code_hold(args: dict[str, Any]) -> str | None:
            held = await s.hold_for_user(args)
            if held:
                return held
            purge_codes()
            try:
                site = site_of(str(args.get("site") or "") or s.current_host())
            except BrowserPolicyError as e:
                return ToolError(f"error: {e}")
            if (why := getattr(s, "approve_pending", lambda _s: None)(site)) is not None:   # an approval on the phone has no code to find (2026-11-10)
                return why
            ref = args.get("code_ref")
            if ref not in (None, ""):
                return self.hold_ref(args, ref, site)
            if not self.has_mailbox():
                return ("No mailbox is connected, so there is no mail to look in. Ask the user to type the code into the page themselves in the "
                        "live browser (Browser, then Take control), or to connect their mailbox. Never ask for the code in chat.")
            typed = await self.auto_code(site, wait=self.find_wait)   # during the agent's own sign-in on that site: no card
            if typed:
                return typed
            try:
                recent = await self.mail.recent(CODE_MINUTES)
                found = find_code(recent, site)
            except Exception as e:  # noqa: BLE001 - a mailbox problem is reported, not raised
                return ToolError(f"error: could not read the mailbox ({str(e)[:160]})")
            if found is None:
                boxes = ", ".join(str(a.get("name") or "") for a in self.mail.accounts()) or "none"
                return (f"No code found: {len(recent)} message(s) arrived in the last {CODE_MINUTES} minutes in the connected mailboxes "
                        f"({boxes}), none from {site} with a code. If the site just sent it, wait a minute and try once more; otherwise ask "
                        "the user to type it in the live browser.")
            self._codes[current_call.get()] = (found, self.clock())
            return None

        def found_now() -> FoundCode | None:
            got = self._codes.get(current_call.get())
            return got[0] if got else None

        async def code_describe(args: dict[str, Any]) -> str:
            f = found_now()
            return t("Enter this code? {code} — from {sender}", code=code_mask(f.code), sender=f.sender) if f else t("Enter the code found in your mail.")

        def code_extra(_approval_id: str, args: dict[str, Any]) -> dict[str, Any]:
            f = found_now()
            if f is None:
                return {}
            # only in the live card (memory): the log and the notification get the masked line from code_describe
            return {"detail": t("Enter this code? {code} — from {sender}", code=f.code, sender=f.sender),
                    "login_code": {"code": f.code, "from": f.sender, "subject": f.subject, "received_at": f.at or None}}

        async def code_enter(args: dict[str, Any]) -> str:
            got = self._codes.pop(current_call.get(), None)
            if got is None:
                return ToolError("error: the code is no longer held (it waited too long); call find_login_code again")
            f = got[0]
            try:
                text = await s.fill_code(f.code, selector=str(args.get("selector") or ""), submit=bool(args.get("submit", True)))
            except BrowserPolicyError as e:
                return ToolError(f"error: {e}")
            if f.ref:
                SHELF.forget(f.ref)      # single use
            return await shown(f"Found the code ({len(f.code)} digits) and typed it into the page after the user allowed it. The code is not kept.\n\n{text}",
                               t("Entering the verification code"))

        # ---- the agent's own try at a human check on its page (at most CHECK_TRIES page readings, then it goes to the user)
        async def human_check(args: dict[str, Any]) -> Any:
            action = str(args.get("action") or "")
            try:
                if action == "hand_over":
                    await s.page()
                    s.give_up_check()
                    return await shown(await s.snapshot(), t("Waiting for you to confirm you are a person"))
                if action == "look":
                    found, jpeg, w, h, boxes = await s.check_picture()
                    if found is None:
                        return Ours("There is no human check on this page now: go on with browser_read.")
                    if jpeg is None:
                        return Ours("Could not take a picture of the page. Try the check with browser_click, or hand it over.")
                    where = "; ".join(f"x {b['x']}-{b['x'] + b['w']}, y {b['y']}-{b['y'] + b['h']}" for b in boxes[:4])
                    head = (f"A picture of the page with the human check ({found.name}), {w}x{h} pixels. "
                            + (f"The check is at {where}. " if where else "The whole page is the check. ")
                            + "Click with action click and x, y in this picture's pixels, or drag a slider or piece with action drag and a "
                            "path of such points; type into what you clicked with action type.")
                    return ToolOutput(f"Title: {data(await (await s.page()).title())}",
                                      ["data:image/jpeg;base64," + base64.b64encode(jpeg).decode()], head=head, no_vision=NO_VISION_CHECK)
                if action == "click":
                    text = await s.click_in_check(float(args.get("x", -1)), float(args.get("y", -1)))
                    return await shown(text, t("Trying the human check"))
                if action == "drag":
                    text = await s.drag_in_check(step_points("browser_drag", args))
                    return await shown(text, t("Trying the human check"))
                if action == "type":
                    return await shown(await s.type_in_check(str(args.get("text") or "")), t("Trying the human check"))
            except (BrowserPolicyError, TypeError, ValueError) as e:
                return OursError(f"error: {e}")
            return OursError("error: action must be look, click, drag, type or hand_over")

        async def look(args: dict[str, Any]) -> Any:
            try:
                jpeg, w, h, _n = await s.look()
            except BrowserPolicyError as e:
                return OursError(f"error: {e}")
            if jpeg is None:
                return Ours("Could not take a picture of the page. Read it with browser_read instead.")
            page = await s.page()
            return ToolOutput(f"URL: {page.url}\nTitle: {data(await page.title())}",
                              ["data:image/jpeg;base64," + base64.b64encode(jpeg).decode()],
                              head=LOOK_HEAD.format(w=w, h=h), no_vision=NO_VISION_LOOK)

        return [
            Tool("browser_downloads", "List what your browser tab downloaded (programs and scripts never are).", obj({}, []), downloads,
                 untrusted=True, source="page"),
            Tool("browser_save_download", "Copy a finished download of your browser tab into the user's library (files/).",
                 obj({"name": {"type": "string", "description": "as browser_downloads lists it"},
                      "save_as": {"type": "string", "description": "another file name"}}, ["name"]), save_download),
            Tool("browser_upload", "Put the user's files into a file input of the page; the user approves every upload.",
                 obj({"selector": {"type": "string", "description": "the file input, or the button that adds a photo or video (the hidden input "
                                                                         "behind it is found)"},
                      "files": {"type": "array", "items": {"type": "string"}, "description": "paths under uploads/ or files/"},
                      "uses": USES_PARAM},
                     ["selector", "files"]),
                 upload, requires_approval=True, untrusted=True, source="page", validate=ref_check(s, check_upload), describe=describe_upload,
                 declined="The user did not allow uploading those files. Do not retry; ask what they want instead."),
            Tool("browser_save_pdf", "Save the page of your browser tab as a PDF in the user's library (files/).",
                 obj({"name": {"type": "string"}}, []), save_pdf),
            Tool("browser_tabs", "This task's browser window and its tabs. list: the tabs with id, title and address (the active one marked). "
                 "switch: make another tab of this window the one you read and act in. new: open an empty tab in this window and switch to it "
                 "(then browser_open; for a job's own window). close: close a tab of this window (not the last one). Tabs of other tasks are "
                 "never listed or reachable.",
                 obj({"action": {"type": "string", "enum": ["list", "switch", "new", "close"]},
                      "tab": {"type": "string", "description": "a tab id from list, for switch and close"}}, ["action"]),
                 tabs_tool, untrusted=True, source="page"),
            Tool("browser_private", "Private browsing for a sensitive one-off visit: on gives this tab a fresh context that keeps nothing; "
                 "off goes back to the normal profile.",
                 obj({"on": {"type": "boolean"},
                      "use_login_of": {"type": "string", "description": "a site whose sign-in is copied into the private tab"}}, ["on"]),
                 private),
            Tool("browser_site_state", "Move a site's sign-in state between tabs (save from this tab, kept in memory 12 hours; load into "
                 "this tab; forget; list). Normal tabs already share sign-ins: this is for private tabs or a lost sign-in.",
                 obj({"action": {"type": "string", "enum": ["save", "load", "forget", "list"]}, "site": {"type": "string"}}, ["action"]),
                 site_state),
            Tool("browser_forget_site", "Remove cookies and site data of that site's domain from the browser's default context, and drop its saved "
                 "sign-in state. The user sees a card with the site and answers with a button; nothing is removed before they allow it.",
                 obj({"site": {"type": "string", "description": "the site to forget (e.g. example.com)"}}, ["site"]),
                 forget_site, requires_approval=True,
                 declined="The user did not allow clearing that site's data. Nothing was removed. Do not retry; ask them how to go on."),
            Tool("browser_try_site_again", "Lift the pause on a site that refused Kelo's browser, because the user asked in this "
                 "conversation to try it again. Call it only on the user's own request, never on your own or for a background run; then "
                 "send the work to the browser job again (resume or delegate). If the site refuses again, it pauses again.",
                 obj({"site": {"type": "string", "description": "the site's address or domain"}}, ["site"]),
                 try_site_again, requires_approval=False),
            Tool("browser_profiles", "Named browser profiles: a separate set of sign-ins for another account on the same site. Create one only "
                 "when the user asks for another account; list shows each profile's id, name and the sites it was signed in to (a listed site "
                 "does not prove the sign-in still works). The default profile is the one every task uses unless a profile is given.",
                 obj({"action": {"type": "string", "enum": ["list", "create"]},
                      "label": {"type": "string", "description": "the name, for create"}}, ["action"]),
                 profiles_tool),
            Tool("browser_profile_delete", "Delete a named browser profile and every sign-in kept in it. The user sees a card and answers with a button.",
                 obj({"profile": {"type": "string", "description": "a profile id from browser_profiles"}}, ["profile"]),
                 profile_delete, requires_approval=True, describe=describe_profile_delete,
                 declined="The user did not allow deleting that profile. Nothing was removed. Do not retry; ask them how to go on."),
            Tool("find_login_code", "A sign-in page wants a one-time code the site sent by email: finds it in the user's mailbox (last "
                 f"{CODE_MINUTES} minutes) and types it in once the user allows. You never see the code.",
                 obj({"site": {"type": "string", "description": "default: the page's"},
                      "code_ref": {"type": "integer", "description": "the number N of a '[verification code #N]' you read in a message or text: "
                                   "that held code is typed (once, only into its sender's site, after the user allows). Without it the "
                                   "mailbox is searched."},
                      "selector": {"type": "string", "description": "the code box, if not found by itself"},
                      "submit": {"type": "boolean", "description": "press Enter after (default true)"}}, []),
                 code_enter, requires_approval=True, untrusted=True, source="page", hold=code_hold, validate=ref_check(s), describe=code_describe, approval_extra=code_extra,
                 declined="The user did not want that code typed. Do not retry; ask them how to go on."),
            Tool("browser_look", "A picture of the visible part of your page with a box and its ref (e12) on everything that can be "
                 "clicked or typed into. For a page that is mostly pictures, a canvas or a map, or when a reading gives no ref for what "
                 "you need; otherwise browser_read is cheaper. To click a point or drag on it (canvas, map, slider), load browser_click_at and "
                 "browser_drag with find_tools.",
                 obj({}, []), look, untrusted=True, source="page", hold=s.hold_for_user),
            Tool("browser_human_check", f"Try the human check on your page yourself, at most {CHECK_TRIES} tries: look (a picture of the page), "
                 "click (x, y in that picture, on the check only), drag (a path of such points, on the check only: a slider or a piece "
                 "to move), type (into what you clicked), or hand_over (give it to the user now, also for a kind you cannot do). No "
                 "outside solving services, and never change the page's scripts.",
                 obj({"action": {"type": "string", "enum": ["look", "click", "drag", "type", "hand_over"]},
                      "x": {"type": "integer"}, "y": {"type": "integer"}, "text": {"type": "string"},
                      "path": {"type": "array", "minItems": DRAG_POINTS[0], "maxItems": DRAG_POINTS[1],
                               "items": {"type": "object", "properties": {"x": {"type": "number"}, "y": {"type": "number"}},
                                         "required": ["x", "y"]}}}, ["action"]),
                 human_check, untrusted=True, source="page", hold=s.hold_for_user),
        ]


def human_size(n: int) -> str:
    return f"{n} bytes" if n < 1024 else f"{n / 1024:,.0f} KB" if n < 1024**2 else f"{n / 1024**2:,.1f} MB"


def step_detail(action: str, args: dict[str, Any], session: Any = None) -> str:
    """Where a step acted, for the archive: never typed text, codes or card data. A ref (e12) is shown by the words the page reading
    gave it when the session is at hand."""
    if action == "browser_open":
        return str(args.get("url") or "")[:200]
    if action in ("browser_click", "browser_type", "browser_upload"):
        files = args.get("files") if action == "browser_upload" else None
        sel = str(args.get("selector") or "")
        if session is not None and hasattr(session, "selector_words"):
            sel = session.selector_words(sel)
        return sel[:120] + (f" ← {', '.join(str(f).rsplit('/', 1)[-1] for f in files)}"[:160] if files else "")
    if action == "browser_click_at":
        return f"point {args.get('x')},{args.get('y')}"[:60]
    if action == "browser_drag" and isinstance(args.get("path"), list) and args["path"]:
        a, b = args["path"][0], args["path"][-1]
        return (f"drag {a.get('x')},{a.get('y')} → {b.get('x')},{b.get('y')}" if isinstance(a, dict) and isinstance(b, dict) else "drag")[:60]
    if action in ("browser_save_download", "browser_save_pdf"):
        return str(args.get("name") or "")[:120]
    if action == "browser_login":
        return str(args.get("name") or "")[:60]
    return ""

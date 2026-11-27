"""The app's download / delete of the Claude and agy sidecars.

The updater does the Docker part (updater_service /cli); the server only passes fixed commands on
and never controls a container.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from . import balances, i18n, review
from .api.provider_policy import CONSENT_VERSION
from .i18n import N_, t
from .models import forget
from .providers import cli_manage, cli_remote, get_provider
from .providers import cli_update
from .providers.cli_remote import NOT_ANSWERING, NOT_DOWNLOADED, NOT_HERE, say
from .providers.cli_status_cache import COLD_WAIT
from .server_updates import OFFER_FRESH, UpdaterClient, UpdaterDown
from .updates import _size

SIDECARS = {cli_manage.CLAUDE: "claude", cli_manage.AGY: "agy"}

# The sentences about the download itself; the ones about where Claude / Antigravity can be had are cli_remote's (one set).
OWNER_ONLY = N_("Only the owner's device can download or delete it")
DISK = N_("Not enough free space on the computer the Kelo server is installed on: {need} needed, {free} free")
BUSY_UPDATE = N_("An update or another download is running on your Kelo server. Try again when it finishes")
MAIN_MODEL = N_("This is your main model. Choose another main model first")
FAILED = N_("The download did not finish ({detail})")
START_FAILED = N_("The download could not start ({detail})")
REMOVE_FAILED = N_("Deleting did not finish ({detail})")
LEFT_BEHIND = N_("Deleted, but something was left behind ({detail})")
# the configured updater did not answer just now (restarting itself, busy): never "no updater" (NOT_HERE); said without a name
NOT_CHECKED = N_("Your Kelo server can't check this right now. Try again in a moment.")
CACHE = 5.0   # seconds an updater answer, or its failure, is used again (the number section 6.2 of the brief gave the view)
NOT_READY = ("absent", "failed", "downloading", "removing")   # not on the server (yet): NOT_DOWNLOADED


class CliDownloads:
    """The app's download / delete of the Claude and agy sidecars. The updater does the Docker part (updater_service /cli); the server
    only passes fixed commands on and never controls a container."""

    def __init__(self, client: UpdaterClient, settings: Any, store: Any, cli_statuses: Any, provider_key: Any,
                 *, usage_cache: dict[str, Any] | None = None, clock: Callable[[], float] = time.time):
        self.client = client
        self.settings = settings
        self.store = store
        self._cli_statuses = cli_statuses
        self.provider_key = provider_key
        self.usage_cache = usage_cache if usage_cache is not None else {}
        self.clock = clock
        self._cached_view: dict[str, Any] | None = None
        self._cached_at: float | None = None                       # when the cached answer was ASKED; None: nothing read yet
        self._good: tuple[dict[str, Any] | None, float] = (None, 0.0)   # the updater's last real answer and when it was asked
        self._reading: asyncio.Future[dict[str, Any] | None] | None = None
        self._waited: asyncio.Future[dict[str, Any] | None] | None = None   # the read in flight whose one bounded wait is used up
        self._updater_state = "yes"   # the last read: "yes" (answered), "no_cli" (an updater without /cli), "down" (did not answer)

    @property
    def cli_statuses(self) -> Any:
        if callable(self._cli_statuses):
            return self._cli_statuses()
        return self._cli_statuses

    def resolve_name(self, name: str) -> str | None:
        """The registry's own name for a subscription CLI, or None. Only the registry resolves names (aliases included),
        so "claude" stays the API provider."""
        try:
            real = get_provider(name).name
        except (KeyError, ValueError):
            return None
        return real if real in SIDECARS else None

    def consent_of(self, name: str) -> dict[str, Any] | None:
        try:
            v = json.loads(self.store.meta(f"consent:{name}") or "null")
        except ValueError:
            return None
        return v if isinstance(v, dict) and v.get("version", 0) >= CONSENT_VERSION else None

    async def updater_view(self, *, fresh: bool = False, wait: float | None = None) -> dict[str, Any] | None:
        """GET /cli (both CLIs in one answer), or None; `why_none()` then says why. One read at a time is shared by every caller, and
        its answer is used again for CACHE seconds. `fresh` (before an action): a read of its own, waited for to its end
        (UpdaterClient's own timeout); None when it did not answer. `wait` (the list, a row, a choice): the read in flight is waited
        for at most that long ONCE (cli_status_cache.COLD_WAIT); every later caller during the same read answers at once. When the
        configured updater does not answer (now, or within the wait), the last real answer is used while it is younger than
        server_updates.OFFER_FRESH (an outage such as the updater restarting itself is not "no updater")."""
        if not self.client.configured:
            return None
        asked = self.clock()
        if not fresh and self._cached_at is not None and asked - self._cached_at < CACHE:
            # the cache holds nothing or the last good answer (_remember): its age is checked on every hit too, so the stand-in a
            # failed read kept is not used past OFFER_FRESH
            return None if self._cached_view is None else self._last_good()
        if fresh:
            task = asyncio.ensure_future(self._read(asked, keep_last=False))
        else:
            if self._reading is None or self._reading.done():
                self._reading = asyncio.ensure_future(self._read(asked, keep_last=True))
            task = self._reading
        if wait is None:
            return await asyncio.shield(task)
        if task is self._waited:
            return self._last_good()
        try:
            return await asyncio.wait_for(asyncio.shield(task), wait)
        except asyncio.TimeoutError:
            self._waited = task
            self._updater_state = "down"
            return self._last_good()

    def why_none(self) -> str:
        """Why updater_view gave None: "none" (this copy has no updater, or one without the download commands: NOT_HERE) or "down"
        (the configured updater did not answer just now and nothing fresh is known: NOT_CHECKED)."""
        return "down" if self.client.configured and self._updater_state == "down" else "none"

    def _last_good(self) -> dict[str, Any] | None:
        body, at = self._good
        return body if body is not None and self.clock() - at < OFFER_FRESH else None

    async def _read(self, asked: float, *, keep_last: bool) -> dict[str, Any] | None:
        try:
            code, body = await self.client.call("GET", "/cli")
        except Exception:   # down, refused, timed out, an answer that is no JSON: not answering NOW
            code, body = 0, None
        if code == 200 and isinstance(body, dict):
            self._updater_state = "yes"
            self._remember(body, asked)
            return body
        if code == 404:   # an updater older than the download commands: this copy cannot download from the app
            self._updater_state = "no_cli"
            self._remember(None, asked)
            return None
        self._updater_state = "down"
        if not keep_last:   # an action's own read: the action is refused (NOT_CHECKED); the list keeps what it knew
            return None
        got = self._last_good()
        self._remember(got, asked, real=False)   # the cache waits CACHE before the next read; the last good keeps its own age
        return got

    def _remember(self, got: dict[str, Any] | None, asked: float, *, real: bool = True) -> None:
        """The newest question wins: an answer to an older question (a read that began before an action) never replaces a newer one.
        Only a real answer of the updater (`real`) becomes the last good answer, stamped with when it was asked: a failed read that
        reuses it never makes it younger, so it ends after OFFER_FRESH. The cached view is therefore None or the last good answer."""
        if self._cached_at is not None and asked < self._cached_at:
            return
        self._cached_view, self._cached_at = got, asked
        if got is not None and real:
            self._good = (got, asked)

    def can_download_now(self) -> bool:
        """downloadable_here without a wait, for a sentence said right after a call that failed (cli_remote.too_old_text): an updater
        is configured and its last read did not say it lacks the download commands."""
        return self.client.configured and self._updater_state != "no_cli"

    async def downloadable_here(self) -> bool:
        """Whether the app can download Claude / Antigravity on this copy: it has an updater with the download commands. One that does
        not answer right now still counts (an outage is not "no updater", R8-1); an extra copy, or an updater without /cli, does not."""
        return await self.updater_view(wait=COLD_WAIT) is not None or self.why_none() == "down"

    def _none_text(self, real: str) -> str:
        return t(NOT_CHECKED) if self.why_none() == "down" else say(NOT_HERE, real)

    async def view(self, name: str, *, owner: bool, cli: dict[str, Any] | None, wait: float | None = COLD_WAIT) -> dict[str, Any]:
        """The download object for GET /api/providers and GET /api/providers/{name}/download."""
        real = self.resolve_name(name)
        if not real or real not in SIDECARS:
            raise HTTPException(404, f"unknown sidecar provider {name!r}")

        cli_key = SIDECARS[real]
        product = cli_update.PRODUCT.get(cli_key, "Claude Code" if cli_key == "claude" else "Antigravity CLI")

        u = await self.updater_view(wait=wait)
        if u is not None:
            u_cli = u.get(cli_key, {})
            state = u_cli.get("state", "absent")
            step = u_cli.get("step")
            raw_err = u_cli.get("error")
            error = t(FAILED, detail=raw_err) if (state == "failed" and raw_err) else (raw_err if state == "failed" else None)
            remove_error = u_cli.get("remove_error")
            if state != "removing" and remove_error:
                error = t(REMOVE_FAILED, detail=remove_error)
            login_removed = bool(u_cli.get("login_removed"))
            warning = t(LEFT_BEHIND, detail=u_cli["warning"]) if u_cli.get("warning") else None
            restart = u_cli.get("restart") is True          # the updater reads the running server's token (one rule, R3-1)
            cancel_late = u_cli.get("cancel_late") is True
            started_at = float(u_cli.get("started_at") or 0.0)
            measured = u_cli.get("measured") or {}
            size = measured.get("bytes")
            took = measured.get("seconds")
            if state == "ready" and not (cli and cli.get("installed")):
                self.cli_statuses.invalidate(real, now=True)
        elif cli_remote.remote_url(real) is None:
            # Native server without Docker / updater
            state = "local"
            step = None
            error = None
            login_removed = False
            warning = None
            started_at = 0.0
            size = None
            took = None
            restart = cancel_late = False                    # no updater: no download here, so no restart
        else:
            state = "ready" if (cli and cli.get("installed")) else "unavailable"
            step = None
            error = None
            login_removed = False
            warning = None
            started_at = 0.0
            size = None
            took = None
            restart = cancel_late = False                    # no updater: no download here, so no restart

        can_manage = bool(owner and u is not None and not self.settings.review_mode)
        if state == "local":
            message = ""
        elif not owner:
            message = t(OWNER_ONLY)
        elif u is None or state == "unavailable":
            message = self._none_text(real)
        else:
            message = ""

        return {
            "state": state,
            "step": step,
            "can_manage": can_manage,
            "message": message,
            "error": error,
            "size": size,
            "took": took,
            "started_at": started_at,
            "product": product,
            "restart": restart,
            "cancel_late": cancel_late,
            "login_removed": login_removed,
            "warning": warning,
        }

    async def unready_text(self, real: str, *, cli: dict[str, Any] | None = None,
                           view: dict[str, Any] | None = None) -> str | None:
        """Why Claude / Antigravity cannot answer here, by the same download state the apps show: not on the server yet
        (NOT_DOWNLOADED), not addable from the app on this server (NOT_HERE), or there but not answering (NOT_ANSWERING); None when
        it is ready and answers (or a native server's own install). One rule for the chat line and the list's hint."""
        if cli is None:
            cli = await self.cli_statuses.get(real)
        v = view or await self.view(real, owner=True, cli=cli)
        if v["state"] in NOT_READY:
            return say(NOT_DOWNLOADED, real)
        if v["state"] == "unavailable":
            return self._none_text(real)
        if v["state"] == "ready" and not (cli and cli.get("installed")):
            return say(NOT_ANSWERING, real)
        return None

    async def choose_refusal(self, real: str) -> tuple[str, bool] | None:
        """Choosing it as the main, fallback or background model (PUT /api/profile): (sentence, downloadable here) while it is not on
        this server: NOT_DOWNLOADED (True: it can be downloaded here, so the consent comes first) or NOT_HERE / NOT_CHECKED (False:
        refused before the consent). A downloaded one that does not answer right now may be chosen (its turn says why)."""
        v = await self.view(real, owner=True, cli=await self.cli_statuses.get(real))
        if v["state"] in NOT_READY:
            return say(NOT_DOWNLOADED, real), True
        if v["state"] == "unavailable":
            return self._none_text(real), False
        return None

    async def start(self, name: str) -> tuple[int, dict[str, Any]]:
        real = self.resolve_name(name)
        if not real or real not in SIDECARS:
            raise HTTPException(404, f"unknown sidecar provider {name!r}")
        u = await self.updater_view(fresh=True)
        if u is None:   # no updater here (NOT_HERE) or it did not answer now (NOT_CHECKED): said before the consent is asked
            raise HTTPException(503, self._none_text(real))
        if self.consent_of(real) is None:
            raise HTTPException(428, f"consent_required:{real}")
        cli_key = SIDECARS[real]
        state = (u.get(cli_key) or {}).get("state")
        if state == "downloading":   # already on its way: the same answer as the first press
            return 202, await self.view(real, owner=True, cli=None)
        if state == "removing":
            raise HTTPException(409, t(BUSY_UPDATE))
        asked = self.clock()
        code, body = await self._updater("POST", f"/cli/{cli_key}/download", real)

        if code in (200, 202):
            self._remember(body if isinstance(body, dict) else None, asked)
            return code, await self.view(real, owner=True, cli=None)
        if code == 409 and body.get("code") == "disk":
            raise HTTPException(409, t(DISK, need=_size(body.get("need")), free=_size(body.get("free"))))
        raise self._refused(code, body, START_FAILED)

    async def _updater(self, method: str, path: str, real: str) -> tuple[int, Any]:
        try:
            return await self.client.call(method, path)
        except UpdaterDown:   # it answered the read just before: not answering now is not "no updater"
            raise HTTPException(503, t(NOT_CHECKED)) from None

    @staticmethod
    def _refused(code: int, body: Any, template: str) -> HTTPException:
        """An updater refusal in the user's words: busy is BUSY_UPDATE; anything else is `template` with the updater's reason."""
        if code == 409 and isinstance(body, dict) and body.get("code") == "busy":
            return HTTPException(409, t(BUSY_UPDATE))
        detail = body.get("detail") if isinstance(body, dict) else None
        return HTTPException(code, t(template, detail=str(detail or f"HTTP {code}")))

    async def remove(self, name: str, *, with_login: bool = False) -> tuple[int, dict[str, Any]]:
        """Delete a CLI. Order (never loses only the sign-in): the updater is asked first; only after it took the job are the
        fallback / background / caches cleared. The sign-in goes with the home volume (remove-with-login), so nothing is signed
        out by this server."""
        real = self.resolve_name(name)
        if not real or real not in SIDECARS:
            raise HTTPException(404, f"unknown sidecar provider {name!r}")
        cli_key = SIDECARS[real]
        action = "remove-with-login" if with_login else "remove"

        u = await self.updater_view(fresh=True)
        if u is None:
            raise HTTPException(503, self._none_text(real))
        state = (u.get(cli_key) or {}).get("state", "absent")

        if state == "downloading":   # the owner cancels the build (also with the checkbox: a cancel removes nothing), R3-5
            asked = self.clock()
            code, body = await self._updater("POST", f"/cli/{cli_key}/cancel", real)
            if code not in (200, 202):   # 200: it had ended meanwhile; the view below says how (ready + cancel_late, or absent)
                raise self._refused(code, body, FAILED)
            self._remember(body if isinstance(body, dict) else None, asked)
            return 202, {"ok": True, "fallback_cleared": False, "background_cleared": False,
                         "download": await self.view(real, owner=True, cli=None)}
        if state == "removing":
            raise HTTPException(409, t(BUSY_UPDATE))
        if state == "failed" and (u.get(cli_key) or {}).get("error"):
            # a failed download, or docker that could not be read (R4-0): say why instead of "not downloaded"
            raise HTTPException(409, t(FAILED, detail=(u.get(cli_key) or {})["error"]))
        if state != "ready":
            raise HTTPException(404, "not downloaded")

        prof = self.store.profile()
        main_prov = self.provider_key((prof.get("provider") or self.settings.provider or "").strip())
        if main_prov == real:
            raise HTTPException(409, "main_model_uses_download: " + t(MAIN_MODEL))

        # A chat or background job streaming to this CLI right now (the server's own count), or the sidecar's busy flag
        st = await cli_manage.cli_status(real)
        if cli_remote.active(real) > 0 or st.get("busy") is True:
            raise HTTPException(409, t(cli_update.BUSY))

        asked = self.clock()
        code, body = await self._updater("POST", f"/cli/{cli_key}/{action}", real)
        if code not in (200, 202):
            raise self._refused(code, body, REMOVE_FAILED)

        # The updater took the job: only now clear what points at this CLI
        self._remember(body if isinstance(body, dict) else None, asked)
        fallback_cleared = bool(prof.get("fallback_provider")) and self.provider_key(prof["fallback_provider"]) == real
        if fallback_cleared:
            self.store.set_profile(fallback_provider="", fallback_model="")
        background_cleared = bool(prof.get("background_provider")) and self.provider_key(prof["background_provider"]) == real
        if background_cleared:
            self.store.set_profile(background_provider="", background_model="")
        forget(real)
        self.usage_cache.pop(real, None)
        cli_manage.forget_status(real)
        self.cli_statuses.invalidate(real, now=True)

        return 202, {
            "ok": True,
            "fallback_cleared": fallback_cleared,
            "background_cleared": background_cleared,
            "download": await self.view(real, owner=True, cli=None),
        }


def routes(router: APIRouter, cd: CliDownloads, require_auth: Any, require_owner: Any) -> None:
    @router.get("/api/providers/{name}/download", dependencies=[Depends(require_auth)])
    async def get_download(name: str, request: Request) -> dict[str, Any]:
        if cd.settings.review_mode:
            raise HTTPException(403, review.UNOFFICIAL_OFF)
        real = cd.resolve_name(name)
        if not real or real not in SIDECARS:
            raise HTTPException(404, f"unknown sidecar provider {name!r}")
        owner = request.state.device_id is None or bool(request.state.device_owner)
        cli = await cd.cli_statuses.get(real)
        return await cd.view(real, owner=owner, cli=cli)

    @router.post("/api/providers/{name}/download", dependencies=[Depends(require_owner)])
    async def post_download(name: str) -> JSONResponse:
        if cd.settings.review_mode:
            raise HTTPException(403, review.UNOFFICIAL_OFF)
        real = cd.resolve_name(name)
        if not real or real not in SIDECARS:
            raise HTTPException(404, f"unknown sidecar provider {name!r}")
        code, view = await cd.start(real)
        return JSONResponse(status_code=code, content=view)

    @router.delete("/api/providers/{name}/download", dependencies=[Depends(require_owner)])
    async def delete_download(name: str, login: str | None = Query(default=None)) -> JSONResponse:
        if cd.settings.review_mode:
            raise HTTPException(403, review.UNOFFICIAL_OFF)
        real = cd.resolve_name(name)
        if not real or real not in SIDECARS:
            raise HTTPException(404, f"unknown sidecar provider {name!r}")
        with_login = login in ("1", "true", "True")
        code, res = await cd.remove(real, with_login=with_login)
        return JSONResponse(status_code=code, content=res)

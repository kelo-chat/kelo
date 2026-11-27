"""Tests for subscription models in the app: always listed, download / delete via the updater, and the removed enable/setup --cli."""

from pathlib import Path

import httpx
import pytest

from assistant.providers import cli_remote
from assistant.providers.types import ChatRequest
from assistant.providers.types import ProviderError
from assistant.server import Settings, create_app
from assistant.store import Store
from test_server import AUTH, Running, scripted, settings

UTOKEN = "u" * 40
TOKEN = "t" * 32
UNOFFICIAL = ("claude-subscription-directsdk-experimental", "antigravity-oauth", "openai-codex", "qwen-oauth", "minimax-oauth")
CLAUDE = "claude-subscription-directsdk-experimental"
MISSING = "The download did not finish"


def _cli(state="absent", **extra):
    """One CLI of the updater's GET /cli, with exactly the fields the real updater answers (pinned by
    test_the_fake_updater_answers_with_the_real_updaters_fields)."""
    return {"state": state, "restart": False, "step": None, "error": None, "started_at": 0.0, "finished_at": 0.0,
            "profile": False, "image": False, "running": False, "login_removed": None, "warning": None, "remove_error": None,
            "cancel_late": False, "measured": {"bytes": None, "seconds": None}, **extra}


class FakeUpdater:
    """The updater's /cli API (cards 1 and 2 contract). remove always answers 202 and the removal finishes when the test says so."""

    def __init__(self):
        self.state = {"claude": _cli(), "agy": _cli()}
        self.calls = []
        self.refuse = None        # "busy" (409), "forbidden" (403), "disk" (409 on download)
        self.disk = {"need": 2390000000, "free": 500000000}
        self.down = False

    def finish_removal(self, cli, *, login_removed=False):
        self.state[cli] = _cli(login_removed=login_removed)

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("down")
        assert request.headers["authorization"] == f"Bearer {UTOKEN}"
        path = request.url.path
        self.calls.append((request.method, path))
        if request.method == "POST":
            assert request.content in (b"{}", b"")
        if path == "/cli":
            return httpx.Response(200, json=self.state)
        for cli in ("claude", "agy"):
            if path == f"/cli/{cli}/download":
                if self.refuse == "disk":
                    return httpx.Response(409, json={"code": "disk", "detail": "disk full", **self.disk})
                if self.refuse == "busy":
                    return httpx.Response(409, json={"code": "busy", "detail": "busy"})
                self.state[cli]["state"] = "downloading"
                self.state[cli]["step"] = "preparing"
                return httpx.Response(202, json=self.state)
            if path in (f"/cli/{cli}/remove", f"/cli/{cli}/remove-with-login"):
                if self.refuse == "busy" or self.state[cli]["state"] == "downloading":   # the updater: a remove never cancels
                    return httpx.Response(409, json={"code": "busy", "detail": "a job is running"})
                if self.refuse == "forbidden":
                    return httpx.Response(403, json={"detail": "owner only"})
                self.state[cli]["state"] = "removing"
                return httpx.Response(202, json=self.state)
            if path == f"/cli/{cli}/cancel":
                if self.state[cli]["state"] == "removing":
                    return httpx.Response(409, json={"code": "busy", "detail": "a removal is running; it cannot be cancelled"})
                if self.state[cli]["state"] == "downloading":
                    return httpx.Response(202, json=self.state)   # the build stops at its next step; the state stays until then
                return httpx.Response(200, json=self.state)       # nothing runs: nothing changed
        return httpx.Response(404, json={})


@pytest.fixture
def fake():
    return FakeUpdater()


def _no_cache(app):
    """The server keeps the updater's GET /cli for 5 s; a test that changes the fake between two reads starts each read fresh."""
    app.state.cli_downloads._cached_at = None


def _app(tmp_path, fake, **kw):
    return create_app(settings(db_path=str(tmp_path / "s.db"), updater_url="http://updater:9400", updater_token=UTOKEN, **kw),
                      tools=[], stream_fn=scripted(), updater_transport=httpx.MockTransport(fake.handler))


async def test_subscription_models_are_listed_without_any_setting(tmp_path, monkeypatch):
    monkeypatch.setenv("ASSISTANT_UNOFFICIAL_PROVIDERS", "0")
    app = create_app(Settings(token=TOKEN, provider="openai", model="m", cdp_host=None, db_path=str(tmp_path / "s.db")),
                     tools=[], stream_fn=scripted())
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        provs = {p["name"]: p for p in (await c.get("/api/providers")).json()}
        for u in UNOFFICIAL:
            assert u in provs


async def test_review_copies_still_hide_refuse_and_cannot_download(tmp_path):
    app = create_app(Settings(token=TOKEN, provider="openai", model="m", cdp_host=None, db_path=str(tmp_path / "s.db"),
                              review_mode=True), tools=[], stream_fn=scripted())
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        provs = {p["name"]: p for p in (await c.get("/api/providers")).json()}
        for u in UNOFFICIAL:
            assert u not in provs
        assert (await c.put("/api/profile", json={"provider": "openai-codex", "model": "m"})).status_code == 403
        assert (await c.post("/api/providers/openai-codex/login/start", json={})).status_code == 403
        assert (await c.get("/api/providers/claude-cli/download")).status_code == 403
        assert (await c.post("/api/providers/claude-cli/download", json={})).status_code == 403
        assert (await c.delete("/api/providers/claude-cli/download")).status_code == 403


async def test_the_claude_row_is_absent_with_no_numbers_before_the_first_download(fake, tmp_path):
    async with Running(_app(tmp_path, fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        provs = {p["name"]: p for p in (await c.get("/api/providers")).json()}
        claude_row = provs[CLAUDE]
        assert "download" in claude_row
        dl = claude_row["download"]
        assert dl["state"] == "absent"
        assert dl["can_manage"] is True
        assert dl["size"] is None
        assert dl["took"] is None
        assert dl["product"] == "Claude Code"

        res = await c.get("/api/providers/claude-cli/download")
        assert res.status_code == 200
        assert res.json() == dl


async def test_the_numbers_are_only_the_updaters_measurement(fake, tmp_path):
    fake.state["claude"]["measured"] = {"bytes": 2390000000, "seconds": 412.5}
    async with Running(_app(tmp_path, fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        res = await c.get("/api/providers/claude-cli/download")
        assert res.status_code == 200
        dl = res.json()
        assert dl["size"] == 2390000000
        assert dl["took"] == 412.5


async def test_download_asks_consent_first_and_only_the_owner_may_start_it(fake, tmp_path):
    app = _app(tmp_path, fake)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        # 1. consent check
        r = await c.post("/api/providers/claude-cli/download", json={})
        assert r.status_code == 428 and "consent_required" in r.json()["detail"]

        # accept consent
        assert (await c.put("/api/providers/claude-cli/consent", json={"accepted": True})).status_code == 200

        # 2. non-owner cannot start download (review copy device)
        rev_app = create_app(settings(db_path=str(tmp_path / "s.db"), updater_url="http://updater:9400", updater_token=UTOKEN, review_mode=True),
                             tools=[], stream_fn=scripted(), updater_transport=httpx.MockTransport(fake.handler))
        async with Running(rev_app) as rev_srv, httpx.AsyncClient(base_url=rev_srv.url, headers=AUTH) as rev_c:
            assert (await rev_c.post("/api/providers/claude-cli/download", json={})).status_code == 403

        # 3. owner starts download
        fake.calls.clear()
        r_owner = await c.post("/api/providers/claude-cli/download", json={})
        assert r_owner.status_code == 202
        assert r_owner.json()["state"] == "downloading"
        assert fake.calls == [("GET", "/cli"), ("POST", "/cli/claude/download")]


async def test_download_on_a_full_disk_says_what_is_needed_and_free(fake, tmp_path):
    fake.refuse = "disk"
    async with Running(_app(tmp_path, fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await c.put("/api/providers/claude-cli/consent", json={"accepted": True})
        r = await c.post("/api/providers/claude-cli/download", json={})
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert "2.2" in detail or "2.3" in detail or "2.4" in detail or "GB" in detail
        assert "500" in detail or "MB" in detail


async def test_without_the_updater_the_row_says_why_and_download_answers_503(tmp_path, monkeypatch):
    monkeypatch.setenv("ASSISTANT_CLI_CLAUDE_URL", "http://claude-cli:9300")
    app = create_app(settings(db_path=str(tmp_path / "s.db"), updater_url="", updater_token=""),
                     tools=[], stream_fn=scripted())
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        r = await c.get("/api/providers/claude-cli/download")
        assert r.status_code == 200
        dl = r.json()
        assert dl["can_manage"] is False
        assert dl["state"] == "unavailable"
        assert dl["message"] == "Claude can't be downloaded in the app on this Kelo server. It is added on the computer the Kelo server is installed on."

        await c.put("/api/providers/claude-cli/consent", json={"accepted": True})
        r_post = await c.post("/api/providers/claude-cli/download", json={})
        assert r_post.status_code == 503
        assert r_post.json()["detail"] == dl["message"]


async def test_delete_refuses_the_main_model_and_clears_fallback_and_background(fake, tmp_path):
    db = tmp_path / "s.db"
    store = Store(db)
    store.set_profile(provider=CLAUDE, model="claude-3-7-sonnet", fallback_provider="agy", fallback_model="gemini")
    fake.state["claude"]["state"] = "ready"
    fake.state["agy"]["state"] = "ready"
    app = _app(tmp_path, fake)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        # main model in use -> 409
        r = await c.delete("/api/providers/claude-cli/download")
        assert r.status_code == 409
        assert "main_model_uses_download" in r.json()["detail"]

        # change main model, delete fallback agy
        await c.put("/api/profile", json={"provider": "openai", "model": "gpt-4o"})
        r_del = await c.delete("/api/providers/agy/download")
        assert r_del.status_code == 202
        body = r_del.json()
        assert body["ok"] is True
        assert body["fallback_cleared"] is True

        prof = (await c.get("/api/profile")).json()
        assert prof["fallback_provider"] == ""


async def test_delete_refuses_while_the_cli_answers_a_chat(fake, tmp_path, monkeypatch):
    from assistant.providers import cli_manage

    async def busy_status(name):
        return {"installed": True, "installable": False, "logged_in": True, "busy": True, "hint": ""}

    monkeypatch.setattr(cli_manage, "cli_status", busy_status)
    fake.state["claude"]["state"] = "ready"
    async with Running(_app(tmp_path, fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        r = await c.delete("/api/providers/claude-cli/download")
        assert r.status_code == 409
        assert "answering a chat right now" in r.json()["detail"]
        assert not any(p.endswith("/remove") for _, p in fake.calls)


async def test_delete_refuses_while_a_stream_to_the_cli_is_open_even_with_an_old_sidecar(fake, tmp_path, monkeypatch):
    fake.state["claude"]["state"] = "ready"   # the status has no busy field here: the server's own count decides
    monkeypatch.setitem(cli_remote._open_streams, CLAUDE, 1)
    async with Running(_app(tmp_path, fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        r = await c.delete("/api/providers/claude-cli/download")
        assert r.status_code == 409
        assert "answering a chat right now" in r.json()["detail"]
        cli_remote._open_streams.pop(CLAUDE, None)
        r2 = await c.delete("/api/providers/claude-cli/download")
        assert r2.status_code == 202


async def test_the_stream_count_drops_after_an_error(monkeypatch):
    monkeypatch.setenv("ASSISTANT_CLI_CLAUDE_URL", "http://claude-cli:9300")
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    req = ChatRequest(model="m", messages=[])
    gen = cli_remote.stream(CLAUDE, req, client=http)
    with pytest.raises(ProviderError):
        async for _ in gen:
            pass
    assert cli_remote.active(CLAUDE) == 0
    await http.aclose()


async def test_delete_during_a_download_sends_cancel_not_remove(fake, tmp_path):
    """R3-5: the updater's /remove never cancels (409 while a download runs); a DELETE during a download is its /cancel, with or
    without the sign-in checkbox, and nothing is cleared."""
    Store(tmp_path / "s.db").set_profile(fallback_provider=CLAUDE, fallback_model="claude-3-7-sonnet")
    fake.state["claude"]["state"] = "downloading"
    fake.state["claude"]["step"] = "building"
    async with Running(_app(tmp_path, fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        for query in ("", "?login=1"):
            r = await c.delete(f"/api/providers/claude-cli/download{query}")
            assert r.status_code == 202
            assert r.json()["download"]["state"] == "downloading"
        assert fake.calls.count(("POST", "/cli/claude/cancel")) == 2
        assert not any(p.startswith("/cli/claude/remove") for _, p in fake.calls)
        assert (await c.get("/api/profile")).json()["fallback_provider"] == CLAUDE


async def test_a_cancel_that_came_too_late_answers_the_real_state(fake, tmp_path):
    """The updater's cancel answers 200 when nothing runs any more; the server still answers 202 + the view, and the view says
    the truth (here: ready with cancel_late), so the app's following of the job ends at once."""
    fake.state["claude"]["state"] = "downloading"
    real = fake.handler

    def ended_meanwhile(request):
        if request.url.path == "/cli/claude/cancel":          # the start ended between the server's look and the cancel
            fake.state["claude"] = _cli("ready", cancel_late=True, profile=True, image=True, running=True)
        return real(request)
    app = create_app(settings(db_path=str(tmp_path / "s.db"), updater_url="http://updater:9400", updater_token=UTOKEN),
                     tools=[], stream_fn=scripted(), updater_transport=httpx.MockTransport(ended_meanwhile))
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        r = await c.delete("/api/providers/claude-cli/download")
        assert r.status_code == 202
        dl = r.json()["download"]
        assert dl["state"] == "ready" and dl["cancel_late"] is True


async def test_delete_keeps_the_sign_in_unless_asked(fake, tmp_path, monkeypatch):
    from assistant.providers import cli_manage
    logged_out = []
    monkeypatch.setattr(cli_manage, "cli_logout", lambda name: logged_out.append(name))
    fake.state["claude"]["state"] = "ready"
    async with Running(_app(tmp_path, fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        r = await c.delete("/api/providers/claude-cli/download")
        assert r.status_code == 202
        assert r.json()["download"]["state"] == "removing"
        assert ("POST", "/cli/claude/remove") in fake.calls
        assert not any(p.endswith("remove-with-login") for _, p in fake.calls)
        assert not logged_out


async def test_delete_with_login_asks_the_updater_then_removes_the_home_volume(fake, tmp_path, monkeypatch):
    """No separate sign-out call any more: the updater's remove-with-login takes the sign-in with the home volume."""
    from assistant.providers import cli_manage
    logged_out = []
    monkeypatch.setattr(cli_manage, "cli_logout", lambda name: logged_out.append(name))
    fake.state["claude"]["state"] = "ready"
    async with Running(_app(tmp_path, fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        r = await c.delete("/api/providers/claude-cli/download?login=1")
        assert r.status_code == 202
        assert ("POST", "/cli/claude/remove-with-login") in fake.calls
        assert not logged_out


async def test_delete_with_login_refuses_the_main_model_like_sign_out(fake, tmp_path):
    db = tmp_path / "s.db"
    store = Store(db)
    store.set_profile(provider=CLAUDE, model="claude-3-7-sonnet")
    fake.state["claude"]["state"] = "ready"
    async with Running(_app(tmp_path, fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        r = await c.delete("/api/providers/claude-cli/download?login=1")
        assert r.status_code == 409
        assert "main_model_uses_download" in r.json()["detail"]


async def test_delete_with_login_changes_nothing_when_the_updater_is_off(fake, tmp_path, monkeypatch):
    from assistant.providers import cli_manage
    logged_out, forgot = [], []
    monkeypatch.setattr(cli_manage, "cli_logout", lambda name: logged_out.append(name))
    monkeypatch.setattr(cli_manage, "forget_status", lambda name: forgot.append(name))
    fake.state["claude"]["state"] = "ready"
    fake.down = True
    async with Running(_app(tmp_path, fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        r = await c.delete("/api/providers/claude-cli/download?login=1")
        assert r.status_code == 503
        assert not logged_out and not forgot
        assert not any(p.endswith("remove-with-login") for _, p in fake.calls)


async def test_delete_with_login_changes_nothing_when_the_updater_refuses(fake, tmp_path, monkeypatch):
    from assistant.providers import cli_manage
    logged_out = []
    monkeypatch.setattr(cli_manage, "cli_logout", lambda name: logged_out.append(name))
    fake.state["claude"]["state"] = "ready"
    db = tmp_path / "s.db"
    Store(db).set_profile(fallback_provider=CLAUDE, fallback_model="claude-3-7-sonnet")
    async with Running(_app(tmp_path, fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        for refuse, status in (("forbidden", 403), ("busy", 409)):
            fake.refuse = refuse
            r = await c.delete("/api/providers/claude-cli/download?login=1")
            assert r.status_code == status
            assert not logged_out
            prof = (await c.get("/api/profile")).json()
            assert prof["fallback_provider"] == CLAUDE   # not cleared: the updater did not take the job


async def test_delete_with_login_asks_the_updater_first_then_clears_the_caches(fake, tmp_path, monkeypatch):
    import assistant.cli_downloads as cd
    from assistant.providers import cli_manage
    events = []
    monkeypatch.setattr(cli_manage, "forget_status", lambda name: events.append("forget_status"))
    monkeypatch.setattr(cd, "forget", lambda name: events.append("forget"))
    fake.state["claude"]["state"] = "ready"
    async with Running(_app(tmp_path, fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        r = await c.delete("/api/providers/claude-cli/download?login=1")
        assert r.status_code == 202
        assert events == ["forget", "forget_status"]


async def test_a_failed_remove_shows_its_reason(fake, tmp_path):
    fake.state["claude"] = _cli("ready", remove_error="the volume is busy")
    async with Running(_app(tmp_path, fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        dl = (await c.get("/api/providers/claude-cli/download")).json()
        assert dl["state"] == "ready"
        assert dl["error"] == "Deleting did not finish (the volume is busy)"


async def test_the_view_takes_restart_from_the_updater(fake, tmp_path, monkeypatch):
    """N-2: the updater reads the running server's token (R3-1), so its `restart` is the only source; this server's own token is
    not looked at, and without an updater there is no download and no restart."""
    app = _app(tmp_path, fake)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        for own in ("r" * 32, ""):
            monkeypatch.setenv("CLI_RUNNER_TOKEN", own)
            for flag in (True, False):
                fake.state["claude"]["restart"] = flag
                _no_cache(app)
                assert (await c.get("/api/providers/claude-cli/download")).json()["restart"] is flag
        fake.state["claude"]["restart"] = True
        fake.down = True
        _no_cache(app)
        dl = (await c.get("/api/providers/claude-cli/download")).json()
        assert dl["restart"] is False      # an updater that stopped answering: its last answer stays (review 3, point 1)


async def test_the_view_passes_cancel_late_and_the_restarting_step(fake, tmp_path):
    """R2-2 / R3-2: the two updater fields the apps read are passed through unchanged (no new text)."""
    app = _app(tmp_path, fake)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        fake.state["claude"] = _cli("downloading", step="restarting")
        dl = (await c.get("/api/providers/claude-cli/download")).json()
        assert dl["state"] == "downloading" and dl["step"] == "restarting" and dl["cancel_late"] is False
        fake.state["claude"] = _cli("ready", cancel_late=True, profile=True, image=True, running=True)
        _no_cache(app)
        dl = (await c.get("/api/providers/claude-cli/download")).json()
        assert dl["state"] == "ready" and dl["cancel_late"] is True


async def test_a_docker_lookup_the_updater_could_not_read_is_failed_with_its_reason(fake, tmp_path):
    """R4-0: the updater says `failed` with the reason and null facts when docker could not be read. The view shows the reason;
    a delete then is refused with that reason (it is not "not downloaded": the CLI may well be there)."""
    reason = "could not read which containers of main run: Cannot connect to the Docker daemon"
    fake.state["claude"] = _cli("failed", error=reason, profile=True, image=None, running=None)
    async with Running(_app(tmp_path, fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        dl = (await c.get("/api/providers/claude-cli/download")).json()
        assert dl["state"] == "failed" and dl["error"] == f"{MISSING} ({reason})"
        r = await c.delete("/api/providers/claude-cli/download")
        assert r.status_code == 409 and reason in r.json()["detail"]
        assert not any(p.startswith("/cli/claude/remove") for _, p in fake.calls)
        fake.state["claude"] = _cli("absent")
        assert (await c.delete("/api/providers/claude-cli/download")).status_code == 404


def test_the_fake_updater_answers_with_the_real_updaters_fields(tmp_path, monkeypatch):
    """The fake above follows the updater that is really merged (card 1): the same CLIs and the same fields in GET /cli."""
    from assistant.instances import IMAGE_VARS
    from test_updater_service import make
    for var in IMAGE_VARS:
        monkeypatch.delenv(var, raising=False)
    svc, *_ = make(tmp_path)
    real = svc.cli_status()
    fake = FakeUpdater().state
    assert set(real) == set(fake) == {"claude", "agy"}
    for cli in real:
        assert set(real[cli]) == set(fake[cli]), cli
        assert set(real[cli]["measured"]) == set(fake[cli]["measured"])


def test_the_command_the_docs_and_notices_name_exists(monkeypatch):
    """F2-4: the terminal path the docs and the notices name is card 1's `kelo instance cli`; on a branch without it this fails."""
    import assistant.manage as manage
    from assistant.cli import main
    seen = []
    monkeypatch.setattr(manage, "run_command", lambda args, **kw: seen.append(args) or 0)
    assert main(["instance", "cli", "test1", "download", "claude"]) == 0
    assert main(["instance", "cli", "test1", "remove", "agy", "--with-login", "--yes"]) == 0
    a, b = seen
    assert (a.cmd, a.icmd, a.name, a.action, a.cli, a.with_login, a.yes) == ("instance", "cli", "test1", "download", "claude",
                                                                             False, False)
    assert (b.action, b.cli, b.with_login, b.yes) == ("remove", "agy", True, True)
    root = Path(__file__).resolve().parents[2]
    for rel in ("docs/install.md", "README.md", "README.ko.md", "server/src/assistant/updates.py"):
        assert "instance cli" in (root / rel).read_text(encoding="utf-8"), rel


async def test_claude_alone_is_the_api_provider_everywhere(fake, tmp_path):
    async with Running(_app(tmp_path, fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        r = await c.put("/api/profile", json={"provider": "claude", "model": "m"})
        assert r.status_code != 428
        assert (await c.get("/api/providers/claude/download")).status_code == 404
        assert (await c.post("/api/providers/claude/download", json={})).status_code == 404
        assert (await c.delete("/api/providers/claude/download")).status_code == 404
        # the registry's own names for the two CLIs still work
        for name in ("claude-cli", "claude-subscription", CLAUDE):
            assert (await c.get(f"/api/providers/{name}/download")).status_code == 200
        assert (await c.get("/api/providers/agy/download")).status_code == 200
        assert (await c.get("/api/providers/antigravity/download")).status_code == 200


def test_policy_resolves_claude_only_as_the_registry_does():
    from assistant.api.provider_policy import ProviderPolicy
    from assistant.providers import get_provider
    assert get_provider("claude").name == "anthropic"
    assert ProviderPolicy.unofficial_name("claude") is None
    assert ProviderPolicy.unofficial_name("claude-cli") == CLAUDE
    assert ProviderPolicy.unofficial_name("agy") == "antigravity-oauth"


async def test_released_apps_see_a_hint_to_use_the_newest_app(fake, tmp_path):
    async with Running(_app(tmp_path, fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        provs = {p["name"]: p for p in (await c.get("/api/providers")).json()}
        claude = provs[CLAUDE]
        assert claude["cli"]["hint"] == "Claude is not on your Kelo server yet. Download it first in My -> Model (in the newest Kelo app)."
        assert claude["cli"]["installable"] is False


def test_the_enable_and_setup_cli_commands_are_gone(capsys):
    """They end with exit 2 and one line that says what replaced them (test_cli_words.test_the_old_commands_say_what_replaced_them)."""
    from assistant.cli import GONE_COMMANDS, main
    assert main(["enable", "oauth"]) == 2
    assert main(["setup", "--cli", "claude"]) == 2
    assert capsys.readouterr().out.count(GONE_COMMANDS) == 2


def test_no_user_text_names_enable_oauth():
    root = Path(__file__).resolve().parents[2]
    targets = [
        *list((root / "server" / "src").rglob("*.py")),
        *list((root / "server" / "content").rglob("*")),
        *list((root / "docs").rglob("*.md")),
        *list(root.glob("README*.md")),
        root / "compose.yml",
    ]
    forbidden = ["enable oauth", "setup --cli"]
    found = []
    for path in targets:
        if path.is_file() and not path.name.endswith(".pyc"):
            text = path.read_text(encoding="utf-8", errors="ignore")
            if path.name == "cli.py":   # the one line that tells a user of the old commands what replaced them
                text = text.replace('GONE_COMMANDS = ("`enable oauth`, `disable oauth` and `setup --cli` are gone', "")
            for word in forbidden:
                if word in text:
                    found.append(f"{path.relative_to(root)}: found {word!r}")
    assert not found, "Forbidden phrases found:\n" + "\n".join(found)


def test_status_lists_the_downloaded_clis(tmp_path, monkeypatch, capsys):
    (tmp_path / "compose.yml").write_text("services: {}\n")
    (tmp_path / ".env").write_text("ASSISTANT_TOKEN=owner-token-owner-token-1234\nCOMPOSE_PROFILES=claude\n")
    monkeypatch.chdir(tmp_path)
    import assistant.manage as manage
    from assistant.cli import main
    from assistant.instances import Instances
    from test_instances import FakeRun
    run = FakeRun()
    monkeypatch.setattr(manage, "Instances", lambda root: Instances(root, run=run, port_free=lambda p: True))
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "Claude / agy downloaded: claude" in out


def test_the_docs_name_the_instance_cli_command():
    root = Path(__file__).resolve().parents[2]
    install_doc = (root / "docs" / "install.md").read_text(encoding="utf-8")
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert "instance cli" in install_doc
    assert "instance cli" in readme

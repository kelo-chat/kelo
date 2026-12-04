"""Card 2 review 2: what the server says about Claude and Antigravity when they are not downloaded, cannot be downloaded from the app
on this server, or do not answer. One set of plain sentences (providers/cli_remote.py) for the released apps, the new apps, the chat
and the hints; no developer words. Also: the provider list never waits long on a silent updater, updater texts are wrapped, and the
old terminal commands say what replaced them."""

import ast
import asyncio
import json
import re
import time
from pathlib import Path

import httpx
import pytest

from assistant.providers import cli_manage, cli_remote
from assistant.server import Settings, create_app
from assistant.store import Store
from test_cli_downloads import CLAUDE, UTOKEN, FakeUpdater, _app, _cli, _no_cache, fake  # noqa: F401 - the fixture
from test_server import AUTH, BODY, TOKEN, Running, follow, read_events, scripted, settings

SRC = Path(__file__).resolve().parents[1] / "src" / "assistant"
FIXTURES = Path(__file__).parent / "fixtures" / "app_requests"
# the released apps the coordinator named: Android 0.10.7 / 0.10.8, desktop 1.0.14 / 1.0.15, iOS 1.0.5 / 1.0.6 (= release 0.10.7 / 0.10.8)
RELEASED = ("android-0.10.7", "android-0.10.8", "desktop-1.0.14", "desktop-1.0.15", "ios-0.10.7", "ios-0.10.8")
DEV_WORDS = ("docker", "Docker", "container", "sidecar", "Sidecar", "CLI", "compose", "assistant update", "--profile", "CLI_RUNNER",
             ".env", "terminal", "컨테이너", "사이드카", "터미널", "agy")

NOT_DOWNLOADED = "Claude is not on your Kelo server yet. Download it first in My -> Model (in the newest Kelo app)."
NOT_HERE = "Claude can't be downloaded in the app on this Kelo server. It is added on the computer the Kelo server is installed on."
NOT_ANSWERING = "Claude is on your Kelo server but is not answering right now. Try again later."
KO_NOT_DOWNLOADED = "Claude은(는) 아직 Kelo 서버에 없어요. 먼저 최신 Kelo 앱의 마이 → 모델에서 내려받아 주세요."


def released_body(key: str) -> dict:
    """PUT /api/profile as the released apps send it (Android/desktop ModelSettingsViewModel.save, iOS ModelSettingsModel.save at
    release commit 0c1f686c): every model field at once."""
    body = {"provider": "", "model": "", "fallback_provider": "", "fallback_model": "", "background_provider": "",
            "background_model": ""}
    body[key] = CLAUDE
    body[key.replace("provider", "model")] = "claude-sonnet"
    return body


def plain(text: str) -> bool:
    return not any(w in (text or "") for w in DEV_WORDS)


def no_updater_app(tmp_path, **kw):
    return create_app(settings(db_path=str(tmp_path / "s.db"), updater_url="", updater_token="", **kw), tools=[],
                      stream_fn=kw.pop("stream_fn", None) or scripted())


# ---------------------------------------------------------------------------------------------- 1. choosing and using it


@pytest.mark.parametrize("release", RELEASED)
async def test_a_released_app_cannot_choose_a_model_that_is_not_downloaded(release, fake, tmp_path):
    spec = json.loads((FIXTURES / f"{release}.json").read_text(encoding="utf-8"))
    app = _app(tmp_path, fake)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, **spec["headers"]}) as c:
        assert (await c.put(f"/api/providers/{CLAUDE}/consent", json={"accepted": True})).status_code == 200
        before = (await c.get("/api/profile")).json()
        for key in ("provider", "fallback_provider", "background_provider"):
            r = await c.put("/api/profile", json=released_body(key))
            assert r.status_code == 409, (key, r.status_code, r.text)
            assert r.json()["detail"] == NOT_DOWNLOADED                       # the released apps show this detail as it is
        r = await c.put("/api/profile", json=released_body("provider"), headers={"Accept-Language": "ko"})
        assert r.status_code == 409 and r.json()["detail"] == KO_NOT_DOWNLOADED
        after = (await c.get("/api/profile")).json()
        assert {k: after[k] for k in ("provider", "fallback_provider", "background_provider")} == \
               {k: before[k] for k in ("provider", "fallback_provider", "background_provider")}
        fake.state["claude"] = _cli("ready", profile=True, image=True, running=True)
        _no_cache(app)
        assert (await c.put("/api/profile", json=released_body("provider"))).status_code == 200


async def test_a_choice_that_did_not_change_is_never_refused(fake, tmp_path):
    """The released apps send every model field on each save: a stored choice is not refused again (its turn says why)."""
    Store(tmp_path / "s.db").set_profile(fallback_provider=CLAUDE, fallback_model="claude-sonnet")
    async with Running(_app(tmp_path, fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        r = await c.put("/api/profile", json={**released_body("fallback_provider"), "effort": ""})
        assert r.status_code == 200, r.text


async def test_a_copy_that_cannot_download_says_where_it_is_added(tmp_path, monkeypatch):
    """No updater (an extra copy, or a server without it): never "download it in the app"; the same sentence everywhere."""
    monkeypatch.setenv("ASSISTANT_CLI_CLAUDE_URL", "http://127.0.0.1:9")
    async with Running(no_updater_app(tmp_path)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        assert (await c.put(f"/api/providers/{CLAUDE}/consent", json={"accepted": True})).status_code == 200
        r = await c.put("/api/profile", json=released_body("provider"))
        assert r.status_code == 409 and r.json()["detail"] == NOT_HERE
        dl = (await c.get(f"/api/providers/{CLAUDE}/download")).json()
        assert dl["state"] == "unavailable" and dl["message"] == NOT_HERE
        r = await c.post(f"/api/providers/{CLAUDE}/download", json={})
        assert r.status_code == 503 and r.json()["detail"] == NOT_HERE
        row = {p["name"]: p for p in (await c.get("/api/providers")).json()}[CLAUDE]
        assert row["cli"]["hint"] == NOT_HERE


async def test_a_copy_without_the_updater_whose_claude_runs_shows_ready_and_may_choose_it(tmp_path, monkeypatch):
    monkeypatch.setenv("ASSISTANT_CLI_CLAUDE_URL", "http://127.0.0.1:9")

    async def running(name):
        return {"installed": True, "installable": False, "logged_in": True, "hint": "", "remote": True}
    monkeypatch.setattr(cli_manage, "cli_status", running)
    async with Running(no_updater_app(tmp_path)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await c.put(f"/api/providers/{CLAUDE}/consent", json={"accepted": True})
        dl = (await c.get(f"/api/providers/{CLAUDE}/download")).json()
        assert dl["state"] == "ready" and dl["can_manage"] is False
        assert (await c.put("/api/profile", json=released_body("provider"))).status_code == 200


def via_sidecar():
    async def fn(provider, request, **kw):
        async for ev in cli_remote.stream(provider, request):
            yield ev
    return fn


async def _turn_error(app):
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, timeout=60) as c:
        async with c.stream("POST", "/api/chat", json=BODY, headers=AUTH) as r:
            events = await read_events(r)
    errors = [e for e in events if e.get("type") == "error"]
    assert errors, events
    return errors[-1], events


async def test_a_turn_on_a_model_that_is_not_downloaded_says_so_in_plain_words(fake, tmp_path, monkeypatch):
    monkeypatch.setenv("ASSISTANT_CLI_CLAUDE_URL", "http://127.0.0.1:9")       # nothing listens: the sidecar is not there
    app = create_app(Settings(token=TOKEN, provider=CLAUDE, model="claude-sonnet", cdp_host=None, db_path=str(tmp_path / "s.db"),
                              updater_url="http://updater:9400", updater_token=UTOKEN),
                     tools=[], stream_fn=via_sidecar(), updater_transport=httpx.MockTransport(fake.handler))
    err, events = await _turn_error(app)
    assert err["message"] == NOT_DOWNLOADED
    assert "docker" not in json.dumps(events)


async def test_a_turn_on_a_downloaded_model_that_does_not_answer_says_so(fake, tmp_path, monkeypatch):
    monkeypatch.setenv("ASSISTANT_CLI_CLAUDE_URL", "http://127.0.0.1:9")
    fake.state["claude"] = _cli("ready", profile=True, image=True, running=True)
    app = create_app(Settings(token=TOKEN, provider=CLAUDE, model="claude-sonnet", cdp_host=None, db_path=str(tmp_path / "s.db"),
                              updater_url="http://updater:9400", updater_token=UTOKEN),
                     tools=[], stream_fn=via_sidecar(), updater_transport=httpx.MockTransport(fake.handler))
    err, events = await _turn_error(app)
    assert err["message"] == NOT_ANSWERING
    assert "docker" not in json.dumps(events)


# ---------------------------------------------------------------------------------------------- 2. no developer words


def _sentences(path: Path) -> list[str]:
    """Every literal sentence the module hands to t() / N_() (what the apps may show)."""
    out = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) in ("t", "N_") and node.args:
            a = node.args[0]
            if isinstance(a, ast.Constant) and isinstance(a.value, str):
                out.append(a.value)
    return out


# the native server's own hints (state `local`, no Docker: kelo-native-server, not shipped yet; R6-2 left them on purpose)
NATIVE_ONLY = {"Automatic agy install works only on macOS/Linux", "agy is already installed",   # install_agy: native only (no runner)
               "In a terminal: `agy update`", "Run `agy` once in a terminal and sign in with your Google account",
               "In a terminal: `claude update`", "Run `claude` in a terminal and sign in with /login",
               "The server has no claude CLI. Install: curl -fsSL https://claude.ai/install.sh | bash (or npm install -g "
               "@anthropic-ai/claude-code), then in a terminal: `claude` \u2192 /login"}


@pytest.mark.parametrize("module", ["cli_downloads.py", "providers/cli_remote.py", "providers/login_flows.py", "providers/cli_login.py",
                                    "providers/cli_manage.py", "api/providers.py"])
def test_no_sentence_the_apps_see_about_claude_or_antigravity_has_developer_words(module):
    bad = [s for s in _sentences(SRC / module) if not plain(s) and s not in NATIVE_ONLY]
    assert not bad, bad


def test_the_docker_path_texts_of_cli_manage_and_cli_update_are_plain():
    from assistant.providers import cli_update
    assert plain(cli_manage.in_container_hint(CLAUDE)) and "<name>" not in cli_manage.in_container_hint(CLAUDE)
    assert plain(cli_update.BUSY)


@pytest.mark.parametrize("kind", ["off", "token", "ok"])
def test_the_hints_of_a_sidecar_status_are_plain(kind):
    for v in cli_remote.hints(CLAUDE, kind).values():
        assert plain(v), v


async def test_every_text_of_the_rows_is_plain_in_every_state(fake, tmp_path):
    app = _app(tmp_path, fake)
    states = [_cli("absent"), _cli("downloading", step="building"), _cli("failed", error="could not read which containers run"),
              _cli("ready", profile=True, image=True, running=True, warning="the image stays: in use")]
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        for st in states:
            fake.state["claude"] = st
            _no_cache(app)
            row = {p["name"]: p for p in (await c.get("/api/providers")).json()}[CLAUDE]
            for text in (row["cli"].get("hint"), row["cli"].get("update_hint"), row["download"]["message"]):
                assert plain(text), (st["state"], text)


# ---------------------------------------------------------------------------------------------- 3. a silent updater


async def test_the_provider_list_does_not_wait_on_a_silent_updater(tmp_path):
    answered = asyncio.Event()
    calls = []

    async def silent(request):
        calls.append(request.url.path)
        await answered.wait()                     # connected, but no answer
        return httpx.Response(200, json=FakeUpdater().state)
    app = create_app(settings(db_path=str(tmp_path / "s.db"), updater_url="http://updater:9400", updater_token=UTOKEN),
                     tools=[], stream_fn=scripted(), updater_transport=httpx.MockTransport(silent))
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=60) as c:
        try:
            t0 = time.monotonic()
            r = await asyncio.wait_for(c.get("/api/providers"), 20)
            assert r.status_code == 200
            assert time.monotonic() - t0 < 5                  # cli_status_cache.COLD_WAIT for the one read both rows share
            await asyncio.wait_for(c.get("/api/providers"), 20)
            assert calls.count("/cli") == 1                   # the read in flight is shared, never started per row or request
        finally:
            answered.set()                                    # the server can end its requests before it stops


async def test_an_updater_that_failed_is_not_asked_again_within_the_cache_time(tmp_path):
    calls = []

    def down(request):
        calls.append(request.url.path)
        raise httpx.ConnectError("down")
    app = create_app(settings(db_path=str(tmp_path / "s.db"), updater_url="http://updater:9400", updater_token=UTOKEN),
                     tools=[], stream_fn=scripted(), updater_transport=httpx.MockTransport(down))
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await c.get("/api/providers")
        await c.get("/api/providers")
    assert calls == ["/cli"]                                  # one read for both rows; its failure is kept for the cache time


async def test_an_old_updater_without_the_cli_commands_is_no_updater(tmp_path, monkeypatch):
    monkeypatch.setenv("ASSISTANT_CLI_CLAUDE_URL", "http://127.0.0.1:9")

    def old(request):
        return httpx.Response(404, json={"detail": "not found"})
    app = create_app(settings(db_path=str(tmp_path / "s.db"), updater_url="http://updater:9400", updater_token=UTOKEN),
                     tools=[], stream_fn=scripted(), updater_transport=httpx.MockTransport(old))
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await c.put(f"/api/providers/{CLAUDE}/consent", json={"accepted": True})
        row = {p["name"]: p for p in (await c.get("/api/providers")).json()}[CLAUDE]
        assert row["download"]["state"] == "unavailable" and row["download"]["message"] == NOT_HERE
        assert (await c.get(f"/api/providers/{CLAUDE}/download")).json()["message"] == NOT_HERE
        r = await c.post(f"/api/providers/{CLAUDE}/download", json={})
        assert r.status_code == 503 and r.json()["detail"] == NOT_HERE


# ---------------------------------------------------------------------------------------------- 4. updater texts wrapped


async def test_the_updaters_texts_reach_the_app_inside_a_translated_sentence(fake, tmp_path):
    fake.state["claude"] = _cli("absent", warning="the image stays: in use")
    real = fake.handler

    def refuses(request):
        if request.url.path == "/cli/claude/download":
            return httpx.Response(409, json={"code": "error", "detail": "could not read the free space on the Docker disk"})
        return real(request)
    app = create_app(settings(db_path=str(tmp_path / "s.db"), updater_url="http://updater:9400", updater_token=UTOKEN),
                     tools=[], stream_fn=scripted(), updater_transport=httpx.MockTransport(refuses))
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        dl = (await c.get(f"/api/providers/{CLAUDE}/download", headers={"Accept-Language": "ko"})).json()
        assert dl["warning"] == "지웠지만 남은 것이 있어요 (the image stays: in use)"
        await c.put(f"/api/providers/{CLAUDE}/consent", json={"accepted": True})
        r = await c.post(f"/api/providers/{CLAUDE}/download", json={}, headers={"Accept-Language": "en"})
        assert r.status_code == 409
        assert r.json()["detail"] == "The download could not start (could not read the free space on the Docker disk)"


# ---------------------------------------------------------------------------------------------- 5-7. small points


def test_the_old_commands_say_what_replaced_them(capsys):
    from assistant.cli import main
    for argv in (["enable", "oauth"], ["disable", "oauth"], ["setup", "--cli", "claude"]):
        assert main(argv) == 2
        out = capsys.readouterr()
        line = out.out + out.err
        assert "My -> Model" in line and "kelo instance cli" in line and "invalid choice" not in line


def test_the_in_container_hint_names_the_model_and_says_where_it_is_added():
    assert cli_manage.in_container_hint(CLAUDE) == NOT_HERE


async def test_an_extra_copy_is_refused_before_the_consent_is_asked(tmp_path, monkeypatch):
    monkeypatch.setenv("ASSISTANT_CLI_CLAUDE_URL", "http://127.0.0.1:9")
    async with Running(no_updater_app(tmp_path)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        r = await c.post(f"/api/providers/{CLAUDE}/download", json={})       # no consent yet
        assert r.status_code == 503 and r.json()["detail"] == NOT_HERE


async def test_a_download_while_one_runs_answers_the_view_and_while_deleting_is_busy(fake, tmp_path):
    app = _app(tmp_path, fake)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await c.put(f"/api/providers/{CLAUDE}/consent", json={"accepted": True})
        fake.state["claude"] = _cli("downloading", step="building")
        r = await c.post(f"/api/providers/{CLAUDE}/download", json={})
        assert r.status_code == 202 and r.json()["state"] == "downloading"
        assert ("POST", "/cli/claude/download") not in fake.calls
        fake.state["claude"] = _cli("removing")
        _no_cache(app)
        r = await c.post(f"/api/providers/{CLAUDE}/download", json={})
        assert r.status_code == 409
        assert r.json()["detail"] == "An update or another download is running on your Kelo server. Try again when it finishes"


async def test_a_cancel_the_updater_refuses_is_busy(fake, tmp_path):
    real = fake.handler

    def busy_cancel(request):
        if request.url.path == "/cli/claude/cancel":
            return httpx.Response(409, json={"code": "busy", "detail": "a removal is running; it cannot be cancelled"})
        return real(request)
    fake.state["claude"] = _cli("downloading", step="building")
    app = create_app(settings(db_path=str(tmp_path / "s.db"), updater_url="http://updater:9400", updater_token=UTOKEN),
                     tools=[], stream_fn=scripted(), updater_transport=httpx.MockTransport(busy_cancel))
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        r = await c.delete(f"/api/providers/{CLAUDE}/download")
        assert r.status_code == 409
        assert r.json()["detail"] == "An update or another download is running on your Kelo server. Try again when it finishes"


# ---------------------------------------------------------------------------------------------- card 2 review 3

NOT_CHECKED = "Your Kelo server can't check this right now. Try again in a moment."
DEV_EVENT = re.compile(r"(?i)sidecar|docker|container|compose|\bcli\b")


async def test_an_updater_that_restarts_itself_keeps_the_last_state_and_never_says_not_here(fake, tmp_path, monkeypatch):
    """Point 1: the configured updater not answering now is not "no updater": the last real answer stays (OFFER_FRESH), and
    without one the server says it could not check now; NOT_HERE only for a copy without an updater (or without /cli)."""
    monkeypatch.setenv("ASSISTANT_CLI_CLAUDE_URL", "http://127.0.0.1:9")
    fake.state["claude"] = _cli("downloading", step="building", started_at=1.0)
    app = _app(tmp_path, fake)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        assert (await c.get(f"/api/providers/{CLAUDE}/download")).json()["state"] == "downloading"
        fake.down = True                                   # the updater restarts itself
        _no_cache(app)
        dl = (await c.get(f"/api/providers/{CLAUDE}/download")).json()
        assert dl["state"] == "downloading" and dl["message"] == ""
    fake2 = FakeUpdater()
    fake2.down = True                                      # down from the start: nothing known
    (tmp_path / "b").mkdir(exist_ok=True)
    app = _app(tmp_path / "b", fake2)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await c.put(f"/api/providers/{CLAUDE}/consent", json={"accepted": True})
        dl = (await c.get(f"/api/providers/{CLAUDE}/download")).json()
        assert dl["state"] == "unavailable" and dl["message"] == NOT_CHECKED
        r = await c.post(f"/api/providers/{CLAUDE}/download", json={})
        assert r.status_code == 503 and r.json()["detail"] == NOT_CHECKED
        r = await c.put("/api/profile", json=released_body("provider"))
        assert r.status_code == 409 and r.json()["detail"] == NOT_CHECKED
        assert NOT_HERE not in json.dumps((await c.get("/api/providers")).json())


async def test_a_silent_updater_costs_one_bounded_wait_per_read(tmp_path, monkeypatch):
    """Point 2: the read in flight is waited for once (COLD_WAIT); every later request during it answers at once.
    The waits are counted, not timed: each wait_for of the updater read is recorded with its bound and cut to a few
    milliseconds, so the test does not depend on how busy the machine is."""
    import types

    from assistant import cli_downloads
    from assistant.providers.cli_status_cache import COLD_WAIT
    waits: list[float] = []

    async def counted(aw, timeout=None):
        waits.append(timeout)
        return await asyncio.wait_for(aw, 0.05)
    monkeypatch.setattr(cli_downloads, "asyncio", types.SimpleNamespace(**{**vars(asyncio), "wait_for": counted}))
    answered = asyncio.Event()

    async def silent(request):
        await answered.wait()
        return httpx.Response(200, json=FakeUpdater().state)
    app = create_app(settings(db_path=str(tmp_path / "s.db"), updater_url="http://updater:9400", updater_token=UTOKEN),
                     tools=[], stream_fn=scripted(), updater_transport=httpx.MockTransport(silent))
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=60) as c:
        try:
            await c.get("/api/providers")
            first = list(waits)
            assert first and set(first) == {COLD_WAIT}                  # waited, every wait bounded by COLD_WAIT
            await c.get("/api/providers")
            assert waits == first                                       # the same read: no second wait
        finally:
            answered.set()


async def test_an_older_read_never_overwrites_the_answer_of_an_action(tmp_path):
    """Point 3: a GET /cli that began before a POST and ends after it does not bring back the old state."""
    fake = FakeUpdater()
    first_get = asyncio.Event()
    gets = []

    async def handler(request):
        if request.url.path == "/cli":
            gets.append(1)
            if len(gets) == 1:                                  # the list's read: slow, and it says "absent"
                old = json.loads(json.dumps(fake.state))
                await first_get.wait()
                return httpx.Response(200, json=old)
        return fake.handler(request)
    app = create_app(settings(db_path=str(tmp_path / "s.db"), updater_url="http://updater:9400", updater_token=UTOKEN),
                     tools=[], stream_fn=scripted(), updater_transport=httpx.MockTransport(handler))
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=60) as c:
        await c.put(f"/api/providers/{CLAUDE}/consent", json={"accepted": True})
        await c.get("/api/providers")                           # starts the slow read (the list waits COLD_WAIT, then goes on)
        r = await c.post(f"/api/providers/{CLAUDE}/download", json={})
        assert r.status_code == 202 and r.json()["state"] == "downloading"
        first_get.set()
        await asyncio.sleep(0.2)                                # the old read ends now
        assert (await c.get(f"/api/providers/{CLAUDE}/download")).json()["state"] == "downloading"


async def test_the_whole_chat_event_has_no_developer_words(fake, tmp_path, monkeypatch):
    """Point 4: the error event's `detail` too (the apps receive it)."""
    monkeypatch.setenv("ASSISTANT_CLI_CLAUDE_URL", "http://127.0.0.1:9")
    app = create_app(Settings(token=TOKEN, provider=CLAUDE, model="claude-sonnet", cdp_host=None, db_path=str(tmp_path / "s.db"),
                              updater_url="http://updater:9400", updater_token=UTOKEN),
                     tools=[], stream_fn=via_sidecar(), updater_transport=httpx.MockTransport(fake.handler))
    err, events = await _turn_error(app)
    assert not DEV_EVENT.search(json.dumps(err)), err


async def test_the_sign_in_path_sentences_are_plain(monkeypatch, tmp_path):
    """Point 5: what the runner sends on a failed sign-in, usage or sign-out (relayed by cli_remote with t(detail)). Review 5: what
    a sign-in really raises when the CLI is missing or cannot start (no class name, no "CLI")."""
    from assistant.providers import cli_login
    from assistant.providers.types import ProviderError
    assert cli_remote.NOT_INSTALLED == "It is not installed on your Kelo server."
    assert cli_remote.SIGN_IN_NOT_STARTED == "The sign-in did not start. Try again in a moment."
    assert cli_remote.DID_NOT_ANSWER == "It did not answer. Try again later."
    assert all(plain(x) for x in (cli_remote.NOT_INSTALLED, cli_remote.SIGN_IN_NOT_STARTED, cli_remote.DID_NOT_ANSWER))
    assert not [x for x in _sentences(SRC / "providers" / "cli_login.py") if not plain(x)]   # what it raises is cli_remote's set
    monkeypatch.setattr(cli_manage, "find_command", lambda names, env=None: None)
    with pytest.raises(ProviderError) as missing:
        await cli_login.CliLogin(CLAUDE).start()
    with pytest.raises(ProviderError) as broken:
        await cli_login.CliLogin(CLAUDE, command=[str(tmp_path / "no-such-program")]).start()
    assert (str(missing.value), missing.value.status) == (cli_remote.NOT_INSTALLED, 503)
    assert (str(broken.value), broken.value.status) == (cli_remote.SIGN_IN_NOT_STARTED, 502)


async def test_the_update_hint_is_said_only_when_it_is_true(fake, tmp_path, monkeypatch):
    """Point 5: "can't be updated from the app here" never goes to the owner who can update it; another device gets it."""
    async def updatable(name):
        return {"installed": True, "installable": False, "logged_in": True, "hint": "", "remote": True, "self_update": True,
                "update_hint": "Claude can't be updated from the app here.", "version": "2.1.0"}
    monkeypatch.setattr(cli_manage, "cli_status", updatable)
    fake.state["claude"] = _cli("ready", profile=True, image=True, running=True)
    async with Running(_app(tmp_path, fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        row = {p["name"]: p for p in (await c.get("/api/providers")).json()}[CLAUDE]
        assert row["cli"]["updatable"] is True and row["cli"]["update_hint"] == ""


# ---------------------------------------------------------------------------------------------- card 2 review 4

def _clocked(app, start=1000.0):
    """The download view's clock, moved by the test (OFFER_FRESH is 1800 s)."""
    now = [start]
    app.state.cli_downloads.clock = lambda: now[0]
    return now


@pytest.mark.parametrize("how", ["refused", "http500", "timeout"])
async def test_the_last_good_answer_keeps_its_own_age_through_an_outage(how, tmp_path, monkeypatch):
    """Point 1: reads during an outage never make the last good answer younger; after OFFER_FRESH it is no longer used.
    `timeout` (review 5): the first read hangs past the bounded wait (COLD_WAIT) and then ends as UpdaterClient's own timeout ends
    it; the later ones time out at once. A read that never ends stored nothing and so tested nothing."""
    from assistant.server_updates import OFFER_FRESH
    from assistant.cli_downloads import CACHE
    monkeypatch.setenv("ASSISTANT_CLI_CLAUDE_URL", "http://127.0.0.1:9")
    fake = FakeUpdater()
    fake.state["claude"] = _cli("downloading", step="building", started_at=1.0)
    out = {"on": False}
    hang = asyncio.Event()

    async def handler(request):
        if out["on"]:
            if how == "refused":
                raise httpx.ConnectError("down")
            if how == "http500":
                return httpx.Response(500, json={"detail": "restarting"})
            await hang.wait()                                       # hangs ...
            raise httpx.ReadTimeout("timed out", request=request)   # ... until the client's own timeout ends it
        return fake.handler(request)
    app = create_app(settings(db_path=str(tmp_path / "s.db"), updater_url="http://updater:9400", updater_token=UTOKEN),
                     tools=[], stream_fn=scripted(), updater_transport=httpx.MockTransport(handler))
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=60) as c:
        try:
            now = _clocked(app)
            assert (await c.get(f"/api/providers/{CLAUDE}/download")).json()["state"] == "downloading"
            out["on"] = True
            while now[0] < 1000.0 + OFFER_FRESH - 2 * CACHE:          # read often during the outage, as the apps do
                now[0] += CACHE + 1
                assert (await c.get(f"/api/providers/{CLAUDE}/download")).json()["state"] == "downloading"
                if how == "timeout" and not hang.is_set():            # the view answered from the bounded wait
                    hang.set()                                        # the client's timeout ends the hanging read now
                    await app.state.cli_downloads._reading            # and the read has stored what it stores
            now[0] = 1000.0 + OFFER_FRESH + CACHE + 1
            dl = (await c.get(f"/api/providers/{CLAUDE}/download")).json()
            assert dl["state"] == "unavailable" and dl["message"] == NOT_CHECKED
        finally:
            hang.set()


async def test_a_failed_action_does_not_hide_the_last_good_answer(tmp_path, monkeypatch):
    """Point 2: an action whose own read failed is refused (503 NOT_CHECKED), and the list, the row and a choice go on from the
    last good answer (a ready model is not refused)."""
    monkeypatch.setenv("ASSISTANT_CLI_CLAUDE_URL", "http://127.0.0.1:9")
    fake = FakeUpdater()
    fake.state["claude"] = _cli("ready", profile=True, image=True, running=True)
    app = _app(tmp_path, fake)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await c.put(f"/api/providers/{CLAUDE}/consent", json={"accepted": True})
        await c.put("/api/providers/antigravity-oauth/consent", json={"accepted": True})
        assert (await c.get(f"/api/providers/{CLAUDE}/download")).json()["state"] == "ready"
        fake.down = True
        r = await c.post("/api/providers/antigravity-oauth/download", json={})
        assert r.status_code == 503 and r.json()["detail"] == NOT_CHECKED
        assert (await c.get(f"/api/providers/{CLAUDE}/download")).json()["state"] == "ready"
        assert (await c.put("/api/profile", json=released_body("provider"))).status_code == 200


IN_APP = "Claude 2.1.300 is on your Kelo server and 2.1.319 is out. Update it in My -> Model."
AGAIN = "Claude 2.1.300 is on your Kelo server and 2.1.319 is out. Delete it in My -> Model and download it again."
ON_COMPUTER = "Claude 2.1.300 is on your Kelo server and 2.1.319 is out. It is updated on the computer the Kelo server is installed on."


def _updater_for(copy):
    """The updater a copy has: "main" (one with /cli), "down" (configured, not answering now), "old" (no /cli: 404), "none"."""
    if copy == "none":
        return {}
    fake = FakeUpdater()
    fake.down = copy == "down"
    old = lambda request: httpx.Response(404, json={"detail": "not found"})   # noqa: E731
    return {"updater_url": "http://updater:9400", "updater_token": UTOKEN,
            "transport": httpx.MockTransport(old if copy == "old" else fake.handler)}


@pytest.mark.parametrize("kind,copy,body", [
    ({"remote": True, "self_update": True}, "main", IN_APP),
    ({"remote": True, "self_update": True}, "none", IN_APP),       # the runner updates itself: the app's Update works on any copy
    ({"remote": True}, "main", AGAIN),
    ({"remote": True}, "down", AGAIN),                             # an updater that does not answer now is still an updater
    ({"remote": True}, "none", ON_COMPUTER),                       # review 5: an extra copy cannot download in the app
    ({"remote": True}, "old", ON_COMPUTER),                        # an updater without the download commands: the same
    ({}, "none", ON_COMPUTER),
])
async def test_the_update_notice_is_one_plain_sentence_per_situation(kind, copy, body, monkeypatch, tmp_path):
    """Point 3: no CLI, no glued sentence, no command (a native server says where it is updated). Review 5: "download it again" only
    where the app can download it."""
    from assistant.providers import releases
    from test_model_freshness import fetcher

    async def status(name):
        if name == cli_manage.CLAUDE:
            return {"installed": True, "installable": False, "logged_in": True, "version": "2.1.300 (Claude Code)", "hint": "",
                    "update_hint": "In a terminal: `claude update`", **kind}
        return {"installed": False, "installable": False, "logged_in": None, "hint": ""}
    monkeypatch.setattr(cli_manage, "cli_status", status)
    releases.set_fetcher(fetcher({"claude": "2.1.319", "agy": "1.5.3"}))
    up = _updater_for(copy)
    transport = up.pop("transport", None)
    app = create_app(settings(db_path=str(tmp_path / "s.db"), **up), tools=[], stream_fn=scripted(), updater_transport=transport)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await releases.latest("claude")
        await c.get("/api/providers")
        now = time.time()
        await app.state.check_cli_updates(now)
        assert await app.state.check_cli_updates(now + 3 * 86400 + 1) == [cli_manage.CLAUDE]
        note = (await c.get("/api/notifications")).json()["items"][0]
        assert note["title"] == "A newer Claude is out" and note["body"] == body
        assert plain(note["title"] + note["body"]) and "`" not in note["body"]


async def test_the_fallback_event_detail_is_plain(tmp_path, monkeypatch):
    monkeypatch.setenv("ASSISTANT_CLI_CLAUDE_URL", "http://127.0.0.1:9")
    from assistant.providers.types import Done, TextDelta

    async def fn(provider, request, **kw):
        if provider == CLAUDE:
            async for ev in cli_remote.stream(provider, request):
                yield ev
        else:
            yield TextDelta("hello")
            yield Done("stop")
    Store(tmp_path / "s.db").set_profile(provider=CLAUDE, model="claude-sonnet", fallback_provider="openai", fallback_model="m")
    app = create_app(settings(db_path=str(tmp_path / "s.db")), tools=[], stream_fn=fn)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, timeout=60) as c:
        async with c.stream("POST", "/api/chat", json=BODY, headers=AUTH) as r:
            events = await read_events(r)
    fallbacks = [e for e in events if e.get("type") == "fallback"]
    assert fallbacks and not DEV_EVENT.search(json.dumps(fallbacks)), fallbacks


async def test_the_update_hint_is_said_when_the_runner_cannot_update_itself(fake, tmp_path, monkeypatch):
    """Point 6: the other side of R8-5: a runner without self-update gets the hint, also on the owner's device."""
    async def old_runner(name):
        return {"installed": True, "installable": False, "logged_in": True, "hint": "", "remote": True, "version": "2.1.0"}
    monkeypatch.setattr(cli_manage, "cli_status", old_runner)
    fake.state["claude"] = _cli("ready", profile=True, image=True, running=True)
    async with Running(_app(tmp_path, fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        row = {p["name"]: p for p in (await c.get("/api/providers")).json()}[CLAUDE]
        assert row["cli"]["updatable"] is False and row["cli"]["update_hint"] == "Claude can't be updated from the app here."


async def test_an_extra_copy_refuses_the_choice_before_the_consent(tmp_path, monkeypatch):
    """Point 7 (decided by Kelo Bot): nobody is asked to agree to something they cannot use; a main copy still asks first."""
    monkeypatch.setenv("ASSISTANT_CLI_CLAUDE_URL", "http://127.0.0.1:9")
    async with Running(no_updater_app(tmp_path)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        r = await c.put("/api/profile", json=released_body("provider"))       # no consent yet
        assert r.status_code == 409 and r.json()["detail"] == NOT_HERE
    fake = FakeUpdater()
    (tmp_path / "m").mkdir()
    async with Running(_app(tmp_path / "m", fake)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        r = await c.put("/api/profile", json=released_body("provider"))
        assert r.status_code == 428


# ---------------------------------------------------------------------------------------------- card 2 review 5 (follow-ups c)

CLASS_WORD = re.compile(r"\b[A-Z][A-Za-z]*(Error|Exception|Exhausted|Unreachable|Timeout)\b")
MODEL_FAILED = "The AI model could not answer this time. Please try again in a moment."
USED_UP = "The AI model's usage limit is used up"


def _ends_in(make):
    """Claude's stream: it ends in the error `make()` raises (the CLI's own, or one the runner relays)."""
    async def fn(provider, request, **kw):
        raise make()
        yield   # an async generator (unreachable)
    return fn


def _relayed(message):
    """The runner's "error" event, as cli_remote.stream reads it (decode_event raises the ProviderError)."""
    return lambda: cli_remote.decode_event({"type": "error", "message": message})


@pytest.mark.parametrize("how,status,error", [
    ("no_runner_address", "failed", MODEL_FAILED),
    ("cannot_start", "failed", MODEL_FAILED),
    ("cli_text", "failed", MODEL_FAILED),
    ("usage_limit", "waiting_model", USED_UP),
    ("not_answering", "waiting_model", NOT_ANSWERING),
])
async def test_the_task_detail_and_the_chat_events_of_a_claude_turn_are_plain(how, status, error, tmp_path, monkeypatch):
    """Review 5, point A: every error of a Claude / Antigravity turn reaches GET /api/tasks/{id} (`error`, `result`), the task list
    and the chat events as the chat's own plain sentence: no class name, no runner or CLI words (the technical text: the log)."""
    from assistant.providers.types import QuotaExhausted
    if how == "no_runner_address":
        monkeypatch.delenv("ASSISTANT_CLI_CLAUDE_URL", raising=False)
        fn = via_sidecar()                                   # cli_remote.stream without an address: "no sidecar URL configured"
    else:
        fn = _ends_in({
            "cannot_start": _relayed(f"{CLAUDE}: cannot start (FileNotFoundError: x)"),
            "cli_text": _relayed("agy exited with code 1: Error: sidecar stream closed"),
            "usage_limit": lambda: QuotaExhausted(f"{CLAUDE}: usage limit reached", provider=CLAUDE, reset_at=time.time() + 3600),
            "not_answering": lambda: cli_remote.SidecarUnreachable(CLAUDE, "not reachable"),
        }[how])
    app = create_app(Settings(token=TOKEN, provider=CLAUDE, model="claude-sonnet", cdp_host=None, db_path=str(tmp_path / "s.db")),
                     tools=[], stream_fn=fn)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=60) as c:
        events = await follow(c, (await c.post("/api/turns", json={"text": "hello"})).json()["id"])
        listed = (await c.get("/api/tasks")).json()["items"][0]
        task = (await c.get(f"/api/tasks/{listed['id']}")).json()
    assert (task["status"], task["error"]) == (status, error), task
    shown = json.dumps([events, listed["result"], listed.get("error"), task["result"], task["error"]], ensure_ascii=False)
    assert not DEV_EVENT.search(shown) and not CLASS_WORD.search(shown) and "agy" not in shown, shown


OLD_RUNNER = [   # (what a runner image built before the plain sentences still sends, what the app is shown)
    ("The CLI is not installed", "It is not installed on your Kelo server."),
    ("agy is not installed", "It is not installed on your Kelo server."),
    ("Could not run the CLI (FileNotFoundError)", "It did not answer. Try again later."),
    ("Could not run agy (PermissionError)", "It did not answer. Try again later."),
    ("agy models timed out", "It did not answer. Try again later."),
    ("Could not get the model list. Check that you are signed in to agy", "Could not get the model list. Check that you are signed in."),
    ("The CLI did not show its sign-in screen. Try again in a moment", "The sign-in did not start. Try again in a moment."),
    ("The CLI did not give a sign-in address. Try again in a moment", "The sign-in did not start. Try again in a moment."),
    ("The CLI is answering a chat right now. Try again when it finishes", "It is answering a chat right now. Try again when it finishes"),
    ("Checking usage timed out", "Checking usage timed out"),                    # a sentence of today's runner: as it is
]
RUNNER_CALLS = {
    "models": lambda c: cli_remote.models(CLAUDE, client=c),
    "usage": lambda c: cli_remote.usage(CLAUDE, client=c),
    "logout": lambda c: cli_remote.logout(CLAUDE, client=c),
    "login": lambda c: cli_remote.login_start(CLAUDE, client=c),
    "update": lambda c: cli_remote.update_start(CLAUDE, client=c),
}


@pytest.mark.parametrize("old,new", OLD_RUNNER)
async def test_an_old_runners_words_reach_the_app_as_the_plain_sentence(old, new, monkeypatch):
    """Review 5, point A: every place the server relays a runner's `detail` maps an older runner's words to today's sentence."""
    from assistant.providers.types import ProviderError
    monkeypatch.setenv("ASSISTANT_CLI_CLAUDE_URL", "http://runner:8790")
    said = {}
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(502, json={"detail": old}))) as c:
        for name, call in RUNNER_CALLS.items():
            with pytest.raises(ProviderError) as e:
                await call(c)
            said[name] = str(e.value)
    assert said == dict.fromkeys(RUNNER_CALLS, new)


async def test_an_old_runners_words_are_said_in_the_users_language(monkeypatch):
    from assistant import i18n
    from assistant.providers.types import ProviderError
    monkeypatch.setenv("ASSISTANT_CLI_CLAUDE_URL", "http://runner:8790")
    token = i18n.use("ko")
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda r: httpx.Response(502, json={"detail": "agy is not installed"}))) as c:
            with pytest.raises(ProviderError) as e:
                await cli_remote.usage(CLAUDE, client=c)
    finally:
        i18n.reset(token)
    assert str(e.value) == "Kelo 서버에 설치되어 있지 않아요."


async def test_a_stand_in_for_the_last_good_answer_gets_old_in_the_cache_too(tmp_path, monkeypatch):
    """Review 5, point C: a failed read keeps the last good answer for CACHE seconds; within those seconds it is not used once it
    is older than OFFER_FRESH (the age is checked on a cache hit too)."""
    from assistant.server_updates import OFFER_FRESH
    monkeypatch.setenv("ASSISTANT_CLI_CLAUDE_URL", "http://127.0.0.1:9")
    fake = FakeUpdater()
    fake.state["claude"] = _cli("downloading", step="building", started_at=1.0)
    app = _app(tmp_path, fake)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        now = _clocked(app)
        assert (await c.get(f"/api/providers/{CLAUDE}/download")).json()["state"] == "downloading"
        fake.down = True
        now[0] = 1000.0 + OFFER_FRESH - 1                     # the last good answer is still fresh: the failed read keeps it
        assert (await c.get(f"/api/providers/{CLAUDE}/download")).json()["state"] == "downloading"
        now[0] = 1000.0 + OFFER_FRESH + 1                     # two seconds later: a cache hit, the answer is too old now
        dl = (await c.get(f"/api/providers/{CLAUDE}/download")).json()
        assert dl["state"] == "unavailable" and dl["message"] == NOT_CHECKED and dl["can_manage"] is False


TOO_OLD_ON_COMPUTER = ("Claude on your Kelo server is too old for this. It is updated on the computer the Kelo server is installed on.")
SIGN_OUT_FAILED = "Could not remove the sign-in. Try again in a moment."


@pytest.mark.parametrize("copy,expected", [
    ("main", "Claude on your Kelo server is too old for this. Delete it in My -> Model and download it again."),   # the app downloads it
    ("none", TOO_OLD_ON_COMPUTER),   # review 6: an extra copy cannot download in the app; it is updated on the computer
])
async def test_an_old_runner_says_how_it_is_updated_on_its_copy(copy, expected, monkeypatch, tmp_path):
    """Review 6 (F): "Delete it in My -> Model and download it again" only where the app can download. Sign-out, sign-in and update
    all raise the same sentence from cli_remote; the copy decides which one."""
    up = _updater_for(copy)
    transport = up.pop("transport", None)
    app = create_app(settings(db_path=str(tmp_path / "s.db"), **up), tools=[], stream_fn=scripted(), updater_transport=transport)
    assert app is not None
    monkeypatch.setattr(cli_remote, "remote_url", lambda provider: "http://sidecar.test")
    old = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(404, json={"detail": "not found"})))
    with pytest.raises(Exception) as gone:
        await cli_remote.logout(CLAUDE, client=old)
    assert str(gone.value) == expected and plain(str(gone.value))


async def test_a_sign_out_that_cannot_remove_the_file_says_it_in_plain_words(monkeypatch, tmp_path):
    """Review 6 (G): the sign-out error carried the class name ("Could not remove the sign-in (IsADirectoryError)"). It is now one
    plain sentence; the technical reason stays out of the app."""
    from assistant.providers import cli_manage as manage
    from assistant.providers.types import ProviderError
    folder = tmp_path / "claude"
    (folder / ".credentials.json").mkdir(parents=True)   # a directory where the credentials file should be: unlink fails
    monkeypatch.setattr(manage, "_claude_config_dir", lambda: folder)
    monkeypatch.setattr(manage, "find_command", lambda names, env=None: None)
    with pytest.raises(ProviderError) as failed:
        await manage.cli_logout(CLAUDE, local=True)
    assert str(failed.value) == SIGN_OUT_FAILED
    assert not any(word in str(failed.value) for word in ("Error", "error", "(", ")"))

"""GitHub sign-in tokens renew: a token made by the web sign-in needs the app's client secret to renew, so the renewal goes through the
operator's broker (or is made on the broker itself). Against a pretend GitHub; no real service is contacted."""

import base64
import hashlib
import json
import time
from urllib.parse import parse_qs, urlsplit

import httpx

from assistant import mcp_oauth
from assistant.github_web import GitHubWeb, TOKEN
from assistant.mcp_oauth import RENEWERS, bundle, open_token
from assistant.netguard import Reply
from assistant.oauth_connect import DeviceFlows
from assistant.server import Settings, create_app
from assistant.store import Store

from test_server import AUTH, TOKEN as ACCESS, Running, scripted

CLIENT = "Ov23liKeloApp123456"
SECRET = "0123456789abcdef0123456789abcdef01234567"
RELAY = "https://kelo.example.org/oauth/relay"
BROKER = "https://kelo.example.org"
REFRESH = "ghr_" + "1" * 36   # a refresh token is long, as GitHub makes them


def j(obj, status=200):
    return Reply(status, {"content-type": "application/json"}, json.dumps(obj).encode(), False)


class FakeGitHub:
    """GitHub's token endpoint: a refresh needs the client secret (as GitHub requires for a web sign-in token)."""

    def __init__(self):
        self.calls: list[dict] = []          # every form posted to github.com, for checking what was sent
        self.challenge = ""

    async def fetch(self, method, url, *, allowed_hosts, headers=None, content=None):
        host = urlsplit(url).hostname
        assert host in allowed_hosts
        if url != TOKEN:
            return j({}, 404)
        form = {k: v[0] for k, v in parse_qs(content.decode()).items()}
        self.calls.append(form)
        if form.get("grant_type") == "refresh_token":
            if form.get("client_secret") == SECRET and form.get("refresh_token") == REFRESH:
                return j({"access_token": "gho_renewed", "refresh_token": "ghr_2", "expires_in": 28800, "token_type": "bearer",
                          "scope": "repo,read:user"})
            return j({"error": "incorrect_client_credentials", "error_description": "The client_id and/or client_secret passed are incorrect."})
        ok = (form.get("client_secret") == SECRET and form.get("code") == "gh-code" and form.get("redirect_uri") == RELAY
              and base64.urlsafe_b64encode(hashlib.sha256(form.get("code_verifier", "").encode()).digest()).rstrip(b"=").decode() == self.challenge)
        if not ok:
            return j({"error": "bad_verification_code"})
        return j({"access_token": "gho_web_1", "refresh_token": REFRESH, "expires_in": 28800, "scope": "repo,read:user", "token_type": "bearer"})

    async def whoami(self, url, token):
        return {"login": "octocat"} if token in ("gho_web_1", "gho_renewed") else {}


def expired_github_bundle(refresh=REFRESH):
    b = bundle({"token_endpoint": TOKEN, "client_id": CLIENT}, {"access_token": "gho_web_1", "refresh_token": refresh, "expires_in": 28800})
    b["expires_at"] = time.time() - 10
    return json.dumps(b)


async def test_an_expired_web_sign_in_token_is_renewed_with_the_app_secret_on_the_broker(tmp_path, monkeypatch):
    fake = FakeGitHub()
    st = Store(tmp_path / "op.db")
    gh = GitHubWeb(st, DeviceFlows(st, get_json=fake.whoami), relay=RELAY, fetcher=fake.fetch)
    gh.set_app(CLIENT, SECRET)                                                   # this copy is the broker
    monkeypatch.setitem(RENEWERS, TOKEN, gh.refresh)
    st.save_credential("github-api", "GitHub · @octocat", ["api.github.com"], {"type": "bearer_header"}, "", kind="api")
    st.set_credential_secret("github-api", expired_github_bundle())
    cred = st.credential("github-api")

    opened = await open_token(st, cred, fake.fetch)

    assert opened["secret"] == "gho_renewed"
    saved = json.loads(st.credential("github-api")["secret"])
    assert saved["refresh_token"] == "ghr_2" and saved["expires_at"] > time.time()
    assert fake.calls[-1]["client_secret"] == SECRET and fake.calls[-1]["client_id"] == CLIENT
    assert any(r["detail"] == "OAuth sign-in renewed" for r in st.vault_log() if r.get("item") == "github-api")


async def test_another_copy_renews_through_the_broker(tmp_path, monkeypatch):
    fake = FakeGitHub()
    app = create_app(Settings(token=ACCESS, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "op.db"), oauth_relay=RELAY,
                              public_url=BROKER), tools=[], stream_fn=scripted(), mcp_fetcher=fake.fetch, device_get=fake.whoami)
    async with Running(app) as op, httpx.AsyncClient(base_url=op.url, headers=AUTH) as oc:
        await oc.put("/api/oauth-apps/github", json={"client_id": CLIENT, "client_secret": SECRET})
        github_hosts: list[str] = []

        async def via_broker(method, url, *, allowed_hosts, headers=None, content=None):
            if url.startswith(f"{BROKER}/broker/"):
                r = await httpx.AsyncClient(base_url=op.url).request(method, url.replace(BROKER, ""), headers=headers, content=content)
                return Reply(r.status_code, dict(r.headers), r.content, False)
            github_hosts.append(url)
            return await fake.fetch(method, url, allowed_hosts=allowed_hosts, headers=headers, content=content)

        st = Store(tmp_path / "friend.db")
        gh = GitHubWeb(st, DeviceFlows(st, get_json=fake.whoami), relay=RELAY, broker=BROKER, fetcher=via_broker)
        monkeypatch.setitem(RENEWERS, TOKEN, gh.refresh)
        st.save_credential("github-api", "GitHub · @octocat", ["api.github.com"], {"type": "bearer_header"}, "", kind="api")
        st.set_credential_secret("github-api", expired_github_bundle())

        opened = await open_token(st, st.credential("github-api"), via_broker)

        assert opened["secret"] == "gho_renewed"
        assert github_hosts == []                                                      # the friend's copy never asks github.com itself
        assert fake.calls[-1]["client_secret"] == SECRET                               # the broker asks it with the app secret
        assert json.loads(st.credential("github-api")["secret"])["refresh_token"] == "ghr_2"
        assert (await oc.get("/api/vault")).json()["items"] == []                       # the broker kept nothing


async def test_the_broker_exchange_hands_back_what_renews_the_token(tmp_path, monkeypatch):
    fake = FakeGitHub()
    app = create_app(Settings(token=ACCESS, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "op.db"), oauth_relay=RELAY,
                              public_url=BROKER), tools=[], stream_fn=scripted(), mcp_fetcher=fake.fetch, device_get=fake.whoami)
    async with Running(app) as op, httpx.AsyncClient(base_url=op.url, headers=AUTH) as oc:
        await oc.put("/api/oauth-apps/github", json={"client_id": CLIENT, "client_secret": SECRET})

        async def via_broker(method, url, *, allowed_hosts, headers=None, content=None):
            if url.startswith(f"{BROKER}/broker/"):
                r = await httpx.AsyncClient(base_url=op.url).request(method, url.replace(BROKER, ""), headers=headers, content=content)
                return Reply(r.status_code, dict(r.headers), r.content, False)
            return await fake.fetch(method, url, allowed_hosts=allowed_hosts, headers=headers, content=content)

        st = Store(tmp_path / "friend.db")
        gh = GitHubWeb(st, DeviceFlows(st, get_json=fake.whoami), relay=RELAY, broker=BROKER, fetcher=via_broker)
        url = await gh.start("https://friend.trycloudflare.com")
        fake.challenge = parse_qs(urlsplit(url).query)["code_challenge"][0]
        state = parse_qs(urlsplit(url).query)["state"][0]
        origin, problem = await gh.finish(state, "gh-code")
        assert (origin, problem) == ("https://friend.trycloudflare.com", "")

        saved = json.loads(st.credential("github-api")["secret"])
        assert saved["mark"] == mcp_oauth.MARK and saved["refresh_token"] == REFRESH and saved["token_endpoint"] == TOKEN
        assert saved["access_token"] == "gho_web_1" and saved["client_secret"] == ""
        assert st.credential("github-api")["name"] == "github-api"
        # 8 hours later the friend's copy renews it through the broker, without the owner connecting again
        monkeypatch.setitem(RENEWERS, TOKEN, gh.refresh)
        saved["expires_at"] = time.time() - 10
        st.set_credential_secret("github-api", json.dumps(saved))
        assert (await open_token(st, st.credential("github-api"), via_broker))["secret"] == "gho_renewed"


async def test_a_bundle_without_a_registered_renewer_still_renews_by_the_direct_post(tmp_path, monkeypatch):
    monkeypatch.delitem(RENEWERS, TOKEN, raising=False)
    seen: list[tuple[str, dict]] = []

    async def fetch(method, url, *, allowed_hosts, headers=None, content=None):
        seen.append((url, {k: v[0] for k, v in parse_qs(content.decode()).items()}))
        return j({"access_token": "ms_new", "refresh_token": "ms_r2", "expires_in": 3600})

    b = bundle({"token_endpoint": "https://login.example.com/oauth2/token", "client_id": "app-1"}, {"access_token": "ms_old", "refresh_token": "ms_r1", "expires_in": 3600})
    b["expires_at"] = time.time() - 10
    st = Store(tmp_path / "m.db")
    st.save_credential("microsoft-mail", "Mail", ["graph.microsoft.com"], {"type": "bearer_header"}, "", kind="api")
    st.set_credential_secret("microsoft-mail", json.dumps(b))

    opened = await open_token(st, st.credential("microsoft-mail"), fetch)

    assert opened["secret"] == "ms_new"
    assert seen == [("https://login.example.com/oauth2/token", {"grant_type": "refresh_token", "refresh_token": "ms_r1", "client_id": "app-1"})]

"""A known key is found when digits, letters, "_", "-" or an escape are glued to its left (secret_guard.py per-family left edge, the
masker's held words in agent/found_secrets.py). ANY families (no left condition), UPPER (AWS, SendGrid: no capital on the left) and
LOWER (sk-ant-, sk-, Stripe, gh?_, a connector's own prefix: a digit or the end of an escape, never a letter, "_" or "-"). Ordinary
kebab/snake compounds, all-caps codes, numbers and hashes stay unhidden. Synthetic fake keys only; fake model, no network."""

import re

import httpx
import pytest

from assistant import secret_guard as sg
from assistant.agent.found_secrets import FoundSecrets, Masker
from assistant.server import Settings, create_app
from test_server import AUTH, TOKEN, Running
from test_secret_guard import recording

HIDDEN = "[hidden]"
AWS = "AKIAZQ81LMN0PQRSTUVW"
OAI = "sk-proj-AbC123dEf456GhI789jKl012"
ANT = "sk-ant-api03-Zq7xW2mK9pL4vN8rT1yB6cD3"
STR = "sk_live_51HxYzAbCdEfGhIjKlMnOp"
GH = "ghp_aB3dE5gH7jK9mN1pQ3sT5vX7zA9cE1gI3kM5"
PAT = "github_pat_11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyzABCDEF"
GL = "glpat-xY12zA34bC56dE78fG90"
SLACK = "xoxb-123456789012-1234567890123-AbCdEfGhIjKlMnOpQrStUvWx"
GOO = "AIzaSyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q"
NPM = "npm_" + "aB3dE5gH7jK9mN1pQ3sT5vX7zA9cE1gI3kM5"
HF = "hf_" + "aBcDeFgHiJkLmNoPqRsTuVwXyZaBcD"
XAI = "xai-" + "aB3dE5gH7jK9mN1pQ3sT5vX7zA9cE1gI3kM5aB3dE5"
SHP = "shpat_" + "0123456789abcdef0123456789abcdef"
SG = "SG.aB3dE5gH7jK9mN1pQ3sT5v.X7zA9cE1gI3kM5aB3dE5gH"
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
PEM = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n-----END PRIVATE KEY-----"

# name: (key, kind, label, edge)
FAMILIES = {
    "aws": (AWS, "api_key", "AWS", "upper"), "sendgrid": (SG, "api_key", "", "upper"),
    "anthropic": (ANT, "api_key", "Anthropic", "lower"), "openai": (OAI, "api_key", "OpenAI", "lower"),
    "stripe": (STR, "api_key", "Stripe", "lower"), "github": (GH, "token", "GitHub", "lower"),
    "github_pat": (PAT, "token", "GitHub", "any"), "gitlab": (GL, "token", "GitLab", "any"), "slack": (SLACK, "token", "Slack", "any"),
    "google": (GOO, "api_key", "Google", "any"), "npm": (NPM, "api_key", "", "any"), "hf": (HF, "api_key", "", "any"),
    "xai": (XAI, "api_key", "", "any"), "shopify": (SHP, "api_key", "", "any"), "jwt": (JWT, "token", "", "any"),
    "pem": (PEM, "private_key", "", "any"),
}
ALL = list(FAMILIES)
UPPER_OR_ANY = [n for n, f in FAMILIES.items() if f[3] != "lower"]
ANY = [n for n, f in FAMILIES.items() if f[3] == "any"]
LOWER = [n for n, f in FAMILIES.items() if f[3] == "lower"]


def covered(text, name, finder=sg.find):
    """Some hit covers the whole key, with the family's own kind and label."""
    key, kind, label, _ = FAMILIES[name]
    k0 = text.index(key)
    return any(h.start <= k0 and h.end >= k0 + len(key) and h.kind == kind and h.label == label for h in finder(text))


# ---------------------------------------------------------------------------------------------------------------------- found
def test_t1_the_finding():
    hits = sg.find("12" + AWS)
    assert [(h.start, h.end, h.kind, h.label) for h in hits] == [(2, 22, "api_key", "AWS")]


@pytest.mark.parametrize("name", ALL)
def test_t2_glued_after_digits(name):
    assert covered("내 키 12" + FAMILIES[name][0] + " 저장해줘", name)


@pytest.mark.parametrize("name", UPPER_OR_ANY)
def test_t3_glued_after_small_letters(name):
    assert covered("내 키 abc" + FAMILIES[name][0] + " 저장해줘", name)


@pytest.mark.parametrize("glue", ["x_", "x-"])
@pytest.mark.parametrize("name", UPPER_OR_ANY)
def test_t4_glued_after_underscore_and_dash(name, glue):
    assert covered("내 키 " + glue + FAMILIES[name][0] + " 저장해줘", name)


@pytest.mark.parametrize("name", ["aws", "sendgrid"])
def test_t5_an_all_caps_word_before_is_not_a_key(name):
    assert not covered("part XY" + FAMILIES[name][0], name)


def test_t5_the_any_families_follow_a_capital():
    for name in ANY:
        assert covered("part XY" + FAMILIES[name][0], name), name


@pytest.mark.parametrize("esc", ["\\n", "\\r", "\\t"])
@pytest.mark.parametrize("name", ALL)
def test_t6_after_a_json_escape(name, esc):
    assert covered('{"note":"line1' + esc + FAMILIES[name][0] + '"}', name)


@pytest.mark.parametrize("name", ALL)
def test_t7_after_url_percent_encoding(name):
    assert covered("https://x.test/cb?next=%2Fhome%3Ftoken%3D" + FAMILIES[name][0] + "&a=1", name)


@pytest.mark.parametrize("name", ALL)
def test_t8_guard_the_usual_places(name):
    key = FAMILIES[name][0]
    for text in ("https://x.test/cb?token=" + key + "&a=1", '{"key":"' + key + '"}', "키는" + key):
        assert covered(text, name), text


@pytest.mark.parametrize("name", ALL)
def test_t9_key_hits_of_a_package_file(name):
    key = FAMILIES[name][0]
    assert covered("12" + key, name, sg.key_hits)
    assert covered('{"note":"line1\\n' + key + '"}', name, sg.key_hits)
    if FAMILIES[name][3] != "lower":
        assert covered("abc" + key, name, sg.key_hits)
    assert len(sg.key_hits("12" + AWS)) == 1 and sg.key_hits("12" + AWS)[0].start == 2


# ------------------------------------------------------------------------------------------------------------ false positives
COMPOUNDS = ["task-management-dashboard-settings", "network_test_connectivityChecker", "user_pk_test_fixturevaluesABCDEF",
             "laughs_EveryMorningBeforeBreakfastAgain", "cs-sk-translation-strings-v2"]
ALLCAPS = ["EURASIAJ03RZPONT6MBSPV5", "part LEUCOPLAKIAJFZS4WEAEYFYJ9PC", "see the ESG.sustainabilityreportingframework.environmentalimpactmetrics",
           "config MSG.welcomemessagetemplatetext.renderedoutputvalue ok"]
ORDINARY = ["주문번호 2024110912345678 배송 언제 와?", "commit 3f9a1c07d2b8e4f6a1c3e5b7d9f1a3c5e7b9d1f3",
            "sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08", "010-1234-5678", "+82 10 1234 5678", "1Z999AA10123456784",
            "2024년11월12일 3시30분 1층 203호", "SKU-ASIA-2024-XL", "2024-11-09T10:30:00Z", "11/09/2024", "model ABC1234XYZ", "I like fantasia in Asia/Seoul",
            '<img src="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==">']


@pytest.mark.parametrize("text", COMPOUNDS)
def test_t10_snake_and_kebab_compounds_are_not_keys(text):
    assert sg.find(text) == []


@pytest.mark.parametrize("text", ALLCAPS)
def test_t11_all_caps_glue_is_not_a_key(text):
    assert sg.find(text) == []


@pytest.mark.parametrize("text", ORDINARY)
def test_t12_ordinary_text_is_not_a_key(text):
    assert sg.find(text) == []


# ----------------------------------------------------------------------------------------------------------------------- masker
def stream(*pieces, end="finish"):
    m = Masker()
    out = "".join(m.feed(p) for p in pieces)
    return out + (m.finish() if end == "finish" else m.stop())


def test_t14_a_key_start_split_inside_a_word():
    out = stream("key fooAK", "IAZQLMN", "OPQRSTUVWXY done")
    assert "ZQLMN" not in out and "OPQRS" not in out and HIDDEN in out and out.endswith(" done")


def test_t15_a_key_start_glued_to_a_word():
    out = stream("key fooAKIAZQLMN", "OPQRSTUVWXY done")
    assert "ZQLMN" not in out and "OPQRS" not in out


def test_t16_stop_after_a_glued_start():
    m = Masker()
    out = m.feed("key fooAKIAZQLMN") + m.stop()
    assert "ZQLMN" not in out and out == "key " + HIDDEN


def test_t17_stop_across_pieces():
    m = Masker()
    out = m.feed("key fooAK") + m.feed("IAZQLMN") + m.stop()
    assert "IAZQLMN" not in out and "ZQLMN" not in out


def test_t18_ordinary_words_are_not_held():
    for text in ("I like fantasia", "of euthanasia", "the Asia trip", "a desk task"):
        m = Masker()
        assert m.feed(text) == text and m.finish() == ""


def test_t18_the_clause_reads_the_part_already_passed_on():
    m = Masker()
    first = m.feed("see fooAKIAZQLMN")   # held at once: the start is inside the word
    assert first == "see " and m.feed("OPQRSTUVWXY") == "" and HIDDEN in m.finish() + first


def test_m14_key_starts_covers_every_any_and_upper_start():
    for start in ("-----BEGIN PRIVATE KEY-----", "AIza", "eyJ", "github_pat_", "glpat-", "xoxb-", "xapp-", "npm_", "hf_", "xai-", "shpat_", "AKIA",
                  "ASIA", "SG."):
        assert sg.KEY_STARTS.search("foo" + start), start
    for plain in ("fantasia", "euthanasia", "Asia", "ordinary words"):
        assert sg.KEY_STARTS.search(plain) is None, plain


# ----------------------------------------------------------------------------------------------------------- tool result and chat
def test_t19_a_tool_result_hides_a_key_after_an_escape():
    fs = FoundSecrets()
    out = fs.hide('{"body":"line1\\n' + OAI + '"}')
    assert OAI not in out and "[secret #1: api_key, hidden" in out
    got = fs.get("1")
    assert got is not None and got.value == OAI and got.label == "OpenAI"


async def test_t20_a_chat_message_with_a_glued_key_is_held(tmp_path):
    fn, calls = recording()
    app = create_app(Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "a.db")), tools=[], stream_fn=fn)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        r = await c.post("/api/turns", json={"text": "12" + AWS + " 저장해줘"})
        assert r.status_code == 409, r.text
        d = r.json()["detail"]
        assert d["code"] == "secret_in_message" and d["label"] == "AWS" and AWS not in r.text
        assert calls == [] and (await c.get("/api/messages")).json() == []


# ------------------------------------------------------------------------------------------------------------------- connectors
def test_t21_a_connectors_prefix_follows_a_digit_never_a_letter():
    pats = [("acme", "acme_[A-Za-z0-9]{12}")]
    body = "aB3dE5gH7jK9"
    assert [(h.start, h.target) for h in sg.find("12acme_" + body, pats)] == [(2, ("connector", "acme"))]
    assert sg.find("xacme_" + body, pats) == []
    assert sg.find("x_acme_" + body, pats) == [] and sg.find("x-acme_" + body, pats) == []
    assert [h.start for h in sg.find('{"n":"a\\nacme_' + body + '"}', pats)] == [9]

"""Signed payment approvals (docs/approval-signing.md, approval_sign.py): the message bytes, the shared vectors every app tests
against, which approvals count as payments, the phone's approval key, and the answer route's checks."""

import asyncio
import base64
import json
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from assistant import approval_sign
from assistant.agent import Tool
from assistant.providers import Done, TextDelta, ToolCall
from assistant.server import Settings, create_app
from assistant.tool_roles import PAY_TOOLS

from split_pay import SHOP, Split, direct, job, settle

SHOP_PAGE = SHOP
from test_server import AUTH, TOKEN, Running, follow

VECTORS = Path(__file__).resolve().parents[2] / "docs" / "security" / "approval-sign-vectors.json"


def new_key():
    key = ec.generate_private_key(ec.SECP256R1())
    spki = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return key, base64.b64encode(spki).decode()


def sign(key, message: bytes) -> str:
    return base64.b64encode(key.sign(message, ec.ECDSA(hashes.SHA256()))).decode()


def app_settings(tmp_path, **kw):
    return Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "a.db"), **kw)


# ---- the pure rules and the shared vectors --------------------------------------------------------------------------------------

def test_the_vectors_file_verifies_and_its_bad_cases_do_not():
    doc = json.loads(VECTORS.read_text(encoding="utf-8"))
    assert doc["alg"] == "ES256" and len(doc["approvals"]) == 3 and len(doc["bad"]) == 2
    for a in doc["approvals"]:
        msg = approval_sign.approval_message(a["approval_id"], a["decision"] == "approve", a["issued_at"])
        assert msg.hex() == a["message_hex"]
        assert approval_sign.verify(doc["public_key_spki_b64"], msg, a["sig_b64"]) is True
    for b in doc["bad"]:
        assert approval_sign.verify(doc["public_key_spki_b64"], bytes.fromhex(b["message_hex"]), b["sig_b64"]) is False, b["name"]


def test_the_signed_message_is_exactly_the_documented_bytes():
    assert approval_sign.approval_message("abc", True, 1700000000) == b"kelo-approval v1\nabc\napprove\n1700000000"
    assert approval_sign.approval_message("abc", False, 7) == b"kelo-approval v1\nabc\ndeny\n7"


def test_payments_are_the_purchase_card_and_the_paying_click_only():
    assert approval_sign.is_payment({"name": "confirm_purchase"})
    assert approval_sign.is_payment({"name": "x", "payment": {"site": "shop.example"}})
    assert approval_sign.is_payment({"name": "browser_click", "commit": "pay"})
    assert not approval_sign.is_payment({"name": "send"})
    assert not approval_sign.is_payment({"name": "purchase_result", "ask": "Charged 2 instead of 1"})   # a wrong charge: no money moves
    assert not approval_sign.is_payment({"name": "browser_click", "commit": "security"})
    assert not approval_sign.is_payment({})


def test_only_p256_keys_with_es256_are_accepted_and_garbage_never_verifies():
    p384 = ec.generate_private_key(ec.SECP384R1()).public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    for bad_key in (base64.b64encode(p384).decode(), "not base64 !!", "", base64.b64encode(b"junk").decode()):
        try:
            approval_sign.check_public_key("ES256", bad_key)
        except approval_sign.BadKey:
            pass
        else:
            raise AssertionError(f"accepted {bad_key[:20]!r}")
    _, pub = new_key()
    try:
        approval_sign.check_public_key("RS256", pub)
    except approval_sign.BadKey:
        pass
    else:
        raise AssertionError("accepted another alg")
    assert approval_sign.verify(pub, b"m", "AAAA") is False
    assert approval_sign.verify("junk", b"m", "AAAA") is False


# ---- through the server ---------------------------------------------------------------------------------------------------------

async def pair(c, name="폰"):
    code = (await c.post("/api/devices/pair", headers=AUTH)).json()["code"]
    r = await c.post("/api/pair", json={"code": code, "name": name})
    return {"Authorization": f"Bearer {r.json()['token']}"}, r.json()["device_id"]


async def pending_one(c, phone):
    for _ in range(200):
        items = (await c.get("/api/approvals/pending", headers=phone)).json()["items"]
        if items:
            return items[0]
        await asyncio.sleep(0.02)
    raise AssertionError("no approval is waiting")


def payment_tool():
    async def handler(args):
        return "paid"

    async def describe(args):
        return "Pay the shop"

    return Tool("confirm_purchase", "confirm_purchase", {"type": "object"}, handler, requires_approval=True, describe=describe,
                approval_extra=lambda approval_id, args: {"payment": {"site": "shop.example", "amount_text": "12,000"}})


def plain_tool():
    async def handler(args):
        return "sent"

    async def describe(args):
        return "Send a note"

    return Tool("send", "send", {"type": "object"}, handler, requires_approval=True, describe=describe)


def replies(*calls):
    """A fake model: for each turn, the tool call named, then the closing text (one turn per name)."""
    seq = []
    for name in calls:
        seq += [[ToolCall(f"c-{name}-{len(seq)}", name, "{}"), Done("tool_calls")], [TextDelta("ok"), Done("stop")]]
    it = iter(seq)

    async def fn(provider, request, **kw):
        for ev in next(it):
            yield ev
    return fn


def shop_browser(split):
    """A checkout job needs a browser (a copy without one says so): a page of the shop the jobs pay at."""
    if not split:
        return None
    from assistant.tools.browser import BrowserSession
    from test_agent_profile import ShotPage

    async def connect():
        return ShotPage(SHOP_PAGE)
    return BrowserSession(connect=connect)


def pay_model(split, *names):
    """The same turns two ways: with the switch off the chat makes each call itself (the old path); with the split on (the default) a
    payment is made by a checkout job the chat hands over, and any other call stays with the chat."""
    if split:
        return Split(*[job((n, {})) if n in PAY_TOOLS else direct(n) for n in names])
    return replies(*names)


async def start_turn(c, text="결제해줘"):
    return (await c.post("/api/turns", json={"text": text}, headers=AUTH)).json()["id"]


async def test_a_phone_stores_its_approval_key_and_replacing_it_needs_the_old_one(tmp_path):
    async with Running(create_app(app_settings(tmp_path), tools=[], stream_fn=replies())) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        phone, device_id = await pair(c)
        old_key, old_pub = new_key()
        listing = {d["id"]: d for d in (await c.get("/api/devices", headers=phone)).json()["devices"]}
        assert listing[device_id]["approval_key"] is False and "approval_key" in listing[device_id]
        assert "public_key" not in json.dumps(listing)
        r = await c.post("/api/devices/approval-key", json={"alg": "ES256", "public_key": old_pub}, headers=phone)
        assert r.status_code == 200 and r.json() == {"ok": True, "approval_key": True}
        assert {d["id"]: d for d in (await c.get("/api/devices", headers=phone)).json()["devices"]}[device_id]["approval_key"] is True
        assert (await c.post("/api/devices/approval-key", json={"alg": "ES256", "public_key": old_pub}, headers=AUTH)).status_code == 403
        assert (await c.post("/api/devices/approval-key", json={"alg": "RS256", "public_key": old_pub}, headers=phone)).status_code == 422
        p384 = base64.b64encode(ec.generate_private_key(ec.SECP384R1()).public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).decode()
        assert (await c.post("/api/devices/approval-key", json={"alg": "ES256", "public_key": p384}, headers=phone)).status_code == 422
        # replacing: the old key must sign the new one
        _, new_pub = new_key()
        assert (await c.post("/api/devices/approval-key", json={"alg": "ES256", "public_key": new_pub}, headers=phone)).json()["code"] == \
            "signature_required"
        stranger, _ = new_key()
        msg = approval_sign.key_message("ES256", new_pub)
        bad = await c.post("/api/devices/approval-key", json={"alg": "ES256", "public_key": new_pub, "sig": sign(stranger, msg)}, headers=phone)
        assert bad.status_code == 403 and bad.json()["code"] == "bad_signature"
        good = await c.post("/api/devices/approval-key", json={"alg": "ES256", "public_key": new_pub, "sig": sign(old_key, msg)}, headers=phone)
        assert good.status_code == 200


@pytest.mark.parametrize("split", [False, True], ids=["chat-switch-off", "checkout-job"])
async def test_a_payment_needs_the_phones_signature_and_a_refusal_keeps_the_card_open(tmp_path, split):
    fn = pay_model(split, "confirm_purchase")
    async with Running(create_app(app_settings(tmp_path, payment_specialist=split), tools=[payment_tool()], stream_fn=fn, with_worker_tools=split, browser=shop_browser(split))) as srv, \
            httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        phone, _ = await pair(c)
        key, pub = new_key()
        assert (await c.post("/api/devices/approval-key", json={"alg": "ES256", "public_key": pub}, headers=phone)).status_code == 200
        tid = await start_turn(c)
        card = await pending_one(c, phone)
        aid, issued = card["approval_id"], card["issued_at"]
        assert card["name"] == "confirm_purchase" and isinstance(issued, int)
        url = f"/api/approvals/{aid}"
        r = await c.post(url, json={"approve": True}, headers=phone)
        assert r.status_code == 403 and r.json()["code"] == "signature_required"
        assert (await pending_one(c, phone))["approval_id"] == aid                               # still open
        other, _ = new_key()
        assert (await c.post(url, json={"approve": True, "sig": sign(other, approval_sign.approval_message(aid, True, issued))},
                             headers=phone)).json()["code"] == "bad_signature"
        assert (await c.post(url, json={"approve": True, "sig": sign(key, approval_sign.approval_message(aid, False, issued))},
                             headers=phone)).json()["code"] == "bad_signature"                    # a signature for "deny" is no approval
        assert (await c.post(url, json={"approve": True, "sig": sign(key, approval_sign.approval_message(aid, True, issued + 1))},
                             headers=phone)).json()["code"] == "bad_signature"
        assert (await pending_one(c, phone))["approval_id"] == aid
        ok = await c.post(url, json={"approve": True, "sig": sign(key, approval_sign.approval_message(aid, True, issued))}, headers=phone)
        assert ok.status_code == 200 and ok.json()["decision"] == "allowed_once"
        assert (await c.post(url, json={"approve": True, "sig": sign(key, approval_sign.approval_message(aid, True, issued))},
                             headers=phone)).status_code == 404                                    # answered once
        await follow(c, tid)


@pytest.mark.parametrize("split", [False, True], ids=["chat-switch-off", "checkout-job"])
async def test_denials_and_other_approvals_are_not_signed(tmp_path, split):
    fn = pay_model(split, "confirm_purchase", "send")
    async with Running(create_app(app_settings(tmp_path, payment_specialist=split), tools=[payment_tool(), plain_tool()], stream_fn=fn,
                                             with_worker_tools=split, browser=shop_browser(split))) as srv, \
            httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        phone, _ = await pair(c)
        key, pub = new_key()
        await c.post("/api/devices/approval-key", json={"alg": "ES256", "public_key": pub}, headers=phone)
        tid = await start_turn(c, "결제해줘")
        card = await pending_one(c, phone)
        r = await c.post(f"/api/approvals/{card['approval_id']}", json={"approve": False}, headers=phone)
        assert r.status_code == 200 and r.json()["decision"] == "denied"
        await follow(c, tid)
        await settle(c)                                  # one checkout job per shop: the next payment waits for this job to end
        tid = await start_turn(c, "보내줘")
        card = await pending_one(c, phone)
        assert card["name"] == "send"
        r = await c.post(f"/api/approvals/{card['approval_id']}", json={"approve": True}, headers=phone)
        assert r.status_code == 200 and r.json()["decision"] == "allowed_once"
        await follow(c, tid)


@pytest.mark.parametrize("split", [False, True], ids=["chat-switch-off", "checkout-job"])
async def test_a_phone_without_a_key_still_pays_until_the_owner_requires_signatures(tmp_path, split):
    fn = pay_model(split, "confirm_purchase", "confirm_purchase", "confirm_purchase")
    async with Running(create_app(app_settings(tmp_path, payment_specialist=split), tools=[payment_tool()], stream_fn=fn, with_worker_tools=split, browser=shop_browser(split))) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        phone, _ = await pair(c)
        assert (await c.get("/api/profile", headers=AUTH)).json()["require_signed_payments"] is False
        tid = await start_turn(c)
        card = await pending_one(c, phone)
        assert (await c.post(f"/api/approvals/{card['approval_id']}", json={"approve": True}, headers=phone)).status_code == 200   # as before
        await follow(c, tid)
        await settle(c)

        put = await c.put("/api/profile", json={"require_signed_payments": True}, headers=AUTH)
        assert put.status_code == 200 and put.json()["require_signed_payments"] is True
        assert (await c.get("/api/profile", headers=AUTH)).json()["require_signed_payments"] is True
        tid = await start_turn(c)
        card = await pending_one(c, phone)
        r = await c.post(f"/api/approvals/{card['approval_id']}", json={"approve": True}, headers=phone)
        assert r.status_code == 403 and r.json()["code"] == "signature_required"
        assert r.json()["detail"]["message"] == \
            "Approve payments in the Kelo phone app (you may need to update the app)."
        assert (await c.post(f"/api/approvals/{card['approval_id']}", json={"approve": False}, headers=phone)).status_code == 200
        await follow(c, tid)
        await settle(c)
        assert (await c.put("/api/profile", json={"require_signed_payments": False}, headers=AUTH)).json()["require_signed_payments"] is False


# ---- registering the key the server already holds for this device changes nothing and needs no signature (Kelo Bot, 2026-11-30)

async def test_the_same_key_again_is_ok_with_no_signature_and_no_write(tmp_path, monkeypatch):
    async with Running(create_app(app_settings(tmp_path), tools=[], stream_fn=replies())) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        phone, device_id = await pair(c)
        key, pub = new_key()
        assert (await c.post("/api/devices/approval-key", json={"alg": "ES256", "public_key": pub}, headers=phone)).status_code == 200
        writes = []
        from assistant.store import Store
        real = Store.set_approval_key
        monkeypatch.setattr(Store, "set_approval_key", lambda self, *a, **k: (writes.append(a), real(self, *a, **k))[1])
        again = await c.post("/api/devices/approval-key", json={"alg": "ES256", "public_key": pub}, headers=phone)
        assert again.status_code == 200 and again.json() == {"ok": True, "approval_key": True}
        assert writes == []                                                   # the same key: nothing is written


async def test_a_different_key_still_needs_the_old_keys_signature(tmp_path):
    async with Running(create_app(app_settings(tmp_path), tools=[], stream_fn=replies())) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        phone, _ = await pair(c)
        old_key, old_pub = new_key()
        _, new_pub = new_key()
        await c.post("/api/devices/approval-key", json={"alg": "ES256", "public_key": old_pub}, headers=phone)
        r = await c.post("/api/devices/approval-key", json={"alg": "ES256", "public_key": new_pub}, headers=phone)
        assert r.status_code == 403 and r.json()["code"] == "signature_required"
        stranger, _ = new_key()
        msg = approval_sign.key_message("ES256", new_pub)
        r = await c.post("/api/devices/approval-key", json={"alg": "ES256", "public_key": new_pub, "sig": sign(stranger, msg)}, headers=phone)
        assert r.status_code == 403 and r.json()["code"] == "bad_signature"
        r = await c.post("/api/devices/approval-key", json={"alg": "ES256", "public_key": new_pub, "sig": sign(old_key, msg)}, headers=phone)
        assert r.status_code == 200                                           # the old key's signature replaces it
        r = await c.post("/api/devices/approval-key", json={"alg": "ES256", "public_key": old_pub}, headers=phone)
        assert r.status_code == 403                                           # and the old key is a different key now


async def test_another_devices_key_is_not_the_same_key_for_this_device(tmp_path):
    async with Running(create_app(app_settings(tmp_path), tools=[], stream_fn=replies())) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        a, _ = await pair(c, "a")
        b, _ = await pair(c, "b")
        ka, pa = new_key()
        kb, pb = new_key()
        await c.post("/api/devices/approval-key", json={"alg": "ES256", "public_key": pa}, headers=a)
        await c.post("/api/devices/approval-key", json={"alg": "ES256", "public_key": pb}, headers=b)
        r = await c.post("/api/devices/approval-key", json={"alg": "ES256", "public_key": pa}, headers=b)
        assert r.status_code == 403                                           # A's key sent by B is not B's key: it needs B's signature


# ---- v2: the signature also covers what the card showed (docs/approval-signing.md) -----------------------------------------------

def v2_doc():
    return json.loads(VECTORS.read_text(encoding="utf-8"))


def test_card_hash_matches_the_vectors():
    doc = v2_doc()
    assert len(doc["card_hashes"]) >= 3
    for e in doc["card_hashes"]:
        assert approval_sign.card_bytes(e["card"]).hex() == e["input_hex"], e["name"]
        assert approval_sign.card_hash(e["card"]) == e["card_hash"], e["name"]


def test_the_hostile_vectors_are_distinct_or_equal_where_they_should_be():
    # R2: NFC vs NFD, delimiter injection, list and item boundaries, empty vs missing, trailing space, a long value.
    doc = v2_doc()
    by_name = {e["name"]: e for e in doc["card_hashes"]}
    hostile = [e for e in doc["card_hashes"] if e["name"].startswith("hostile_")]
    assert len(hostile) == 12
    for e in hostile:
        if "same_as" in e:
            assert e["input_hex"] == by_name[e["same_as"]]["input_hex"], e["name"]
            assert e["card_hash"] == by_name[e["same_as"]]["card_hash"], e["name"]
        if "differs_from" in e:
            assert e["input_hex"] != by_name[e["differs_from"]]["input_hex"], e["name"]
            assert e["card_hash"] != by_name[e["differs_from"]]["card_hash"], e["name"]
    # every hostile case that is not declared equal has its own bytes and its own hash
    distinct = [e for e in hostile if "same_as" not in e]
    assert len({e["input_hex"] for e in distinct}) == len(distinct)
    assert len({e["card_hash"] for e in distinct}) == len(distinct)
    # the long value: one changed character at its very end changes the hash (no truncation)
    long_card = json.loads(json.dumps(by_name["hostile_long_value"]["card"]))
    long_card["payment"]["summary"] = long_card["payment"]["summary"][:-1] + "y"
    assert approval_sign.card_hash(long_card) != by_name["hostile_long_value"]["card_hash"]
    assert len(approval_sign.card_bytes(by_name["hostile_long_value"]["card"])) > 70000


def test_the_v2_message_is_exactly_the_documented_bytes():
    assert approval_sign.approval_message_v2("abc", True, 1700000000, "00" * 32) == \
        b"kelo-approval v2\nabc\napprove\n1700000000\n" + b"00" * 32
    assert approval_sign.approval_message_v2("abc", False, 7, "ff") == b"kelo-approval v2\nabc\ndeny\n7\nff"


@pytest.mark.parametrize("value,text", [("x", "x"), (True, ""), (False, ""), (2, "2"), (2.0, "2"), (-0.0, "0"), (1.5, ""), (2 ** 53, ""),
                                        (None, ""), ({}, ""), ([], ""), ("", ""), ("한", "한")])
def test_card_text_rules(value, text):
    assert approval_sign.card_text(value) == text


CARD = {
    "name": "confirm_purchase", "site": "shop.example", "detail": "Pay 12,000",
    "lines": [{"label": "L0", "value": "V0"}, {"label": "L1", "value": "V1"}],
    "payment": {"site": "shop.example", "summary": "Two things", "amount_text": "12,000 KRW", "currency": "KRW", "coupon": "SAVE5",
                "items": [{"name": "Tea", "options": ["red", "large"], "quantity": 2, "price_text": "5,000"}],
                "shipping": {"label": "Home", "name": "Kim", "phone": "010", "formatted": "Seoul\n1-2"}, "order": {"what": "tea"}},
    "card": {"label": "Visa", "brand": "visa", "last4": "4242"},
}
PATHS = ["name", "site", "detail", "lines.0.label", "lines.0.value", "lines.1.value", "payment.site", "payment.summary",
         "payment.amount_text", "payment.currency", "payment.coupon", "payment.items.0.name", "payment.items.0.options.0",
         "payment.items.0.options.1", "payment.items.0.quantity", "payment.items.0.price_text", "payment.shipping.label",
         "payment.shipping.name", "payment.shipping.phone", "payment.shipping.formatted", "payment.order.what", "card.label",
         "card.brand", "card.last4"]


def with_path(card, path, value):
    import copy
    out, node = copy.deepcopy(card), None
    node = out
    keys = path.split(".")
    for k in keys[:-1]:
        node = node[int(k)] if isinstance(node, list) else node[k]
    last = keys[-1]
    if isinstance(node, list):
        node[int(last)] = value
    else:
        node[last] = value
    return out


@pytest.mark.parametrize("path", PATHS)
def test_every_shown_field_changes_the_hash(path):
    new = 3 if path.endswith("quantity") else "changed"
    assert approval_sign.card_hash(with_path(CARD, path, new)) != approval_sign.card_hash(CARD)


def test_a_new_line_or_item_or_option_changes_the_hash():
    import copy
    more = copy.deepcopy(CARD)
    more["lines"].append({"label": "x", "value": "y"})
    assert approval_sign.card_hash(more) != approval_sign.card_hash(CARD)
    more = copy.deepcopy(CARD)
    more["payment"]["items"][0]["options"].append("z")
    assert approval_sign.card_hash(more) != approval_sign.card_hash(CARD)


def test_fields_not_drawn_do_not_change_the_hash():
    h = approval_sign.card_hash(CARD)
    for extra in ({"payment": {**CARD["payment"], "amount": 12000.0}}, {"reason_text": "why"}, {"expires_at": 5}, {"issued_at": 9},
                  {"card": {**CARD["card"], "id": "c1"}}, {"arguments": {"a": 1}}, {"approval_id": "x"}):
        assert approval_sign.card_hash({**CARD, **extra}) == h, extra


def test_the_length_prefix_stops_one_field_leaking_into_the_next():
    a = {**CARD, "name": "a\nsite\n3\nxyz", "site": ""}
    b = {**CARD, "name": "a", "site": "xyz"}
    assert approval_sign.card_hash(a) != approval_sign.card_hash(b)


def test_a_card_without_payment_or_card_still_hashes():
    assert len(approval_sign.card_hash({"name": "browser_click", "commit": "pay", "payment": None})) == 64
    assert approval_sign.card_hash({}) == approval_sign.card_hash({"payment": None, "card": None, "lines": None})


def test_the_v2_vectors_verify_and_the_bad_ones_do_not():
    doc = v2_doc()
    pub = doc["public_key_spki_b64"]
    by_name = {e["name"]: e for e in doc["card_hashes"]}
    assert len(doc["approvals_v2"]) == 3 and {b["name"] for b in doc["bad_v2"]} >= {"card_hash_changed", "v1_signature_as_v2", "v2_signature_as_v1"}
    for a in doc["approvals_v2"]:
        assert a["card_hash"] == by_name[a["card"]]["card_hash"]
        msg = approval_sign.approval_message_v2(a["approval_id"], a["decision"] == "approve", a["issued_at"], a["card_hash"])
        assert msg.hex() == a["message_hex"]
        assert approval_sign.verify(pub, msg, a["sig_b64"]) is True
    for b in doc["bad_v2"]:
        assert approval_sign.verify(pub, bytes.fromhex(b["message_hex"]), b["sig_b64"]) is False, b["name"]
    assert len(doc["approvals"]) == 3 and len(doc["bad"]) == 2          # the v1 part is untouched


def test_the_generator_reproduces_the_v2_part():
    import sys
    sys.path.insert(0, str(Path(__file__).parent))
    import approval_sign_vectors_gen as gen
    fresh, doc = gen.generate(), v2_doc()
    for key in ("approvals", "bad", "card_hashes", "approvals_v2", "bad_v2", "public_key_spki_b64"):
        assert fresh[key] == doc[key], key


# ---- through the server (the card offers v2; the answer is checked against the card the server keeps) ---------------------------------

LINES_ALL = {"X-Kelo-App-Lines": "all"}


async def pending_card(c, phone):
    for _ in range(200):
        items = (await c.get("/api/approvals/pending", headers={**phone, **LINES_ALL})).json()["items"]
        if items:
            return items[0]
        await asyncio.sleep(0.02)
    raise AssertionError("no approval is waiting")


def sign_v2(key, card, approve=True, issued=None):
    h = approval_sign.card_hash(card)
    return sign(key, approval_sign.approval_message_v2(card["approval_id"], approve, issued if issued is not None else card["issued_at"], h))


async def paying_server(tmp_path, split, *names):
    fn = pay_model(split, *names)
    return Running(create_app(app_settings(tmp_path, payment_specialist=split), tools=[payment_tool(), plain_tool()], stream_fn=fn,
                              with_worker_tools=split, browser=shop_browser(split)))


@pytest.mark.parametrize("split", [False, True], ids=["chat-switch-off", "checkout-job"])
async def test_a_payment_card_offers_v2_and_other_cards_do_not(tmp_path, split):
    async with await paying_server(tmp_path, split, "confirm_purchase", "send") as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        phone, _ = await pair(c)
        tid = await start_turn(c)
        card = await pending_card(c, phone)
        assert card["sig_v"] == 2
        await c.post(f"/api/approvals/{card['approval_id']}", json={"approve": False}, headers=phone)
        await follow(c, tid)
        await settle(c)
        tid = await start_turn(c, "보내줘")
        card = await pending_card(c, phone)
        assert card["name"] == "send" and "sig_v" not in card
        await c.post(f"/api/approvals/{card['approval_id']}", json={"approve": False}, headers=phone)
        await follow(c, tid)


@pytest.mark.parametrize("split", [False, True], ids=["chat-switch-off", "checkout-job"])
async def test_a_v2_signature_over_the_shown_card_approves_and_another_card_is_refused(tmp_path, split):
    async with await paying_server(tmp_path, split, "confirm_purchase") as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        phone, _ = await pair(c)
        key, pub = new_key()
        await c.post("/api/devices/approval-key", json={"alg": "ES256", "public_key": pub}, headers=phone)
        tid = await start_turn(c)
        card = await pending_card(c, phone)
        url = f"/api/approvals/{card['approval_id']}"
        changed = {**card, "payment": {**card["payment"], "amount_text": "1,000,000"}}
        r = await c.post(url, json={"approve": True, "sig_v": 2, "sig": sign_v2(key, changed)}, headers=phone)
        assert r.status_code == 403 and r.json()["code"] == "bad_signature"
        assert (await pending_card(c, phone))["approval_id"] == card["approval_id"]                 # still open
        r = await c.post(url, json={"approve": True, "sig_v": 2, "sig": sign(key, approval_sign.approval_message(
            card["approval_id"], True, card["issued_at"]))}, headers=phone)                          # v1 bytes claiming v2
        assert r.status_code == 403
        ok = await c.post(url, json={"approve": True, "sig_v": 2, "sig": sign_v2(key, card)}, headers=phone)
        assert ok.status_code == 200 and ok.json()["decision"] == "allowed_once"
        await follow(c, tid)


async def test_v1_is_accepted_from_a_device_that_never_signed_v2_but_not_after(tmp_path):
    async with await paying_server(tmp_path, False, "confirm_purchase", "confirm_purchase", "confirm_purchase") as srv, \
            httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        a, _ = await pair(c, "a")
        b, _ = await pair(c, "b")
        ka, pa = new_key()
        kb, pb = new_key()
        await c.post("/api/devices/approval-key", json={"alg": "ES256", "public_key": pa}, headers=a)
        await c.post("/api/devices/approval-key", json={"alg": "ES256", "public_key": pb}, headers=b)
        tid = await start_turn(c)
        card = await pending_card(c, a)
        assert (await c.post(f"/api/approvals/{card['approval_id']}", json={"approve": True, "sig_v": 2, "sig": sign_v2(ka, card)},
                             headers=a)).status_code == 200                                         # A signs v2 once
        await follow(c, tid)
        tid = await start_turn(c)
        card = await pending_card(c, a)
        url = f"/api/approvals/{card['approval_id']}"
        v1 = sign(ka, approval_sign.approval_message(card["approval_id"], True, card["issued_at"]))
        r = await c.post(url, json={"approve": True, "sig": v1}, headers=a)                          # A never goes back to v1
        assert r.status_code == 403 and r.json()["code"] == "bad_signature"
        assert (await pending_card(c, a))["approval_id"] == card["approval_id"]
        assert (await c.post(url, json={"approve": True, "sig_v": 2, "sig": sign_v2(ka, card)}, headers=a)).status_code == 200
        await follow(c, tid)
        tid = await start_turn(c)
        card = await pending_card(c, b)
        v1b = sign(kb, approval_sign.approval_message(card["approval_id"], True, card["issued_at"]))
        assert (await c.post(f"/api/approvals/{card['approval_id']}", json={"approve": True, "sig": v1b}, headers=b)).status_code == 200  # B never did v2
        await follow(c, tid)


async def test_sig_v_out_of_range_is_422(tmp_path):
    async with await paying_server(tmp_path, False, "confirm_purchase") as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        phone, _ = await pair(c)
        await start_turn(c)
        card = await pending_card(c, phone)
        for v in (3, 0):
            assert (await c.post(f"/api/approvals/{card['approval_id']}", json={"approve": True, "sig_v": v}, headers=phone)).status_code == 422


def test_the_signature_version_of_a_device_only_goes_up(tmp_path):
    from assistant.store import Store
    store = Store(str(tmp_path / "s.db"))
    device = store.redeem_pairing(store.new_pairing(), "phone")[0]
    assert store.approval_sig_v(device) == 1
    store.raise_approval_sig_v(device, 2)
    store.raise_approval_sig_v(device, 1)
    assert store.approval_sig_v(device) == 2


# ---- R3: an unpaired surrogate in a payment card is refused when the card is made (told, never cleaned), and never a 500 at Allow

def surrogate_tool(handler_ran: list):
    async def handler(args):
        handler_ran.append(args)
        return "paid"

    async def describe(args):
        return "Pay the shop"

    return Tool("confirm_purchase", "confirm_purchase", {"type": "object"}, handler, requires_approval=True, describe=describe,
                approval_extra=lambda approval_id, args: {"payment": {"site": "shop\ud800.example", "amount_text": "12,000"}})


async def test_a_payment_card_with_an_unpaired_surrogate_is_refused_when_made_and_the_run_is_told(tmp_path):
    ran, seen = [], []
    base = replies("confirm_purchase")

    async def recording(provider, request, **kw):
        seen.append(repr(request))
        async for ev in base(provider, request, **kw):
            yield ev
    fn = recording
    async with Running(create_app(app_settings(tmp_path, payment_specialist=False), tools=[surrogate_tool(ran), plain_tool()], stream_fn=fn,
                                  with_worker_tools=False, browser=None)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        phone, _ = await pair(c)
        tid = await start_turn(c)
        await follow(c, tid)
        assert (await c.get("/api/approvals/pending", headers=phone)).json()["items"] == []   # no card was shown
        assert ran == []                                                                      # nothing was run
        assert any("cannot be stored" in s for s in seen)                                     # the run is told it was not made


async def test_a_stored_payment_card_with_a_surrogate_is_a_403_and_stays_open_never_a_500(tmp_path):
    async with await paying_server(tmp_path, False, "confirm_purchase") as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        phone, _ = await pair(c)
        key, pub = new_key()
        assert (await c.post("/api/devices/approval-key", json={"alg": "ES256", "public_key": pub}, headers=phone)).status_code == 200
        await start_turn(c)
        card = await pending_card(c, phone)
        app_state = srv.server.config.app.state.appctx
        app_state.pending_approvals[card["approval_id"]]["payment"]["site"] = "shop\ud800.example"   # a card that could not be made
        r = await c.post(f"/api/approvals/{card['approval_id']}", json={"approve": True, "sig_v": 2, "sig": sign_v2(key, card)},
                         headers=phone)
        assert r.status_code == 403 and r.json()["detail"]["code"] == "bad_signature"
        assert app_state.pending_approvals[card["approval_id"]]["payment"]["site"] == "shop\ud800.example"   # still open, not changed


def signed_with(activity, approval_id):
    return activity.store._all("SELECT signed_with FROM approval_log WHERE id = ?", (approval_id,))[0]["signed_with"]


async def test_the_approval_log_keeps_the_signature_version_the_server_accepted(tmp_path):
    async with await paying_server(tmp_path, False, "confirm_purchase", "confirm_purchase") as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        a, _ = await pair(c, "a")
        b, _ = await pair(c, "b")
        ka, pa = new_key()
        kb, pb = new_key()
        await c.post("/api/devices/approval-key", json={"alg": "ES256", "public_key": pa}, headers=a)
        await c.post("/api/devices/approval-key", json={"alg": "ES256", "public_key": pb}, headers=b)
        activity = srv.server.config.app.state.activity
        tid = await start_turn(c)
        card = await pending_card(c, a)
        r = await c.post(f"/api/approvals/{card['approval_id']}", json={"approve": True, "sig_v": 2, "sig": sign_v2(ka, card)}, headers=a)
        assert r.status_code == 200
        assert signed_with(activity, card["approval_id"]) == 2                 # v2 from a phone that signs v2: recorded as 2
        await follow(c, tid)
        tid = await start_turn(c)
        card = await pending_card(c, b)
        v1 = sign(kb, approval_sign.approval_message(card["approval_id"], True, card["issued_at"]))
        r = await c.post(f"/api/approvals/{card['approval_id']}", json={"approve": True, "sig": v1}, headers=b)
        assert r.status_code == 200
        assert signed_with(activity, card["approval_id"]) == 1                 # v1 from an old phone: recorded as 1
        await follow(c, tid)


def test_an_approval_log_from_before_the_change_gets_the_column_and_keeps_its_rows(tmp_path):
    from assistant.activity import Activity
    from assistant.store import Store
    store = Store(tmp_path / "a.db")
    act = Activity(store)
    act.log_approval("ap-old", task_id=None, tool="confirm_purchase", label="Buy", site="shop.example", detail="d", kind="send")
    act.answer_approval("ap-old", "allowed_once", "app")
    store._run("ALTER TABLE approval_log DROP COLUMN signed_with")   # the schema as it was before signed_with existed
    assert "signed_with" not in {r[1] for r in store._db.execute("PRAGMA table_info(approval_log)")}
    again = Activity(Store(tmp_path / "a.db"))                        # opening the old file again migrates it
    assert "signed_with" in {r[1] for r in again.store._db.execute("PRAGMA table_info(approval_log)")}
    assert again.approval("ap-old")["decision"] == "allowed_once"
    assert signed_with(again, "ap-old") == 0                           # an old row: not signed
    again.log_approval("ap-v1", task_id=None, tool="confirm_purchase", label="Buy", site="shop.example", detail="d", kind="send")
    again.answer_approval("ap-v1", "allowed_once", "app", 1)
    again.log_approval("ap-v2", task_id=None, tool="confirm_purchase", label="Buy", site="shop.example", detail="d", kind="send")
    again.answer_approval("ap-v2", "allowed_once", "app", 2)
    assert (signed_with(again, "ap-v1"), signed_with(again, "ap-v2")) == (1, 2)

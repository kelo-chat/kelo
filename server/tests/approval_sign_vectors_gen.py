"""Writes docs/security/approval-sign-vectors.json: the shared test vectors for signed payment approvals (approval_sign.py).

The key pair is a TEST key derived from a fixed label: its private part lives only here, is used for these vectors and is never
used for anything real. The apps only need the public key and the signatures in the file.

  uv run python server/tests/approval_sign_vectors_gen.py --write   # (re)writes the file: the v1 part is kept as it is (its signatures are
                                                                    # random, never re-signed); the v2 part is deterministic (RFC 6979)
  uv run python server/tests/approval_sign_vectors_gen.py --check   # exit 1 when a vector does not verify or the v2 part differs
"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from assistant import approval_sign  # noqa: E402

FILE = Path(__file__).resolve().parents[2] / "docs" / "security" / "approval-sign-vectors.json"
LABEL = b"kelo approval-sign TEST key v1 (not a real key)"
APPROVALS = [   # (approval_id, decision, issued_at)
    ("3f9c0a1e5b7d42c8a6e1f0b9d2c4a7e3", True, 1789000000),
    ("b1e4d7a20c9f4e6b8d3a5c7e9f1b2d4a", True, 1789000123),
    ("6a2c8e4f0b1d3c5e7a9b2d4f6e8c0a1b", False, 1789003600),
]


def test_key() -> ec.EllipticCurvePrivateKey:
    order = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551   # P-256 group order
    d = int.from_bytes(hashlib.sha256(LABEL).digest(), "big") % (order - 1) + 1
    return ec.derive_private_key(d, ec.SECP256R1())


def v2_cards() -> list[dict]:
    kor = {"type": "approval_request", "name": "confirm_purchase", "site": "shop.example", "detail": "결제를 진행합니다",
           "lines": [{"label": "가게", "value": "shop.example"}, {"label": "합계", "value": "12,000원"}, {"label": "a", "value": "b"},
                     {"label": "c", "value": "d"}, {"label": "e", "value": "f"}],
           "payment": {"site": "shop.example", "summary": "차 두 가지", "amount": 12000.0, "amount_text": "12,000원", "currency": "KRW",
                       "coupon": "SAVE5",
                       "items": [{"name": "홍차", "options": ["빨강", "큰 것"], "quantity": 2, "price_text": "5,000원"},
                                 {"name": "녹차", "options": [], "quantity": 2.0, "price_text": "2,000원"}],
                       "shipping": {"source": "profile", "label": "집", "name": "김켈로", "phone": "+821012345678",
                                    "formatted": "서울시 어딘가 1\n2층", "country": "KR"},
                       "order": {"what": "차"}},
           "card": {"id": "c1", "label": "신한", "brand": "visa", "last4": "4242"}}
    click = {"type": "approval_request", "name": "browser_click", "site": "shop.example", "commit": "pay",
             "detail": "Click Pay now\nTotal 5.00", "lines": [{"label": "Button", "value": "Pay now"}, {"label": "Total", "value": "5.00"}]}
    edge = {"name": "confirm_purchase", "site": "a", "detail": "\nsite\n3\nabc\n",
            "payment": {"site": "\u1112\u1161\u11ab", "summary": 5, "amount_text": "1", "currency": "USD", "coupon": None,
                        "items": [{"name": "x", "quantity": 1.5, "price_text": "1"}, {"name": "y", "quantity": True, "options": ["o"]}],
                        "shipping": None, "order": None}}
    return [{"name": "korean_purchase", "card": kor}, {"name": "paying_click", "card": click}, {"name": "edge_values", "card": edge},
            {"name": "no_payment_no_card", "card": {"name": "confirm_purchase", "payment": None}}]


def base_card() -> dict:
    """A small payment card the hostile cases change one thing of (each case below says what it differs from or equals)."""
    return {"name": "confirm_purchase", "site": "shop.example", "detail": "pay", "lines": [{"label": "Total", "value": "10 USD"}],
            "payment": {"site": "shop.example", "summary": "one", "amount_text": "10", "currency": "USD",
                        "items": [{"name": "item", "options": ["o1"], "quantity": 1, "price_text": "10"}],
                        "shipping": None, "order": None, "coupon": None},
            "card": {"label": "Card", "brand": "visa", "last4": "4242"}}


def _with(path: list, value, drop: bool = False) -> dict:
    c = json.loads(json.dumps(base_card()))
    node = c
    for k in path[:-1]:
        node = node[k]
    if drop:
        del node[path[-1]]
    else:
        node[path[-1]] = value
    return c


def hostile_cards() -> list[dict]:
    """Hostile values for the shared vectors. `same_as` = the two must hash to the same bytes (a missing field and an empty one both draw
    nothing); `differs_from` = the bytes must differ. Every other case is only checked against its own stored bytes."""
    long_value = "x" * 70000   # over 64 KiB: a length is never cut short
    nfc = "caf\u00e9"          # NFC: one code point
    nfd = "cafe\u0301"         # NFD: e + combining acute: different bytes, same look
    return [
        {"name": "hostile_nfc_merchant", "card": _with(["payment", "site"], nfc), "differs_from": "hostile_nfd_merchant"},
        {"name": "hostile_nfd_merchant", "card": _with(["payment", "site"], nfd)},
        {"name": "hostile_delimiter_in_merchant", "card": _with(["payment", "site"], "shop\npayment.summary\n3\none\n"),
         "differs_from": "hostile_nfd_merchant"},
        {"name": "hostile_delimiter_in_item_name", "card": _with(["payment", "items"], [{"name": "item\nprice_text\n2\n10\n", "options": ["o1"],
                                                                                    "quantity": 1, "price_text": "10"}]),
         "differs_from": "hostile_nfd_merchant"},
        {"name": "hostile_option_joined", "card": _with(["payment", "items"], [{"name": "item", "options": ["o1\no2"], "quantity": 1,
                                                                                "price_text": "10"}])},
        {"name": "hostile_option_split", "card": _with(["payment", "items"], [{"name": "item", "options": ["o1", "o2"], "quantity": 1,
                                                                               "price_text": "10"}]), "differs_from": "hostile_option_joined"},
        {"name": "hostile_two_items", "card": _with(["payment", "items"], [{"name": "item", "options": ["o1"], "quantity": 1, "price_text": "10"},
                                                                          {"name": "item", "options": [], "quantity": 1, "price_text": "10"}]),
         "differs_from": "hostile_option_split"},
        {"name": "hostile_empty_coupon", "card": _with(["payment", "coupon"], ""), "same_as": "hostile_missing_coupon"},
        {"name": "hostile_missing_coupon", "card": _with(["payment", "coupon"], None, drop=True)},
        {"name": "hostile_null_coupon", "card": _with(["payment", "coupon"], None), "same_as": "hostile_missing_coupon"},
        {"name": "hostile_trailing_space", "card": _with(["payment", "amount_text"], "10 "), "differs_from": "hostile_missing_coupon"},
        {"name": "hostile_long_value", "card": _with(["payment", "summary"], long_value), "differs_from": "hostile_missing_coupon"},
    ]


V2_APPROVALS = [   # (approval_id, decision, issued_at, card name)
    ("c0a7e1d93b5f4a6c8e2d1f0b7a9c3e5d", True, 1789100000, "korean_purchase"),
    ("0d4b8f2a6c1e4d7a9b3f5c8e2a1d6b4f", True, 1789100500, "paying_click"),
    ("9e3c7a1f5b2d4e8a6c0b1d3f7e9a2c4b", False, 1789101000, "korean_purchase"),
]


def v2_part(key, pub: str) -> dict:
    cards = [{"name": c["name"], "card": c["card"], "input_hex": approval_sign.card_bytes(c["card"]).hex(),
              "card_hash": approval_sign.card_hash(c["card"])} for c in v2_cards() + hostile_cards()]
    for c, h in zip(hostile_cards(), cards[len(cards) - len(hostile_cards()):]):
        for rel in ("same_as", "differs_from"):
            if rel in c:
                h[rel] = c[rel]
    by_name = {c["name"]: c for c in cards}

    def sig(msg: bytes) -> str:
        return base64.b64encode(key.sign(msg, ec.ECDSA(hashes.SHA256(), deterministic_signing=True))).decode()
    approvals = []
    for approval_id, approve, issued_at, card_name in V2_APPROVALS:
        msg = approval_sign.approval_message_v2(approval_id, approve, issued_at, by_name[card_name]["card_hash"])
        approvals.append({"approval_id": approval_id, "decision": "approve" if approve else "deny", "issued_at": issued_at,
                          "card": card_name, "card_hash": by_name[card_name]["card_hash"], "message_hex": msg.hex(), "sig_b64": sig(msg)})
    first = approvals[0]
    changed = json.loads(json.dumps(by_name[first["card"]]["card"]))
    changed["payment"]["amount_text"] = "1,200,000원"
    wrong = approval_sign.approval_message_v2(first["approval_id"], True, first["issued_at"], approval_sign.card_hash(changed))
    v1_msg = approval_sign.approval_message(first["approval_id"], True, first["issued_at"])
    bad = [
        {"name": "card_hash_changed", "message_hex": wrong.hex(), "sig_b64": first["sig_b64"], "expect": "bad_signature"},
        {"name": "v1_signature_as_v2", "message_hex": first["message_hex"], "sig_b64": sig(v1_msg), "expect": "bad_signature"},
        {"name": "v2_signature_as_v1", "message_hex": v1_msg.hex(), "sig_b64": first["sig_b64"], "expect": "bad_signature"},
    ]
    return {"card_hashes": cards, "approvals_v2": approvals, "bad_v2": bad}


def generate() -> dict:
    key = test_key()
    spki = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    public_key = base64.b64encode(spki).decode()
    if FILE.exists():   # the v1 part stays exactly as published (its signatures are random: never re-signed)
        old = json.loads(FILE.read_text(encoding="utf-8"))
        return {**{k: old[k] for k in ("format", "suite", "alg", "test_key_only", "public_key_spki_b64", "approvals", "bad")},
                **v2_part(key, public_key)}
    approvals = []
    for approval_id, approve, issued_at in APPROVALS:
        msg = approval_sign.approval_message(approval_id, approve, issued_at)
        sig = base64.b64encode(key.sign(msg, ec.ECDSA(hashes.SHA256()))).decode()
        approvals.append({"approval_id": approval_id, "decision": "approve" if approve else "deny", "issued_at": issued_at,
                          "message_hex": msg.hex(), "sig_b64": sig})
    first = approvals[0]
    msg_later = approval_sign.approval_message(first["approval_id"], True, first["issued_at"] + 1)
    flipped = bytearray(base64.b64decode(first["sig_b64"]))
    flipped[10] ^= 0x01   # inside r of the DER signature
    bad = [
        {"name": "issued_at_changed", "message_hex": msg_later.hex(), "sig_b64": first["sig_b64"], "expect": "bad_signature"},
        {"name": "signature_byte_flipped", "message_hex": first["message_hex"], "sig_b64": base64.b64encode(bytes(flipped)).decode(),
         "expect": "bad_signature"},
    ]
    return {"format": 1, "suite": "approval-sign v1", "alg": "ES256", "test_key_only": True,
            "public_key_spki_b64": public_key, "approvals": approvals, "bad": bad,
            **v2_part(key, public_key)}


def dumps(doc: dict) -> str:
    return json.dumps(doc, indent=1, ensure_ascii=False) + "\n"


def by_name_cards(doc: dict) -> dict:
    return {e["name"]: e for e in doc.get("card_hashes", [])}


def check(doc: dict) -> list[str]:
    problems = []
    pub = doc["public_key_spki_b64"]
    for a in doc["approvals"]:
        msg = approval_sign.approval_message(a["approval_id"], a["decision"] == "approve", a["issued_at"])
        if msg.hex() != a["message_hex"]:
            problems.append(f"message differs for {a['approval_id']}")
        if not approval_sign.verify(pub, bytes.fromhex(a["message_hex"]), a["sig_b64"]):
            problems.append(f"valid vector does not verify: {a['approval_id']}")
    for b in doc["bad"]:
        if approval_sign.verify(pub, bytes.fromhex(b["message_hex"]), b["sig_b64"]):
            problems.append(f"bad vector verifies: {b['name']}")
    for e in doc.get("card_hashes", []):
        if approval_sign.card_bytes(e["card"]).hex() != e["input_hex"] or approval_sign.card_hash(e["card"]) != e["card_hash"]:
            problems.append(f"card hash differs: {e['name']}")
        if "same_as" in e and e["input_hex"] != by_name_cards(doc)[e["same_as"]]["input_hex"]:
            problems.append(f"{e['name']} should equal {e['same_as']}")
        if "differs_from" in e and e["input_hex"] == by_name_cards(doc)[e["differs_from"]]["input_hex"]:
            problems.append(f"{e['name']} should differ from {e['differs_from']}")
    for a in doc.get("approvals_v2", []):
        msg = approval_sign.approval_message_v2(a["approval_id"], a["decision"] == "approve", a["issued_at"], a["card_hash"])
        if msg.hex() != a["message_hex"] or not approval_sign.verify(pub, msg, a["sig_b64"]):
            problems.append(f"v2 vector does not verify: {a['approval_id']}")
    for b in doc.get("bad_v2", []):
        if approval_sign.verify(pub, bytes.fromhex(b["message_hex"]), b["sig_b64"]):
            problems.append(f"bad v2 vector verifies: {b['name']}")
    fresh = generate()
    for k in ("card_hashes", "approvals_v2", "bad_v2"):
        if doc.get(k) != fresh[k]:
            problems.append(f"{k} differs from a fresh generate()")
    return problems


if __name__ == "__main__":
    if "--write" in sys.argv:
        FILE.write_text(dumps(generate()), encoding="utf-8")
        print("wrote", FILE)
    doc = json.loads(FILE.read_text(encoding="utf-8"))
    problems = check(doc)
    for p in problems:
        print("PROBLEM", p)
    sys.exit(1 if problems else 0)

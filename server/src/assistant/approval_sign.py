"""Signed payment approvals (docs/approval-signing.md): the phone signs the answer to a payment card with a key that lives only in its
hardware keystore (Android Keystore / Secure Enclave), so a leaked device token alone cannot approve a payment.

Pure functions, no web framework here:

- `is_payment(event)`: which approval cards are payments (the kinds are listed in the doc and in the report).
- `approval_message(approval_id, approve, issued_at)`: the exact bytes the phone signs:
  UTF-8 of "kelo-approval v1\\n" + approval_id + "\\n" + ("approve" | "deny") + "\\n" + str(issued_at).
- `key_message(alg, public_key)`: the bytes an old key signs to replace a device's approval key.
- `check_public_key` / `verify`: ECDSA P-256 with SHA-256, DER signatures, keys as base64 SubjectPublicKeyInfo DER.

Shared test vectors: docs/security/approval-sign-vectors.json (server/tests/test_approval_sign.py checks them).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
from collections.abc import Mapping
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import load_der_public_key

ALG = "ES256"
MESSAGE_PREFIX = "kelo-approval v1\n"
MESSAGE_PREFIX_V2 = "kelo-approval v2\n"   # v2 also carries the hash of the card the phone showed
CARD_PREFIX = "kelo-card v1\n"
SIG_V2 = 2                                  # the version a payment card offers (event["sig_v"]) and an answer names (sig_v)
MAX_CARD_INT = 2 ** 53
KEY_MESSAGE_PREFIX = "kelo-approval-key v1\n"
MAX_KEY_BYTES = 256          # a P-256 SubjectPublicKeyInfo is 91 bytes; anything much bigger is not that key
MAX_SIG_BYTES = 256          # a DER ECDSA P-256 signature is 70-72 bytes


class BadKey(ValueError):
    """A public key that is not a usable ES256 key (wrong encoding, not P-256, too big)."""


def is_payment(event: dict[str, Any]) -> bool:
    """A payment approval: the purchase card (checkout_review or confirm_purchase, which carry "payment"), or a browser click the page judged to be the
    one that pays (commit "pay"). Denials and every other kind are not payments."""
    return bool(event.get("payment")) or event.get("name") in ("confirm_purchase", "checkout_review") or event.get("commit") == "pay"


def approval_message(approval_id: str, approve: bool, issued_at: int) -> bytes:
    decision = "approve" if approve else "deny"
    return f"{MESSAGE_PREFIX}{approval_id}\n{decision}\n{int(issued_at)}".encode("utf-8")


def approval_message_v2(approval_id: str, approve: bool, issued_at: int, card_hash_hex: str) -> bytes:
    decision = "approve" if approve else "deny"
    return f"{MESSAGE_PREFIX_V2}{approval_id}\n{decision}\n{int(issued_at)}\n{card_hash_hex}".encode("utf-8")


def card_text(v: Any) -> str:
    """One card value as the hash sees it: a string as it is, an integral number below 2^53 as its digits, anything else ""."""
    if isinstance(v, str):
        return v
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return ""
    if isinstance(v, float) and (v != v or v in (float("inf"), float("-inf")) or v != int(v)):
        return ""
    n = int(v)
    return str(n) if abs(n) < MAX_CARD_INT else ""


def _obj(v: Any) -> Mapping[str, Any]:
    return v if isinstance(v, Mapping) else {}


def _arr(v: Any) -> list[Any]:
    return v if isinstance(v, list) else []


class UnhashableCard(ValueError):
    """A hashed card value holds a character UTF-8 cannot store (an unpaired surrogate). Such a payment card is refused when it is made:
    it is never cleaned up, and the phone is never asked to sign it."""


def card_bytes(card: Mapping[str, Any]) -> bytes:
    """What the phone signs a payment card by (docs/approval-signing.md): the fields the card draws, each as `key`, byte length, value,
    so no value can run into the next. The same bytes in Kotlin and Swift (the shared vectors)."""
    out = bytearray(CARD_PREFIX.encode("utf-8"))

    def put(key: str, value: Any) -> None:
        try:
            raw = card_text(value).encode("utf-8")
        except UnicodeEncodeError:
            raise UnhashableCard(key) from None
        out.extend(f"{key}\n{len(raw)}\n".encode("utf-8") + raw + b"\n")

    def count(key: str, n: int) -> None:
        put(key, n)

    for k in ("name", "site", "detail"):
        put(k, card.get(k))
    lines = _arr(card.get("lines"))
    count("lines", len(lines))
    for i, line in enumerate(lines):
        put(f"lines.{i}.label", _obj(line).get("label"))
        put(f"lines.{i}.value", _obj(line).get("value"))
    p = _obj(card.get("payment"))
    for k in ("site", "summary", "amount_text", "currency", "coupon"):
        put(f"payment.{k}", p.get(k))
    items = _arr(p.get("items"))
    count("payment.items", len(items))
    for i, item in enumerate(items):
        it = _obj(item)
        put(f"payment.items.{i}.name", it.get("name"))
        options = _arr(it.get("options"))
        count(f"payment.items.{i}.options", len(options))
        for j, o in enumerate(options):
            put(f"payment.items.{i}.options.{j}", o)
        put(f"payment.items.{i}.quantity", it.get("quantity"))
        put(f"payment.items.{i}.price_text", it.get("price_text"))
    s = _obj(p.get("shipping"))
    for k in ("label", "name", "phone", "formatted"):
        put(f"payment.shipping.{k}", s.get(k))
    put("payment.order.what", _obj(p.get("order")).get("what"))
    c = _obj(card.get("card"))
    for k in ("label", "brand", "last4"):
        put(f"card.{k}", c.get(k))
    return bytes(out)


def card_hash(card: Mapping[str, Any]) -> str:
    return hashlib.sha256(card_bytes(card)).hexdigest()


def hashable(card: Mapping[str, Any]) -> bool:
    """False when the card holds a value the hash cannot take (UnhashableCard)."""
    try:
        card_bytes(card)
    except UnhashableCard:
        return False
    return True


def key_message(alg: str, public_key: str) -> bytes:
    return f"{KEY_MESSAGE_PREFIX}{alg}\n{public_key}".encode("utf-8")


def _b64decode(value: str, limit: int) -> bytes:
    if not isinstance(value, str) or not value or len(value) > limit * 2:
        raise BadKey("not base64")
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        raise BadKey("not base64") from None


def load_public_key(public_key: str) -> ec.EllipticCurvePublicKey:
    """The P-256 key from base64 SubjectPublicKeyInfo DER. Raises BadKey for anything else."""
    der = _b64decode(public_key, MAX_KEY_BYTES)
    if len(der) > MAX_KEY_BYTES:
        raise BadKey("key too large")
    try:
        key = load_der_public_key(der)
    except (ValueError, TypeError):
        raise BadKey("not a public key (SubjectPublicKeyInfo DER)") from None
    if not isinstance(key, ec.EllipticCurvePublicKey) or key.curve.name != "secp256r1":
        raise BadKey("not a P-256 key")
    return key


def check_public_key(alg: str, public_key: str) -> None:
    if alg != ALG:
        raise BadKey(f"alg must be {ALG}")
    load_public_key(public_key)


def verify(public_key: str, message: bytes, sig: str) -> bool:
    """True when `sig` (base64 DER ECDSA over SHA-256 of `message`) was made by the key. Never raises for a bad signature or key."""
    try:
        key = load_public_key(public_key)
        der = _b64decode(sig, MAX_SIG_BYTES)
    except BadKey:
        return False
    if len(der) > MAX_SIG_BYTES:
        return False
    try:
        key.verify(der, message, ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, ValueError, TypeError):
        return False
    return True

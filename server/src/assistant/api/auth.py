"""Who is asking: the master token (the owner's own tools on the server machine) or a paired device's token, with a brute-force guard.

`AuthGuard` is the one place every route's auth goes through (`Depends(guard.require_auth)` and the owner / master variants), the
live-view WebSocket (auth_failed / auth_blocked) and POST /api/pair (throttle). KE2E (docs/security/e2e-and-phone-key.md 1.3)
plugs in here: a device marked e2e-only is refused when its token arrives on plaintext /api/* (`check_transport`). api/auth_first.py
(AuthBeforeBody) runs a route's checks before its request body is read. `ClientAddress` says which address a request counts against: the
`cf-connecting-ip` header only from the copy's own tunnel connector, the connecting peer from anyone else. A correct token is never refused
because of failures (only a wrong or missing one meets the 429).
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import secrets
import socket
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from typing import Any

from fastapi import HTTPException, Request

AUTH_FAIL_LIMIT = 10  # failed bearer attempts per client...
AUTH_FAIL_WINDOW = 60.0  # ...per this many seconds
UNGUESSABLE_LENGTH = len(secrets.token_urlsafe(32))   # a generated key (a device token, the generated master token, the operator link key); while an address is blocked only a key this long is let through, since a shorter chosen one could be guessed against the yes/no answer
# A recreated tunnel container is recognised again within one failure window; meanwhile its requests count by the tunnel's own address
# and a right token still passes.
TUNNEL_RESOLVE_EVERY = AUTH_FAIL_WINDOW


def resolve_names(names: Iterable[str]) -> set[str]:
    """The addresses of these host names (Docker's DNS inside the copy's network). A name that does not resolve (a tunnel whose profile
    is off) has none. Never raises."""
    out: set[str] = set()
    for name in names:
        try:
            for info in socket.getaddrinfo(name, None, proto=socket.IPPROTO_TCP):
                out.add(str(info[4][0]).split("%")[0])
        except (socket.gaierror, OSError, UnicodeError):
            continue
    return out


class ClientAddress:
    """Which address a request counts against. The `cf-connecting-ip` header is believed ONLY when the request's direct peer is one of the
    trusted proxies (the copy's own tunnel connector: names resolved by Docker's DNS, or addresses / networks from the setting); from any
    other peer (a LAN client, Caddy, the owner's reverse proxy, Tailscale, loopback) the header is ignored and the peer counts."""

    def __init__(self, trusted: Iterable[str], resolve: Callable[[tuple[str, ...]], set[str]] = resolve_names,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.networks: list[Any] = []
        self.names: list[str] = []
        for entry in trusted:
            entry = str(entry).strip()
            if not entry:
                continue
            try:
                self.networks.append(ipaddress.ip_network(entry, strict=False))
            except ValueError:
                self.names.append(entry)
        self.resolve, self.clock = resolve, clock
        self._resolved: set[str] = set()
        self._at: float | None = None
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        if self.names:
            self._refresh()   # the first answer arrives in a thread; until then no name is trusted (the header is ignored: fail closed)

    def _refresh(self) -> None:
        """Asks Docker's DNS again, off the event loop (a name that does not resolve can block for seconds). One lookup at a time; the old
        set is served until the new one arrives."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._at = self.clock()
            self._thread = threading.Thread(target=self._lookup, name="tunnel-resolve", daemon=True)
            self._thread.start()

    def _lookup(self) -> None:
        try:
            self._resolved = set(self.resolve(tuple(self.names)))
        except Exception:  # noqa: BLE001 - no answer: nobody is trusted until the next one
            self._resolved = set()

    def wait(self) -> None:
        """Until the lookup in progress has finished (tests)."""
        t = self._thread
        if t is not None:
            t.join(10)

    def trusted_peer(self, peer: str) -> bool:
        try:
            addr = ipaddress.ip_address(peer)
        except ValueError:
            return False
        if any(addr in net for net in self.networks):
            return True
        if not self.names:
            return False
        # every request that carries the header re-checks the age (a recreated tunnel container's old address is recycled to another
        # container): once the window is over the names are asked again, and the old set serves only until the new one arrives
        if self._at is None or self.clock() - self._at >= TUNNEL_RESOLVE_EVERY:
            self._refresh()
        return peer in self._resolved

    def of(self, conn: Any) -> str:
        peer = conn.client.host if conn.client else "?"
        header = (conn.headers.get("cf-connecting-ip") or "").strip()
        if header and self.trusted_peer(peer):
            try:
                return str(ipaddress.ip_address(header))
            except ValueError:
                return peer
        return peer


class AuthGuard:
    PASSED = "kelo.auth_passed"   # scope key: this request's caller was checked and let in (api/auth_first.py may check before the body)

    def __init__(self, token: str, store: Any, note_use: Callable[[Request], None], review_mode: bool = False, link_sha256: str = "",
                 client_address: ClientAddress | None = None):
        from ..settings import TRUSTED_TUNNELS
        self.client_address = client_address or ClientAddress(TRUSTED_TUNNELS)
        self.token = token
        self.review_mode = review_mode   # a review copy: its devices never get the "owner" side (operator settings, Keyguard, auto-pay)
        self.link_sha256 = link_sha256   # a site copy: the SHA-256 of the operator link key (operator_link.py); "" = no link
        self.store = store
        self.note_use = note_use   # a signed-in request counts as the app being used (server.py note_use)
        self.failures: dict[str, deque[float]] = {}

    def client_key(self, request: Any) -> str:
        # the real client behind a tunnel is in cf-connecting-ip, believed only from the copy's own tunnel connector (ClientAddress)
        return self.client_address.of(request)

    def blocked(self, request: Any) -> bool:
        """Whether this client has too many recent failures (nothing is counted or raised here)."""
        recent = self.failures.get(self.client_key(request))
        if not recent:
            return False
        now = time.monotonic()
        while recent and now - recent[0] > AUTH_FAIL_WINDOW:
            recent.popleft()
        return len(recent) >= AUTH_FAIL_LIMIT

    def throttle(self, request: Any) -> tuple[deque[float], float]:
        """The client's recent failures (older ones dropped) and now; 429 once there are too many. A caller appends `now` on failure."""
        key, now = self.client_key(request), time.monotonic()
        recent = self.failures.setdefault(key, deque())
        while recent and now - recent[0] > AUTH_FAIL_WINDOW:
            recent.popleft()
        if len(recent) >= AUTH_FAIL_LIMIT:  # brute-force guard: only failed attempts count
            raise HTTPException(429, "too many failed attempts; try again later",
                                headers={"Retry-After": str(int(AUTH_FAIL_WINDOW))})
        return recent, now

    def check_transport(self, request: Request, device: dict[str, Any]) -> None:
        """KE2E (e2e-and-phone-key.md 1.3): a device's first call through /e2e marks it e2e-only; from then on its token is refused on
        plaintext /api/* (403 {"code": "e2e_required"}), so a stolen token cannot be used around the encryption. The master token is
        never affected (the owner's own tools on the server machine)."""
        through_e2e = bool(request.scope.get("kelo_e2e"))
        if through_e2e:
            if not device.get("e2e_only"):
                self.store.set_device_e2e_only(device["id"])
            return
        if device.get("e2e_only"):
            raise HTTPException(403, {"code": "e2e_required",
                                      "message": "this device talks to the server end to end only; update or pair the app again"})

    def require_auth(self, request: Request) -> None:
        if request.scope.get(self.PASSED):        # already let in for this request (AuthBeforeBody ran the check before the body);
            return                                # request.state (device_id, device_owner) lives in the scope and is still set
        supplied = request.headers.get("authorization", "")
        scheme, _, value = supplied.partition(" ")
        request.state.device_id = None            # None = the master token (the owner's own tools); otherwise the signed-in device
        request.state.device_owner = False        # may this caller change server-wide settings: every signed-in device may (False only on a review copy)
        # A blocked address gets no yes/no answer to a guess: the master token is checked there only when it is as long as a generated key
        # (a shorter chosen one could be guessed against the answer: it is checked only while the address is not blocked, as before);
        # a device token is always checked (it is generated, 256 bits).
        master_checkable = len(self.token) >= UNGUESSABLE_LENGTH or not self.blocked(request)
        if scheme.lower() == "bearer" and master_checkable and secrets.compare_digest(value.encode(), self.token.encode()):
            request.scope[self.PASSED] = True
            self.note_use(request)
            return
        device = self.store.device_for_token(value) if scheme.lower() == "bearer" and value else None
        if device:
            self.check_transport(request, device)
            request.state.device_id = device["id"]
            request.state.device_owner = not self.review_mode
            request.scope[self.PASSED] = True
            self.note_use(request)
            return
        recent, now = self.throttle(request)   # only a wrong or missing token meets the limit: a correct one passed above, blocked or not
        recent.append(now)
        if len(self.failures) > 1000:  # source: protection, bounds memory under a spray of addresses (a client's failures older than a window carry no information)
            for k in [k for k, v in self.failures.items() if not v or now - v[-1] > AUTH_FAIL_WINDOW]:
                self.failures.pop(k, None)
        raise HTTPException(401, "invalid or missing bearer token", headers={"WWW-Authenticate": "Bearer"})

    def require_owner(self, request: Request) -> None:
        """Server-wide settings (Keyguard, operator settings, updates, cleanup ...): the access key or any signed-in device; there are no
        owner devices any more, every device has the same rights. The one exception is a review copy (ASSISTANT_REVIEW_MODE): the
        reviewers' devices (they signed in with an access code) are refused, so a reviewer cannot lock or reconfigure the review server."""
        self.require_auth(request)
        if request.state.device_id is not None and self.review_mode:
            raise HTTPException(403, "this demo server cannot be reconfigured from a device")

    def require_operator(self, request: Request) -> None:
        """The operator's lists (/api/operator/*) on a site copy: the access key, a signed-in device, or the operator link key of the
        main copy that the site trusts (its SHA-256 is kept here; the key itself is only in that copy's .env). The link key is
        accepted on these routes only, and it never counts as an owner or a device (request.state.operator_link)."""
        supplied = request.headers.get("authorization", "")
        scheme, _, value = supplied.partition(" ")
        if self.link_sha256 and scheme.lower() == "bearer" and value:
            if hmac.compare_digest(hashlib.sha256(value.encode()).hexdigest(), self.link_sha256):
                request.state.device_id = None
                request.state.device_owner = False
                request.state.operator_link = True
                return
        request.state.operator_link = False
        self.require_owner(request)

    @staticmethod
    def owner_flag(review_mode: bool) -> bool:
        """What the old `owner` field of an API answer says now: true for every device, false on a review copy."""
        return not review_mode

    def require_master(self, request: Request) -> None:
        """The master token itself (whoever controls the server machine): access codes, the end-to-end key."""
        self.require_auth(request)
        if request.state.device_id is not None:
            raise HTTPException(403, "only the access key on the server machine can do this")

    @staticmethod
    def device_of(conn: Any) -> str:
        """Who is asking, as a browser owner key: the paired device's id, or "owner" for the master token."""
        dev = getattr(conn.state, "device_id", None)
        return str(dev) if dev is not None else "owner"

    def auth_failed(self, conn: Any) -> None:
        self.failures.setdefault(self.client_key(conn), deque()).append(time.monotonic())

    def auth_blocked(self, conn: Any) -> bool:
        recent, now = self.failures.get(self.client_key(conn)) or deque(), time.monotonic()
        return sum(1 for t in recent if now - t <= AUTH_FAIL_WINDOW) >= AUTH_FAIL_LIMIT

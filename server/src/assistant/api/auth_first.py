"""A route that needs sign-in checks the caller before its request body is taken from the connection.

FastAPI reads and parses a route's typed body (a pydantic model, Form, UploadFile) before it solves the route's dependencies, so
`Depends(require_auth)` alone let a stranger make the server wait for, and hold, a body of any size before the 401. AuthBeforeBody,
the innermost ASGI layer, hands the app a receive that, the first time anything asks for the body, first runs the matched route's
AuthGuard checks (require_auth / require_owner / require_master / require_operator, in the order FastAPI would run them). A
refused request gets its 401 / 403 / 429 with none of its body read (the server has buffered at most what uvicorn reads ahead).
Nothing else changes: a route without such a check (the public ones, server/tests/test_auth_before_body.py PUBLIC) is passed
through, and a route whose checks already ran as dependencies (no typed body) reads its body as before. AuthGuard remembers a
passed check for the request (AuthGuard.PASSED), so a check and its side effects (note_use, the e2e-only mark) happen once.
Inside KE2E this layer sees the inner request (it sits under E2EGateway), so a sealed request is checked the same way.
A public route with a typed body reads at most PUBLIC_BODY_MAX bytes of it; more is 413.
A signed-in route reads at most AUTH_BODY_MAX bytes of its body (the upload limit the server already has): an announced length over it is
refused before any byte is read, a body without a length at the piece that passes it, told with its size and the limit (413 too_large).
The upload routes (/api/uploads) keep their own limits.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from ..home import MAX_UPLOAD
from ..i18n import t
from .auth import AuthGuard

# source: protection - no route takes a body without an end; one request holds at most one upload file's worth, the limit the server already
# keeps for a file (home.MAX_UPLOAD), so a text, a key or a list is never read past what a file may be
AUTH_BODY_MAX = MAX_UPLOAD
UPLOAD_PREFIX = "/api/uploads"   # these routes stream a file into the home with their own limits (home.py)
PUBLIC_BODY_MAX = 64_000   # owner's decision (auth-before-body Q1 = B): the most a route without sign-in reads of a typed body


def megabytes(n: int) -> str:
    return f"{n / 1_000_000:.1f} MB" if n >= 100_000 else f"{max(n, 1) / 1000:.1f} KB"


def too_large(size: int, limit: int) -> HTTPException:
    return HTTPException(413, {"code": "too_large", "size": size, "limit": limit,
                               "message": t("This is too large to send: {size}. The most one request takes is {limit}.",
                                            size=megabytes(size), limit=megabytes(limit))})


def route_guards(route: Any) -> list[Callable[[Request], None]]:
    """The AuthGuard checks among a route's dependencies (and theirs), in the order FastAPI runs them; [] for a public route."""
    out: list[Callable[[Request], None]] = []

    def walk(dependant: Any) -> None:
        for sub in dependant.dependencies:
            walk(sub)   # FastAPI solves a dependency's own dependencies first
            if isinstance(getattr(sub.call, "__self__", None), AuthGuard) and sub.call not in out:
                out.append(sub.call)

    dependant = getattr(route, "dependant", None)
    if dependant is not None:
        walk(dependant)
    return out


class AuthBeforeBody:
    """ASGI layer: the matched route's sign-in checks run before the first piece of the request body is received."""

    def __init__(self, app: Any):
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        checked = False
        capped = False   # a public route with a typed body: read at most PUBLIC_BODY_MAX of it
        bound = 0        # a signed-in route: read at most AUTH_BODY_MAX of it
        taken = 0

        async def receive_after_check() -> dict[str, Any]:
            nonlocal checked, capped, taken, bound
            if not checked:
                checked = True
                route = scope.get("route")
                guards = route_guards(route)
                if guards and not scope.get(AuthGuard.PASSED):   # not yet checked as a dependency (a typed body is read before them)
                    request = Request(scope)
                    for guard in guards:   # the router has put the matched route in the scope
                        await run_in_threadpool(guard, request)        # raises HTTPException: FastAPI answers it, body unread
                capped = not guards and getattr(route, "body_field", None) is not None
                bound = AUTH_BODY_MAX if guards and not str(scope.get("path") or "").startswith(UPLOAD_PREFIX) else 0
                declared = next((v for k, v in scope.get("headers") or [] if k == b"content-length"), b"0")
                if bound and declared.isdigit() and int(declared) > bound:
                    raise too_large(int(declared), bound)
                if capped and declared.isdigit() and int(declared) > PUBLIC_BODY_MAX:
                    raise HTTPException(413, "request too large")
            msg = await receive()
            if bound and msg.get("type") == "http.request":
                taken += len(msg.get("body", b""))
                if taken > bound:
                    raise too_large(taken, bound)
            if capped and msg.get("type") == "http.request":
                taken += len(msg.get("body", b""))
                if taken > PUBLIC_BODY_MAX:
                    raise HTTPException(413, "request too large")
            return msg

        await self.app(scope, receive_after_check, send)

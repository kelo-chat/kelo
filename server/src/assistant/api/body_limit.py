"""Reading a raw request body (a route that takes a Request, not a typed body) with a size limit.

The body is counted as it arrives, so a body without Content-Length (Transfer-Encoding: chunked) is refused at the piece that
passes the limit instead of after it was read whole; an announced Content-Length over the limit is refused before any of it.
A typed body on a public route is capped by AuthBeforeBody instead (auth_first.py PUBLIC_BODY_MAX).
server/tests/test_auth_before_body.py walks every public route with a body and fails when one reads a whole oversized body first.
"""

from __future__ import annotations

from fastapi import HTTPException, Request


async def read_capped(request: Request, limit: int, detail: str) -> bytes:
    """The request body, at most `limit` bytes; more is HTTPException(413, detail)."""
    declared = request.headers.get("content-length")
    if declared:
        try:
            over = int(declared) > limit
        except ValueError:
            over = False   # a malformed header: the count below still holds the limit
        if over:
            raise HTTPException(413, detail)
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > limit:
            raise HTTPException(413, detail)
    return bytes(raw)

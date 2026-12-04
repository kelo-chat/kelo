"""Error answers (docs/security/e2e-and-phone-key.md 5.10): an HTTPException whose detail is {"code": ..., ...} is answered as
{"detail": {...as before...}, "code": "<code>"}, so every app's error type can read `code` at the top level next to `detail`
(older apps keep reading detail.code). Everything else is FastAPI's own answer, unchanged."""

from __future__ import annotations

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..i18n import t


async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
    detail = exc.detail
    if isinstance(detail, dict) and isinstance(detail.get("code"), str):
        return JSONResponse({"detail": detail, "code": detail["code"]}, status_code=exc.status_code, headers=exc.headers)
    return await http_exception_handler(request, exc)


async def locked_error(request: Request, exc: Exception) -> Response:
    """Keyguard holds no key (keyguard.Locked): 423 {"code": "locked"}; the apps show "Kelo is locked: open it" and unlock."""
    return JSONResponse({"detail": {"code": "locked", "message": str(exc)}, "code": "locked"}, status_code=423)


def field_sentence(errors: list[dict]) -> str:
    """One plain sentence for the first refused field of a request: its name and the limit it broke. Never the value (it may be a secret)."""
    e = errors[0] if errors else {}
    kind, given = str(e.get("type") or ""), e.get("input")
    if kind.startswith("json_") or kind == "model_attributes_type":
        return t("The request could not be read.")   # malformed JSON: its loc is a position in the body, not a field
    # a list index (messages.0.text) is not a name the owner knows: the name of the field only
    loc = [str(x) for x in e.get("loc") or () if x not in ("body", "query", "path", "header") and not str(x).isdigit()]
    field = ".".join(loc) or "request"
    ctx = e.get("ctx") or {}
    if kind == "string_too_long" and isinstance(given, str):
        return t("{field} is too long: {n} characters, the most is {max}.", field=field, n=len(given), max=ctx.get("max_length"))
    if kind == "too_long" and hasattr(given, "__len__"):
        return t("{field} has too many entries: {n}, the most is {max}.", field=field, n=len(given), max=ctx.get("max_length"))
    if kind == "string_too_short":
        return t("{field} is too short: at least {min} characters.", field=field, min=ctx.get("min_length"))
    if kind == "missing":
        return t("{field} is missing.", field=field)
    return t("{field} is not valid.", field=field)


async def field_error(request: Request, exc: RequestValidationError) -> Response:
    """A field a request got wrong (a limit, a missing value, a wrong type) is one plain sentence in `detail` and `code` invalid_field:
    the apps show `detail` as it is (FastAPI's own answer is a list they could only print as "HTTP 422")."""
    return JSONResponse({"detail": field_sentence(exc.errors()), "code": "invalid_field"}, status_code=422)

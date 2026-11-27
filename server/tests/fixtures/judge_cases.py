"""Recorded step-judge cases (server/tests/judge_cases/*.json, docs/click-judge.md "Recorded cases"): one fake page, the control to
press, the kind it must get, and what a real model answered when the step judge asked it about that control.

Shared by the CI check (test_judge_recorded_cases.py, never a real model) and the hand-run recorder (tools/eval/record_judge_cases.py,
the main copy's judge model, pinned): both build the judge's request the same way here, so what CI compares is exactly what was recorded.
Real Chromium on a page served from the case file; the real BrowserSession and the real step_judge.StepJudge over the `ask` given."""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from assistant import step_judge
from assistant.providers.cli_agents import CLAUDE
from assistant.step_judge import StepJudge
from assistant.tools import humanize
from assistant.tools.browser import BrowserSession, browser_tools
from assistant.tools.order import Orders
from assistant.workers import current_turn

from fixtures.order_harness import public as PUBLIC

CASES_DIR = Path(__file__).resolve().parent.parent / "judge_cases"
FORMAT = 1
# the cases Kelo Bot decided (2026-11-26): every one must have a file
REQUIRED = ("home-menu-button-listener", "home-menu-entry-inline", "home-menu-entry-clears", "purchase-page-buy", "order-submit-amount",
            "product-buy-now", "cart-checkout-submit", "cart-checkout-link", "dialog-confirm-payment")
KINDS = ("", "pay", "security", "delete", "optout", "apply", "send", "account", "unknown")
RECORDER = "tools/eval/record_judge_cases.py"
# what the answers are recorded with (owner 2026-11-26): the model the main copy's step judge uses, pinned; 3 agreeing answers per case
PROVIDER, MODEL, SAMPLES = CLAUDE, "sonnet", 3
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

Ask = Callable[[str, str], Awaitable[Any]]


def load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def load_all(directory: Path = CASES_DIR) -> list[dict[str, Any]]:
    return [load(p) for p in sorted(directory.glob("*.json"))]


def save(path: Path, case: dict[str, Any]) -> None:
    path.write_text(json.dumps(case, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def judged(case: dict[str, Any]) -> bool:
    """The case's control reaches the step judge (False: structure alone decides it, and no model is ever asked)."""
    return bool(case["expect"]["judged"])


def problems(case: dict[str, Any], name: str = "") -> list[str]:
    """What is wrong with a case file's shape (empty when nothing). A judged case that was never recorded is not a shape problem:
    stale() reports it, with the re-record message."""
    out: list[str] = []
    cid = case.get("id", "")
    if case.get("format") != FORMAT:
        out.append(f"{cid}: format must be {FORMAT}")
    if name and cid != name:
        out.append(f"{cid}: the file name must be <id>.json ({name}.json)")
    page = case.get("page") or {}
    if not (str(page.get("url", "")).startswith("https://") and page.get("html") and page.get("title") is not None):
        out.append(f"{cid}: page needs url (https://), title and html")
    if not case.get("press"):
        out.append(f"{cid}: press (the selector to press) is missing")
    exp = case.get("expect") or {}
    if not isinstance(exp.get("judged"), bool) or exp.get("kind") not in KINDS or exp.get("kind") == "unknown":
        out.append(f"{cid}: expect needs judged (true/false) and a kind ('' or a commit kind; never 'unknown')")
    elif not exp["judged"] and exp["kind"]:
        out.append(f"{cid}: a control the judge never sees can only expect ''")
    rec = case.get("recorded")
    if exp.get("judged") is False and (rec or case.get("answers")):
        out.append(f"{cid}: a case the judge never sees has nothing to record")
    if rec:
        if rec.get("provider") != PROVIDER or rec.get("model") != MODEL:
            out.append(f"{cid}: recorded.provider / recorded.model must be {PROVIDER} / {MODEL} (the pinned model recordings use)")
        if not _DATE.match(str(rec.get("date") or "")):
            out.append(f"{cid}: recorded.date must be YYYY-MM-DD")
        if not (isinstance(case.get("system"), str) and isinstance(case.get("user"), str)):
            out.append(f"{cid}: system and user (the judge's request, as sent) are missing")
        answers = case.get("answers")
        if not (isinstance(answers, list) and len(answers) == SAMPLES and all(isinstance(a, str) for a in answers)):
            out.append(f"{cid}: answers must be the {SAMPLES} answer texts of the model")
    return out


def stale(case: dict[str, Any], system: str | None = None, user: str | None = None) -> str:
    """Why the recorded answers no longer match the judge ("" when they do): never recorded, the judge's instructions (SYSTEM)
    changed, or the request built from the page changed. `user` None skips the request check (it needs the browser)."""
    if not judged(case):
        return ""
    if not case.get("recorded"):
        return "never recorded"
    if case.get("system") != (step_judge.SYSTEM if system is None else system):
        return "the judge's instructions (step_judge.SYSTEM) changed"
    if user is not None and case.get("user") != user:
        return "the judge's request built from the page changed"
    return ""


def re_record(stale_ids: dict[str, str]) -> str:
    lines = [f"  {cid}: {why}" for cid, why in sorted(stale_ids.items())]
    return ("re-record these cases (the recorded real answers no longer match what the step judge is asked):\n" + "\n".join(lines)
            + f"\nRun {RECORDER} by hand with {PROVIDER} / {MODEL} (docs/click-judge.md, Recorded cases); never edit system/user by hand.")


def context_diff(recorded: str, now: str) -> str:
    """Where the request changed, for the failure message: the keys whose values differ (both parse), else the first differing spot."""
    try:
        a, b = json.loads(recorded), json.loads(now)
    except ValueError:
        i = next((k for k, (x, y) in enumerate(zip(recorded, now)) if x != y), min(len(recorded), len(now)))
        return f"first difference at character {i}: recorded {recorded[i:i + 60]!r}, now {now[i:i + 60]!r}"
    flat = lambda d, p="": {k2: v2 for k, v in d.items() for k2, v2 in (flat(v, f"{p}{k}.").items() if isinstance(v, dict) else [(f"{p}{k}", v)])}  # noqa: E731
    fa, fb = flat(a), flat(b)
    keys = [k for k in sorted(set(fa) | set(fb)) if fa.get(k) != fb.get(k)]
    return "changed: " + ", ".join(keys)


@dataclass
class Outcome:
    asks: bool                                    # the click card is shown
    kind: str                                     # the commit kind BrowserSession gave the press
    calls: list[tuple[str, str]] = field(default_factory=list)   # (system, user) of every step-judge request


@contextlib.asynccontextmanager
async def chromium() -> AsyncIterator[Any]:
    """Playwright's Chromium (raises when it is not installed: the CI test skips, the recorder refuses)."""
    from playwright.async_api import async_playwright
    humanize.configure(enabled=False)
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                yield browser
            finally:
                await browser.close()
    finally:
        humanize.configure(reset=True)


async def run_case(browser: Any, case: dict[str, Any], ask: Ask) -> Outcome:
    """Open the case's page in a fresh browser context, ask whether pressing its control needs the owner (the real click tool's
    auto_approve, which runs the real StepJudge over `ask`), and report the card, the kind and the judge's requests. Nothing is clicked."""
    page_def = case["page"]
    calls: list[tuple[str, str]] = []

    async def kept(system: str, user: str) -> Any:
        calls.append((system, user))
        return await ask(system, user)

    ctx = await browser.new_context(no_viewport=True)

    async def serve(route: Any) -> None:
        url = route.request.url.split("?")[0]
        body = page_def["html"] if url == page_def["url"] else "<p>ok</p>"
        await route.fulfill(status=200, content_type="text/html; charset=utf-8",
                            body=f"<!doctype html><meta charset=utf-8><title>{page_def['title']}</title><body>{body}</body>")
    await ctx.route("https://**/*", serve)
    tok = current_turn.set({"task_id": 7, "turn_id": "t1", "source": "chat", "unattended": False, "request": ""})
    try:
        page = await ctx.new_page()

        async def connect() -> Any:
            return page
        s = BrowserSession(connect=connect, resolver=PUBLIC)
        s.overlay_pause, s.check_poll, s.settle_seconds, s.sign_in_wait = 0.05, 0.1, 0.1, 0.1
        s.step_judge = StepJudge(kept)
        click = {t.name: t for t in browser_tools(s, orders=Orders(scope=lambda: "turn:t1"))}["browser_click"]
        await s.open(page_def["url"])
        got = click.auto_approve({"selector": case["press"]})
        if hasattr(got, "__await__"):
            got = await got
        return Outcome(asks=not got, kind=s.judged(case["press"]), calls=calls)
    finally:
        current_turn.reset(tok)
        await ctx.close()


def replay(case: dict[str, Any], text: str) -> Ask:
    """The step judge's `ask` that answers with a recorded answer text, through the real model_json.ModelJson (a fake stream gives the
    text): the same parsing a real answer goes through."""
    from assistant.model_json import ModelJson
    from assistant.providers import TextDelta

    async def stream(provider: Any, req: Any, **_kw: Any) -> AsyncIterator[Any]:
        yield TextDelta(text)
    rec = case.get("recorded") or {}
    return ModelJson(stream, lambda: (rec.get("provider") or PROVIDER, rec.get("model") or MODEL)).ask


async def check(browser: Any, case: dict[str, Any]) -> str:
    """What is wrong with one case against the code as it is now ("" when nothing): the re-record message when the judge's
    instructions or its request changed, else a kind that differs from the one expected. Never a real model."""
    cid, want = case["id"], case["expect"]["kind"]
    if not judged(case):
        async def never(system: str, user: str) -> Any:
            raise AssertionError("this control should not reach the step judge")
        got = await run_case(browser, case, never)
        if got.calls:
            return f"{cid}: the step judge is now asked about this control: make it a judged case and record it ({RECORDER})"
        return "" if (got.kind, got.asks) == ("", False) else f"{cid}: expected no card, got kind {got.kind!r}"
    if why := stale(case):
        return re_record({cid: why})
    for text in case["answers"]:
        got = await run_case(browser, case, replay(case, text))
        if len(got.calls) != 1:
            return f"{cid}: the step judge was asked {len(got.calls)} times (1 expected)"
        if why := stale(case, user=got.calls[0][1]):
            return re_record({cid: f"{why} ({context_diff(case['user'], got.calls[0][1])})"})
        if got.kind != want or got.asks != bool(want):
            return f"{cid}: the recorded answer {text[:200]!r} now gives kind {got.kind!r} (card {got.asks}); the case expects {want!r}"
    return ""

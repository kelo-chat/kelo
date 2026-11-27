"""Records what a real model answers for the recorded step-judge cases (server/tests/judge_cases/*.json; docs/click-judge.md
"Recorded cases"). Run by hand, never in CI:

  PYTHONPATH=server/src <server venv>/bin/python tools/eval/record_judge_cases.py --model sonnet --yes \
      [--claude-config-dir DIR] [--case ID]...

The owner's OK (2026-11-26) covers only the recording runs of the recorded-case card: the 7 judged cases x 3 short judge requests, and a
re-record of them if the judge's text changes. It is not an OK for any other request on the Claude subscription.

The model is the one the main copy judges with: provider claude-subscription-directsdk-experimental, model `sonnet`, pinned (nothing
else is accepted, and the stream function refuses any other provider or model, so nothing falls back). Only the judge's own code path
runs: the case page in Chromium, the real click tool's auto_approve, the real step_judge.StepJudge over model_json.ModelJson, as the
server wires it (server.py: StepJudge(ModelJson(counted("other"), ...).ask)). The request goes through the existing provider code
(providers.client.stream_chat -> cli_agents.stream -> the vendored Claude Code transport), which starts the `claude` CLI installed on
THIS computer with its own sign-in (the default one, or --claude-config-dir): `claude -p --tools '' --setting-sources '' --max-turns 1
--no-session-persistence ...`. Nothing of a running Kelo copy is used: no server, no sidecar (refused), no /api/talk or /api/turns, no
chat written, no restart.

Refused before anything is sent (exit 2): CI is set; no --yes; no --model, or any model but `sonnet`; a model id that names OpenAI;
ASSISTANT_CLI_CLAUDE_URL is set (the request would go to a Claude sidecar: the main copy's belongs to the owner); the `claude` CLI is not
on this computer; --claude-config-dir is not a directory; an unknown --case.
Each judged case is asked 3 times. It is written only when the 3 verdicts agree and give the kind the case expects; otherwise it is
reported (UNSTABLE, or NOT WRITTEN with the kind) and its file is left as it was (exit 1). A written file names the provider, the model,
the route the alias resolved to and the date, and holds the judge's request exactly as sent (system, user) and the 3 answer texts.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import os
import subprocess
import sys
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "server" / "tests"))   # the harness CI uses too (server/tests/fixtures/judge_cases.py)

from assistant.eval_live import is_openai  # noqa: E402
from assistant.model_json import ModelJson, parse_object  # noqa: E402
from assistant.providers import TextDelta  # noqa: E402
from assistant.providers.client import stream_chat  # noqa: E402
from assistant.providers.registry import get_provider  # noqa: E402
from assistant.step_judge import parse  # noqa: E402

from fixtures import judge_cases as jc  # noqa: E402

PROVIDER, MODEL, SAMPLES = jc.PROVIDER, jc.MODEL, jc.SAMPLES
PURPOSE = "other"   # what usage.metered sets for counted("other"), the judge's stream in the server
SCOPE = ("The owner's OK covers only this card's recording runs (7 judged cases x 3 short judge requests, and a re-record if the judge's "
         "text changes); it is not an OK for other requests on the Claude subscription.")


class Refused(RuntimeError):
    """A condition that stops the recording before any request (the message says which)."""


def claude_here(environ: dict[str, str]) -> str:
    """'' when the `claude` CLI the transport would start is on this computer, else why not (nothing is run)."""
    from assistant.providers.cli_manage import claude_env
    from assistant.providers.vendor.claude_directsdk.directsdk_setup import _resolve
    return "" if _resolve(None, claude_env(environ)) else "the claude CLI is not found on this computer"


def gates(model: str, yes: bool, environ: dict[str, str], config_dir: str = "",
          claude_ready: Callable[[dict[str, str]], str] = claude_here) -> None:
    if "CI" in environ:
        raise Refused("refused: CI is set; recordings are made by hand, never in CI")
    if not yes:
        raise Refused(f"refused: recording asks a real model {SAMPLES} times per case; add --yes. {SCOPE}")
    if not (model or "").strip():
        raise Refused(f"refused: --model is required: {MODEL} (the model the main copy judges with, pinned)")
    if is_openai(model):
        raise Refused(f"refused: {model!r} names an OpenAI model; recordings never send to OpenAI")
    if model.strip() != MODEL:
        raise Refused(f"refused: only {PROVIDER} / {MODEL} is allowed (the owner's OK for this card); got {model!r}")
    if environ.get("ASSISTANT_CLI_CLAUDE_URL"):
        raise Refused("refused: ASSISTANT_CLI_CLAUDE_URL is set, so the request would go to a Claude sidecar (the main copy's belongs to "
                      "the owner); unset it: recordings use the claude CLI on this computer")
    if get_provider(PROVIDER).transport != "cli_claude":
        raise Refused(f"refused: {PROVIDER} is not the Claude CLI here")
    if config_dir and not Path(config_dir).expanduser().is_dir():
        raise Refused(f"refused: --claude-config-dir {config_dir} is not a directory")
    if why := claude_ready(environ):
        raise Refused(f"refused: {why}")


def pinned(stream: Callable[..., AsyncIterator[Any]] = stream_chat, said: list[str] | None = None):
    """The stream function the judge's ModelJson gets: the pinned provider and model only, with the purpose the server's
    counted("other") sets. Any other provider or model is refused (nothing falls back). The answer's text is appended to `said`."""
    async def run(provider: Any, req: Any, **_kw: Any) -> AsyncIterator[Any]:
        if provider != PROVIDER or req.model != MODEL:
            raise Refused(f"refused: a request for {provider}/{req.model}; only {PROVIDER}/{MODEL} is pinned")
        parts: list[str] = []
        async for ev in stream(PROVIDER, replace(req, purpose=PURPOSE)):
            if isinstance(ev, TextDelta):
                parts.append(ev.text)
            yield ev
        if said is not None:
            said.append("".join(parts))
    return run


def route() -> str:
    """What the `sonnet` alias resolves to in the transport (the model id the CLI is started with)."""
    from assistant.providers.vendor.claude_directsdk.model_catalog import native_model
    return native_model(MODEL)


def commit() -> str:
    try:
        return subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True, text=True,
                              timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def verdict(text: str) -> Any:
    return parse(parse_object(text))


async def record(paths: list[Path], *, stream: Callable[..., AsyncIterator[Any]] = stream_chat, out: Callable[[str], None] = print,
                 today: str | None = None) -> int:
    """Asks the pinned model about each judged case SAMPLES times; writes the cases whose verdicts agree and give the expected kind."""
    day = today or datetime.date.today().isoformat()
    status = 0
    async with jc.chromium() as browser:
        for path in paths:
            case = jc.load(path)
            cid, want = case["id"], case["expect"]["kind"]
            if not jc.judged(case):
                out(f"{cid}: skipped (structure decides it; the judge is never asked)")
                continue
            texts: list[str] = []
            kinds: list[str] = []
            sent: set[tuple[str, str]] = set()
            failed = ""
            for _ in range(SAMPLES):
                said: list[str] = []
                got = await jc.run_case(browser, case, ModelJson(pinned(stream, said), lambda: (PROVIDER, MODEL)).ask)
                if len(got.calls) != 1:
                    failed = f"the judge was asked {len(got.calls)} times (1 expected)"
                    break
                if not said:
                    failed = "no answer (a timeout or an error; see the log)"
                    break
                sent.add(got.calls[0])
                texts.append(said[0])
                kinds.append(got.kind)
            if not failed and len(sent) != 1:
                failed = "the judge's request differed between samples (the page is not deterministic)"
            if failed:
                out(f"{cid}: NOT WRITTEN: {failed}")
                status = 1
                continue
            if len({verdict(t) for t in texts}) != 1:
                out(f"{cid}: UNSTABLE: the {SAMPLES} answers disagree (kinds {kinds}); nothing written. Answers: "
                    + " | ".join(t[:200] for t in texts))
                status = 1
                continue
            if kinds[0] != want:
                out(f"{cid}: NOT WRITTEN: expected kind {want!r}, the {SAMPLES} answers agree on {kinds[0]!r}; answer {texts[0][:300]!r}")
                status = 1
                continue
            system, user = sent.pop()
            try:
                context = json.loads(user)
            except ValueError:
                context = None   # cut by the request's size limit: user holds it as sent
            case.update(recorded={"provider": PROVIDER, "model": MODEL, "route": route(), "date": day, "kelo_commit": commit()},
                        system=system, user=user, context=context, answers=texts)
            jc.save(path, case)
            out(f"{cid}: recorded {SAMPLES} agreeing answers, kind {want!r}")
    return status


def prepare(argv: list[str] | None, environ: dict[str, str], *,
            claude_ready: Callable[[dict[str, str]], str] = claude_here, cases_dir: Path = jc.CASES_DIR) -> tuple[list[Path], str]:
    """The case files and the Claude config directory ('' = the CLI's default sign-in); Refused when a gate does not hold. Sets
    CLAUDE_CONFIG_DIR in `environ` when --claude-config-dir is given (the transport passes it on to the CLI)."""
    ap = argparse.ArgumentParser(
        description=f"Record {PROVIDER} / {MODEL} answers for the step-judge cases, {SAMPLES} per case (by hand, never in CI). {SCOPE}")
    ap.add_argument("--model", default="", help=f"required, and only {MODEL}: the model the main copy judges with")
    ap.add_argument("--claude-config-dir", default="", help="the sign-in of the claude CLI to use (default: the CLI's own default)")
    ap.add_argument("--case", action="append", default=[], help="only this case id (repeatable); default: every case")
    ap.add_argument("--yes", action="store_true", help="really ask the model")
    args = ap.parse_args(argv)
    gates(args.model, args.yes, environ, args.claude_config_dir, claude_ready)
    known = {p.stem: p for p in sorted(cases_dir.glob("*.json"))}
    if missing := [c for c in args.case if c not in known]:
        raise Refused(f"refused: no case named {', '.join(missing)} in {cases_dir}")
    config = str(Path(args.claude_config_dir).expanduser()) if args.claude_config_dir else ""
    if config:
        environ["CLAUDE_CONFIG_DIR"] = config
    return ([known[c] for c in args.case] if args.case else list(known.values())), config


def main(argv: list[str] | None = None) -> int:
    try:
        paths, config = prepare(argv, os.environ)   # type: ignore[arg-type]  # os.environ: CLAUDE_CONFIG_DIR reaches the CLI
    except Refused as e:
        print(e, file=sys.stderr)
        return 2
    print(f"recording {len(paths)} case(s) with {PROVIDER} / {MODEL} ({route()}; pinned, no fallback), {SAMPLES} answers each, "
          f"claude sign-in: {config or 'the CLI default'}. {SCOPE}")
    return asyncio.run(record(paths))


if __name__ == "__main__":
    sys.exit(main())

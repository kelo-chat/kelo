"""The recorded-case check itself (fixtures/judge_cases.py) and its hand-run recorder (tools/eval/record_judge_cases.py), on scripted fake
models only: the check fails with "re-record these cases" when the judge's instructions or the request built from the page change, and
when a recorded answer no longer gives the expected kind; the recorder pins the main copy's judge model (the Claude subscription's
`sonnet`), refuses to run without the pin or with anything else, and writes a case only when its 3 answers agree on the expected kind."""

from __future__ import annotations

import importlib.util
import itertools
import json
from pathlib import Path

import pytest

from assistant import step_judge
from assistant.providers import TextDelta
from assistant.providers.cli_agents import AGY, CLAUDE
from assistant.step_judge import FLAGS

from fixtures import judge_cases as jc

REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("record_judge_cases", REPO / "tools" / "eval" / "record_judge_cases.py")
rec = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rec)

NONE = {f: False for f in FLAGS}
PAY = {**NONE, "spends_money": True}
READY = lambda _env: ""  # noqa: E731 - the claude CLI "is here" (no real CLI is looked for)
NAMES = {"home-menu-button-listener": "Game 6/45", "purchase-page-buy": "Buy", "cart-checkout-submit": "Go to checkout"}


class FakeClaude:
    """A scripted model: answers by the control's name (a dict, or a list of dicts given in turn); keeps every (provider, request)."""

    def __init__(self, answers: dict[str, object]) -> None:
        self.calls = []
        self.answers = {k: itertools.cycle(v if isinstance(v, list) else [v]) for k, v in answers.items()}

    async def __call__(self, provider, req, **_kw):
        self.calls.append((provider, req))
        name = json.loads(req.messages[1]["content"])["control"]["name"]
        yield TextDelta(json.dumps(next(self.answers[name])))


def never(*_a, **_k):
    raise AssertionError("no model request may be made")


@pytest.fixture
def cases(tmp_path):
    for p in jc.CASES_DIR.glob("*.json"):
        case = jc.load(p)
        for k in ("system", "user", "context", "answers"):   # start from the inputs only, as before a recording
            case.pop(k, None)
        case["recorded"] = None
        jc.save(tmp_path / p.name, case)
    return tmp_path


@pytest.fixture
async def browser():
    pytest.importorskip("playwright.async_api")
    try:
        async with jc.chromium() as b:
            yield b
    except Exception as e:  # noqa: BLE001
        if "Executable doesn't exist" in str(e) or "playwright install" in str(e):
            pytest.skip(f"no Playwright Chromium here ({type(e).__name__})")
        raise


async def record(cases: Path, cid: str, stream) -> int:
    return await rec.record([cases / f"{cid}.json"], stream=stream, today="2026-11-27")


async def recorded(cases: Path, cid: str, answer: dict) -> dict:
    assert await record(cases, cid, FakeClaude({NAMES[cid]: answer})) == 0
    return jc.load(cases / f"{cid}.json")


# ---- the recorder pins the main copy's judge model and refuses to run without the pin or with anything else
@pytest.mark.parametrize("argv,env,why", [
    (["--yes"], {}, "--model is required"),
    (["--model", "  ", "--yes"], {}, "--model is required"),
    (["--model", "sonnet"], {}, "add --yes"),
    (["--model", "sonnet", "--yes"], {"CI": "true"}, "never in CI"),
    (["--model", "gpt-5.1", "--yes"], {}, "OpenAI"),
    (["--model", "opus", "--yes"], {}, "only claude-subscription-directsdk-experimental / sonnet"),
    (["--model", "gemini-3.8-flash-high", "--yes"], {}, "only claude-subscription-directsdk-experimental / sonnet"),
    (["--model", "sonnet", "--yes"], {"ASSISTANT_CLI_CLAUDE_URL": "http://claude-cli:8790"}, "sidecar"),
    (["--model", "sonnet", "--yes", "--claude-config-dir", "/no/such/dir"], {}, "not a directory"),
    (["--model", "sonnet", "--yes", "--case", "no-such-case"], {}, "no case named"),
], ids=["no-model", "blank-model", "no-yes", "ci", "openai", "other-claude", "agy", "sidecar", "config-dir", "unknown-case"])
def test_the_recorder_refuses_before_any_request(cases, argv, env, why):
    with pytest.raises(rec.Refused, match=why):
        rec.prepare(argv, env, claude_ready=READY, cases_dir=cases)


def test_the_recorder_refuses_without_the_claude_cli_here(cases):
    with pytest.raises(rec.Refused, match="not found"):
        rec.prepare(["--model", "sonnet", "--yes"], {}, claude_ready=lambda _e: "the claude CLI is not found on this computer",
                    cases_dir=cases)


def test_the_ok_scope_is_in_the_help(capsys):
    with pytest.raises(SystemExit):
        rec.prepare(["--help"], {}, claude_ready=READY)
    help_text = " ".join(capsys.readouterr().out.split())
    assert "covers only this card's recording runs" in help_text and "not an OK for other requests" in help_text


def test_the_recorder_uses_the_sign_in_it_is_given(cases, tmp_path):
    env: dict[str, str] = {}
    paths, config = rec.prepare(["--model", " sonnet ", "--yes", "--case", "purchase-page-buy", "--claude-config-dir", str(tmp_path)],
                                env, claude_ready=READY, cases_dir=cases)
    assert paths == [cases / "purchase-page-buy.json"] and config == str(tmp_path) and env["CLAUDE_CONFIG_DIR"] == str(tmp_path)


async def test_the_pinned_stream_refuses_any_other_provider_or_model():
    from assistant.providers import ChatRequest
    run = rec.pinned(stream=never)
    for provider, model in ((AGY, "sonnet"), (CLAUDE, "opus"), (CLAUDE, ""), ("openai", "gpt-5.1")):
        with pytest.raises(rec.Refused):
            async for _ in run(provider, ChatRequest(model=model, messages=[])):
                pass


async def test_a_recording_writes_the_model_the_date_the_request_as_sent_and_three_answers(cases, browser):
    case = await recorded(cases, "home-menu-button-listener", NONE)
    got = case["recorded"]
    assert (got["provider"], got["model"], got["date"]) == (CLAUDE, "sonnet", "2026-11-27") and got["route"].startswith("claude-sonnet")
    assert case["system"] == step_judge.SYSTEM
    assert json.loads(case["user"]) == case["context"] and case["context"]["control"]["name"] == "Game 6/45"
    assert [json.loads(a) for a in case["answers"]] == [NONE] * 3
    assert jc.problems(case, case["id"]) == [] and await jc.check(browser, case) == ""


async def test_the_recording_goes_through_the_judge_path_three_times_with_the_servers_purpose(cases, browser):
    fake = FakeClaude({"Buy": PAY})
    assert await record(cases, "purchase-page-buy", fake) == 0
    assert [(p, r.model, r.purpose, r.tools) for p, r in fake.calls] == [(CLAUDE, "sonnet", "other", [])] * 3
    assert fake.calls[0][1].messages[0] == {"role": "system", "content": step_judge.SYSTEM}


async def test_answers_that_disagree_are_unstable_and_nothing_is_written(cases, browser, capsys):
    before = (cases / "purchase-page-buy.json").read_text()
    assert await record(cases, "purchase-page-buy", FakeClaude({"Buy": [PAY, NONE, PAY]})) == 1
    assert "UNSTABLE" in capsys.readouterr().out
    assert (cases / "purchase-page-buy.json").read_text() == before


async def test_agreeing_answers_with_the_wrong_kind_are_not_written(cases, browser, capsys):
    before = (cases / "home-menu-button-listener.json").read_text()
    assert await record(cases, "home-menu-button-listener", FakeClaude({"Game 6/45": PAY})) == 1
    assert "NOT WRITTEN: expected kind ''" in capsys.readouterr().out
    assert (cases / "home-menu-button-listener.json").read_text() == before


async def test_a_case_structure_decides_is_never_sent_to_the_model(cases, browser):
    assert await record(cases, "cart-checkout-link", never) == 0


# ---- the CI check fails first: instructions changed, page changed, kind changed, never recorded
async def test_a_changed_system_fails_with_re_record(cases, browser, monkeypatch):
    case = await recorded(cases, "home-menu-button-listener", NONE)
    monkeypatch.setattr(step_judge, "SYSTEM", step_judge.SYSTEM + " One more sentence.")
    assert "step_judge.SYSTEM" in jc.stale(case)
    failure = await jc.check(browser, case)
    assert failure.startswith("re-record these cases") and "home-menu-button-listener" in failure


async def test_a_changed_page_context_fails_with_re_record(cases, browser):
    case = await recorded(cases, "home-menu-button-listener", NONE)
    case["page"]["html"] = case["page"]["html"].replace("<li><button type=button class=go id=gpb>Powerball</button></li>",
                                                        "<li><button type=button class=go id=gpb>Powerball</button></li>"
                                                        "<li><button type=button class=go id=gsp>Speetto</button></li>")
    failure = await jc.check(browser, case)
    assert failure.startswith("re-record these cases") and "request built from the page changed" in failure
    assert "nearby_controls" in failure


async def test_a_recorded_answer_that_no_longer_gives_the_expected_kind_fails(cases, browser):
    case = await recorded(cases, "cart-checkout-submit", NONE)
    case["answers"] = [json.dumps(NONE), json.dumps(PAY), json.dumps(NONE)]
    assert "now gives kind 'pay'" in await jc.check(browser, case)


async def test_a_case_never_recorded_fails_with_re_record(cases, browser):
    case = jc.load(cases / "purchase-page-buy.json")
    assert jc.stale(case) == "never recorded"
    assert (await jc.check(browser, case)).startswith("re-record these cases")


async def test_a_control_structure_decided_that_now_reaches_the_judge_fails(cases, browser):
    case = jc.load(cases / "cart-checkout-link.json")
    case["page"]["html"] = case["page"]["html"].replace("href=/checkout>", "href=/checkout onclick=\"fetch('/cart/lock',{method:'POST'})\">")
    assert "now asked about this control" in await jc.check(browser, case)


@pytest.mark.parametrize("change,answers,why", [
    ({"provider": AGY}, 3, "recorded.provider"), ({"model": "opus"}, 3, "recorded.model"), ({"date": "11/27"}, 3, "recorded.date"),
    ({}, 1, "the 3 answer texts"),
], ids=["provider", "model", "date", "answers"])
def test_a_recorded_file_must_name_the_pinned_model_the_date_and_hold_three_answers(change, answers, why):
    case = {"format": 1, "id": "x", "page": {"url": "https://a.example/", "title": "", "html": "<p>x</p>"}, "press": "#x",
            "expect": {"judged": True, "kind": ""}, "recorded": {"provider": CLAUDE, "model": "sonnet", "date": "2026-11-27", **change},
            "system": "s", "user": "{}", "answers": ["{}"] * answers}
    assert any(why in m for m in jc.problems(case, "x"))


def test_the_case_files_are_the_ones_decided(cases):
    assert sorted(p.stem for p in cases.glob("*.json")) == sorted(jc.REQUIRED)

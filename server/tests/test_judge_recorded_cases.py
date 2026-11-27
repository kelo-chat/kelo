"""Recorded step-judge cases (docs/click-judge.md "Recorded cases"): what a real model answered for a fixed set of controls, replayed
through the real step judge. Never a real model here.

Each case file (server/tests/judge_cases/<id>.json) holds a fake page, the control to press, the kind it must get, and, recorded by hand
with a pinned agy model (tools/eval/record_judge_cases.py), the judge's request exactly as sent (system, user) and the model's answers.
CI builds the request again from the page and compares it, and step_judge.SYSTEM, with the recorded copy: any change fails with
"re-record these cases", so a change to the judge's instructions or to what it is shown can never ship with stale answers. Then each
recorded answer goes through ModelJson -> StepJudge -> the click card, and the kind must be the expected one."""

from __future__ import annotations

import pytest

from fixtures import judge_cases as jc

CASES = jc.load_all()


@pytest.fixture
async def browser():
    pytest.importorskip("playwright.async_api")
    try:
        async with jc.chromium() as b:
            yield b
    except Exception as e:  # noqa: BLE001 - only a launch failure gets here before the test body
        if "Executable doesn't exist" in str(e) or "playwright install" in str(e):
            pytest.skip(f"no Playwright Chromium here ({type(e).__name__})")
        raise


def test_every_decided_case_has_a_file_of_the_right_shape():
    names = {p.stem for p in jc.CASES_DIR.glob("*.json")}
    assert set(jc.REQUIRED) <= names, f"missing case files: {sorted(set(jc.REQUIRED) - names)}"
    bad = [m for p in sorted(jc.CASES_DIR.glob("*.json")) for m in jc.problems(jc.load(p), p.stem)]
    assert not bad, "\n".join(bad)


def test_the_recorded_answers_were_given_to_the_judges_current_instructions():
    # no browser needed: a change to step_judge.SYSTEM fails here even where Chromium is missing
    stale = {c["id"]: why for c in CASES if (why := jc.stale(c))}
    assert not stale, jc.re_record(stale)


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
async def test_a_recorded_case_gets_its_expected_kind_from_the_same_request(browser, case):
    failure = await jc.check(browser, case)
    assert not failure, failure

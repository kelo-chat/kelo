"""2026-11-17: every forget_plan failed because ModelJson capped the judge's answer at 500 tokens and the JSON was cut off. The fix
(p-model-json-cap, 2026-11-27) sends no output cap: hidden reasoning and the answer share a cap on the main model's path, so a fixed
number cut answers. A cut answer (finish "length") is no answer, so the caller's retry or its safe side applies."""

import asyncio

from assistant.model_json import ModelJson
from assistant.providers import Done, TextDelta


def test_the_judge_request_carries_no_output_cap():
    seen = []

    async def stream(provider, req, **_k):
        seen.append(req.max_tokens)
        yield TextDelta('{"about": [1, 2]}')
        yield Done("stop")

    mj = ModelJson(stream, lambda: ("p", "m"))
    assert asyncio.run(mj.ask("s", "u")) == {"about": [1, 2]}
    assert seen == [None]


def test_a_cut_answer_is_no_answer():
    async def stream(provider, req, **_k):
        yield TextDelta('{"about": [1]}')
        yield Done("length")

    assert asyncio.run(ModelJson(stream, lambda: ("p", "m")).ask("s", "u")) is None


def test_a_finished_answer_still_parses():
    async def stop(provider, req, **_k):
        yield TextDelta('{"about": [1]}')
        yield Done("stop")

    async def no_done(provider, req, **_k):
        yield TextDelta('{"about": [1]}')

    assert asyncio.run(ModelJson(stop, lambda: ("p", "m")).ask("s", "u")) == {"about": [1]}
    assert asyncio.run(ModelJson(no_done, lambda: ("p", "m")).ask("s", "u")) == {"about": [1]}

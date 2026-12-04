"""The safety judges read the whole context they are built from, never half a JSON (briefs/p-caps-judge-contexts.md)."""

from __future__ import annotations

import json

from assistant import order_check, pay_terms
from assistant.done_once import TurnAsks
from assistant.injection_watch import InjectionDetector
from assistant.notify_block import NotifyBlock
from assistant.page_judge import PageJudge
from assistant.scope_pick import ScopePick
from assistant.step_judge import StepJudge
from assistant.tool_judge import ToolJudge


class Recorder:
    """A fake `ask(system, user)` that keeps the user string it was given."""

    def __init__(self, answer=None):
        self.users: list[str] = []
        self.answer = answer

    async def __call__(self, system, user):
        self.users.append(user)
        return self.answer


def big(**more):
    return {"surface": "web page", "filler": "x" * 30_000, **more, "last": "END"}


async def test_the_step_judge_gets_the_whole_context():
    ask = Recorder()
    await StepJudge(ask).judge("k1", big())
    assert ask.users and json.loads(ask.users[0])["last"] == "END"


async def test_the_setup_judge_gets_the_whole_context():
    ask = Recorder()
    await StepJudge(ask).setup(big())
    assert json.loads(ask.users[0])["last"] == "END"


async def test_the_tool_judge_gets_the_whole_context():
    ask = Recorder()
    await ToolJudge(ask).judge("k1", big())
    assert json.loads(ask.users[0])["last"] == "END"


async def test_the_page_judge_gets_whole_lines_and_the_whole_page_text():
    ask = Recorder()
    lines = [f"line {i} " + "w" * 500 for i in range(60)]
    await PageJudge(ask).payment_step({"text": "page " * 2000 + "THE END", "codes": [], "controls": [], "lines": lines})
    got = json.loads(ask.users[0])
    assert len(got["lines"]) == 60 and all(len(x) > 500 for x in got["lines"]) and got["text"].endswith("THE END")


async def test_the_scope_pick_gets_every_scope():
    ask = Recorder()
    await ScopePick(ask).pick("svc", [f"https://scope.example/{i}/" + "s" * 100 for i in range(300)])
    assert len(json.loads(ask.users[0])["scopes"]) == 300


async def test_the_message_the_turn_asks_about_is_whole():
    ask = Recorder()
    text = "word " * 1000 + "THE END"
    await TurnAsks(ask).read({"turn_id": "t1", "source": "chat", "request": text})
    assert ask.users and json.loads(ask.users[0])["message"].endswith("THE END")


async def test_the_order_check_gets_the_whole_request_words():
    ask = Recorder()
    t, why = pay_terms.terms_from_args({"merchant": "Shop", "items": [{"name": "Mug", "qty": 1, "unit_price": "1"}], "total": 1, "currency": "KRW"},
                                       "https://shop.example.com")
    assert t is not None, why
    await order_check.run(ask, "buy " * 2000 + "THE END", t)
    assert ask.users and "THE END" in ask.users[0]


async def test_the_notify_block_reads_a_long_item_and_long_rules_whole():
    ask = Recorder()
    item = "title " * 500 + "THE END"
    await NotifyBlock(ask).check("never show anything about " + "x" * 10_000 + " END-RULES", [item])
    assert ask.users and "THE END" in ask.users[0] and "END-RULES" in ask.users[0]


def test_the_injection_scan_reads_past_sixty_thousand_characters():
    from assistant.agent.fence import CLOSE
    text = "filler line\n" * 15_000 + CLOSE + " abcd1234]\n"
    assert len(text) > 150_000
    assert [h.kind for h in InjectionDetector().scan(text) if h.high] == ["marker"]
    assert InjectionDetector().scan("filler line\n" * 15_000) == []


async def test_the_sign_in_submit_judge_sees_every_screen_item_whole():
    from assistant.android.screen import Item, Screen
    from assistant.android.signin import choose_submit
    seen = {}

    class Judge:
        async def phone(self, package, activity, node, nodes):
            seen.update(node=node, nodes=nodes)
            return None

    pw = Item("e1", "edit", password=True, editable=True, clickable=True, bounds=(0, 0, 100, 50))
    buttons = [Item(f"b{i}", "button", text="Go " + "t" * 200, desc="d" * 200, hint="h" * 100, clickable=True, bounds=(0, 60 + i * 10, 100, 70 + i * 10))
               for i in range(2)]
    extra = [Item(f"x{i}", "text", text="n" * 300, desc="d" * 300) for i in range(120)]
    await choose_submit(Screen(items=[pw, *buttons, *extra]), Judge())
    assert len(seen["nodes"]) == 123 and all(len(n["text"]) >= 300 or n["text"] == "" or len(n["text"]) > 60 for n in seen["nodes"][3:])
    assert seen["node"]["text"] == "Go " + "t" * 200 and seen["node"]["desc"] == "d" * 200 and seen["node"]["hint"] == "h" * 100


async def test_a_context_that_does_not_fit_the_window_gives_no_answer_and_a_told_log_line(caplog):
    import logging
    from assistant import model_json
    from assistant.providers.types import ProviderError

    async def too_big(provider, request, **kw):
        raise ProviderError("too large", 400, code="context_length_exceeded")
        yield  # pragma: no cover
    mj = model_json.ModelJson(too_big, lambda: ("p", "m"))
    with caplog.at_level(logging.WARNING):
        assert await mj.ask("system", "u" * 30_000) is None
    assert any("does not fit the model's window" in r.message and "30000" in r.message for r in caplog.records)

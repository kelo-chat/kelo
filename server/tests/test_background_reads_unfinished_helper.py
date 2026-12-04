"""whole_text and CutReply (p-background-reads-unfinished): the finish reason decides, never the text."""

import pytest

from assistant import outages
from assistant.providers import CutReply, Done, TextDelta, whole_text


def stream(*events):
    async def gen():
        for ev in events:
            yield ev
    return gen()


@pytest.mark.parametrize("done", [[Done("stop")], [Done("other")], []])
async def test_a_reply_that_finished_or_has_no_end_is_read_whole(done):
    assert await whole_text(stream(TextDelta("a"), TextDelta("b"), *done)) == "ab"


@pytest.mark.parametrize("finish", ["length", "dropped"])
async def test_a_cut_reply_raises_cut_reply(finish):
    with pytest.raises(CutReply) as e:
        await whole_text(stream(TextDelta("abc"), Done(finish)))
    assert e.value.finish == finish and e.value.outage == (finish == "dropped") and "3 characters" in str(e.value)


def test_a_drop_reads_as_the_model_not_reached_and_a_length_cut_as_failed():
    assert outages.failure_kind(CutReply("dropped", 3)) == "model"
    assert outages.failure_kind(CutReply("length", 3)) == "failed"

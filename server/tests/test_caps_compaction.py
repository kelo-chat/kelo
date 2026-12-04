"""Caps removal for compaction, run digests, and prompt lists (p-caps-compaction). Fake streams only."""

from __future__ import annotations

import json
import re
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from assistant import compaction, prompt
from assistant.agent import Tool, run_agent
from assistant.agent.fence import fence
from assistant.agent.loop import DIGEST_KEEP_LAST, PAGE_KEEP, digest_of, digest_tool_results, page_digest
from assistant.providers import Done, TextDelta, ToolCall
from assistant.store import Store
from assistant.windows import Window


def _store(tmp_path) -> Store:
    return Store(tmp_path / "db.sqlite")


def _fake_stream(replies: list[str] | None = None):
    calls: list[object] = []
    queue = list(replies or ["요약 완료"])

    async def stream(provider, request, **kw):
        calls.append(request)
        text = queue.pop(0) if len(queue) > 1 else queue[0]
        yield TextDelta(text)
        yield Done("stop")

    return calls, stream


async def test_fold_keeps_9000_char_message_whole_without_shortened_mark(tmp_path):
    store = _store(tmp_path)
    for i in range(4):
        store.add_message("user" if i % 2 == 0 else "assistant", f"head {i}")
    long_lines = "\n".join(f"line {i:03d}: " + "a" * 80 for i in range(100))
    assert len(long_lines) >= 9_000
    long_id = store.add_message("user", long_lines)
    store.add_message("assistant", "recent tail")

    calls, stream = _fake_stream(["summary of long message"])
    c = compaction.Compactor(store, stream)
    res = await c.fold_through("p", "m", Window(6_000, None, "override"), long_id)

    assert res["status"] == "done"
    combined = "\n".join(r.messages[1]["content"] for r in calls)
    assert compaction.SHORTENED not in combined
    assert "line 000:" in combined and "line 099:" in combined


async def test_fold_considers_3000_messages_and_runs_7_calls_until_done(tmp_path):
    store = _store(tmp_path)
    for i in range(4):
        store.add_message("user" if i % 2 == 0 else "assistant", f"head {i}")
    ids = [store.add_message("user" if i % 2 == 0 else "assistant", f"msg-{i:04d} " + "x" * 120) for i in range(3_000)]

    window = Window(60_000, None, "override")
    calls, stream = _fake_stream()
    c = compaction.Compactor(store, stream)

    # All 3,000 messages after head are considered (no FETCH_LIMIT=2000).
    _, _, cands = c._candidates(None)
    assert len(cands) == 3_000

    # A span needing >= 7 fold calls with a small window completes all of them (no MAX_FOLD_CALLS=4).
    small_window = Window(24_000, None, "override")
    res = await c.fold_through("p", "m", small_window, ids[-1])
    assert res["status"] == "done"
    assert len(calls) >= 7
    assert store.conversation_summary()["up_to_message_id"] == ids[-1]


async def test_summary_request_has_no_max_tokens_and_stores_3000_token_summary_whole(tmp_path):
    store = _store(tmp_path)
    for i in range(6):
        store.add_message("user" if i % 2 == 0 else "assistant", f"m{i} " + "x" * 100)
    through = store.add_message("user", "fold me")

    long_summary = "Summary point: " + ("word " * 1_800) + "END_OF_SUMMARY"
    assert compaction.est_tokens(long_summary) >= 3_000

    calls, stream = _fake_stream([long_summary])
    c = compaction.Compactor(store, stream)
    res = await c.fold_through("p", "m", Window(128_000, None, "override"), through)

    assert res["status"] == "done"
    assert calls[0].max_tokens is None
    saved = store.conversation_summary()["summary"]
    assert saved.endswith("END_OF_SUMMARY")
    assert compaction.est_tokens(saved) >= 3_000


async def test_memory_flush_reads_40000_token_span_in_room_parts_all_sent(tmp_path):
    store = _store(tmp_path)
    for i in range(4):
        store.add_message("user" if i % 2 == 0 else "assistant", f"head {i}")
    # ~40,000 tokens total across 40 messages (~1,000 tokens = ~3,000 chars each).
    ids = [store.add_message("user", f"flush-msg-{i:02d} " + "a" * 3_000) for i in range(40)]

    flushed_parts: list[str] = []

    async def flush_fn(provider: str, model: str, transcript: str) -> None:
        flushed_parts.append(transcript)

    _, stream = _fake_stream(["summary"])
    c = compaction.Compactor(store, stream, flush_fn=flush_fn)
    res = await c.fold_through("p", "m", Window(32_000, None, "override"), ids[-1])

    assert res["status"] == "done"
    assert len(flushed_parts) >= 2
    joined = "\n".join(flushed_parts)
    for i in range(40):
        assert f"flush-msg-{i:02d}" in joined


async def test_digest_of_read_only_tool_names_tool_and_same_arguments_and_page_digest_keeps_url_and_notes_whole():
    ro_digest = digest_of("schedule_list", json.dumps({"enabled": True}), "line 1\nline 2", read_only=True)
    assert "schedule_list" in ro_digest
    assert "same arguments" in ro_digest

    rw_digest = digest_of("send_mail", json.dumps({"to": "a@b.c"}), "sent ok", read_only=False)
    assert "same arguments" not in rw_digest and "the rest of its result is not kept" not in rw_digest
    # a result longer than its first line: the digest says the rest is not kept (no step log to read it from)
    rw_more = digest_of("send_mail", json.dumps({"to": "a@b.c"}), "sent ok\nsecond line of the result", read_only=False)
    assert rw_more.endswith("the rest of its result is not kept]")

    # Through the real agent loop: read-only tool result digested with "same arguments".
    step = 0

    async def stream(provider, request, **kw):
        nonlocal step
        step += 1
        if step == 1:
            yield ToolCall("c1", "lookup_items", json.dumps({"query": "shoes"}))
        elif step <= 5:
            yield ToolCall(f"c{step}", "lookup_items", json.dumps({"query": f"q{step}"}))
        else:
            # Inspect the digested first tool result in history sent to the model.
            tool_msgs = [m["content"] for m in request.messages if m.get("role") == "tool"]
            assert any("lookup_items" in c and "same arguments" in c for c in tool_msgs)
            yield TextDelta("done")
        yield Done("stop")

    async def ro_handler(args):
        return "found item: " + ("x" * 900)

    tools = [Tool("lookup_items", "lookup", {"type": "object", "properties": {"query": {"type": "string"}}},
                  ro_handler, read_only=True)]
    events = [e async for e in run_agent("p", "m", [{"role": "user", "content": "find"}], tools, stream_fn=stream,
                                         max_steps=10, context_window=1_200)]
    assert events[-1].__class__.__name__ == "AgentDone"

    long_url = "https://example.com/" + ("segment/" * 38) + "end"
    assert len(long_url) > 300
    long_notes = "note-start " + ("detail " * 80) + "note-end"
    assert len(long_notes) > 400
    fenced_page = fence("page body", source="page", head=f"URL: {long_url}\nTitle: Shop\n{long_notes}")
    pd = page_digest("browser_look", fenced_page)
    assert long_url in pd
    assert "note-end" in pd


def test_prompt_lists_tell_tool_names():
    now = datetime(2026, 11, 6, 10, 0, tzinfo=ZoneInfo("Asia/Seoul"))
    base = now.timestamp()
    schedules = [{"id": i, "name": f"sched {i}", "enabled": True, "next_run_ts": base + (i + 1) * 3600, "timezone": "Asia/Seoul"}
                 for i in range(9)]
    s_line = prompt.schedules_line(schedules, "Asia/Seoul", now)
    assert "(+4 more: call schedule_list for all)" in s_line

    jobs = [{"id": f"w{i}", "title": f"job {i}", "status": "blocked"} for i in range(8)]
    j_line = prompt.jobs_line(jobs)
    assert "(+3 more: call workers_list for all)" in j_line

    follows = [{"title": f"Item {i}", "starts_at": base + (i + 1) * 86400, "source": "calendar"} for i in range(7)]
    f_line = prompt.follow_line(follows, "Asia/Seoul", now)
    assert "(+2 more: call follow_list for all)" in f_line


def test_q_c4_pins_unchanged():
    assert compaction.TARGET == 0.10
    assert compaction.RECENT_SHARE == 0.05
    assert compaction.HEAD_MESSAGES == 4
    assert compaction.HEAD_TOKENS == 2_000
    assert compaction.MIN_KEEP == 2
    assert DIGEST_KEEP_LAST == 3
    assert PAGE_KEEP == 2


async def test_a_summary_over_its_share_is_condensed_once_and_the_condensed_text_is_stored(tmp_path):
    store = _store(tmp_path)
    for i in range(4):
        store.add_message("user" if i % 2 == 0 else "assistant", f"head {i}")
    through = store.add_message("user", "fold me " + "x" * 300)
    long_reply = "Summary: " + ("word " * 600)   # about 1,000 tokens: over the 10 % share of a 6,000 window
    calls, stream = _fake_stream([long_reply, "condensed summary"])
    c = compaction.Compactor(store, stream)
    res = await c.fold_through("p", "m", Window(6_000, None, "override"), through)

    assert res["status"] == "done"
    assert len(calls) == 2
    assert calls[1].messages[1]["content"].endswith("New messages:\n(none)")
    assert store.conversation_summary()["summary"] == "condensed summary"


async def test_stored_summary_counts_exactly_the_messages_up_to_its_mark_with_oversized_messages_and_a_growing_summary(tmp_path):
    store = _store(tmp_path)
    for i in range(4):
        store.add_message("user" if i % 2 == 0 else "assistant", f"head {i}")
    # each message is larger than a room of a 9,000 window, so it is cut into parts; only its first part carries its tag
    ids = [store.add_message("user", f"m{i:03d}-" + "text " * 4_000) for i in range(12)]
    window = Window(9_000, None, "override")
    seen: set[str] = set()
    requests: list[object] = []

    async def stream(provider, request, **kw):
        requests.append(request)
        seen.update(re.findall(r"m\d{3}-", request.messages[1]["content"]))
        yield TextDelta(" ".join(sorted(seen)) + " " + "pad " * 600)   # the summary grows with every call
        yield Done("stop")

    c = compaction.Compactor(store, stream)
    res = await c.fold_through("p", "m", window, ids[-1])

    assert res["status"] == "done"
    saved = store.conversation_summary()
    mark = ids.index(saved["up_to_message_id"])
    assert set(re.findall(r"m\d{3}-", saved["summary"])) == {f"m{i:03d}-" for i in range(mark + 1)}
    assert all(compaction.request_tokens(r.messages) <= window.context * compaction.COMPACT_AT for r in requests)


async def test_a_digested_read_only_call_can_be_repeated_as_its_note_promises():
    """MF1: the digest note says "call <tool> again with the same arguments for the current result"; the repeat guard must let that call run."""
    from assistant.agent.loop import REPEAT_NOTE
    step = 0
    ran: list[str] = []
    seen_results: list[str] = []

    async def stream(provider, request, **kw):
        nonlocal step
        step += 1
        if step <= 5:
            yield ToolCall(f"c{step}", "lookup_items", json.dumps({"query": "shoes" if step == 1 else f"q{step}"}))
        elif step == 6:   # the first result is a digest by now: the model does what the digest told it to do
            assert any("lookup_items" in m["content"] and "same arguments" in m["content"] for m in request.messages if m.get("role") == "tool")
            yield ToolCall("c6", "lookup_items", json.dumps({"query": "shoes"}))
        else:
            seen_results.extend(m["content"] for m in request.messages if m.get("role") == "tool" and m.get("tool_call_id") == "c6")
            yield TextDelta("done")
        yield Done("stop")

    async def handler(args):
        ran.append(args["query"])
        return "found item: " + ("x" * 900)

    tools = [Tool("lookup_items", "lookup", {"type": "object", "properties": {"query": {"type": "string"}}}, handler, read_only=True)]
    events = [e async for e in run_agent("p", "m", [{"role": "user", "content": "find"}], tools, stream_fn=stream, max_steps=12,
                                         context_window=1_200)]
    assert events[-1].__class__.__name__ == "AgentDone"
    assert ran.count("shoes") == 2, ran                      # the promised repeat ran
    assert seen_results and not any(REPEAT_NOTE in r for r in seen_results), seen_results


async def test_a_call_that_is_not_digested_is_still_refused_when_repeated():
    """The guard stays for a result the model still has: only a digested call leaves the repeat set."""
    from assistant.agent.loop import REPEAT_NOTE
    step = 0
    ran: list[str] = []
    answers: list[str] = []

    async def stream(provider, request, **kw):
        nonlocal step
        step += 1
        if step <= 2:
            yield ToolCall(f"c{step}", "lookup_items", json.dumps({"query": "shoes"}))
        else:
            answers.extend(m["content"] for m in request.messages if m.get("role") == "tool")
            yield TextDelta("done")
        yield Done("stop")

    async def handler(args):
        ran.append(args["query"])
        return "found"

    tools = [Tool("lookup_items", "lookup", {"type": "object", "properties": {"query": {"type": "string"}}}, handler, read_only=True)]
    [e async for e in run_agent("p", "m", [{"role": "user", "content": "find"}], tools, stream_fn=stream, max_steps=6)]
    assert ran == ["shoes"] and any(REPEAT_NOTE in a for a in answers)


# ---- a fold that fails is told: the owner once while it lasts, and the chat model by a line that names read_earlier_messages

def _app_with_unfoldable_summary(tmp_path, calls, window=8_000):
    """A chat whose stored summary alone (about 7,000 tokens) leaves no room to fold on this window: the fold fails with NoRoom."""
    import httpx  # noqa: F401
    from assistant.server import Settings, create_app
    from test_server import TOKEN

    async def fn(provider, request, **kw):
        calls.append(request)
        yield TextDelta("ok")
        yield Done("stop")

    app = create_app(Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "s.db"),
                              home_dir=str(tmp_path / "home"), context_overrides={"m": window}), tools=[], stream_fn=fn)
    store = app.state.store
    ids = [store.add_message("user" if i % 2 == 0 else "assistant", f"message {i} " + "word " * 120) for i in range(16)]
    assert store.save_conversation_summary("word " * 4_200, ids[7], 4, expect_up_to=0)
    return app


async def test_a_failed_fold_tells_the_owner_once_and_the_chat_model_where_to_read(tmp_path):
    import httpx
    from test_server import AUTH, Running, follow
    calls: list = []
    app = _app_with_unfoldable_summary(tmp_path, calls)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=60) as c:
        for text in ("hello", "and again"):
            r = await c.post("/api/turns", json={"text": text})
            assert r.status_code == 200, r.text[:200]
            await follow(c, r.json()["id"])
    chat = [r for r in calls if not r.messages[0]["content"].startswith("You keep the running summary")]
    assert chat, calls
    for req in chat:   # the chat model is told that older turns are outside its reading, and how to read them
        told = [m["content"] for m in req.messages if m.get("role") == "system" and "read_earlier_messages" in m["content"]]
        assert told, [m["content"][:80] for m in req.messages]
    notes = [n for n in app.state.activity.notifications()["items"] if n["type"] == "look_failed"]
    assert len(notes) == 1, notes   # the owner is told once while it lasts, not at every turn


async def test_a_fold_that_ends_with_the_summary_back_in_its_share_clears_the_owners_notice(tmp_path):
    import httpx
    from test_server import AUTH, Running, follow
    calls: list = []
    app = _app_with_unfoldable_summary(tmp_path, calls)
    store = app.state.store
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=60) as c:
        r = await c.post("/api/turns", json={"text": "hello"})
        await follow(c, r.json()["id"])
        assert store.meta("compaction:fold_told") == "1"
        cur = store.conversation_summary()
        assert store.save_conversation_summary("short summary", cur["up_to_message_id"], 0, expect_up_to=cur["up_to_message_id"])
        r = await c.post("/api/turns", json={"text": "next"})
        await follow(c, r.json()["id"])
        assert store.meta("compaction:fold_told") == ""   # the problem is gone: the notice is cleared, a later failure is told again


async def test_a_fold_with_no_room_is_a_failed_status_with_its_reason_and_calls_no_model(tmp_path):
    store = _store(tmp_path)
    for i in range(4):
        store.add_message("user" if i % 2 == 0 else "assistant", f"head {i}")
    ids = [store.add_message("user", f"m{i} " + "word " * 100) for i in range(6)]
    assert store.save_conversation_summary("word " * 4_200, ids[0], 1, expect_up_to=0)
    calls, stream = _fake_stream()
    c = compaction.Compactor(store, stream)
    res = await c.fold_through("p", "m", Window(8_000, None, "override"), ids[-1])
    assert res["status"] == "failed" and res["reason"].startswith("NoRoom"), res
    assert c.last_error.startswith("NoRoom") and calls == []
    assert store.conversation_summary()["up_to_message_id"] == ids[0]


def test_a_digest_keeps_the_tool_call_id_of_the_result_it_replaces():
    calls = [{"id": f"c{i}", "type": "function", "function": {"name": "lookup_items", "arguments": json.dumps({"query": f"q{i}"})}}
             for i in range(6)]
    history: list = [{"role": "user", "content": "find"}]
    for call in calls:
        history.append({"role": "assistant", "content": "", "tool_calls": [call]})
        history.append({"role": "tool", "tool_call_id": call["id"], "content": "found item: " + "x" * 900})
    out, n = digest_tool_results(history, 100, read_only_tools={"lookup_items"})
    assert n >= 1
    digested = [m for m in out if m.get("role") == "tool" and m["content"].startswith("[earlier result")]
    assert digested
    assert [m["tool_call_id"] for m in out if m.get("role") == "tool"] == [c["id"] for c in calls]   # every result still answers its call


async def test_a_summary_still_over_its_share_after_the_one_fit_pass_is_a_failed_fold_and_the_smaller_text_is_stored(tmp_path):
    store = _store(tmp_path)
    for i in range(4):
        store.add_message("user" if i % 2 == 0 else "assistant", f"head {i}")
    through = store.add_message("user", "fold me " + "x" * 300)
    calls, stream = _fake_stream(["Summary: " + "word " * 900, "Summary: " + "word " * 500, "condensed to fit"])
    c = compaction.Compactor(store, stream)
    res = await c.fold_through("p", "m", Window(6_000, None, "override"), through)
    assert res["status"] == "failed" and "share" in res["reason"], res
    assert len(calls) == 2                                      # the fold and one fit pass: the third text is never asked for
    assert store.conversation_summary()["summary"] == ("Summary: " + "word " * 500).strip()   # smaller than before: kept


async def test_a_condensing_that_does_not_shrink_is_a_failed_fold_and_stores_nothing_new(tmp_path):
    store = _store(tmp_path)
    for i in range(4):
        store.add_message("user" if i % 2 == 0 else "assistant", f"head {i}")
    through = store.add_message("user", "fold me " + "x" * 300)
    big = "Summary: " + "word " * 900
    calls, stream = _fake_stream([big, big + " more"])
    c = compaction.Compactor(store, stream)
    res = await c.fold_through("p", "m", Window(6_000, None, "override"), through)
    assert res["status"] == "failed" and "share" in res["reason"], res    # told, not clipped quietly at read time
    assert len(calls) == 2
    assert store.conversation_summary()["summary"] == big.strip()   # the saved summary is the one that folded the message


async def test_a_summary_cut_at_read_time_is_flagged_for_the_chat_model(tmp_path):
    store = _store(tmp_path)
    ids = [store.add_message("user" if i % 2 == 0 else "assistant", f"message {i} " + "word " * 120) for i in range(16)]
    assert store.save_conversation_summary("word " * 3_000, ids[7], 4, expect_up_to=0)
    c = compaction.Compactor(store, _fake_stream()[1])
    a = c.assemble(Window(8_000, None, "override"), 500)
    assert a.over and a.info.get("summary_shortened") is True


def _huge_message(store) -> int:
    for i in range(4):
        store.add_message("user" if i % 2 == 0 else "assistant", f"head {i}")
    big = "\n".join(f"line {i:04d}: " + "alpha beta gamma delta epsilon zeta" for i in range(3000))
    return store.add_message("user", big)


async def test_a_fold_keeps_its_progress_inside_a_huge_message_when_a_later_part_fails(tmp_path):
    store = _store(tmp_path)
    big_id = _huge_message(store)
    window = Window(9_000, None, "override")
    requests: list = []
    fail_on = {3}

    async def stream(provider, request, **kw):
        requests.append(request)
        if len(requests) in fail_on:
            raise RuntimeError("the model is down")
        yield TextDelta(f"S{len(requests)}")
        yield Done("stop")
        return

    c = compaction.Compactor(store, stream)
    first = await c.fold_through("p", "m", window, big_id)
    assert first["status"] == "failed" and len(requests) == 3
    sent_before = {n for r in requests[:2] for n in re.findall(r"line (\d{4}):", r.messages[1]["content"])}
    fail_on.clear()
    second = await c.fold_through("p", "m", window, big_id)
    assert second["status"] == "done"
    again = requests[3:]
    assert again[0].messages[1]["content"].startswith("Previous summary:\nS2\n")             # it goes on from the last good summary
    sent_after = {n for r in again for n in re.findall(r"line (\d{4}):", r.messages[1]["content"])}
    assert not (sent_before & sent_after), sorted(sent_before & sent_after)[:3]           # the parts already summarized are not read again
    assert sent_before | sent_after == {f"{i:04d}" for i in range(3000)}                   # and nothing is left out
    assert store.conversation_summary()["up_to_message_id"] == big_id


async def test_a_background_fold_does_not_repeat_a_failed_fold_of_the_same_state(tmp_path):
    store = _store(tmp_path)
    for i in range(4):
        store.add_message("user" if i % 2 == 0 else "assistant", f"head {i}")
    for i in range(30):
        store.add_message("user" if i % 2 == 0 else "assistant", f"m{i} " + "word " * 120)
    window = Window(6_000, None, "override")
    requests: list = []
    ok = [False]

    async def stream(provider, request, **kw):
        requests.append(request)
        if not ok[0]:
            raise RuntimeError("the model is down")
        yield TextDelta("summary")
        yield Done("stop")

    c = compaction.Compactor(store, stream)
    first = await c.compact("p", "m", window, 500)                    # the turn's own fold fails
    assert first["status"] == "failed" and len(requests) == 1
    again = await c.compact("p", "m", window, 500, background=True)   # the after-turn fold: same state, same model: not asked again
    assert again["status"] == "failed" and len(requests) == 1
    third = await c.compact("p", "m", window, 500)                    # the next turn's own fold tries again
    assert len(requests) == 2 and third["status"] == "failed"
    ok[0] = True
    assert (await c.compact("p", "m2", window, 500, background=True))["status"] in ("done", "partial")   # another model is a new try


def test_every_kept_number_in_these_cuts_is_marked_open_in_code():
    import pathlib
    src = pathlib.Path(compaction.__file__).parent
    marks = {
        "compaction.py": ["NEXT_TURN_MARGIN = ", "HEAD_MESSAGES, HEAD_TOKENS = ", "allowed = max(60, budget // 4)"],
        "agent/loop.py": ["line[:197]", "[:120]"],
    }
    for name, needles in marks.items():
        lines = (src / name).read_text(encoding="utf-8").splitlines()
        for needle in needles:
            hit = [ln for ln in lines if needle in ln]
            assert hit, (name, needle)
            assert all("OPEN" in ln for ln in hit), (name, needle, hit)


# ---- revision 2: the note names a tool that can read what it says; the owner's reason is whole; build() passes the fold outcome; one fit pass

def _chat_requests(calls: list) -> list:
    return [r for r in calls if not str(r.messages[0].get("content", "")).startswith("You keep the running summary")]


async def test_after_a_failed_fold_the_model_reads_the_left_out_messages_with_the_tool_inside_a_real_turn(tmp_path):
    import httpx
    from assistant.server import Settings, create_app
    from test_server import AUTH, TOKEN, Running, follow
    calls: list = []
    answers: list[str] = []

    async def fn(provider, request, **kw):
        calls.append(request)
        chat = _chat_requests([request])
        if chat and not any(m.get("role") == "tool" for m in request.messages):
            joined = "\n".join(str(m.get("content")) for m in request.messages if m.get("role") != "system")
            present = {int(n) for n in re.findall(r"message (\d+) word", joined)}
            gone = [i for i in range(8, 16) if i not in present]
            assert gone, "the probe needs left-out messages"
            yield ToolCall("r1", "read_earlier_messages", json.dumps({"query": f"message {gone[0]} "}))
        else:
            answers.extend(str(m.get("content")) for m in request.messages if m.get("role") == "tool")
            yield TextDelta("ok")
        yield Done("stop")

    app = create_app(Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "s.db"),
                              home_dir=str(tmp_path / "home"), context_overrides={"m": 14_000}), stream_fn=fn)   # the real tools
    store = app.state.store
    ids = [store.add_message("user" if i % 2 == 0 else "assistant", f"message {i} " + "word " * 120) for i in range(16)]
    assert store.save_conversation_summary("word " * 7_800, ids[7], 4, expect_up_to=0)   # no room to fold on this window: NoRoom
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=120) as c:
        r = await c.post("/api/turns", json={"text": "hello"})
        assert r.status_code == 200, r.text[:200]
        await follow(c, r.json()["id"])
    assert answers and re.search(r"#\d+ .*message (\d+) word", answers[0]), answers[:1]
    gone_ids = {int(n) for n in re.findall(r"message (\d+) word", answers[0])}
    assert gone_ids & set(range(8, 16)), gone_ids            # a message after the summary's end: the note's promise is kept


def test_read_earlier_messages_reaches_what_left_the_request_after_the_summary(tmp_path):
    from assistant.earlier_messages import read_earlier
    store = _store(tmp_path)
    ids = [store.add_message("user", f"message {i} here") for i in range(10)]
    assert store.save_conversation_summary("s", ids[3], 4, expect_up_to=0)
    assert "message 6 here" not in read_earlier(store, {})                       # nothing is known to be left out: as before
    got = read_earlier(store, {}, request_from=ids[8])                           # ids[4]..ids[7] were left out of the request
    assert "message 6 here" in got and "message 8 here" not in got
    assert "message 6 here" in read_earlier(store, {"query": "message 6"}, request_from=ids[8])


async def test_a_fold_failure_in_a_turn_tells_the_model_too_in_the_same_turn(tmp_path):
    import httpx
    from assistant.server import Settings, create_app
    from test_server import AUTH, TOKEN, Running, follow
    chat_requests: list = []

    async def fn(provider, request, **kw):
        if str(request.messages[0].get("content", "")).startswith("You keep the running summary"):
            raise RuntimeError("the summariser is down")
        chat_requests.append(request)
        if not any(m.get("role") == "tool" for m in request.messages):
            yield ToolCall("b1", "big_lookup", "{}")
        else:
            yield TextDelta("ok")
        yield Done("stop")

    async def big(args):
        return "found item: " + "word " * 2_600

    tools = [Tool("big_lookup", "lookup", {"type": "object", "properties": {}}, big, read_only=True)]
    app = create_app(Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "s.db"),
                              home_dir=str(tmp_path / "home"), context_overrides={"m": 6_000}), tools=tools, stream_fn=fn)
    store = app.state.store
    for i in range(12):
        store.add_message("user" if i % 2 == 0 else "assistant", f"message {i} " + "word " * 100)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=120) as c:
        r = await c.post("/api/turns", json={"text": "hello"})
        assert r.status_code == 200, r.text[:200]
        await follow(c, r.json()["id"])
    told = lambda req: [m for m in req.messages if m.get("role") == "system" and "read_earlier_messages" in str(m.get("content"))]   # noqa: E731
    assert len(chat_requests) >= 2 and not told(chat_requests[0]), "the first request fitted: nothing was left out yet"
    assert told(chat_requests[-1]), [str(m.get("content"))[:60] for m in chat_requests[-1].messages]
    assert app.state.store.meta("compaction:fold_told") == "1"          # and the owner was told


async def test_the_owner_is_told_the_whole_error_message_of_a_failed_fold(tmp_path):
    store = _store(tmp_path)
    for i in range(4):
        store.add_message("user" if i % 2 == 0 else "assistant", f"head {i}")
    through = store.add_message("user", "fold me " + "x" * 300)

    async def stream(provider, request, **kw):
        raise RuntimeError("model said: " + "because " * 80 + "THE-END")
        yield  # pragma: no cover

    c = compaction.Compactor(store, stream)
    res = await c.fold_through("p", "m", Window(6_000, None, "override"), through)
    assert res["status"] == "failed" and res["reason"].startswith("RuntimeError: model said: ") and res["reason"].endswith("THE-END"), res


async def test_build_passes_the_fold_outcome_on_to_the_owner(tmp_path):
    import httpx
    from assistant.server import Settings, create_app
    from test_server import AUTH, TOKEN, Running, follow
    calls: list = []
    told_when_sent: list = []

    async def fn(provider, request, **kw):
        calls.append(request)
        told_when_sent.append([n for n in app.state.activity.notifications()["items"] if n["type"] == "look_failed"])   # before the reply
        yield TextDelta("ok")
        yield Done("stop")

    app = create_app(Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "s.db"),
                              home_dir=str(tmp_path / "home"), context_overrides={"m": 8_000}), tools=[], stream_fn=fn)
    store, compactor = app.state.store, app.state.compactor
    for i in range(40):
        store.add_message("user" if i % 2 == 0 else "assistant", f"message {i} " + "word " * 150)

    async def failing(*args, **kwargs):
        return {"status": "failed", "folded": 0, "reason": "STUB-REASON-7"}
    compactor.compact = failing
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=60) as c:
        r = await c.post("/api/turns", json={"text": "hello"})
        await follow(c, r.json()["id"])
    assert told_when_sent and told_when_sent[0], "build() told nobody before the request went out (the after-turn fold must not be the one)"
    notes = [n for n in app.state.activity.notifications()["items"] if n["type"] == "look_failed"]
    assert len(notes) == 1 and "STUB-REASON-7" in str(notes[0]), notes


async def test_the_fit_pass_asks_once_with_the_share_stated_and_a_summary_still_over_fails_told(tmp_path):
    store = _store(tmp_path)
    for i in range(4):
        store.add_message("user" if i % 2 == 0 else "assistant", f"head {i}")
    through = store.add_message("user", "fold me " + "x" * 300)
    texts = ["Summary: " + "word " * (1_000 - 3 * n) for n in range(200)]   # shrinks by a few tokens a call: never within the share
    calls, stream = _fake_stream(texts)
    c = compaction.Compactor(store, stream)
    window = Window(6_000, None, "override")
    res = await c.fold_through("p", "m", window, through)
    share = int(window.context * c.target) - compaction.request_tokens(c._head(None, True)[0])
    assert res["status"] == "failed" and "share" in res["reason"], res
    assert len(calls) == 2, len(calls)                                      # the fold, and one fit pass: no more passes
    assert f"{share} tokens" in calls[1].messages[0]["content"]             # the pass states the share it must fit

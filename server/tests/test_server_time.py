"""A test's client of a server running in this test process waits in the server's own time (server_time.py): time the machine keeps
the process off the CPU is not charged to the server; a stuck server, or one whose own work holds the answer up, still fails."""
import asyncio
import os
import signal
import sys
import time

import httpx
import pytest
from fastapi import FastAPI

from assistant.providers import Done, TextDelta
from assistant.server import create_app
from test_server import AUTH, Running, follow, settings

READ = 0.5   # the client's read timeout in these tests (kept short so they are quick); every other time here is a multiple of it
CHILD = os.path.join(os.path.dirname(__file__), "server_time_child.py")


async def test_a_server_in_a_process_the_machine_keeps_off_the_cpu_still_answers():
    """A busy machine, made exact: the process that runs the server and its client is stopped (SIGSTOP) for twice the read timeout
    while a request is in flight, then continued. The server is alive and answers: the client gets the answer, not a ReadTimeout."""
    proc = await asyncio.create_subprocess_exec(sys.executable, CHILD, str(READ), stdin=asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        assert await proc.stdout.readline() == b"in the handler\n", await proc.stderr.read()
        os.kill(proc.pid, signal.SIGSTOP)            # our own child, by its pid
        await asyncio.sleep(2 * READ)
        os.kill(proc.pid, signal.SIGCONT)
        proc.stdin.write(b"go\n")
        out, err = await proc.communicate()
    finally:
        if proc.returncode is None:
            os.kill(proc.pid, signal.SIGCONT)
            proc.kill()
            await proc.wait()
    assert out.decode().strip() == "answered 200", (out, err.decode()[-3000:])


def _app(handler):
    app = FastAPI()
    app.get("/slow")(handler)
    return app


async def _late(app, release: asyncio.Event | None = None) -> tuple[str, float]:
    """GET /slow with the short read timeout; it must fail with httpx.ReadTimeout. Returns its message and the wall time it took.
    `release` (when given) is set after the timeout and before the server stops, so a handler that waits on it can end."""
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, timeout=READ) as c:
        began = time.perf_counter()
        try:
            with pytest.raises(httpx.ReadTimeout) as err:
                await c.get("/slow")
        finally:
            if release is not None:
                release.set()
        return str(err.value), time.perf_counter() - began


async def test_a_handler_that_never_answers_fails_with_a_clear_timeout():
    release = asyncio.Event()

    async def stuck():
        await release.wait()   # set only after the client gave up, so the server can stop
        return {}

    said, took = await _late(_app(stuck), release)
    assert said.startswith("GET /slow: no answer came within the client's read timeout of 0.5 s of the server's own time"), said
    assert took >= READ


async def test_a_handler_that_blocks_the_event_loop_past_the_timeout_still_fails():
    """A product stall (a synchronous wait on the shared loop) is not excused: the process was able to run all along."""
    def blocked():
        time.sleep(2 * READ)
        return {}

    async def handler():
        return blocked()

    # Under load the stall can end after the timer has already run out, so the failure may be worded either way: "no answer came
    # within ..." (the timer fired first) or "the answer came only after ..." (the reply came late). Both are the server's own time
    # failing, so the outcome is what is asserted, not which wording won the race.
    said, _ = await _late(_app(handler))
    assert "of the server's own time" in said and ("came only after" in said or "no answer came within" in said), said


async def test_a_handler_that_keeps_the_cpu_busy_past_the_timeout_still_fails():
    """The process's own work on the CPU counts as the server's time too."""
    async def busy():
        end = time.process_time() + 2 * READ
        while time.process_time() < end:
            pass
        return {}

    said, _ = await _late(_app(busy))
    assert "of the server's own time" in said, said


async def test_a_request_with_no_read_timeout_and_an_outside_server_are_sent_as_before():
    """Only a server in this process with a read timeout is waited for in server time."""
    from server_time import IN_PROCESS, supervise

    seen = []

    async def send(self, request):
        seen.append(request.extensions["timeout"]["read"])
        return httpx.Response(200)

    wrapped = supervise(send)
    IN_PROCESS.add(1)
    try:
        await wrapped(None, httpx.Request("GET", "http://127.0.0.1:2/", extensions={"timeout": {"read": READ}}))   # not ours
        await wrapped(None, httpx.Request("GET", "http://127.0.0.1:1/", extensions={"timeout": {"read": None}}))  # no timeout
        await wrapped(None, httpx.Request("GET", "http://127.0.0.1:1/", extensions={"timeout": {"read": READ}}))  # ours
    finally:
        IN_PROCESS.discard(1)
    assert seen == [READ, None, None]


async def test_follow_waits_out_the_hold_it_asked_the_server_for():
    """follow() asks the server to hold each ask up to `wait` s while nothing is new. That hold is the server doing what it was asked,
    not the server being late: a reply that is quiet for longer than one hold is still followed to its end."""
    async def quiet(provider, request, **kw):
        await asyncio.sleep(2 * READ)   # nothing new for longer than one hold
        yield TextDelta("hi")
        yield Done("stop")

    async with Running(create_app(settings(), tools=[], stream_fn=quiet)) as srv, \
            httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=READ) as c:
        events = await follow(c, (await c.post("/api/turns", json={"text": "hi"})).json()["id"], wait=READ)
    assert "".join(e["text"] for e in events if e["type"] == "text") == "hi"


@pytest.mark.parametrize("wall, cpu, slept, lost", [
    (0.005, 0.0, 0.005, 0.0),     # on time and idle: an idle loop (a stuck handler) is the server's time
    (1.005, 1.0, 0.005, 0.0),     # late because this process worked (its own code, a collection): the server's time
    (1.005, 0.0, 0.005, 1.0),     # late and the process used no CPU: it was kept off the CPU, not charged
    (1.005, 0.4, 0.005, 0.6),     # partly both
    (0.005, 0.3, 0.005, 0.0),     # threads used more CPU than the step took: never negative
])
def test_off_cpu_charges_only_time_the_process_could_not_run(wall, cpu, slept, lost):
    from server_time import off_cpu
    assert off_cpu(wall, cpu, slept) == pytest.approx(lost)

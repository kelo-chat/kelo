"""How long a test's HTTP client waits for a server that runs inside this test process (test_server.Running).

The test, its httpx client and the uvicorn server under test share one process and one event loop. httpx's read timeout counts
wall-clock time, so the time the operating system keeps this process off the CPU (a busy machine: other test runs, builds, a VM) is
charged to the server under test, and a full suite run fails a different test each time with httpx.ReadTimeout.

The rule: the client's own read timeout (httpx's default, or the value the test gave) is counted in the server's own time, which is
wall-clock time minus the time this process was ready to run but got no CPU. Everything the process does still counts: its code on
the CPU (also a long synchronous call that blocks the event loop), a blocking call that waits on a disk or a lock, an idle loop that
waits for a handler that never answers. So a stuck server fails as before, now with a message that says which request and how the
time was spent; only the machine's run queue is no longer charged to it. An answer that this process's own work held up past the
timeout fails too, also when it is already there (plain httpx lets that pass when the answer and its timer land in the same turn of
the loop, so a synchronous stall inside a handler was never caught).

No number of its own: the timeout is the client's, and the sampling step is the interpreter's own thread switch interval.
"""
from __future__ import annotations

import asyncio
import sys
import threading
import time
from typing import AsyncIterator, Awaitable

import httpx

# Ports of the servers test_server.Running has started in this process and not stopped yet.
IN_PROCESS: set[int] = set()


def off_cpu(wall: float, cpu: float, slept: float) -> float:
    """Of one sampling step (a sleep of `slept` s that took `wall` s while the process used `cpu` s of CPU on all its threads): how long
    the process was ready to run but not running. Only the part after the sleep should have ended can be that, and the CPU the process
    used in the whole step is taken off it, so time the process spent working is never excused."""
    return max(0.0, wall - slept - cpu)


class OffCpuClock:
    """A daemon thread that adds up off_cpu() of every step since it started. Started on first use; one per process."""

    def __init__(self) -> None:
        self.lost = 0.0
        self._started = False
        self._guard = threading.Lock()

    def start(self) -> None:
        with self._guard:
            if not self._started:
                self._started = True
                threading.Thread(target=self._run, name="server-time", daemon=True).start()

    def _run(self) -> None:
        step = sys.getswitchinterval()
        wall, cpu = time.perf_counter(), time.process_time()
        while True:
            time.sleep(step)
            now_wall, now_cpu = time.perf_counter(), time.process_time()
            self.lost += off_cpu(now_wall - wall, now_cpu - cpu, step)
            wall, cpu = now_wall, now_cpu


CLOCK = OffCpuClock()


class Span:
    """Server time since this span began: wall time minus what the process lost off the CPU in the meantime."""

    def __init__(self) -> None:
        CLOCK.start()
        self.wall0, self.lost0 = time.perf_counter(), CLOCK.lost

    def wall(self) -> float:
        return time.perf_counter() - self.wall0

    def lost(self) -> float:
        return CLOCK.lost - self.lost0

    def used(self) -> float:
        return self.wall() - self.lost()


def _late(request: httpx.Request, budget: float, span: Span, what: str) -> httpx.ReadTimeout:
    return httpx.ReadTimeout(
        f"{request.method} {request.url.path}: {what} within the client's read timeout of {budget} s of the server's own time "
        f"(the server under test runs in this process; {span.wall():.2f} s passed on the wall clock, of which the machine kept this "
        f"process off the CPU {span.lost():.2f} s)", request=request)


async def within(budget: float, request: httpx.Request, what: str, step: Awaitable):
    """Await `step` for at most `budget` s of server time; httpx.ReadTimeout when it takes longer (also when it came, but late)."""
    span = Span()
    took: list[float] = []   # the server time at which `step` finished

    async def timed():
        try:
            return await step
        finally:
            took.append(span.used())

    task = asyncio.ensure_future(timed())
    try:
        while not task.done() and span.used() < budget:
            await asyncio.wait({task}, timeout=budget - span.used())
    except BaseException:   # the test itself is cancelled or stops: the request goes with it
        task.cancel()
        raise
    if not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)   # let it finish its cancellation; our own cancellation still propagates
        raise _late(request, budget, span, what)
    if took[0] > budget and task.exception() is None:   # it came, but only after the timeout: this process's own work held it up
        if isinstance(task.result(), httpx.Response):
            await task.result().aclose()
        raise _late(request, budget, span, f"the answer came only after {took[0]:.2f} s, not")
    return task.result()   # the answer, or the error the request itself raised (a refused connection stays that error)


class _Body(httpx.AsyncByteStream):
    """The response body, each read waited for as httpx would (its read timeout is per read), in server time."""

    def __init__(self, inner: httpx.AsyncByteStream, request: httpx.Request, budget: float) -> None:
        self._inner, self._request, self._budget = inner, request, budget

    async def __aiter__(self) -> AsyncIterator[bytes]:
        parts = self._inner.__aiter__()
        while True:
            try:
                yield await within(self._budget, self._request, "no more of the body came", parts.__anext__())
            except StopAsyncIteration:
                return

    async def aclose(self) -> None:
        await self._inner.aclose()


def supervise(send):
    """Wrap httpx.AsyncHTTPTransport.handle_async_request: a request to a server in IN_PROCESS waits in server time; any other
    request (an outside fake, a request with read timeout None) is sent exactly as before."""
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        timeouts = dict(request.extensions.get("timeout") or {})
        budget = timeouts.get("read")
        if budget is None or request.url.port not in IN_PROCESS or request.url.host not in ("127.0.0.1", "localhost"):
            return await send(self, request)
        request.extensions = {**request.extensions, "timeout": {**timeouts, "read": None}}
        response = await within(budget, request, "no answer came", send(self, request))
        response.stream = _Body(response.stream, request, budget)
        return response
    handle_async_request.unwrapped = send
    return handle_async_request


def install() -> None:
    """Put supervise() around httpx.AsyncHTTPTransport.handle_async_request once per process (test_server.py does it on import)."""
    send = httpx.AsyncHTTPTransport.handle_async_request
    if not hasattr(send, "unwrapped"):
        httpx.AsyncHTTPTransport.handle_async_request = supervise(send)

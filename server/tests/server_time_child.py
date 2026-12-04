"""Run by test_server_time.py in a process of its own (argument: the client's read timeout), so the test can stop this process with
SIGSTOP the way a busy machine keeps it off the CPU, without stopping pytest. A server (test_server.Running) and its client run here
as in every server test; the handler says when the request is in flight and answers when the test writes a line to stdin. Prints
"answered <status>" or "ReadTimeout: <message>"."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import httpx  # noqa: E402
from fastapi import FastAPI  # noqa: E402

from test_server import Running  # noqa: E402


async def main(read: float) -> None:
    app = FastAPI()

    @app.get("/slow")
    async def slow():
        print("in the handler", flush=True)
        await asyncio.to_thread(sys.stdin.readline)   # the test stops and continues this process meanwhile, then writes "go"
        return {}

    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, timeout=read) as c:
        try:
            print(f"answered {(await c.get('/slow')).status_code}", flush=True)
        except httpx.ReadTimeout as e:
            print(f"ReadTimeout: {e}", flush=True)


if __name__ == "__main__":
    asyncio.run(main(float(sys.argv[1])))

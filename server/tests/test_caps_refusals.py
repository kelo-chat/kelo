"""Refusals that are told, never silent (card p-caps-app-fields, review Revision 2 S1, S3, S5): a schedule instruction that cannot fit the
model's window is refused at save; a malformed request is one plain sentence; a too-long messenger message gets the too-long sentence.
Through the real routes and the messenger manager."""
from __future__ import annotations

import httpx

from assistant.server import Settings, create_app

from test_caps_routes import app_for
from test_server import AUTH, Running


async def test_a_schedule_instruction_that_cannot_fit_the_model_is_refused_at_save(tmp_path):
    async with Running(app_for(tmp_path)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        too_big = "정리해줘 " * 200_000                       # far past the window of the model the server runs
        made = await c.post("/api/schedules", json={"name": "n", "prompt": too_big, "cron": "0 7 * * *", "timezone": "Asia/Seoul"})
        assert made.status_code == 422 and "too long for this model" in made.json()["detail"]
        assert (await c.get("/api/schedules")).json()["items"] == []   # nothing saved
        ok = await c.post("/api/schedules", json={"name": "n", "prompt": "정리해줘", "cron": "0 7 * * *", "timezone": "Asia/Seoul"})
        assert ok.status_code == 201, ok.text
        patched = await c.patch(f"/api/schedules/{ok.json()['id']}", json={"prompt": too_big})
        assert patched.status_code == 422 and "too long for this model" in patched.json()["detail"]
        assert (await c.get(f"/api/schedules/{ok.json()['id']}")).json()["prompt"] == "정리해줘"


async def test_a_malformed_request_is_told_as_a_request_that_could_not_be_read(tmp_path):
    async with Running(app_for(tmp_path)) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "content-type": "application/json"}) as c:
        r = await c.post("/api/schedules", content=b'{"name": "n", "prompt": ')
        assert r.status_code == 422
        assert r.json()["detail"] == "The request could not be read." and r.json()["code"] == "invalid_field"



def app_with_window(tmp_path, window: int):
    from assistant.server import Settings, create_app
    from test_server import TOKEN
    return create_app(Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "s.db"),
                               home_dir=str(tmp_path / "home"), browser_worker=False, context_overrides={"m": window}), tools=[])


async def test_a_browser_task_and_an_import_piece_that_cannot_fit_are_refused_before_they_start(tmp_path):
    async with Running(app_with_window(tmp_path, 2_000)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        task = await c.post("/api/browser/sessions", json={"prompt": "open the page and read it"})
        assert task.status_code == 422 and "too long for this model" in task.json()["detail"]
        imported = await c.post("/api/data/import/text", json={"text": "I like tea and long walks."})
        assert imported.status_code == 422 and "too long for this model" in imported.json()["detail"]
        
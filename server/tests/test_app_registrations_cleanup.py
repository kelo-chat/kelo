"""The autouse fixture no_app_left_registered (conftest.py) removes what a test's app registered when the test does not run its
lifespan. Two tests in a row: the first builds an app and never closes it; the second shows the listener lists did not keep it.
See the test-process-gc review (reviews/test-process-gc-1202.md), sections 3-5."""

from fastapi.testclient import TestClient

from assistant import reach
from assistant.server import Settings, create_app
from assistant.tools import humanize

TOKEN = "t" * 32
_start = {}


def test_an_app_that_never_runs_its_lifespan_registers_a_listener(tmp_path):
    _start["reach"] = len(reach._listeners)
    _start["pointer"] = len(humanize.pointer_listeners)
    app = create_app(Settings(token=TOKEN, cdp_host=None, db_path=str(tmp_path / "s.db")), tools=[])
    client = TestClient(app)        # no `with`: the lifespan never runs, so nothing is unregistered here
    assert client.get("/healthz").status_code == 200
    assert len(reach._listeners) > _start["reach"]


def test_the_next_test_does_not_see_the_unclosed_app_in_the_listener_lists():
    assert len(reach._listeners) == _start["reach"]
    assert len(humanize.pointer_listeners) == _start["pointer"]

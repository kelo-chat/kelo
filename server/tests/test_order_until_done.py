"""One order is covered until its task is done: no step count and no 45-minute end (owner 2026-11-22). Plain unit tests on Orders."""

from assistant.tools.order import Orders


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def orders(clock, alive=lambda scope: True):
    return Orders(scope=lambda: "turn:t1", owner=lambda: "tab1", clock=clock, alive=alive)


def _prepare_step(o, n):
    return [o.covers("form", "shop.example.com", tool="browser_click", info={}, selector="#next",
                     url="https://shop.example.com/checkout") for _ in range(n)]


def test_an_order_covers_its_preparing_steps_until_it_is_done_not_a_fixed_count():
    clock = Clock()
    o_s = orders(clock)
    o = o_s.start("shop.example.com", "shoes")
    assert all(_prepare_step(o_s, 200))
    assert o.steps == 200


def test_an_order_stays_open_past_45_minutes_while_its_task_runs():
    clock = Clock()
    o_s = orders(clock)
    o = o_s.start("shop.example.com", "shoes")
    clock.t += 3 * 3600
    assert o_s.current() is o
    assert o_s.open_now() is True
    assert any(a["id"] == o.id for a in o_s.active())
    assert o_s.dialog_ok("tab1", "shop.example.com", "go on?") is True


def test_an_order_still_ends_with_its_task_with_its_payment_and_with_end_order():
    clock = Clock()
    flag = {"alive": True}
    o_s = orders(clock, alive=lambda scope: flag["alive"])
    o_s.start("shop.example.com", "shoes")
    flag["alive"] = False
    assert o_s.current() is None                      # the task is over
    flag["alive"] = True
    o = o_s.start("shop.example.com", "shoes")
    o_s.mark_paid()
    assert o.paid is True
    assert _prepare_step(o_s, 1) == [False]           # after its payment the order covers nothing more
    o_s.end()
    assert o_s.current() is None                      # end_order

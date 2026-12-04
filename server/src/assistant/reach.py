"""Kelo reached an outside service: a public host answered a request with a 2xx, or a model answered. The listeners (the push queue)
hear of it at once. Nothing is stored or counted here."""

from __future__ import annotations

import logging
from collections.abc import Callable

log = logging.getLogger(__name__)
_listeners: list[Callable[[], None]] = []


def on_reached(fn: Callable[[], None]) -> Callable[[], None]:
    """Adds a listener; returns the function that removes it again (each app removes its own at shutdown)."""
    _listeners.append(fn)

    def drop() -> None:
        if fn in _listeners:
            _listeners.remove(fn)
    return drop


def reached() -> None:
    """Calls every listener. A listener that raises is logged; the others still hear it and the caller is never raised on."""
    for fn in list(_listeners):
        try:
            fn()
        except Exception as e:  # noqa: BLE001 - one listener's trouble is its own; the call that reached the service goes on
            # by type only: the text of an error can carry a token or a name, and no traceback is written
            log.warning("reach: a listener failed (%s)", type(e).__name__)

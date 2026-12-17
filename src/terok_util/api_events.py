# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Events a running call reports beside its result.

Library code hands an event to [`emit`][terok_util.api_events.emit] and goes
on.  Whoever runs the call decides where the event ends up:
``<prog> api call --more`` writes each one as a JSON line, and with nobody
listening ``emit`` returns ``False``, so the caller shows the event to
people itself.  A warning is the first kind of event; progress follows as
the library stops printing.

The module is stdlib-only, like [`terok_util.api_errors`][terok_util.api_errors].
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, ClassVar

#: Where the running call wants its events; ``None`` when nobody listens.
_sink: ContextVar[Callable[[Any], None] | None] = ContextVar("terok_util_event_sink", default=None)


@dataclass(frozen=True)
class WarningEvent:
    """Something went wrong without stopping the call.

    Attributes:
        component: The part of the program that noticed, such as ``image``.
        message: What went wrong, for people.
    """

    kind: ClassVar[str] = "warning"

    component: str
    message: str


def emit(event: Any) -> bool:
    """Hand *event* to the running call's listener.

    Returns ``False`` when nobody listens; the caller then reports the
    event the way a person at a shell sees it.
    """
    sink = _sink.get()
    if sink is None:
        return False
    sink(event)
    return True


@contextmanager
def events_to(sink: Callable[[Any], None]) -> Iterator[None]:
    """Send every event emitted in this context to *sink*."""
    token = _sink.set(sink)
    try:
        yield
    finally:
        _sink.reset(token)

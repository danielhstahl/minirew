"""The progress log: one bounded, thread-safe event ring per session.

:class:`~minirew.session.MeasurementSession` is a synchronous loop that calls a progress
hook (``start``/``done``/``failed``/``skipped``, plus the occasional extra field), and the
HTTP layer has to turn that into an SSE stream a browser can watch while the run happens
in a worker thread.  A ring buffer with a monotonic sequence number is the smallest thing
that satisfies all four requirements:

* **ordering** - a publisher holds the lock while it appends, so ``seq`` increases in the
  order the session produced the events and a subscriber replaying from ``seq`` 0 sees
  exactly that order;
* **late subscribers** - a client that connects after the run started (or a stream that
  died and comes back with ``Last-Event-ID``) gets the tail it missed, so a browser
  refresh does not lose the run;
* **terminal state is never missed** - :meth:`ProgressLog.close` wakes every waiter, so a
  stream that subscribed before the last event cannot hang;
* **back-pressure is bounded** - ``capacity`` events, full stop; a client that falls
  behind is told with one ``stream_truncated`` frame to re-read the session resource
  instead of being buffered without limit.

Publishing from a thread and waiting from an ``asyncio`` task (through
``anyio.to_thread``) is the whole concurrency story here, which is why this module uses
plain :class:`threading.Condition` and nothing event-loop-specific.
"""

from __future__ import annotations

import json
import threading
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from ..util import iso_now

#: Event types the API publishes.  Documented in ``docs/api.md`` and asserted by the tests;
#: a client may key on these, so adding one is fine and renaming one is not.
EVENT_TYPES = (
    "session_queued",
    "session_started",
    "job_started",
    "job_done",
    "job_failed",
    "job_skipped",
    "progress",
    "plan_started",
    "plan_done",
    "session_completed",
    "session_completed_with_errors",
    "session_failed",
    "session_cancelled",
    "stream_truncated",
)
#: Events after which the stream is finished (the SSE endpoint stops iterating).
TERMINAL_EVENT_TYPES = (
    "session_completed",
    "session_completed_with_errors",
    "session_failed",
    "session_cancelled",
    "stream_truncated",
)


@dataclass(frozen=True)
class ProgressEvent:
    """One published event: a sequence number, a type and whatever the session said."""

    seq: int
    type: str
    ts: str
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def terminal(self) -> bool:
        return self.type in TERMINAL_EVENT_TYPES

    def to_dict(self) -> dict[str, Any]:
        return {"seq": self.seq, "type": self.type, "ts": self.ts, **self.data}

    def json(self) -> str:
        return json.dumps(self.to_dict(), default=str, separators=(",", ":"))

    def sse(self) -> str:
        """The ``text/event-stream`` frame for this event.

        ``id:`` is what a reconnecting ``EventSource`` sends back as ``Last-Event-ID``, so
        a dropped connection resumes instead of replaying (or losing) the run.
        """
        return f"id: {self.seq}\nevent: {self.type}\ndata: {self.json()}\n\n"


@dataclass(frozen=True)
class EventSlice:
    """What one :meth:`ProgressLog.wait` call returned."""

    events: tuple[ProgressEvent, ...] = ()
    #: Highest sequence number now in the log (the resume point for the next call).
    last_seq: int = 0
    #: The log is closed: no more events will ever arrive.
    closed: bool = False
    #: Nothing arrived before the timeout (the caller emits a keepalive).
    timed_out: bool = False
    #: Events between the caller's ``seq`` and the buffer start were evicted.
    truncated: bool = False

    @property
    def seq(self) -> int:
        """Resume point: the last event in this slice, or the caller's if it was empty."""
        return self.events[-1].seq if self.events else self.last_seq


class ProgressLog:
    """Bounded event ring with a blocking ``wait`` (see the module docstring)."""

    def __init__(self, capacity: int = 512) -> None:
        self.capacity = max(1, int(capacity))
        self._events: deque[ProgressEvent] = deque(maxlen=self.capacity)
        self._cond = threading.Condition()
        self._seq = 0
        self._closed = False

    # -- publish ------------------------------------------------------------

    def publish(self, event_type: str, **fields: Any) -> ProgressEvent:
        """Append an event and wake every waiter.  Safe from any thread."""
        with self._cond:
            self._seq += 1
            event = ProgressEvent(
                seq=self._seq, type=str(event_type), ts=iso_now(), data=dict(fields)
            )
            self._events.append(event)
            self._cond.notify_all()
            return event

    def close(self) -> None:
        """Mark the log finished (idempotent) and wake every waiter."""
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    # -- subscribe ----------------------------------------------------------

    @property
    def closed(self) -> bool:
        with self._cond:
            return self._closed

    @property
    def last_seq(self) -> int:
        with self._cond:
            return self._seq

    def events(self, after: int = 0) -> list[ProgressEvent]:
        """Buffered events with ``seq > after`` (no waiting; used by tests and replay)."""
        with self._cond:
            return [event for event in self._events if event.seq > int(after)]

    def wait(self, after: int = 0, timeout: float = 1.0) -> EventSlice:
        """Block until something after ``after`` arrives, the log closes, or ``timeout``.

        Called from a worker thread (``anyio.to_thread.run_sync``) by the SSE endpoint, so
        the event loop is never blocked and the thread is released between waits.
        """
        after = max(0, int(after))
        with self._cond:
            ready = self._cond.wait_for(
                lambda: self._closed or any(e.seq > after for e in self._events),
                timeout=max(0.0, float(timeout)),
            )
            events = [event for event in self._events if event.seq > after]
            truncated = bool(after < self._seq - len(self._events))
            return EventSlice(
                events=tuple(events),
                last_seq=self._seq,
                closed=self._closed,
                timed_out=not ready,
                truncated=truncated,
            )

    def __len__(self) -> int:
        with self._cond:
            return len(self._events)

    def __iter__(self) -> Iterator[ProgressEvent]:
        return iter(self.events())


__all__ = [
    "EVENT_TYPES",
    "TERMINAL_EVENT_TYPES",
    "EventSlice",
    "ProgressEvent",
    "ProgressLog",
]

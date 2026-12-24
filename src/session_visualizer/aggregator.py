"""Background aggregator: drains the sink, maintains cumulative state.

The aggregator runs on its own daemon thread. It is fully decoupled from
the experiment thread via the bounded queue in :class:`NonBlockingEventSink`.
Snapshots are copy-on-read immutable dataclasses so consumers (SSE handler,
plotting code, REST endpoint) can read without coordinating with the
aggregator.

Event handling is duck-typed: the aggregator tolerates both
``experiment_core`` dataclass instances and plain dict events (e.g. parsed
JSONL lines from ``session-recorder``). This keeps the module importable
without a hard dependency on ``experiment-core``.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .fitting import FitResult, FitThrottle
from .sections import PhaseCounts, SectionTracker
from .sink import NonBlockingEventSink, SinkStats


@dataclass(frozen=True)
class Snapshot:
    """Immutable view of the current cumulative state.

    ``response_times`` and ``reinforcement_times`` cover the whole record,
    including phases without a schedule such as habituation. The
    ``schedule_*`` fields cover the latest stretch in which a schedule was
    in effect, from the change to ``RUNNING`` to the change to ``FINISHED``
    or ``IDLE``; ``fits`` are computed from them. All times are as recorded.

    - Without any ``state_change`` in the record, the ``schedule_*`` fields
      cover the whole record. If a phase has been entered they stay empty
      until the first ``state_change``.
    - ``schedule_start_time`` is ``None`` when the start was not seen.
    - ``phase`` is the label of the open phase, ``None`` outside phases.
    """

    wall_clock: float
    last_event_time: float | None
    response_times: tuple[float, ...]
    reinforcement_times: tuple[float, ...]
    state: str
    sink_stats: SinkStats
    fits: dict[str, FitResult] | None = None
    schedule_response_times: tuple[float, ...] = ()
    schedule_reinforcement_times: tuple[float, ...] = ()
    schedule_start_time: float | None = None
    phase: str | None = None
    phases: tuple[PhaseCounts, ...] = ()


@dataclass
class _MutableState:
    response_times: list[float] = field(default_factory=list)
    reinforcement_times: list[float] = field(default_factory=list)
    state: str = "IDLE"
    last_event_time: float | None = None
    sections: SectionTracker = field(default_factory=SectionTracker)


def _event_type(event: Any) -> str | None:
    """Return a canonical event-type string for either dataclass or dict."""
    cls_name = type(event).__name__
    if cls_name == "ResponseEvent":
        return "response"
    if cls_name == "ReinforcerStartEvent":
        return "reinforcer_start"
    if cls_name == "ReinforcerEndEvent":
        return "reinforcer_end"
    if cls_name == "StateChangeEvent":
        return "state_change"
    if isinstance(event, dict):
        t = event.get("type")
        return str(t) if t is not None else None
    return None


def _event_attr(event: Any, name: str) -> Any:
    if isinstance(event, dict):
        return event.get(name)
    return getattr(event, name, None)


def _state_name(state: Any) -> str | None:
    name = getattr(state, "name", state)
    return name if isinstance(name, str) else None


class LiveAggregator:
    """Drain a :class:`NonBlockingEventSink` into an incremental snapshot.

    Parameters
    ----------
    sink:
        The sink to drain. Typically shared with a running ``Session``.
    poll_interval:
        Sleep interval for the drain thread when the queue is empty.
        Short enough to feel live; long enough to keep CPU cost negligible.
    batch_limit:
        Maximum events processed per wake-up. Caps latency spikes when the
        sink has accumulated a burst.
    """

    def __init__(
        self,
        sink: NonBlockingEventSink,
        poll_interval: float = 0.05,
        batch_limit: int = 1024,
        fit_throttle: FitThrottle | None = None,
    ) -> None:
        self._sink = sink
        self._poll_interval = poll_interval
        self._batch_limit = batch_limit
        self._fit_throttle = fit_throttle
        self._state = _MutableState()
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    # Lifecycle ----------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="session-visualizer-aggregator",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 1.0) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    # Drain loop ---------------------------------------------------------
    def _run(self) -> None:
        while not self._stop_event.is_set():
            events = self._sink.drain(limit=self._batch_limit)
            if events:
                self._ingest(events)
            else:
                time.sleep(self._poll_interval)
        # Final drain so tail events reach consumers after stop().
        tail = self._sink.drain()
        if tail:
            self._ingest(tail)

    def _ingest(self, events: list[Any]) -> None:
        with self._lock:
            st = self._state
            for event in events:
                etype = _event_type(event)
                ts = _event_attr(event, "timestamp")
                t = float(ts) if isinstance(ts, (int, float)) else None
                if t is not None:
                    st.last_event_time = t
                if etype == "state_change":
                    before = _event_attr(event, "from") or _event_attr(event, "from_state")
                    after = _event_attr(event, "to") or _event_attr(event, "to_state")
                    after_name = _state_name(after)
                    if after_name is not None:
                        st.state = after_name
                        st.sections.state_change(t, _state_name(before), after_name)
                elif t is None:
                    continue
                elif etype == "response":
                    st.response_times.append(t)
                    st.sections.response(t)
                elif etype == "reinforcer_start":
                    st.reinforcement_times.append(t)
                    st.sections.reinforcer(t)
                elif etype == "phase_enter":
                    st.sections.phase_enter(t, str(_event_attr(event, "label")))
                elif etype == "phase_exit":
                    st.sections.phase_exit(
                        t, str(_event_attr(event, "label")), _event_attr(event, "ended_by")
                    )

    # Read-side ----------------------------------------------------------
    def snapshot(self) -> Snapshot:
        """Copy-on-read: safe to call from any thread at any time."""
        with self._lock:
            st = self._state
            responses = tuple(st.response_times)
            reinforcers = tuple(st.reinforcement_times)
            state = st.state
            last_event_time = st.last_event_time
            schedule_responses = st.sections.responses
            schedule_reinforcers = st.sections.reinforcers
            schedule_start_time = st.sections.start_time
            phase = st.sections.phase
            phases = st.sections.phases
        fits = (
            self._fit_throttle.get(schedule_responses, schedule_reinforcers)
            if self._fit_throttle
            else None
        )
        return Snapshot(
            wall_clock=time.time(),
            last_event_time=last_event_time,
            response_times=responses,
            reinforcement_times=reinforcers,
            state=state,
            sink_stats=self._sink.stats(),
            fits=fits,
            schedule_response_times=schedule_responses,
            schedule_reinforcement_times=schedule_reinforcers,
            schedule_start_time=schedule_start_time,
            phase=phase,
            phases=phases,
        )

    # Context manager ---------------------------------------------------
    def __enter__(self) -> LiveAggregator:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()

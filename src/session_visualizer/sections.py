"""Tell the session apart from the phases around it while events arrive.

A record may hold more than the session proper: a habituation period
before it, a post-session period after it. Responses in those periods are
ordinary ``response`` events, so counting every response mixes them with
the responses made under the schedule.

The rules are those of ``session_recorder``'s ``schedule_sections`` and
``phase_sections``, applied one event at a time:

- A schedule is in effect from a change to ``RUNNING`` to the next change
  to ``FINISHED`` or ``IDLE``. ``REINFORCING`` and ``PAUSED`` lie inside.
- A ``phase_exit`` closes the most recent open ``phase_enter`` of the same
  label. Phases may overlap; an event belongs to every open phase.
- Events belong where they stand in the order of the record. Their times do
  not decide, because at a boundary several events carry the same time.

A live view differs from a finished log in two ways:

- It may join a session that is already running, or lose events. A state
  change that shows a schedule already in effect therefore opens a section
  whose start time is unknown.
- Until the first state change it cannot know whether the record will have
  any. Events are taken as the session's, unless a phase has been entered:
  a record with phases is then taken to be waiting for its session.
"""

from __future__ import annotations

from dataclasses import dataclass, field

_RUNNING = "RUNNING"
_STOPS = frozenset({"FINISHED", "IDLE"})
_DELIVERY_OR_PAUSE = frozenset({"REINFORCING", "PAUSED"})
_IN_EFFECT = _DELIVERY_OR_PAUSE | {_RUNNING}


@dataclass(frozen=True)
class PhaseCounts:
    """One phase of the record and how much was recorded in it.

    ``end_time`` and ``ended_by`` are ``None`` while the phase is open.
    ``ended_by`` is also ``None`` if the record does not say what ended it.
    """

    label: str
    start_time: float
    end_time: float | None
    ended_by: str | None
    responses: int
    reinforcers: int


@dataclass
class _Phase:
    label: str
    start_time: float
    end_time: float | None = None
    ended_by: str | None = None
    responses: int = 0
    reinforcers: int = 0


@dataclass
class SectionTracker:
    """The latest schedule section and every phase, updated event by event."""

    _responses: list[float] = field(default_factory=list)
    _reinforcers: list[float] = field(default_factory=list)
    _start_time: float | None = None
    _in_effect: bool = False
    _state_recorded: bool = False
    _phases: list[_Phase] = field(default_factory=list)

    # Events -------------------------------------------------------------
    def response(self, timestamp: float) -> None:
        if self._collecting:
            self._responses.append(timestamp)
        for phase in self._open_phases():
            phase.responses += 1

    def reinforcer(self, timestamp: float) -> None:
        if self._collecting:
            self._reinforcers.append(timestamp)
        for phase in self._open_phases():
            phase.reinforcers += 1

    def state_change(self, timestamp: float | None, before: str | None, after: str | None) -> None:
        first = not self._state_recorded
        self._state_recorded = True
        if not self._in_effect:
            if self._was_in_effect(first, before, after):
                self._in_effect = True
                self._start_time = None
                if not first:
                    self._clear()
            elif after == _RUNNING:
                self._in_effect = True
                self._start_time = timestamp
                self._clear()
            elif first:
                self._clear()
        if after in _STOPS:
            self._in_effect = False

    def phase_enter(self, timestamp: float, label: str) -> None:
        self._phases.append(_Phase(label, timestamp))

    def phase_exit(self, timestamp: float, label: str, ended_by: str | None) -> None:
        for phase in reversed(self._phases):
            if phase.label == label and phase.end_time is None:
                phase.end_time = timestamp
                phase.ended_by = ended_by
                return

    # Read-side ----------------------------------------------------------
    @property
    def responses(self) -> tuple[float, ...]:
        return () if self._awaiting_session else tuple(self._responses)

    @property
    def reinforcers(self) -> tuple[float, ...]:
        return () if self._awaiting_session else tuple(self._reinforcers)

    @property
    def start_time(self) -> float | None:
        return self._start_time

    @property
    def phase(self) -> str | None:
        """Label of the open phase, the latest entered if several are open."""
        for phase in reversed(self._phases):
            if phase.end_time is None:
                return phase.label
        return None

    @property
    def phases(self) -> tuple[PhaseCounts, ...]:
        return tuple(
            PhaseCounts(p.label, p.start_time, p.end_time, p.ended_by, p.responses, p.reinforcers)
            for p in self._phases
        )

    # Internal -----------------------------------------------------------
    @property
    def _collecting(self) -> bool:
        return self._in_effect or not self._state_recorded

    @property
    def _awaiting_session(self) -> bool:
        return not self._state_recorded and bool(self._phases)

    @staticmethod
    def _was_in_effect(first: bool, before: str | None, after: str | None) -> bool:
        """Whether a change shows that its schedule had started unseen."""
        if before is None:
            return after in _DELIVERY_OR_PAUSE or (first and after == "FINISHED")
        return before in _IN_EFFECT

    def _clear(self) -> None:
        self._responses = []
        self._reinforcers = []

    def _open_phases(self) -> list[_Phase]:
        return [phase for phase in self._phases if phase.end_time is None]


__all__ = ["PhaseCounts", "SectionTracker"]

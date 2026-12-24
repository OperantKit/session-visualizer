"""Opportunistic model fitting over live snapshots.

The goal of this module is to let a live dashboard surface model-based
summaries (bout decomposition, hyperbolic discount fits, single-
alternative matching, demand curves, ...) without ever holding up the
experiment. Two mechanisms enforce that:

- **Lazy import.** ``session-analyzer`` is an optional dependency. If it
  is not installed, :func:`compute_fits` returns ``None`` and no work is
  attempted.
- **Wall-clock throttle.** Fits are expensive relative to the 1-2 Hz
  dashboard tick rate. :class:`FitThrottle` caches the last result and
  re-runs only after ``min_interval`` has elapsed *and* the data has
  changed enough to justify a refit.

Fit quality is not a correctness guarantee of this module — we merely
forward inputs to ``session-analyzer`` and report whatever it produces
(including fit failures). The convention is that any exception inside
the fit function produces a ``None`` entry in the returned dict rather
than propagating to the server loop.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

logger = logging.getLogger(__name__)

# analyze_bouts returns None for fewer inter-response times.
_MIN_BOUT_IRTS = 10


@dataclass(frozen=True)
class FitResult:
    """A single fit result. ``error`` is populated iff the fit raised."""

    name: str
    value: Any | None
    error: str | None


def _try_fit(name: str, fn: Any, *args: Any, **kwargs: Any) -> FitResult:
    try:
        return FitResult(name=name, value=fn(*args, **kwargs), error=None)
    except Exception as exc:  # noqa: BLE001 — we deliberately catch everything
        logger.debug("fit %s failed: %s", name, exc)
        return FitResult(name=name, value=None, error=f"{type(exc).__name__}: {exc}")


def compute_fits(
    response_times: Sequence[float],
    reinforcement_times: Sequence[float],
) -> dict[str, FitResult] | None:
    """Run the subset of session-analyzer fits that need only a single
    session's response/reinforcement time stream.

    Pass the times of one session only. Responses from a habituation
    period, or from another session, would enter the first ratio and the
    inter-response times.

    Currently emits:

    - ``bouts``: bout decomposition of the inter-response times
      (>= 11 responses, that is >= 10 inter-response times).
    - ``latency``: descriptives of the latency from each reinforcer onset
      to the next response.
    - ``pr_classification``: Hodos / linear / unknown PR schedule
      classification (>= 1 reinforcer; full classification requires
      >= 3).
    - ``irt_breakpoint``: live IRT-within-current-step break-point
      indicator with ``active`` / ``approaching`` / ``reached`` /
      ``insufficient_data`` status (>= 2 responses since the last
      reinforcer, or in total when no reinforcers have been delivered).

    Returns ``None`` if ``session-analyzer`` is not importable. This lets
    callers render a degraded dashboard ("fits unavailable") without
    branching on import errors.
    """
    try:
        from session_analyzer.analytics import (
            analyze_bouts,
            analyze_latencies,
            classify_pr_schedule,
            compute_latencies,
            estimate_irt_breakpoint,
            extract_step_ratios,
        )
    except ImportError:
        return None

    response_list = list(response_times)
    reinforcement_list = list(reinforcement_times)

    out: dict[str, FitResult] = {}
    irts = [later - earlier for earlier, later in pairwise(response_list)]
    if len(irts) >= _MIN_BOUT_IRTS:
        out["bouts"] = _try_fit("bouts", analyze_bouts, irts)
    if response_list and reinforcement_list:
        out["latency"] = _try_fit(
            "latency",
            lambda: analyze_latencies(compute_latencies(reinforcement_list, response_list)),
        )
    if reinforcement_list:
        ratios = extract_step_ratios(response_list, reinforcement_list)
        pr_classification = _try_fit(
            "pr_classification", classify_pr_schedule, ratios
        )
        out["pr_classification"] = pr_classification

        # Surface the IRT-based break-point only when we have at least a
        # tentative current-step requirement (from the classification);
        # otherwise the indicator is harder to interpret on a dashboard.
        current_req = 0
        last_completed = 0
        if pr_classification.value is not None:
            current_req = getattr(pr_classification.value, "current_requirement", 0)
            last_completed = getattr(pr_classification.value, "last_completed_ratio", 0)
        out["irt_breakpoint"] = _try_fit(
            "irt_breakpoint",
            estimate_irt_breakpoint,
            response_list,
            reinforcement_list,
            last_completed_ratio=last_completed,
            current_requirement=current_req,
        )
    elif len(response_list) >= 2:
        # No reinforcement yet — still report IRT break-point on the
        # bare response stream so the dashboard surfaces "approaching"
        # behaviour during the very first ratio.
        out["irt_breakpoint"] = _try_fit(
            "irt_breakpoint",
            estimate_irt_breakpoint,
            response_list,
            reinforcement_list,
        )
    return out


class FitThrottle:
    """Cache fit results and re-run only when the data or clock warrants it.

    Invariants:

    - ``get()`` never blocks.
    - A background fit never starves because the caller always releases
      the lock before calling :func:`compute_fits`.
    - When ``compute_fits`` is slow, concurrent ``get()`` calls return the
      stale cached value rather than piling up queued fits.
    """

    def __init__(self, min_interval: float = 1.0) -> None:
        self._min_interval = min_interval
        self._lock = threading.Lock()
        self._last_run: float = 0.0
        self._last_inputs: tuple[int, int, float | None] = (-1, -1, None)
        self._cached: dict[str, FitResult] | None = None
        self._in_flight = False

    def get(
        self,
        response_times: Sequence[float],
        reinforcement_times: Sequence[float],
    ) -> dict[str, FitResult] | None:
        now = time.monotonic()
        # The first time tells a new session from the last one when both
        # happen to have the same counts.
        key = (
            len(response_times),
            len(reinforcement_times),
            response_times[0] if response_times else None,
        )
        with self._lock:
            fresh = now - self._last_run < self._min_interval
            unchanged = key == self._last_inputs
            if self._in_flight or fresh or unchanged:
                return self._cached
            self._in_flight = True

        try:
            result = compute_fits(response_times, reinforcement_times)
        finally:
            with self._lock:
                self._cached = result
                self._last_run = time.monotonic()
                self._last_inputs = key
                self._in_flight = False
        return result

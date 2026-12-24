"""The live view counts the session apart from habituation and other phases.

The main log here has habituation (12 responses), an FR 5 session
(25 responses, 5 reinforcers, 60 to 111 s), and a post-session phase
(2 responses).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from session_analyzer.analytics import extract_step_ratios

from session_visualizer import cli
from session_visualizer.aggregator import LiveAggregator, Snapshot
from session_visualizer.fitting import FitThrottle, compute_fits
from session_visualizer.sink import NonBlockingEventSink

Record = dict[str, Any]


def _response(t: float) -> Record:
    return {"type": "response", "timestamp": t}


def _reinforcer(t: float) -> Record:
    return {"type": "reinforcer_start", "timestamp": t}


def _state(t: float, before: str, after: str) -> Record:
    return {"type": "state_change", "timestamp": t, "from": before, "to": after}


def _enter(t: float, label: str) -> Record:
    return {"type": "phase_enter", "timestamp": t, "label": label}


def _exit(t: float, label: str, ended_by: str | None = None) -> Record:
    return {"type": "phase_exit", "timestamp": t, "label": label, "ended_by": ended_by}


def _fr5(start: float) -> list[Record]:
    """FR 5, five reinforcers of 1 s, one response every 2 s; lasts 51 s."""
    records = [_state(start, "IDLE", "RUNNING")]
    for i in range(1, 26):
        t = start + 2.0 * i
        records.append(_response(t))
        if i % 5 == 0:
            records += [
                _state(t, "RUNNING", "REINFORCING"),
                _reinforcer(t),
                {"type": "reinforcer_end", "timestamp": t + 1.0},
                _state(t + 1.0, "REINFORCING", "RUNNING"),
            ]
    records.append(_state(start + 51.0, "RUNNING", "FINISHED"))
    return records


HABITUATION = [
    _enter(0.0, "habituation"),
    *[_response(2.5 + 5.0 * i) for i in range(12)],
    _exit(60.0, "habituation", "experimenter"),
]
TRAINING = [_enter(60.0, "training"), *_fr5(60.0), _exit(111.0, "training", "reinforcers")]
POST = [_enter(111.0, "post"), _response(121.0), _response(141.0), _exit(170.0, "post", "time")]
LOG = [*HABITUATION, *TRAINING, *POST]


def _aggregate(records: list[Any], **kwargs: Any) -> LiveAggregator:
    """An aggregator that has taken in ``records`` and stopped."""
    sink = NonBlockingEventSink(maxsize=1024)
    aggregator = LiveAggregator(sink, **kwargs)
    aggregator.start()
    for record in records:
        sink.emit(record)
    aggregator.stop(timeout=5.0)
    return aggregator


def _snapshot(records: list[Any]) -> Snapshot:
    return _aggregate(records).snapshot()


# Snapshot -----------------------------------------------------------------


def test_session_is_counted_apart_from_the_phases_around_it() -> None:
    snap = _snapshot(LOG)
    assert len(snap.schedule_response_times) == 25
    assert snap.schedule_response_times[0] == 62.0
    assert snap.schedule_reinforcement_times == (70.0, 80.0, 90.0, 100.0, 110.0)
    assert snap.schedule_start_time == 60.0
    ratios = extract_step_ratios(
        list(snap.schedule_response_times), list(snap.schedule_reinforcement_times)
    )
    assert ratios == [5, 5, 5, 5, 5]
    # The whole record stays available.
    assert len(snap.response_times) == 39


def test_counts_are_kept_per_phase() -> None:
    phases = _snapshot(LOG).phases
    assert [(p.label, p.responses, p.reinforcers) for p in phases] == [
        ("habituation", 12, 0),
        ("training", 25, 5),
        ("post", 2, 0),
    ]
    assert [(p.start_time, p.end_time, p.ended_by) for p in phases] == [
        (0.0, 60.0, "experimenter"),
        (60.0, 111.0, "reinforcers"),
        (111.0, 170.0, "time"),
    ]


def test_current_phase_follows_the_record() -> None:
    assert _snapshot([]).phase is None
    assert _snapshot(LOG[:5]).phase == "habituation"
    assert _snapshot([*HABITUATION, *TRAINING[:4]]).phase == "training"
    assert _snapshot(LOG).phase is None


def test_exit_closes_the_most_recent_phase_of_its_label() -> None:
    snap = _snapshot(
        [
            _enter(0.0, "a"),
            _enter(1.0, "b"),
            _enter(2.0, "a"),
            _response(3.0),
            _exit(4.0, "a"),
            _response(5.0),
            _exit(6.0, "nothing"),
        ]
    )
    assert [(p.label, p.end_time, p.responses) for p in snap.phases] == [
        ("a", None, 2),
        ("b", None, 2),
        ("a", 4.0, 1),
    ]
    assert snap.phase == "b"


def test_habituation_is_not_shown_as_the_session_before_it_starts() -> None:
    snap = _snapshot(HABITUATION)
    assert snap.schedule_response_times == ()
    assert len(snap.response_times) == 12


def test_record_without_state_changes_or_phases_counts_whole() -> None:
    snap = _snapshot([_response(1.0), _reinforcer(1.0), _response(2.0)])
    assert snap.schedule_response_times == (1.0, 2.0)
    assert snap.schedule_reinforcement_times == (1.0,)
    assert snap.schedule_start_time is None


def test_responses_before_an_undeclared_start_are_left_out() -> None:
    snap = _snapshot([_response(1.0), _state(5.0, "IDLE", "RUNNING"), _response(6.0)])
    assert snap.schedule_response_times == (6.0,)
    assert snap.schedule_start_time == 5.0


def test_second_run_of_a_schedule_replaces_the_first() -> None:
    snap = _snapshot([*_fr5(0.0), _response(55.0), *_fr5(100.0)[:4]])
    assert snap.schedule_response_times == (102.0, 104.0, 106.0)
    assert snap.schedule_reinforcement_times == ()
    assert snap.schedule_start_time == 100.0


def test_pause_does_not_end_the_section() -> None:
    snap = _snapshot(
        [
            _state(0.0, "IDLE", "RUNNING"),
            _response(1.0),
            _state(2.0, "RUNNING", "PAUSED"),
            _state(3.0, "PAUSED", "RUNNING"),
            _response(4.0),
        ]
    )
    assert snap.schedule_response_times == (1.0, 4.0)
    assert snap.schedule_start_time == 0.0


def test_return_to_idle_ends_the_section() -> None:
    snap = _snapshot([*_fr5(0.0)[:4], _state(9.0, "RUNNING", "IDLE"), _response(10.0)])
    assert snap.schedule_response_times == (2.0, 4.0, 6.0)


def test_record_whose_schedule_never_ran_has_no_section() -> None:
    snap = _snapshot([_response(1.0), _state(2.0, "IDLE", "FINISHED")])
    assert snap.schedule_response_times == ()
    assert snap.response_times == (1.0,)


def test_view_that_joins_a_running_session_keeps_what_it_saw() -> None:
    """``tail --from-end`` never sees the change to RUNNING."""
    joined = _fr5(0.0)[3:]  # from the third response on
    snap = _snapshot(joined)
    assert len(snap.schedule_response_times) == 23
    assert len(snap.schedule_reinforcement_times) == 5
    assert snap.schedule_start_time is None


def test_state_changes_without_from_are_accepted() -> None:
    """JSONL producers need to give only ``to``."""
    finished_only = [_response(1.0), {"type": "state_change", "timestamp": 2.0, "to": "FINISHED"}]
    assert _snapshot(finished_only).schedule_response_times == (1.0,)

    records = [{k: v for k, v in r.items() if k != "from"} for r in LOG]
    assert len(_snapshot(records).schedule_response_times) == 25


def test_sink_takes_phase_boundaries_from_a_session_in_the_same_process() -> None:
    """Runners hand phase boundaries to ``write_phase_enter`` / ``write_phase_exit``."""
    sink = NonBlockingEventSink(maxsize=2)
    aggregator = LiveAggregator(sink)
    sink.write_phase_enter(timestamp=0.0, label="habituation", context={"location": "A"})
    sink.write_phase_exit(timestamp=9.0, label="habituation", ended_by="time")
    sink.write_phase_enter(timestamp=9.0, label="training")  # full: dropped, never blocks
    assert sink.stats().dropped == 1
    with aggregator:
        pass
    (phase,) = aggregator.snapshot().phases
    assert (phase.label, phase.end_time, phase.ended_by) == ("habituation", 9.0, "time")


# Fits ---------------------------------------------------------------------


def test_fits_use_the_session_only() -> None:
    fits = _aggregate(LOG, fit_throttle=FitThrottle(min_interval=0.0)).snapshot().fits
    assert fits is not None
    assert {name: fit.error for name, fit in fits.items()} == dict.fromkeys(fits)
    assert fits["latency"].value.n == 4
    assert fits["latency"].value.mean == pytest.approx(2.0)
    assert fits["bouts"].value.n_irts == 24
    assert fits["pr_classification"].value.last_completed_ratio == 5


def test_latency_is_reinforcer_onset_to_next_response() -> None:
    fits = compute_fits([1.0, 2.0, 5.0, 6.0, 7.0], [2.0, 6.0])
    assert fits is not None
    assert fits["latency"].error is None
    assert fits["latency"].value.n == 2
    assert fits["latency"].value.mean == pytest.approx(2.0)  # 3 s and 1 s


def test_bouts_are_fitted_to_interresponse_times() -> None:
    times = [100.0 + 2.0 * i for i in range(11)]
    fits = compute_fits(times, [])
    assert fits is not None
    assert fits["bouts"].value.n_irts == 10
    assert fits["bouts"].value.within_bout_irt_sec == pytest.approx(2.0)
    fewer = compute_fits(times[:10], [])
    assert fewer is not None
    assert "bouts" not in fewer  # nine interresponse times are too few


def test_new_section_with_the_same_counts_is_refitted() -> None:
    throttle = FitThrottle(min_interval=0.0)
    first = throttle.get([1.0, 2.0, 3.0], [])
    second = throttle.get([11.0, 15.0, 19.0], [])
    assert second is not first


# HTTP and command line ----------------------------------------------------


def test_figures_draw_the_session_from_its_start(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from session_visualizer import server

    drawn: list[tuple[list[float], list[float]]] = []

    def fake(*, response_times: Any, reinforcement_times: Any, output: Any, **_: Any) -> None:
        drawn.append((list(response_times), list(reinforcement_times)))
        output.write(b"figure")

    for name in (
        "render_cumulative_record",
        "render_irt_coded_cumulative_record",
        "render_response_rate_timeline",
    ):
        monkeypatch.setattr(server, name, fake)

    client = TestClient(server.build_app(_aggregate(LOG)))
    figures = {
        "/figure/cumulative-record": {},
        "/figure/irt-coded-cumulative-record": {"irt_threshold_sec": 3},
        "/figure/response-rate": {"window_sec": 10, "step_sec": 5},
    }
    for path, params in figures.items():
        drawn.clear()
        assert client.get(path, params=params).status_code == 200
        assert client.get(path, params={**params, "section": "all"}).status_code == 200
        (session, whole) = drawn
        assert len(session[0]) == 25
        assert (session[0][0], session[0][-1]) == (2.0, 50.0)
        assert session[1] == [10.0, 20.0, 30.0, 40.0, 50.0]
        assert len(whole[0]) == 39
        assert whole[0][0] == 2.5
        assert client.get(path, params={**params, "section": "x"}).status_code == 400

    # Nothing has been recorded under the schedule yet.
    client = TestClient(server.build_app(_aggregate(HABITUATION)))
    assert client.get("/figure/cumulative-record").status_code == 204
    assert client.get("/figure/cumulative-record", params={"section": "all"}).status_code == 200


def test_snapshot_endpoint_reports_phases_and_fits() -> None:
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from session_visualizer.server import build_app

    aggregator = _aggregate(LOG[:-1], fit_throttle=FitThrottle(min_interval=0.0))
    body = TestClient(build_app(aggregator)).get("/snapshot").json()
    assert body["phase"] == "post"
    assert len(body["schedule_response_times"]) == 25
    assert len(body["schedule_reinforcement_times"]) == 5
    assert body["schedule_start_time"] == 60.0
    assert body["phases"][0] == {
        "label": "habituation",
        "start_time": 0.0,
        "end_time": 60.0,
        "ended_by": "experimenter",
        "responses": 12,
        "reinforcers": 0,
    }
    assert body["fits"]["latency"]["value"]["n"] == 4


def test_replay_prints_the_counts_of_the_session(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "events.jsonl"
    log.write_text("".join(json.dumps(r) + "\n" for r in LOG), encoding="utf-8")
    assert cli.main(["replay", str(log), "--speed", "100000"]) == 0
    assert "responses=25 reinforcers=5 state=FINISHED" in capsys.readouterr().out

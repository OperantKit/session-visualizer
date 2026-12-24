# session-visualizer

:jp: [日本語版 README](README.ja.md)

session-visualizer lets you watch an operant session while it runs: the cumulative record, reinforcer marks, the session state, and optional light model fits, served over HTTP to a browser, a notebook, or [operantkit-frontend](https://github.com/OperantKit/operantkit-frontend). It is for people who run sessions with [OperantKit](https://github.com/OperantKit) and want a live view without risking the session's timing. It attaches to a session in the same Python process, or follows the log file that another process or machine is writing.

- **The session never waits for the display.** Events go into a bounded queue; if the viewer falls behind, events are dropped from the view and counted, never delayed.
- **Same view for local and remote sessions.** Attach to a session in your own program, or follow an OKL or JSONL log file as it grows.
- **A documented HTTP interface.** Snapshots, a live stream, and cumulative-record figures; see the [HTTP API reference](docs/en/http-api.md).

The view is not a record: use [session-recorder](https://github.com/OperantKit/session-recorder) for the durable log and [session-analyzer](https://github.com/OperantKit/session-analyzer) for final analyses. Notes for AI coding agents are in [AGENTS.md](AGENTS.md).

## Installation


Python 3.11 or newer. session-visualizer is not on PyPI yet; install it from GitHub. pip takes the OperantKit packages it needs from PyPI. `fastapi`, `sse-starlette`, and `uvicorn` are needed only for the HTTP server; session-runner only for the example below.

```bash
pip install git+https://github.com/OperantKit/session-visualizer
pip install operantkit-session-runner fastapi sse-starlette uvicorn
```

pip resolves the dependencies between them, and `pip check` reports nothing.

## Example

Run a short FR 3 session, record it to an OKL file, and watch it at the same time:

```python
from contingency import ScheduleBuilder
from experiment_core import ReinforcementCountExit
from session_recorder import OklSink
from session_runner import SessionConfig, SessionRunner, tee
from session_visualizer import LiveAggregator, NonBlockingEventSink

sink = NonBlockingEventSink(maxsize=4096)  # emit() never waits; drops and counts when full
aggregator = LiveAggregator(sink)
aggregator.start()  # background thread builds the snapshot

log = OklSink("fr3.txt")
log.write_header(session_name="fr3", clock_type="VirtualClock", session_start=0.0)
runner = SessionRunner(
    SessionConfig(name="fr3", schedule=ScheduleBuilder.fr(3), exit_condition=ReinforcementCountExit(count=3)),
    sink=tee(log, sink),  # record and watch at once
)
runner.start(start_time=0.0)
t = 0.0
while not runner.is_finished:
    t += 1.0
    if runner.is_reinforcing:
        runner.end_reinforcement(t)
    else:
        runner.handle_response(t)

aggregator.stop()  # final drain
snapshot = aggregator.snapshot()
print(snapshot.state, len(snapshot.response_times), snapshot.reinforcement_times)
# FINISHED 9 (3.0, 7.0, 11.0)
print(snapshot.sink_stats)
# SinkStats(emitted=23, enqueued=23, dropped=0)
```

`snapshot.response_times` and `snapshot.reinforcement_times` hold the times for a cumulative record; `sink_stats.dropped` tells you whether the viewer fell behind. To see the same session in a browser, serve the log file:

```bash
session-visualizer tail fr3.txt --port 8765
```

`http://127.0.0.1:8765/snapshot` then returns the same counts (9 responses, 3 reinforcers, state `FINISHED`), and `http://127.0.0.1:8765/figure/cumulative-record` returns the cumulative record as a PNG.

## Usage

### Following a log file

When the session runs in another process or on another machine, follow the log it writes. The HTTP interface is the same as for a session in your own process.

```bash
session-visualizer tail session.txt                    # OKL log written by session-recorder
session-visualizer tail events.jsonl --format jsonl    # plain JSONL from your own program
session-visualizer tail session.txt --from-end         # skip events written before the viewer started
```

Installing `watchdog` (`pip install watchdog`) lets the tail react to file changes instead of polling, which lowers the delay. From Python, `LogTailSource` does the same with `OKLTailReader` (default) or `JSONLTailReader`.

### Attaching to a session in the same process

```python
from contingency import ScheduleBuilder
from experiment_core import Session
from session_visualizer import LiveAggregator, NonBlockingEventSink, SessionEventBridge

sink = NonBlockingEventSink(maxsize=4096)
aggregator = LiveAggregator(sink)
aggregator.start()

session = Session(ScheduleBuilder.fr(3))
bridge = SessionEventBridge(session, sinks=[sink])  # add an OklSink here to record as well
session.start(0.0)
bridge.sync()  # call after every session operation
```

With session-runner, pass the sink as `sink=`, as in the example above. To serve it over HTTP, build the app with `session_visualizer.server.build_app(aggregator)` and run it with uvicorn.

### Habituation and other phases

A record may also hold responses made outside the session, for example in a habituation period before it. The view keeps them apart:

| `Snapshot` field | What it covers |
|---|---|
| `schedule_response_times`, `schedule_reinforcement_times`, `schedule_start_time` | The latest stretch in which a schedule was in effect: from the change to `RUNNING` to the change to `FINISHED` or `IDLE` |
| `phase`, `phases` | The label of the phase now open, and the responses and reinforcers counted in each phase so far |
| `response_times`, `reinforcement_times` | The whole record |

The fits, the figures, and the counts printed by `replay` use the schedule fields. For a figure of the whole record, add `section=all` to its URL. During habituation the schedule fields are empty.

Phases come from the `phase_enter` and `phase_exit` lines of a log. A program that runs the session in the same process reports them with `sink.write_phase_enter(timestamp=..., label=...)` and `sink.write_phase_exit(timestamp=..., label=...)`.

### HTTP interface

`/snapshot` (current state as JSON), `/events` (a server-sent-events stream of snapshots), `/figure/cumulative-record`, `/figure/irt-coded-cumulative-record`, `/figure/response-rate`, `/theme.json`, and `POST /suggest` (the analyses worth showing for a [contingency-dsl](https://github.com/OperantKit/contingency-dsl) expression, from session-analyzer's [analysis suggestions](https://github.com/OperantKit/session-analyzer/blob/main/docs/en/suggestions.md)). Parameters and response formats are in the [HTTP API reference](docs/en/http-api.md).

A web page can read the server from a browser if the page itself is served from `http://localhost` or `http://127.0.0.1`, on any port; operantkit-frontend on the same computer needs no setting. For a page served from another computer, name its origin when you start the server:

```bash
session-visualizer tail session.txt --allow-origin http://lab-pc:3000
```

### What runs during the session

| What | When | Where |
|---|---|---|
| Cumulative record, response marks, state | Every update | `LiveAggregator` snapshot |
| Moving-window rate, IRT descriptives, log-log generalized-matching slope | On a periodic tick (for example 10 s or 1 min) | `PeriodicTicker` with light fits (`FitThrottle`, `compute_fits`) |
| Non-linear demand curve, EM bout decomposition, bootstrap confidence intervals | After the session | session-analyzer |

The boundary is CPU cost, not whether a measure can be computed: a generalized-matching slope over a few dozen reinforcers is cheap enough for the periodic tick; a demand-curve fit with bootstrap is not.

### Optional extras

| Extra | Adds | Purpose |
|---|---|---|
| `[fit]` | `numpy`, `scipy` | Light periodic fits |
| `[server]` | `fastapi`, `sse-starlette`, `uvicorn` | HTTP server |
| `[stream]` | `watchdog` | File-change signals for `tail` |
| `[realtime]` | nothing | Installs no packages |
| `[full]` | `[fit]`, `[server]`, `[stream]`, `[realtime]` | Everything above |

### Replaying a JSONL log

`replay` reads a file with one JSON object per line, feeds it to the view at the pace the events were recorded, and prints the final counts. Each line needs a `type` (`response`, `reinforcer_start`, `state_change`, `phase_enter`, or `phase_exit`) and a `timestamp` in session seconds. A `state_change` line also carries the new state in `to` and, if known, the previous one in `from`; a phase line carries its `label`, and `phase_exit` may carry `ended_by`. Other keys are ignored. `tail --format jsonl` counts lines of the same shape.

```
{"type": "response", "timestamp": 1.0, "id": 1, "operandum": null, "device_time": null}
```

No OperantKit package writes this format directly. To get one from the `fr3.txt` of the example above, read the OKL log back with session-recorder:

```python
import json
from session_recorder import iter_records

with open("events.jsonl", "w") as f:
    for rec in iter_records("fr3.txt"):
        f.write(json.dumps({"type": rec.type, "timestamp": rec.timestamp, **rec.args}) + "\n")
```

```bash
session-visualizer replay events.jsonl
# responses=9 reinforcers=3 state=FINISHED dropped=0
```

The counts match the snapshot of the example (9 responses, 3 reinforcers, state `FINISHED`). The replay takes about as long as the session (12 seconds here).

## Limitations

- The live view drops events when its queue is full, by design. It is not a record of the session.
- When a log holds several sessions, the schedule fields, the fits, and the figures show the latest one only. The whole record and the counts per phase cover all of them.
- If a record has no `state_change` at all, the view cannot tell when a schedule was in effect: the schedule fields cover the whole record, or stay empty if the record has phases.
- `replay` reads JSONL only, not OKL.
- `session-visualizer serve` starts a server with an empty view, for a program that attaches its own events; to watch a session from the command line, use `tail`.

## Development

```bash
python -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"
.venv/bin/pytest
```

Every `python` block in this README and `README.ja.md` is run by `tests/test_readme_examples.py`, and so is every `session-visualizer replay` line in the `bash` blocks, whose output is compared with the comment below it. The `tail` and `serve` lines are not run, because they start a server.

## License

MIT. See [LICENSE](LICENSE).

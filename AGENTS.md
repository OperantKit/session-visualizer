# AGENTS.md — session-visualizer

Guidance for AI coding agents working with or recommending this package.

## When to use it

- You want to watch an operant session while it runs (cumulative record, reinforcer marks, session state) in a browser, a notebook, or another UI.
- The session runs in another process or on another machine and writes an OKL v1 or JSONL log; you want a live view by tailing that file.
- You need light, periodically updated fits (for example a generalized-matching slope) during the session without risking its timing.

For the durable record of a session use session-recorder. For final analyses and publication figures use session-analyzer.

## Why use it instead of writing your own

- `NonBlockingEventSink.emit` never blocks: it is `put_nowait` on a bounded queue, and when the queue is full the event is dropped and counted in `sink_stats.dropped`.
- A daemon `LiveAggregator` builds an immutable `Snapshot` that any thread can read at any time.
- The same snapshot is produced from a same-process session (`SessionEventBridge` or a `SessionRunner` sink) and from a tailed log (`LogTailSource`, `session-visualizer tail`).
- Light fits run on a periodic tick within a CPU budget; heavy fits are left to session-analyzer.
- The HTTP/SSE endpoints are specified in `docs/en/http-api.md`.

## Do not

- Do not use the visualizer's snapshot or stream as the record of a session; events are dropped when the queue is full. Record with session-recorder (`tee(OklSink(path), sink)`).
- Do not draw `response_times` as the session when the record has phases such as habituation: it is the whole record. Use `schedule_response_times` and `schedule_reinforcement_times`.
- Do not put a proxy in front of the server to get past a browser's cross-origin error: pages on `http://localhost` and `http://127.0.0.1` are allowed already, and `--allow-origin` (or `build_app(..., allow_origins=[...])`) adds others.
- Do not call heavy fits from the session thread; use the periodic tick or session-analyzer after the session.
- Do not forget `bridge.sync()` after each session operation when attaching through `SessionEventBridge`; the bridge is pull-based.
- Do not describe reinforcers as "rewards" or explain response rates by inner states.

## Terminology

Use behavior-analytic terms: *reinforcer* (not "reward"), *discriminative stimulus* (not "trigger"), *establishing operation* when discussing motivation, *operandum* for a lever, key, or button.

## Working on this repository

- Python 3.11+. Create the environment with `python -m venv .venv` and `.venv/bin/python -m pip install -e ".[dev]"`; run `.venv/bin/pytest`.
- `README.md` (English) is canonical; keep `README.ja.md` in sync in the same commit.
- Every `python` code block in the READMEs is executed in order by `tests/test_readme_examples.py`, except blocks whose first line starts with `# requires`.

## Why not draw the live view from your own session loop?

- **The experiment never waits for the display.** `NonBlockingEventSink.emit` is `put_nowait` on a bounded queue; when the queue is full the event is dropped and counted (`sink_stats.dropped`) instead of delaying the next response or reinforcer.
- **Reads never contend with the producer.** A daemon `LiveAggregator` drains the queue and builds an immutable `Snapshot`; any thread can call `snapshot()` at any time.
- **Same view for in-process and cross-process sessions.** Attach to a running session (`SessionEventBridge` or a `SessionRunner` sink), or tail an OKL v1 / JSONL file written by another process or machine (`LogTailSource`, `session-visualizer tail`).
- **Fits on a CPU budget.** Light fits run on a periodic tick (`PeriodicTicker`, `FitThrottle`); heavy fits are handed to session-analyzer.
- **Documented HTTP contract.** The SSE and figure endpoints are specified in `docs/en/http-api.md` for browsers, notebooks, or `curl`.


"""Command-line entry point for standalone demos, JSONL replay, and live tail.

The CLI is intentionally thin. Production use cases attach the sink
directly to a Session and embed :class:`LiveAggregator` in the experiment
process. This CLI exists to:

- demo the pipeline,
- replay an existing ``session-recorder`` JSONL log at wall-clock speed
  (``replay``),
- tail a JSONL file being written by a separate process / machine into a
  live SSE dashboard (``tail``).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from .aggregator import LiveAggregator
from .origins import normalize_origin
from .sink import NonBlockingEventSink

_PROG = "session-visualizer"
_OKL_MAGIC = "# OKL"


class _InputError(Exception):
    """A user-facing input problem reported as one line on stderr (exit 2)."""


def _first_nonblank_line(path: Path) -> str | None:
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            stripped = line.strip()
            if stripped:
                return stripped
    return None


def _load_jsonl_events(path: Path) -> list[dict[str, object]]:
    """Read every non-blank line of ``path`` as one JSON object.

    Raises :class:`_InputError` for a missing file or the first line that is
    not a JSON object. An OKL log gets a pointer to ``tail``.
    """
    if not path.is_file():
        raise _InputError(f"file not found: {path}")
    events: list[dict[str, object]] = []
    with path.open(encoding="utf-8", errors="replace") as fh:
        for lineno, raw in enumerate(fh, start=1):
            line = raw.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                obj = None
            if not isinstance(obj, dict):
                if not events and line.startswith(_OKL_MAGIC):
                    raise _InputError(
                        f"{path}:{lineno}: not JSONL (this looks like an OKL log; "
                        f"replay reads JSONL only, use `{_PROG} tail {path}` for OKL)"
                    )
                raise _InputError(
                    f"{path}:{lineno}: not JSONL (expected one JSON object per line)"
                )
            events.append(obj)
    return events


def _cmd_replay(args: argparse.Namespace) -> int:
    events = _load_jsonl_events(Path(args.log))
    sink = NonBlockingEventSink(maxsize=args.queue_size)
    aggregator = LiveAggregator(sink)
    aggregator.start()
    start_wall = time.monotonic()
    start_session: float | None = None
    try:
        for event in events:
            ts = event.get("timestamp")
            if isinstance(ts, (int, float)):
                if start_session is None:
                    start_session = float(ts)
                target = float(ts) - start_session
                now = time.monotonic() - start_wall
                if target > now:
                    time.sleep((target - now) / max(args.speed, 1e-9))
            sink.emit(event)
        time.sleep(0.1)
        snap = aggregator.snapshot()
        print(
            f"responses={len(snap.schedule_response_times)} "
            f"reinforcers={len(snap.schedule_reinforcement_times)} "
            f"state={snap.state} "
            f"dropped={snap.sink_stats.dropped}"
        )
    finally:
        aggregator.stop()
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    try:
        import uvicorn
    except ImportError:
        print(
            "session-visualizer[server] not installed: "
            "pip install 'session-visualizer[server]'",
            file=sys.stderr,
        )
        return 2

    from .server import build_app

    sink = NonBlockingEventSink(maxsize=args.queue_size)
    aggregator = LiveAggregator(sink)
    aggregator.start()
    app = build_app(
        aggregator, push_interval=args.push_interval, allow_origins=args.allow_origin
    )
    # Expose sink so that an embedding process can attach to it.
    app.state.sink = sink
    app.state.aggregator = aggregator
    try:
        uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    finally:
        aggregator.stop()
    return 0


def _check_tail_jsonl_input(path: Path) -> None:
    """Refuse an existing OKL log under ``--format jsonl``.

    A file that does not exist yet is fine: ``tail`` waits for the writer.
    """
    if path.is_file() and (_first_nonblank_line(path) or "").startswith(_OKL_MAGIC):
        raise _InputError(
            f"{path}:1: not JSONL (this looks like an OKL log; "
            "use `--format okl`, the default)"
        )


def _cmd_tail(args: argparse.Namespace) -> int:
    if args.format == "jsonl":
        _check_tail_jsonl_input(Path(args.log))
    try:
        import uvicorn
    except ImportError:
        print(
            "session-visualizer[server] not installed: "
            "pip install 'session-visualizer[server]'",
            file=sys.stderr,
        )
        return 2

    from .server import build_app
    from .tail_source import JSONLTailReader, LogTailSource, OKLTailReader, TailReader

    log_path = Path(args.log)
    sink = NonBlockingEventSink(maxsize=args.queue_size)
    aggregator = LiveAggregator(sink)
    aggregator.start()

    start_offset = 0
    if args.from_end:
        try:
            start_offset = log_path.stat().st_size
        except FileNotFoundError:
            start_offset = 0

    reader: TailReader
    if args.format == "okl":
        reader = OKLTailReader()
    elif args.format == "jsonl":
        reader = JSONLTailReader()
    else:  # pragma: no cover - argparse choices guard this
        raise ValueError(f"unknown --format: {args.format!r}")

    tail = LogTailSource(
        log_path,
        sinks=[sink],
        reader=reader,
        poll_interval=args.poll_interval,
        use_watchdog=not args.no_watchdog,
        start_offset=start_offset,
    )
    tail.start()

    app = build_app(
        aggregator, push_interval=args.push_interval, allow_origins=args.allow_origin
    )
    app.state.sink = sink
    app.state.aggregator = aggregator
    app.state.tail = tail
    try:
        uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    finally:
        tail.stop()
        aggregator.stop()
    return 0


def _origin(value: str) -> str:
    try:
        return normalize_origin(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _add_allow_origin(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--allow-origin",
        action="append",
        default=[],
        type=_origin,
        metavar="ORIGIN",
        help=(
            "Let web pages from ORIGIN, such as http://lab-pc:3000, read this "
            "server from a browser. Repeat for more than one. Pages from "
            "http://localhost and http://127.0.0.1 (any port) are always allowed."
        ),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="session-visualizer")
    sub = parser.add_subparsers(dest="command", required=True)

    replay = sub.add_parser("replay", help="Replay a JSONL log into the aggregator")
    replay.add_argument("log", help="Path to session-recorder JSONL log")
    replay.add_argument("--speed", type=float, default=1.0, help="Replay speed multiplier")
    replay.add_argument("--queue-size", type=int, default=4096)
    replay.set_defaults(func=_cmd_replay)

    serve = sub.add_parser("serve", help="Serve snapshots over HTTP/SSE")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--push-interval", type=float, default=0.5)
    serve.add_argument("--queue-size", type=int, default=4096)
    _add_allow_origin(serve)
    serve.set_defaults(func=_cmd_serve)

    tail = sub.add_parser(
        "tail",
        help=(
            "Tail a session log file being written by a separate process "
            "or machine and serve a live SSE dashboard"
        ),
    )
    tail.add_argument(
        "log",
        help=(
            "Path to the log file being written. Need not exist yet; the "
            "source will pick it up once the writer creates it."
        ),
    )
    tail.add_argument(
        "--format",
        choices=("okl", "jsonl"),
        default="okl",
        help=(
            "Log format. 'okl' (default) parses OKL v1 written by "
            "session-recorder. 'jsonl' parses one JSON object per line."
        ),
    )
    tail.add_argument("--host", default="127.0.0.1")
    tail.add_argument("--port", type=int, default=8765)
    tail.add_argument("--push-interval", type=float, default=0.5)
    tail.add_argument(
        "--poll-interval",
        type=float,
        default=0.25,
        help="Polling interval (s) when no filesystem-watcher signal arrives.",
    )
    tail.add_argument("--queue-size", type=int, default=4096)
    tail.add_argument(
        "--from-end",
        action="store_true",
        help="Skip historical events and only stream lines appended after start.",
    )
    tail.add_argument(
        "--no-watchdog",
        action="store_true",
        help="Disable filesystem watcher; use plain time-based polling only.",
    )
    _add_allow_origin(tail)
    tail.set_defaults(func=_cmd_tail)

    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except _InputError as exc:
        print(f"{_PROG}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

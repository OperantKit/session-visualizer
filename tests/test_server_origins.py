"""Which web pages may read the server from a browser (CORS).

A browser hands a response to a page on another origin only when the response
names that origin in ``Access-Control-Allow-Origin``. Pages on this computer
are allowed; any other page has to be named by the caller.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

fastapi = pytest.importorskip("fastapi")
pytest.importorskip("httpx")
pytest.importorskip("sse_starlette")
pytest.importorskip("uvicorn")

from fastapi.testclient import TestClient  # noqa: E402

from session_visualizer.aggregator import LiveAggregator  # noqa: E402
from session_visualizer.cli import main  # noqa: E402
from session_visualizer.server import build_app  # noqa: E402
from session_visualizer.sink import NonBlockingEventSink  # noqa: E402

ALLOW = "access-control-allow-origin"

SAME_COMPUTER = [
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:5173",
    "http://localhost",
]
ELSEWHERE = [
    "https://example.com",
    "http://192.0.2.10:3000",
    "http://localhost.example.com",
    "http://localhost:3000.example.com",
    "http://127.0.0.1.example.com:3000",
    "http://127x0x0x1:3000",
    "http://example.com/http://localhost:3000",
    # A page opened from a file, or in a sandboxed frame of any site.
    "null",
]


def _app(**kwargs: object) -> object:
    return build_app(LiveAggregator(NonBlockingEventSink()), **kwargs)


def _allowed(client: TestClient, origin: str) -> str | None:
    response = client.get("/snapshot", headers={"Origin": origin})
    assert response.status_code == 200
    return response.headers.get(ALLOW)


@pytest.mark.integration
class TestDefault:
    @pytest.mark.parametrize("origin", SAME_COMPUTER)
    def test_page_on_this_computer_may_read(self, origin: str) -> None:
        assert _allowed(TestClient(_app()), origin) == origin

    @pytest.mark.parametrize("origin", ELSEWHERE)
    def test_page_elsewhere_may_not_read(self, origin: str) -> None:
        assert _allowed(TestClient(_app()), origin) is None

    def test_request_without_origin_is_served_without_the_header(self) -> None:
        response = TestClient(_app()).get("/snapshot")
        assert response.status_code == 200
        assert ALLOW not in response.headers

    def test_caches_are_told_that_the_answer_depends_on_the_origin(self) -> None:
        client = TestClient(_app())
        response = client.get("/snapshot", headers={"Origin": "http://localhost:3000"})
        assert "Origin" in response.headers.get("vary", "")

    def test_cookies_are_not_shared(self) -> None:
        client = TestClient(_app())
        response = client.get("/snapshot", headers={"Origin": "http://localhost:3000"})
        assert "access-control-allow-credentials" not in response.headers

    @pytest.mark.parametrize(
        ("origin", "status"), [("http://localhost:3000", 200), ("https://example.com", 400)]
    )
    def test_preflight_of_suggest(self, origin: str, status: int) -> None:
        response = TestClient(_app()).options(
            "/suggest",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        assert response.status_code == status
        assert response.headers.get(ALLOW) == (origin if status == 200 else None)


@pytest.mark.integration
class TestAllowOrigins:
    def test_named_origin_is_added_to_the_default(self) -> None:
        client = TestClient(_app(allow_origins=["http://lab-pc:3000"]))
        assert _allowed(client, "http://lab-pc:3000") == "http://lab-pc:3000"
        assert _allowed(client, "http://localhost:3000") == "http://localhost:3000"
        assert _allowed(client, "http://lab-pc:3001") is None
        assert _allowed(client, "https://lab-pc:3000") is None

    @pytest.mark.parametrize(
        ("given", "sent_by_browser"),
        [
            ("http://Lab-PC:3000", "http://lab-pc:3000"),
            ("http://lab-pc:80", "http://lab-pc"),
            ("https://lab-pc:443", "https://lab-pc"),
            ("https://lab-pc:80", "https://lab-pc:80"),
            ("http://[::1]:3000", "http://[::1]:3000"),
        ],
    )
    def test_origin_is_matched_as_a_browser_writes_it(
        self, given: str, sent_by_browser: str
    ) -> None:
        client = TestClient(_app(allow_origins=[given]))
        assert _allowed(client, sent_by_browser) == sent_by_browser

    @pytest.mark.parametrize(
        "bad",
        ["*", "null", "", "lab-pc:3000", "http://lab-pc:3000/", "http://lab-pc/live", "http://*"],
    )
    def test_value_that_could_never_match_is_refused(self, bad: str) -> None:
        with pytest.raises(ValueError, match="not an origin"):
            _app(allow_origins=[bad])


@pytest.mark.parametrize("command", [["serve"], ["tail", "session.txt"]])
def test_cli_refuses_a_bad_origin_in_one_line(
    command: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        main([*command, "--allow-origin", "http://lab-pc:3000/"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "Traceback" not in err
    assert "--allow-origin: 'http://lab-pc:3000/' is not an origin" in err


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _header_of(url: str, origin: str) -> str | None:
    request = urllib.request.Request(url, headers={"Origin": origin})
    with urllib.request.urlopen(request, timeout=5) as response:
        value = response.headers.get("Access-Control-Allow-Origin")
        return None if value is None else str(value)


@pytest.mark.integration
@pytest.mark.parametrize("command", ["serve", "tail"])
def test_running_server_names_the_allowed_pages(command: str, tmp_path: Path) -> None:
    """Both commands pass ``--allow-origin`` on, for the snapshot and the stream."""
    port = _free_port()
    argv = [sys.executable, "-m", "session_visualizer.cli", command]
    if command == "tail":
        log = tmp_path / "session.txt"
        log.write_text('# OKL v1\n# session_name = "x"\n# ---\n0.0\tstart\n', encoding="utf-8")
        argv.append(str(log))
    argv += ["--port", str(port)]
    argv += ["--allow-origin", "http://lab-pc:3000", "--allow-origin", "http://other-pc:3000"]
    proc = subprocess.Popen(
        argv, env=dict(os.environ), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    try:
        base = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 20
        while True:
            try:
                _header_of(f"{base}/snapshot", "http://localhost:3000")
                break
            except urllib.error.URLError:
                assert proc.poll() is None, "the server exited"
                assert time.monotonic() < deadline, "the server did not start"
                time.sleep(0.2)
        for path in ("/snapshot", "/events"):
            for origin in ("http://localhost:3000", "http://lab-pc:3000", "http://other-pc:3000"):
                assert _header_of(base + path, origin) == origin
            assert _header_of(base + path, "https://example.com") is None
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()

"""The desktop app's helpers (app/desktop.py); the window itself needs a display."""

import asyncio
import http.server
import json
import socket
import threading

from app.bg_server import WebSettings
from app.desktop import (
    ServerThread,
    free_port,
    is_own_login_page,
    login_script,
    window_size,
    wait_until_serving,
)


def test_free_port_can_be_bound():
    port = free_port()
    with socket.socket() as s:
        s.bind(("127.0.0.1", port))


def test_login_script_quotes_the_password():
    password = "a'b\"c</script>\\"
    script = login_script(password)
    # The body is a JS string literal holding the JSON: decode both layers.
    start = script.index("body: ") + len("body: ")
    literal, _ = json.JSONDecoder().raw_decode(script[start:])
    assert json.loads(literal) == {"password": password}
    assert "/api/login" in script and "location.replace('/')" in script


def test_wait_until_serving_sees_a_server_and_any_status(monkeypatch):
    # A proxy from the environment must not be asked in the server's place.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    class NotFound(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(404)
            self.end_headers()

        def log_message(self, *args):
            pass

    httpd = http.server.HTTPServer(("127.0.0.1", 0), NotFound)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{httpd.server_port}/login"
        assert wait_until_serving(url, lambda: True, timeout=5)
    finally:
        httpd.shutdown()


def test_wait_until_serving_stops_when_the_server_dies():
    url = f"http://127.0.0.1:{free_port()}/login"
    assert not wait_until_serving(url, lambda: False, timeout=5)


def test_server_thread_runs_main_and_stop_cancels_it():
    started = threading.Event()
    seen = {}
    exited = threading.Event()

    async def main(desktop_web=None):
        seen["settings"] = desktop_web
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            seen["cancelled"] = True
            raise

    settings = WebSettings("127.0.0.1", 1, "p")
    server = ServerThread(main, settings, exited.set)
    server.start()
    assert started.wait(5)
    server.stop(timeout=5)
    assert not server.is_alive()
    assert exited.is_set() and server.error is None
    assert seen == {"settings": settings, "cancelled": True}


def test_server_thread_records_a_crash_and_reports_exit():
    exited = threading.Event()

    async def main(desktop_web=None):
        raise RuntimeError("boom")

    server = ServerThread(main, WebSettings("127.0.0.1", 1, "p"), exited.set)
    server.start()
    server.thread.join(5)
    assert exited.is_set()
    assert isinstance(server.error, RuntimeError)


def test_login_is_only_sent_to_our_own_server():
    base = "http://127.0.0.1:4321"
    assert is_own_login_page("http://127.0.0.1:4321/login", base)
    assert is_own_login_page("http://127.0.0.1:4321/login?next=/", base)
    assert not is_own_login_page("http://127.0.0.1:4322/login", base)
    assert not is_own_login_page("https://example.com/login", base)
    assert not is_own_login_page("http://127.0.0.1:4321/", base)
    assert not is_own_login_page(None, base)


class _Screen:
    def __init__(self, width, height):
        self.width, self.height = width, height


def test_window_starts_larger_on_windows():
    assert window_size("win32") == (1440, 960)
    assert window_size("linux") == (1100, 800)
    assert window_size("darwin") == (1100, 800)


def test_window_fits_a_small_screen():
    assert window_size("win32", [_Screen(1366, 768)]) == (1229, 691)
    assert window_size("win32", [_Screen(2560, 1440)]) == (1440, 960)
    assert window_size("win32", [_Screen(400, 300)]) == (480, 400)  # minimum size

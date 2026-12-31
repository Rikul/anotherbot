"""Desktop app: the web UI in a native window (pywebview).

``./anbot.sh desktop`` starts its own web-only server on a free loopback port,
with a random password made for this launch, and opens the UI in a native
window (WebView2 on Windows, WKWebView on macOS, Qt WebEngine on Linux). The
window logs itself in, so the user never sees the password, while other local
programs and web pages can't drive the agent through the port.

The window needs the main thread (Cocoa and GTK/Qt insist), so the server runs
``app.main.main()`` in a worker thread with its own event loop. Closing the
window stops the server; a ``/restart`` stops the server, which closes the
window, and ``app.main`` then re-executes the process like the background bot.

pywebview is an optional dependency: ``uv sync --extra desktop``.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Coroutine
from urllib.parse import urlsplit

from .bg_server import WebSettings
from .infra.app_logging import log

HOST = "127.0.0.1"
WINDOW_TITLE = "anotherbot"
# Starting window sizes. Windows gets more room: 1100x800 felt cramped there.
WINDOW_SIZE = (1100, 800)
WINDOWS_WINDOW_SIZE = (1440, 960)
MIN_WINDOW_SIZE = (480, 400)
# A starting size never covers more of the screen than this.
SCREEN_FRACTION = 0.9
# How long to wait for the server (imports, MCP servers) before giving up.
READY_TIMEOUT_SECS = 120
# How long closing the window waits for the server to shut down (channels get
# up to 15 s in start_server, then MCP servers and trace files are closed).
STOP_TIMEOUT_SECS = 30

INSTALL_HINT = (
    "The desktop app needs pywebview. Install it with:\n"
    "    uv sync --extra desktop\n"
    "On Linux it uses Qt WebEngine, which needs the usual desktop libraries "
    "(e.g. libegl1, libxkbcommon0, libnss3)."
)


def free_port(host: str = HOST) -> int:
    """A TCP port that is free on ``host`` right now."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return s.getsockname()[1]


def login_script(password: str) -> str:
    """JavaScript that logs the page in with ``password``, then opens the chat."""
    body = json.dumps(json.dumps({"password": password}))
    return (
        "fetch('/api/login', {method: 'POST', "
        "headers: {'Content-Type': 'application/json'}, "
        f"body: {body}}})"
        ".then(function (r) { if (r.ok) location.replace('/'); });"
    )


def wait_until_serving(
    url: str, alive: Callable[[], bool], timeout: float = READY_TIMEOUT_SECS
) -> bool:
    """Poll ``url`` until it answers; False if ``alive()`` turns false or time runs out."""
    # Straight to loopback: an HTTP(S)_PROXY from the environment would answer
    # (or hang) in the server's place.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not alive():
            return False
        try:
            with opener.open(url, timeout=2):
                return True
        except urllib.error.HTTPError:
            return True  # the server answered, just not with 2xx
        except (OSError, http.client.HTTPException):
            time.sleep(0.1)  # not up yet, or something that isn't HTTP
    return False


class ServerThread:
    """Runs ``main(desktop_web=…)`` in a daemon thread with its own event loop."""

    def __init__(
        self,
        main: Callable[..., Coroutine],
        settings: WebSettings,
        on_exit: Callable[[], None],
    ) -> None:
        self._main = main
        self._settings = settings
        self._on_exit = on_exit
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self.error: BaseException | None = None
        self.thread = threading.Thread(target=self._run, name="server", daemon=True)

    def start(self) -> None:
        """Start the server thread."""
        self.thread.start()

    def is_alive(self) -> bool:
        """Whether the server is still running."""
        return self.thread.is_alive()

    def _run(self) -> None:
        try:
            with asyncio.Runner() as runner:
                self._loop = runner.get_loop()
                self._task = self._loop.create_task(
                    self._main(desktop_web=self._settings)
                )
                runner.run(self._wait())
        except BaseException as e:  # pylint: disable=broad-exception-caught  # reported by run_desktop
            self.error = e
            log.exception("Desktop server failed")
        finally:
            self._on_exit()

    async def _wait(self) -> None:
        try:
            await self._task
        except asyncio.CancelledError:
            pass  # stop() — the window was closed

    def stop(self, timeout: float = STOP_TIMEOUT_SECS) -> None:
        """Cancel the server and wait up to ``timeout`` seconds for it to finish."""
        loop, task = self._loop, self._task
        if loop is not None and task is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass  # the loop closed in the meantime
        self.thread.join(timeout)
        if self.thread.is_alive():
            log.warning(
                "Desktop server still shutting down after %ss; exiting", timeout
            )


def is_own_login_page(url: str | None, base_url: str) -> bool:
    """Whether ``url`` is this launch's server's login page (scheme, host, port and path)."""
    own, page = urlsplit(base_url), urlsplit(url or "")
    return (page.scheme, page.netloc, page.path) == (own.scheme, own.netloc, "/login")


def window_size(platform: str, screens=()) -> tuple[int, int]:
    """The window's starting size: larger on Windows, at most 90% of the first screen."""
    width, height = WINDOWS_WINDOW_SIZE if platform == "win32" else WINDOW_SIZE
    if screens:
        screen = screens[0]
        width = min(width, int(screen.width * SCREEN_FRACTION))
        height = min(height, int(screen.height * SCREEN_FRACTION))
    return max(width, MIN_WINDOW_SIZE[0]), max(height, MIN_WINDOW_SIZE[1])


def _screens(webview) -> list:
    """The screens, on Windows only (elsewhere asking would pick a GUI before
    ``webview.start(gui=…)`` does); empty if they can't be read."""
    if sys.platform != "win32":
        return []
    try:
        return list(webview.screens)
    except Exception:  # pylint: disable=broad-exception-caught  # sizing falls back to the default
        return []


def _show_window(webview, settings: WebSettings, base_url: str, server, keep) -> None:
    """Create the window, hand it to ``keep``, and run the GUI until it closes."""
    # Export and trajectory downloads are links to the server.
    webview.settings["ALLOW_DOWNLOADS"] = True
    width, height = window_size(sys.platform, _screens(webview))
    window = webview.create_window(
        WINDOW_TITLE,
        f"{base_url}/login",
        width=width,
        height=height,
        min_size=MIN_WINDOW_SIZE,
    )
    keep(window)

    def on_loaded() -> None:
        # The login page: on start, and after the header's logout button. The
        # password is never shown, so a logged-out window would be stuck:
        # logging straight back in is deliberate. Only ever to our own server.
        if is_own_login_page(window.get_current_url(), base_url):
            window.evaluate_js(login_script(settings.password))

    window.events.loaded += on_loaded
    if not server.is_alive():
        # It stopped before the window existed, so on_server_exit couldn't close it.
        print("The desktop app's server stopped; see the log.", file=sys.stderr)
        raise SystemExit(1)
    log.info("Desktop window open on %s", base_url)
    # Linux: the desktop extra installs Qt; don't try GTK first.
    webview.start(gui="qt" if sys.platform.startswith("linux") else None)


def run_desktop(main: Callable[..., Coroutine]) -> None:
    """Start the server thread and show the window until it is closed."""
    try:
        import webview  # pylint: disable=import-outside-toplevel  # optional dependency
    except ImportError:
        print(INSTALL_HINT, file=sys.stderr)
        raise SystemExit(1) from None

    settings = WebSettings(
        host=HOST, port=free_port(), password=secrets.token_urlsafe(32)
    )
    base_url = f"http://{settings.host}:{settings.port}"
    windows = []  # the window, once it exists

    def on_server_exit() -> None:
        # /restart, or a crash: close the window so app.main can act on it
        for window in windows:
            try:
                window.destroy()
            except Exception:  # pylint: disable=broad-exception-caught  # window may already be gone
                pass

    server = ServerThread(main, settings, on_server_exit)
    server.start()
    if not wait_until_serving(f"{base_url}/login", server.is_alive):
        server.stop()
        print(
            "The desktop app's server did not start; see the log "
            "($ANOTHERBOT_HOME/logs/app.log).",
            file=sys.stderr,
        )
        raise SystemExit(1)

    try:
        _show_window(webview, settings, base_url, server, windows.append)
    finally:
        server.stop()
    if server.error is not None:
        raise SystemExit(1)

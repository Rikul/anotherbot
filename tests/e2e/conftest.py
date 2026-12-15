"""Browser tests for the web UI (``app/channels/frontend``).

Each test starts the real bot (``python -m app.main -q background``, via
``bot_launcher.py`` so a spare can be imported ahead of time) in a fresh
data directory, with only the web channel enabled and the model replaced by
``FakeLLM``, then drives the UI in headless Chromium.

Run them with ``uv run pytest tests/e2e``. They need Playwright's Chromium,
installed once with ``uv run playwright install chromium``; without it they
are skipped. Pass ``--headed`` (and ``--slowmo 300``) to watch a test.

Selectors for the page live in ``ChatPage`` only, so a change to the page's
markup means one edit here, not one per test.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import requests
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Locator, Page, expect

from tests.conftest import CONFIG_ENV_VARS
from tests.e2e.fake_llm import FakeLLM

REPO_ROOT = Path(__file__).resolve().parents[2]
STARTUP_TIMEOUT_SECS = 30
LAUNCHER = Path(__file__).resolve().parent / "bot_launcher.py"

# Long enough for a slow CI box; a passing assertion returns as soon as it holds.
expect.set_options(timeout=10_000)


@pytest.fixture(scope="session")
def browser(launch_browser):
    """pytest-playwright's browser; skips when Chromium is missing (unless required)."""
    try:
        b = launch_browser()
    except PlaywrightError as e:
        # CI sets E2E_REQUIRE_BROWSER, so a broken install fails instead of skipping
        if "Executable doesn't exist" in str(e) and not os.environ.get(
            "E2E_REQUIRE_BROWSER"
        ):
            pytest.skip(
                "Playwright Chromium missing: uv run playwright install chromium"
            )
        raise
    yield b
    b.close()


@pytest.fixture
def fake_llm():
    llm = FakeLLM()
    llm.start()
    yield llm
    llm.stop()
    llm.check()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class BotPool:
    """Bot processes started ahead of time, one spare at a time.

    A spare is ``bot_launcher.py`` with its own data directory: it has done
    the app's imports (about a second) and waits for the test to say go. It
    is started while the previous test runs, so a test rarely waits for it.
    Every test still gets a fresh process and data directory.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self._count = 0
        self._spare: tuple[Path, subprocess.Popen] | None = None
        self._procs: list[subprocess.Popen] = []

    def take(self) -> tuple[Path, subprocess.Popen]:
        """A waiting bot (its home and process); starts the next spare."""
        taken = self._spare or self._spawn()
        self._spare = self._spawn()
        return taken

    def close(self) -> None:
        """End the spare and make sure every bot started this session is gone.

        Bots stopped after a passing test are reaped by daemon threads, which
        die with pytest; reaping them all here kills any still shutting down.
        """
        if self._spare:
            _home, proc = self._spare
            self._spare = None
            proc.stdin.close()  # EOF: exits without starting
        for proc in self._procs:
            _reap(proc)

    def _spawn(self) -> tuple[Path, subprocess.Popen]:
        self._count += 1
        home = self.root / f"bot{self._count}"
        home.mkdir()
        env = {k: v for k, v in os.environ.items() if k not in CONFIG_ENV_VARS}
        # Set every config var, empty ones included: load_dotenv() never
        # overrides a variable that is set, so the developer's .env (bot
        # tokens, model, …) can't reach the bot under test.
        env.update({name: "" for name in CONFIG_ENV_VARS})
        env.update(
            ANOTHERBOT_HOME=str(home),
            LLM_API_KEY="test-key",
            LLM_MODEL="fake-model",
            WEBSOCKET_HOST="127.0.0.1",
            PYTHONPATH=str(REPO_ROOT),
            PYTHONSAFEPATH="1",
        )
        with open(home / "stderr.log", "wb") as stderr:
            proc = subprocess.Popen(  # pylint: disable=consider-using-with  # stopped by BotServer.stop / close
                [sys.executable, str(LAUNCHER)],
                cwd=home,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=stderr,
                start_new_session=True,
                text=True,
            )
        self._procs.append(proc)
        return home, proc


@pytest.fixture(scope="session")
def bot_pool(tmp_path_factory):
    pool = BotPool(tmp_path_factory.mktemp("bots"))
    yield pool
    pool.close()


def _reap(proc: subprocess.Popen) -> None:
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):  # exited meanwhile
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()


class BotServer:
    """The bot as a subprocess, with its own data directory."""

    def __init__(self, home: Path, proc: subprocess.Popen, llm: FakeLLM) -> None:
        self.home = home
        self.proc = proc
        self.llm = llm
        self.port: int | None = None
        self.url = ""
        self.started = False

    @property
    def db_path(self) -> Path:
        return self.home / "app.db"

    def add_skill(self, name: str, description: str, body: str = "Do it.") -> None:
        """Add a user skill (``$ANOTHERBOT_HOME/skills/<name>/SKILL.md``)."""
        skill_dir = self.home / "skills" / name
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {description}\n---\n{body}\n"
        )

    def seed_conversation(
        self, name: str, messages: list[tuple[str, str]] = (), channel: str = "web"
    ) -> int:
        """Store a conversation before the bot starts; returns its ID.

        The bot opens the most recent ``web`` conversation on start, so the
        last one seeded for ``web`` is the active one.
        """
        assert not self.started, "seed before the bot starts"
        # Imported here: app.config reads ANOTHERBOT_HOME at import time, and
        # these take the database path explicitly anyway.
        from app.infra.conversations import ConversationStore  # pylint: disable=import-outside-toplevel
        from app.infra.message_history import MessageHistory  # pylint: disable=import-outside-toplevel

        conv_id = ConversationStore(db_path=self.db_path).create(channel, name=name)
        history = MessageHistory(channel_type=channel, db_path=self.db_path)
        for role, content in messages:
            history.add_message(role, content, conv_id)
        return conv_id

    def start(self, env: dict[str, str] | None = None) -> None:
        """Tell the waiting bot to go, and wait until the web UI answers.

        ``env`` adds config env vars read when the bot starts, e.g.
        ``{"WEB_PASSWORD": "…"}``.
        """
        if self.started:
            return
        self.started = True
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        go = {
            **(env or {}),
            "LLM_BASE_URL": self.llm.base_url,
            "WEBSOCKET_PORT": str(self.port),
        }
        try:
            self.proc.stdin.write(json.dumps(go) + "\n")
            self.proc.stdin.close()
        except BrokenPipeError:
            pass  # it died while waiting: reported below
        deadline = time.monotonic() + STARTUP_TIMEOUT_SECS
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"bot exited on startup:\n{self.diagnostics()}")
            try:
                # any answer will do: with WEB_PASSWORD set it is a 401
                if requests.get(f"{self.url}/api/status", timeout=1).status_code < 500:
                    return
            except requests.ConnectionError:
                pass
            time.sleep(0.05)
        self.stop()
        raise RuntimeError(
            f"bot didn't start in {STARTUP_TIMEOUT_SECS}s:\n{self.diagnostics()}"
        )

    def stop(self, wait: bool = True) -> None:
        """Stop the bot; with ``wait=False`` it is reaped in the background.

        The next test's bot has its own port and data directory, so it
        needn't wait the ~0.2 s this one takes to exit.
        """
        if self.proc.poll() is not None:
            return
        if not self.started:
            self.proc.stdin.close()  # EOF: exits without starting
        else:
            with contextlib.suppress(ProcessLookupError):  # exited meanwhile
                os.killpg(self.proc.pid, signal.SIGTERM)
        if wait:
            _reap(self.proc)
        else:
            threading.Thread(target=_reap, args=(self.proc,), daemon=True).start()

    def diagnostics(self) -> str:
        def tail(path: Path) -> str:
            return path.read_text(errors="replace")[-4000:] if path.exists() else ""

        return (
            f"--- stderr ---\n{tail(self.home / 'stderr.log')}\n"
            f"--- app.log ---\n{tail(self.home / 'logs' / 'app.log')}"
        )


@pytest.fixture
def bot_unstarted(bot_pool, fake_llm, request):
    """The bot, not started yet: seed conversations, then call ``start()``."""
    server = BotServer(*bot_pool.take(), fake_llm)
    yield server
    failed = (
        getattr(request.node, "rep_call", None) and request.node.rep_call.failed
    ) or fake_llm.problems()  # fake_llm's teardown fails the test after this
    # After a failure, wait: the logs are printed once the bot has exited.
    server.stop(wait=bool(failed))
    if failed:
        print(server.diagnostics())


@pytest.fixture
def bot(bot_unstarted):
    bot_unstarted.start()
    return bot_unstarted


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    """Keep each phase's report on the item, so fixtures can see a failure."""
    rep = yield
    setattr(item, f"rep_{rep.when}", rep)
    return rep


class ChatPage:
    """The web UI as a test sees it. All selectors live here."""

    def __init__(self, page: Page, bot: BotServer) -> None:
        self.page = page
        self.bot = bot
        self.input = page.get_by_label("Message")
        self.send_button = page.get_by_role("button", name="Send")
        self.new_button = page.get_by_role("button", name="+ New")
        # Hidden while idle; its accessible name is "Stop", then "Stopping…".
        self.stop_button = page.locator("#stop-btn")
        # The three-dot "working" indicator above the input.
        self.thinking = page.locator("#thinking")
        self.messages = page.locator("#messages .msg-row")
        self.user_messages = page.locator("#messages .msg-row.user .bubble")
        self.ai_rows = page.locator("#messages .msg-row.ai")
        self.ai_messages = self.ai_rows.locator(".bubble")
        self.system_messages = page.locator("#messages .msg-row.system .bubble")
        self.conversations = page.locator("#conv-list .conv-item")
        self.active_conversation = page.locator("#conv-list .conv-item.active")
        # The empty-chat placeholder ("Ask me anything, …").
        self.empty_state = page.locator("#empty")
        # A conversation's ⋯ menu (Rename, Fork, Export, Delete), once open.
        self.menu = page.get_by_role("menu")
        self.rename_input = page.get_by_label("Conversation name")
        # Header controls.
        self.markdown_button = page.get_by_role("button", name="Markdown", exact=True)
        self.raw_button = page.get_by_role("button", name="Raw", exact=True)
        self.theme_button = page.get_by_title("Toggle light/dark")
        # Attachments: the hidden file picker, the chips of files staged for
        # the next message, and what sent messages show for them.
        self.file_input = page.locator("#file-input")
        self.staged_files = page.locator("#attachments .attach-chip")
        self.remove_staged_buttons = page.get_by_title("Remove attachment")
        self.thumbnails = page.locator("#messages").get_by_role(
            "button", name=re.compile(r"^View ")
        )
        self.file_chips = page.locator("#messages .msg-file")
        self.lightbox = page.get_by_role("dialog")
        # Slash-command autocomplete above the input.
        self.suggestions = page.get_by_role("listbox", name="Command suggestions")
        self.suggestion_options = self.suggestions.get_by_role("option")
        self.suggestion_labels = self.suggestion_options.locator(".cmd-label")
        self.logout_button = page.get_by_role("button", name="Log out")

    def open(self) -> ChatPage:
        with self.loading():
            self.page.goto(self.bot.url)
        return self

    def reload(self) -> None:
        with self.loading():
            self.page.reload()

    @contextlib.contextmanager
    def loading(self):
        """Wrap whatever loads the UI (goto, reload, logging in) and wait until
        it is ready: connected, with the history and the command list (for
        autocomplete) fetched and applied, so a test can't send into a
        half-loaded chat or type "/" before the commands are known."""
        with (
            self.page.expect_response(lambda r: "/api/commands" in r.url) as commands,
            self.page.expect_response(lambda r: "/api/messages?" in r.url) as history,
        ):
            yield
        commands.value.finished()
        history.value.finished()
        self.wait_connected()
        self.next_frames()  # the page has applied what it fetched

    def wait_connected(self) -> None:
        # The status dot reads "connected" (or "thinking" mid-turn) once the
        # WebSocket is open; the history then loads on top of the replay.
        expect(self.page.locator("#status-dot")).to_have_class(
            re.compile(r"\b(connected|thinking)\b")
        )
        expect(self.conversations.first).to_be_visible()

    def next_frames(self) -> None:
        """Wait for two animation frames: work the page queued has run."""
        self.page.evaluate(
            "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
        )

    def record_stop_button(self) -> None:
        """Start recording the Stop button's states, as "label|disabled|hidden".

        Its "Stopping…" state can last less time than an assertion takes to
        look, so the page records every change for ``stop_button_states()``.
        """
        self.stop_button.evaluate(
            """b => {
                window.__stopStates = [];
                new MutationObserver(() => window.__stopStates.push(
                    `${b.getAttribute('aria-label')}|${b.disabled}|${b.hidden}`
                )).observe(b, { attributes: true });
            }"""
        )

    def stop_button_states(self) -> list[str]:
        return self.page.evaluate("window.__stopStates")

    def send(self, text: str) -> None:
        self.input.fill(text)
        self.input.press("Enter")

    def conversation(self, name: str) -> Locator:
        """The sidebar row whose name is exactly ``name``."""
        exact = re.compile(rf"^{re.escape(name)}$")
        return self.conversations.filter(
            has=self.page.locator(".conv-name", has_text=exact)
        )

    def conversation_names(self) -> Locator:
        return self.conversations.locator(".conv-name")

    def menu_button(self, name: str) -> Locator:
        return self.page.get_by_role("button", name=f"Actions for {name}", exact=True)

    def open_menu(self, name: str) -> Locator:
        """Open conversation ``name``'s ⋯ menu; returns the menu."""
        self.menu_button(name).click()
        expect(self.menu).to_be_visible()
        return self.menu

    def menu_item(self, label: str) -> Locator:
        return self.menu.get_by_role("menuitem", name=label, exact=True)

    def paste_files(
        self, names_and_types: list[tuple[str, str]], text: str = ""
    ) -> None:
        """Paste files (and optionally plain text) into the message box.

        A synthetic paste event: headless Chromium has no clipboard with files.
        """
        self.input.evaluate(
            """(el, [files, text]) => {
                const dt = new DataTransfer();
                for (const [name, type] of files) {
                    dt.items.add(new File([new Uint8Array([1, 2, 3])], name, { type }));
                }
                if (text) dt.setData('text/plain', text);
                el.dispatchEvent(new ClipboardEvent('paste', {
                    clipboardData: dt, bubbles: true, cancelable: true }));
            }""",
            [names_and_types, text],
        )

    def trajectory_buttons(self, row: Locator | None = None) -> Locator:
        scope = row if row is not None else self.page.locator("#messages")
        return scope.get_by_role(
            "button", name="Download trajectory", include_hidden=True
        )

    def expect_working(self) -> None:
        expect(self.thinking).to_be_visible()
        expect(self.stop_button).to_be_visible()

    def expect_idle(self) -> None:
        expect(self.thinking).to_be_hidden()
        expect(self.stop_button).to_be_hidden()


class LoginPage:
    """The login page (only served when ``WEB_PASSWORD`` is set)."""

    def __init__(self, page: Page) -> None:
        self.page = page
        self.password = page.get_by_placeholder("Password")
        self.submit = page.get_by_role("button", name="Log in")
        self.error = page.locator("#login-error")

    def log_in(self, password: str) -> None:
        self.password.fill(password)
        self.submit.click()


@pytest.fixture
def chat(page: Page, bot: BotServer) -> ChatPage:
    """A tab with the UI open and connected."""
    return ChatPage(page, bot).open()


@pytest.fixture
def open_chat(page: Page, bot_unstarted: BotServer):
    """Start the bot (after seeding ``bot_unstarted``) and open a tab: ``open_chat()``."""

    def open_first_tab() -> ChatPage:
        bot_unstarted.start()
        return ChatPage(page, bot_unstarted).open()

    return open_first_tab


@pytest.fixture
def new_tab(context, bot_unstarted: BotServer):
    """Open another tab (same browser context) on the UI: ``new_tab()``."""

    def open_tab() -> ChatPage:
        bot_unstarted.start()
        return ChatPage(context.new_page(), bot_unstarted).open()

    return open_tab


class FakeSocket:
    """Stands in for the bot's WebSocket (``/ws``), so a test sends the frames.

    HTTP still goes to the real bot (history, conversations, commands); only
    the frames are scripted, which lets a test produce orderings a real
    server rarely does, e.g. a turn's reply replayed while the history that
    already holds it is loading. Use the ``fake_socket`` fixture.
    """

    def __init__(self, page: Page) -> None:
        self.page = page
        self.connections = []  # each WebSocketRoute the page opened, newest last
        self.received: list[dict] = []  # frames the page sent
        self.on_connect: list[dict] = []  # sent to every new connection at once
        page.route_web_socket(re.compile(r"/ws$"), self._accept)

    def _accept(self, ws) -> None:
        self.connections.append(ws)
        ws.on_message(lambda m: self.received.append(json.loads(m)))
        for frame in self.on_connect:
            ws.send(json.dumps(frame))

    def _wait(self, done, what: str, timeout_ms: int = 10_000) -> None:
        """Wait until ``done()``, through Playwright, not time.sleep(): with
        the sync API the route and message handlers only run while the test
        is inside a Playwright call."""
        waited = 0
        while not done():
            if waited >= timeout_ms:
                raise AssertionError(f"timed out waiting for {what}")
            self.page.wait_for_timeout(50)
            waited += 50

    def wait_for_connection(self):
        """The newest connection, waiting for the page to open one if needed."""
        self._wait(lambda: self.connections, "the page to open its WebSocket")
        return self.connections[-1]

    def wait_for_received(self, frame: dict) -> None:
        """Wait until the page has sent ``frame``."""
        self._wait(lambda: frame in self.received, f"the page to send {frame}")

    def send(self, frame: dict) -> None:
        """Send ``frame`` to the page on the newest connection."""
        self.wait_for_connection().send(json.dumps(frame))

    def drop(self) -> None:
        """Close the newest connection, as a restarting server would."""
        self.wait_for_connection().close()


@pytest.fixture
def fake_socket(page: Page) -> FakeSocket:
    """Script ``page``'s WebSocket frames; set ``on_connect`` before opening it.

    Open the page in the test body (``open_chat()``), not with the ``chat``
    fixture, which may open it before this is in place.
    """
    return FakeSocket(page)

"""Browser tests for the web UI (``app/channels/frontend``).

Each test starts the real bot (``python -m app.main background``) in a fresh
data directory, with only the web channel enabled and the model replaced by
``FakeLLM``, then drives the UI in headless Chromium.

Run them with ``uv run pytest tests/e2e``. They need Playwright's Chromium,
installed once with ``uv run playwright install chromium``; without it they
are skipped. Pass ``--headed`` (and ``--slowmo 300``) to watch a test.

Selectors for the page live in ``ChatPage`` only, so a change to the page's
markup means one edit here, not one per test.
"""

from __future__ import annotations

import os
import re
import signal
import socket
import subprocess
import sys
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

# Long enough for a slow CI box; a passing assertion returns as soon as it holds.
expect.set_options(timeout=10_000)


@pytest.fixture(scope="session")
def browser(launch_browser):
    """pytest-playwright's browser, but skip (not fail) when Chromium is missing."""
    try:
        b = launch_browser()
    except PlaywrightError as e:
        if "Executable doesn't exist" in str(e):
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


class BotServer:
    """The bot as a subprocess, with its own data directory."""

    def __init__(self, home: Path, llm: FakeLLM) -> None:
        self.home = home
        self.llm = llm
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.proc: subprocess.Popen | None = None

    @property
    def db_path(self) -> Path:
        return self.home / "app.db"

    def seed_conversation(
        self, name: str, messages: list[tuple[str, str]] = (), channel: str = "web"
    ) -> int:
        """Store a conversation before the bot starts; returns its ID.

        The bot opens the most recent ``web`` conversation on start, so the
        last one seeded for ``web`` is the active one.
        """
        assert self.proc is None, "seed before the bot starts"
        # Imported here: app.config reads ANOTHERBOT_HOME at import time, and
        # these take the database path explicitly anyway.
        from app.infra.conversations import ConversationStore  # pylint: disable=import-outside-toplevel
        from app.infra.message_history import MessageHistory  # pylint: disable=import-outside-toplevel

        conv_id = ConversationStore(db_path=self.db_path).create(channel, name=name)
        history = MessageHistory(channel_type=channel, db_path=self.db_path)
        for role, content in messages:
            history.add_message(role, content, conv_id)
        return conv_id

    def start(self) -> None:
        if self.proc is not None:
            return
        env = {k: v for k, v in os.environ.items() if k not in CONFIG_ENV_VARS}
        # Set every config var, empty ones included: load_dotenv() never
        # overrides a variable that is set, so the developer's .env (bot
        # tokens, model, …) can't reach the bot under test.
        env.update({name: "" for name in CONFIG_ENV_VARS})
        env.update(
            ANOTHERBOT_HOME=str(self.home),
            LLM_API_KEY="test-key",
            LLM_BASE_URL=self.llm.base_url,
            LLM_MODEL="fake-model",
            WEBSOCKET_HOST="127.0.0.1",
            WEBSOCKET_PORT=str(self.port),
            PYTHONPATH=str(REPO_ROOT),
            PYTHONSAFEPATH="1",
        )
        self.proc = subprocess.Popen(  # pylint: disable=consider-using-with  # stopped in stop()
            [sys.executable, "-m", "app.main", "-q", "background"],
            cwd=self.home,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        deadline = time.monotonic() + STARTUP_TIMEOUT_SECS
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"bot exited on startup:\n{self._diagnostics()}")
            try:
                if requests.get(f"{self.url}/api/status", timeout=1).ok:
                    return
            except requests.ConnectionError:
                pass
            time.sleep(0.1)
        self.stop()
        raise RuntimeError(
            f"bot didn't start in {STARTUP_TIMEOUT_SECS}s:\n{self._diagnostics()}"
        )

    def stop(self) -> None:
        if self.proc is None or self.proc.poll() is not None:
            return
        os.killpg(self.proc.pid, signal.SIGTERM)
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(self.proc.pid, signal.SIGKILL)
            self.proc.wait()

    def _diagnostics(self) -> str:
        stderr = ""
        if self.proc and self.proc.stderr and self.proc.poll() is not None:
            stderr = self.proc.stderr.read().decode(errors="replace")[-4000:]
        log_file = self.home / "logs" / "app.log"
        log = log_file.read_text(errors="replace")[-4000:] if log_file.exists() else ""
        return f"--- stderr ---\n{stderr}\n--- app.log ---\n{log}"


@pytest.fixture
def bot_unstarted(tmp_path, fake_llm, request):
    """The bot, not started yet: seed conversations, then call ``start()``."""
    server = BotServer(tmp_path / "home", fake_llm)
    server.home.mkdir()
    yield server
    server.stop()
    if getattr(request.node, "rep_call", None) and request.node.rep_call.failed:
        print(server._diagnostics())  # pylint: disable=protected-access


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

    def open(self) -> ChatPage:
        self.page.goto(self.bot.url)
        self.wait_connected()
        return self

    def wait_connected(self) -> None:
        # The status dot reads "connected" (or "thinking" mid-turn) once the
        # WebSocket is open; the history then loads on top of the replay.
        expect(self.page.locator("#status-dot")).to_have_class(
            re.compile(r"\b(connected|thinking)\b")
        )
        expect(self.conversations.first).to_be_visible()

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

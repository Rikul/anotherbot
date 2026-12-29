import pytest

from app import config
from app.infra import memory_store, restart, skills


def pytest_collection_modifyitems(items):
    """Run the browser tests (marker ``e2e``) last.

    Playwright's sync API keeps an event loop running on the main thread from
    its first use until the session ends, so any asyncio test after it fails
    with "cannot be called from a running event loop".
    """
    items.sort(key=lambda item: item.get_closest_marker("e2e") is not None)

# Every env var app.config.load() reads. Cleared before each test so values from
# the developer's shell or a .env file (load_dotenv runs when app.main is
# imported) can't leak into tests; tests opt in with monkeypatch.setenv().
CONFIG_ENV_VARS = (
    "LLM_API_KEY",
    "LLM_BASE_URL",
    "LLM_MODEL",
    "MAX_ITERATIONS",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_ALLOW_FROM",
    "DISCORD_BOT_TOKEN",
    "DISCORD_ALLOW_FROM",
    "SLACK_BOT_TOKEN",
    "SLACK_APP_TOKEN",
    "SLACK_ALLOW_FROM",
    "WEBSOCKET_HOST",
    "WEBSOCKET_PORT",
    "WEB_PASSWORD",
)


@pytest.fixture(autouse=True)
def isolated_config_env(monkeypatch):
    """Start every test with no config env vars and restore app.config afterwards."""
    for name in CONFIG_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "_config", dict(config._config))
    restart.reset()
    yield
    restart.reset()


@pytest.fixture(autouse=True)
def isolated_memory_db(monkeypatch, tmp_path_factory):
    """Point long-term memory at a temp db: the system prompt reads it on every turn."""
    monkeypatch.setattr(
        memory_store, "DB_PATH", tmp_path_factory.mktemp("memory") / "memory.db"
    )


@pytest.fixture(autouse=True)
def isolated_user_skills(monkeypatch, tmp_path_factory):
    """Point user skills at an empty temp dir, so ~/.anotherbot/skills can't leak in."""
    monkeypatch.setattr(skills, "USER_SKILLS_DIR", tmp_path_factory.mktemp("skills"))

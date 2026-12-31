from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest

from app.bg_server import start_server


def _make_config(telegram_token=None, discord_token=None):
    """Build a mock config that returns only the configured channels."""
    mock_config = MagicMock()
    mock_config.PROJECT_HOME = MagicMock()

    active = {}
    if telegram_token:
        active["telegram"] = True
        mock_config.telegram.get.side_effect = lambda key, default=None: {
            "BOT_TOKEN": telegram_token,
            "ALLOW_FROM": [],
        }.get(key, default)

    if discord_token:
        active["discord"] = True
        mock_config.discord.get.side_effect = lambda key, default=None: {
            "TOKEN": discord_token,
        }.get(key, default)

    mock_config.get.side_effect = lambda key: active.get(key)
    return mock_config


@pytest.mark.asyncio
async def test_start_server_discord_only_starts_discord_agent():
    mock_gather = AsyncMock()
    mock_config = _make_config(discord_token="discord-token")

    with (
        patch("app.bg_server.config", mock_config),
        patch("app.bg_server.os.chdir"),
        patch("app.channels.discord.DiscordChannel") as MockDC,
        patch("app.bg_server.BackgroundAgent") as MockAgent,
        patch("app.bg_server.ScheduledTasks"),
        patch("app.bg_server.MessageQueue") as MockMQ,
        patch("asyncio.gather", mock_gather),
    ):
        mock_dc = MockDC.return_value
        mock_mq = MockMQ.return_value

        await start_server()

    MockDC.assert_called_once_with(mock_mq, token="discord-token", allow_from=[])
    MockAgent.assert_called_once_with(mq=mock_mq, channel=mock_dc, max_iterations=ANY)
    assert mock_gather.called


@pytest.mark.asyncio
async def test_start_server_discord_only_no_telegram_crash():
    """start_server must not AttributeError on config.telegram when only Discord is set."""
    mock_gather = AsyncMock()
    mock_config = _make_config(discord_token="discord-token")
    # config.telegram is not set — accessing it should not be reached
    del mock_config.telegram

    with (
        patch("app.bg_server.config", mock_config),
        patch("app.bg_server.os.chdir"),
        patch("app.channels.discord.DiscordChannel"),
        patch("app.bg_server.BackgroundAgent"),
        patch("app.bg_server.ScheduledTasks"),
        patch("app.bg_server.MessageQueue"),
        patch("asyncio.gather", mock_gather),
    ):
        await start_server()  # must not raise


@pytest.mark.asyncio
async def test_start_server_discord_only_gather_excludes_telegram():
    mock_gather = AsyncMock()
    mock_config = _make_config(discord_token="discord-token")

    with (
        patch("app.bg_server.config", mock_config),
        patch("app.bg_server.os.chdir"),
        patch("app.channels.discord.DiscordChannel") as MockDC,
        patch("app.bg_server.BackgroundAgent") as MockAgent,
        patch("app.bg_server.ScheduledTasks"),
        patch("app.bg_server.MessageQueue") as MockMQ,
        patch("asyncio.gather", mock_gather),
    ):
        mock_dc = MockDC.return_value
        mock_agent = MockAgent.return_value
        mock_mq = MockMQ.return_value

        await start_server()

    # tasks.run + discord run_polling + discord process_incoming + discord process_outgoing = 4
    coros = mock_gather.call_args[0]
    assert len(coros) == 4
    mock_dc.run_polling.assert_called_once()
    mock_agent.process_incoming.assert_called_once()
    mock_mq.process_outgoing.assert_called_once()


@pytest.mark.asyncio
async def test_start_server_exits_when_no_channels_configured():
    mock_gather = AsyncMock()
    mock_config = _make_config()  # neither telegram nor discord

    with (
        patch("app.bg_server.config", mock_config),
        patch("app.bg_server.os.chdir"),
        patch("asyncio.gather", mock_gather),
    ):
        await start_server()

    mock_gather.assert_not_called()


@pytest.mark.asyncio
async def test_start_server_both_channels_uses_separate_mqs():
    mock_gather = AsyncMock()
    mock_config = _make_config(telegram_token="tg-token", discord_token="discord-token")
    mq_instances = []

    def make_mq():
        mq = MagicMock()
        mq_instances.append(mq)
        return mq

    with (
        patch("app.bg_server.config", mock_config),
        patch("app.bg_server.os.chdir"),
        patch("app.channels.telegram.TelegramChannel"),
        patch("app.channels.discord.DiscordChannel"),
        patch("app.bg_server.BackgroundAgent"),
        patch("app.bg_server.ScheduledTasks"),
        patch("app.bg_server.MessageQueue", side_effect=make_mq),
        patch("asyncio.gather", mock_gather),
    ):
        await start_server()

    # One MQ per channel
    assert len(mq_instances) == 2
    assert mq_instances[0] is not mq_instances[1]


@pytest.mark.asyncio
async def test_start_server_discord_missing_token_skips_channel():
    mock_gather = AsyncMock()
    mock_config = _make_config(discord_token=None)
    mock_config.get.side_effect = lambda key: {"discord": True}.get(key)
    mock_config.discord.get.side_effect = lambda key, default=None: (
        None
    )  # TOKEN missing

    with (
        patch("app.bg_server.config", mock_config),
        patch("app.bg_server.os.chdir"),
        patch("asyncio.gather", mock_gather),
    ):
        await start_server()

    mock_gather.assert_not_called()


# --- web channel auth guard (config from env vars) ---


def _closing_gather():
    """Mock asyncio.gather that closes the coroutines it receives (they're never run)."""

    async def gather(*coros, **kwargs):
        for c in coros:
            c.close()

    return AsyncMock(side_effect=gather)


def _web_server_patches():
    return [
        patch("app.bg_server.os.chdir"),
        patch("app.bg_server.BackgroundAgent"),
        patch("app.bg_server.ScheduledTasks"),
    ]


@pytest.mark.asyncio
async def test_exposed_web_without_password_is_skipped_and_server_exits(monkeypatch):
    from app import config

    monkeypatch.setenv("WEBSOCKET_HOST", "0.0.0.0")
    config.load()
    mock_gather = _closing_gather()
    patches = _web_server_patches()
    for p in patches:
        p.start()
    try:
        with patch("asyncio.gather", mock_gather):
            await start_server()
    finally:
        for p in patches:
            p.stop()
    mock_gather.assert_not_called()  # web was the only channel


@pytest.mark.asyncio
async def test_exposed_web_without_password_keeps_other_channels(monkeypatch):
    from app import config

    monkeypatch.setenv("WEBSOCKET_HOST", "0.0.0.0")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "discord-token")
    config.load()
    mock_gather = _closing_gather()
    patches = _web_server_patches()
    for p in patches:
        p.start()
    try:
        with (
            patch("app.channels.discord.DiscordChannel"),
            patch("app.channels.web_channel.WebChannel.run_polling") as web_polling,
            patch("asyncio.gather", mock_gather),
        ):
            await start_server()
    finally:
        for p in patches:
            p.stop()
    assert mock_gather.called
    web_polling.assert_not_called()


@pytest.mark.asyncio
async def test_exposed_web_with_password_starts(monkeypatch):
    from app import config
    from app.channels.web_auth import WebAuthMiddleware

    monkeypatch.setenv("WEBSOCKET_HOST", "0.0.0.0")
    monkeypatch.setenv("WEB_PASSWORD", "s3cret")
    config.load()
    mock_gather = _closing_gather()
    patches = _web_server_patches()
    for p in patches:
        p.start()
    try:
        started = []

        async def fake_run_polling(self):
            pass

        def record(self):
            started.append(self)
            return fake_run_polling(self)

        with (
            patch("app.channels.web_channel.WebChannel.run_polling", record),
            patch("asyncio.gather", mock_gather),
        ):
            await start_server()
    finally:
        for p in patches:
            p.stop()
    assert mock_gather.called
    assert len(started) == 1
    assert isinstance(started[0]._asgi_app, WebAuthMiddleware)


@pytest.mark.asyncio
async def test_scheduled_tasks_gets_channels_keyed_by_delivery_channel_string():
    """ScheduledTasks looks up mqs/channels by the task's delivery_channel string
    ("telegram", "discord", "web"), so the keys must be plain strings, not ChannelType members."""
    mock_config = _make_config(telegram_token="tg-token", discord_token="discord-token")
    mq_instances = []

    def make_mq():
        mq = MagicMock()
        mq_instances.append(mq)
        return mq

    with (
        patch("app.bg_server.config", mock_config),
        patch("app.bg_server.os.chdir"),
        patch("app.channels.telegram.TelegramChannel") as MockTG,
        patch("app.channels.discord.DiscordChannel") as MockDC,
        patch("app.bg_server.BackgroundAgent"),
        patch("app.bg_server.ScheduledTasks") as MockTasks,
        patch("app.bg_server.MessageQueue", side_effect=make_mq),
        patch("asyncio.gather", AsyncMock()),
    ):
        await start_server()

    kwargs = MockTasks.call_args.kwargs
    assert set(kwargs["mqs"]) == {"telegram", "discord"}
    assert set(kwargs["channels"]) == {"telegram", "discord"}
    assert kwargs["channels"].get("telegram") is MockTG.return_value
    assert kwargs["channels"].get("discord") is MockDC.return_value
    tg_mq, dc_mq = mq_instances
    assert kwargs["mqs"].get("telegram") is tg_mq
    assert kwargs["mqs"].get("discord") is dc_mq


def test_telegram_channel_gets_the_agents_command_registry(monkeypatch):
    from app import config
    from app.bg_server import telegram_channel_agent

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    config.load()
    with (
        patch("app.bg_server.BackgroundAgent") as MockAgent,
        patch("app.channels.telegram.ApplicationBuilder"),
    ):
        channel, agent, _ = telegram_channel_agent()
    assert agent is MockAgent.return_value
    assert channel.commands is agent.registry  # published as the command menu


def test_web_channel_gets_the_agents_command_registry(monkeypatch):
    from app import config
    from app.bg_server import web_channel_agent

    monkeypatch.setenv("WEBSOCKET_HOST", "127.0.0.1")
    config.load()
    with patch("app.bg_server.BackgroundAgent") as MockAgent:
        channel, agent, _ = web_channel_agent()
    assert agent is MockAgent.return_value
    assert channel.commands is agent.registry  # listed by /api/commands


# --- restart ---


@pytest.mark.asyncio
async def test_restart_request_cancels_channels_and_returns():
    """/restart or SIGHUP: start_server waits for idle, stops every channel task and returns."""
    import asyncio

    from app.infra import restart

    cancelled = []

    async def forever(name):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(name)

    mock_config = _make_config(discord_token="discord-token")
    with (
        patch("app.bg_server.config", mock_config),
        patch("app.bg_server.os.chdir"),
        patch("app.channels.discord.DiscordChannel") as MockDC,
        patch("app.bg_server.BackgroundAgent") as MockAgent,
        patch("app.bg_server.ScheduledTasks") as MockTasks,
        patch("app.bg_server.MessageQueue") as MockMQ,
        patch("app.bg_server.restart.wait_until_idle", AsyncMock()) as idle,
    ):
        MockDC.return_value.run_polling = lambda: forever("polling")
        MockAgent.return_value.process_incoming = lambda: forever("incoming")
        MockTasks.return_value.run = lambda: forever("tasks")
        MockMQ.return_value.process_outgoing = lambda: forever("outgoing")
        asyncio.get_running_loop().call_later(0.05, restart.request_restart)
        await asyncio.wait_for(start_server(), 5)

    idle.assert_awaited_once()
    assert sorted(cancelled) == ["incoming", "outgoing", "polling", "tasks"]
    assert restart.requested()


@pytest.mark.asyncio
async def test_sighup_requests_restart():
    import asyncio
    import os
    import signal

    from app.infra import restart

    mock_config = _make_config(discord_token="discord-token")

    async def gather(*coros, **kwargs):
        for c in coros:
            c.close()
        os.kill(os.getpid(), signal.SIGHUP)
        await asyncio.Event().wait()

    previous = signal.getsignal(signal.SIGHUP)

    with (
        patch("app.bg_server.config", mock_config),
        patch("app.bg_server.os.chdir"),
        patch("app.channels.discord.DiscordChannel"),
        patch("app.bg_server.BackgroundAgent"),
        patch("app.bg_server.ScheduledTasks"),
        patch("app.bg_server.MessageQueue"),
        patch("app.bg_server.restart.wait_until_idle", AsyncMock()),
        patch("asyncio.gather", AsyncMock(side_effect=gather)),
    ):
        try:
            await asyncio.wait_for(start_server(), 5)
        finally:
            signal.signal(signal.SIGHUP, previous)

    assert restart.requested()


# --- desktop app's server ---


def test_web_settings_replace_the_configured_web_channel(monkeypatch):
    """The desktop app's settings start the web channel even with WEBSOCKET_HOST unset."""
    from app import config
    from app.bg_server import WebSettings, web_channel_agent

    config.load()
    settings = WebSettings(host="127.0.0.1", port=4321, password="secret")
    with patch("app.bg_server.BackgroundAgent"):
        channel, _, _ = web_channel_agent(settings)
    assert (channel.host, channel.port, channel.password) == (
        "127.0.0.1",
        4321,
        "secret",
    )


@pytest.mark.asyncio
async def test_desktop_server_runs_only_the_web_channel(monkeypatch):
    """No bots or scheduler (they'd clash with a background server), no PID file, no SIGHUP."""
    from app.bg_server import WebSettings

    mock_config = _make_config(telegram_token="t", discord_token="d")
    web = (MagicMock(), MagicMock(), MagicMock())
    with (
        patch("app.bg_server.config", mock_config),
        patch("app.bg_server.os.chdir"),
        patch("app.bg_server.telegram_channel_agent") as tg,
        patch("app.bg_server.discord_channel_agent") as dc,
        patch("app.bg_server.web_channel_agent", return_value=web) as wc,
        patch("app.bg_server.ScheduledTasks") as scheduler,
        patch("app.bg_server._write_pid_file") as pid,
        patch("app.bg_server.restart.install_sighup_handler") as sighup,
        patch("asyncio.gather", AsyncMock()),
    ):
        settings = WebSettings(host="127.0.0.1", port=1, password="p")
        await start_server(desktop_web=settings)

    wc.assert_called_once_with(settings)
    tg.assert_not_called()
    dc.assert_not_called()
    pid.assert_not_called()
    sighup.assert_not_called()
    scheduler.assert_not_called()  # the background server's job


@pytest.mark.asyncio
async def test_cancelled_server_waits_for_channels_to_shut_down():
    """Cancelling start_server lets each channel finish its shutdown (uvicorn closing WebSockets)."""
    import asyncio

    finished = []

    async def channel():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)  # graceful shutdown
            finished.append(True)
            raise

    web = (MagicMock(), MagicMock(), MagicMock())
    web[0].run_polling = channel
    web[1].process_incoming = AsyncMock()
    web[2].process_outgoing = AsyncMock()
    tasks = MagicMock()
    tasks.return_value.run = AsyncMock()
    from app.bg_server import WebSettings

    with (
        patch("app.bg_server.os.chdir"),
        patch("app.bg_server.web_channel_agent", return_value=web),
        patch("app.bg_server.ScheduledTasks", tasks),
    ):
        server = asyncio.ensure_future(
            start_server(desktop_web=WebSettings("127.0.0.1", 1, "p"))
        )
        await asyncio.sleep(0.05)
        server.cancel()
        with pytest.raises(asyncio.CancelledError):
            await server
    assert finished == [True]


@pytest.mark.asyncio
async def test_shutdown_wait_is_bounded(monkeypatch):
    """A channel that ignores cancellation can't hang start_server's shutdown."""
    import asyncio

    from app.bg_server import WebSettings

    release = asyncio.Event()

    async def stubborn():
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                pass  # ignores the cancel

    web = (MagicMock(), MagicMock(), MagicMock())
    web[0].run_polling = stubborn
    web[1].process_incoming = AsyncMock()
    web[2].process_outgoing = AsyncMock()
    real_wait = asyncio.wait

    async def short_wait(fs, timeout=None, **kw):
        return await real_wait(fs, timeout=0.1 if timeout else None, **kw)

    with (
        patch("app.bg_server.os.chdir"),
        patch("app.bg_server.web_channel_agent", return_value=web),
        patch("app.bg_server.asyncio.wait", short_wait),
    ):
        server = asyncio.ensure_future(
            start_server(desktop_web=WebSettings("127.0.0.1", 1, "p"))
        )
        await asyncio.sleep(0.05)
        server.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(server, 2)
    release.set()
    await asyncio.sleep(0)

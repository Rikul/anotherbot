from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.channels.channel import ChannelType
from app.channels.message import OutgoingMessage
from app.channels.message_queue import MessageQueue
from app.channels.telegram import TelegramChannel


def make_telegram_channel(allow_from=None):
    mq = MessageQueue()
    with patch("app.channels.telegram.ApplicationBuilder"):
        tc = TelegramChannel(mq=mq, bot_token="test-token", allow_from=allow_from)
    return tc, mq


# --- Initialization ---


def test_registers_delivery_function():
    mq = MessageQueue()
    with patch("app.channels.telegram.ApplicationBuilder"):
        tc = TelegramChannel(mq=mq, bot_token="test-token")
    # register(self, fn) uses the channel object as the key
    assert tc in mq._delivery
    assert mq._delivery[tc].__func__ is TelegramChannel.send_message


def test_stores_bot_token_and_allow_from():
    tc, _ = make_telegram_channel(allow_from=[111, 222])
    assert tc.bot_token == "test-token"
    assert tc.allow_from == [111, 222]


def test_allow_from_defaults_to_empty_list():
    tc, _ = make_telegram_channel()
    assert tc.allow_from == []


# --- send_message ---


@pytest.mark.asyncio
async def test_send_message_sends_to_correct_chat():
    tc, _ = make_telegram_channel()
    tc.app = MagicMock()
    tc.app.bot.send_message = AsyncMock()

    msg = OutgoingMessage(
        content="hi", channel=ChannelType.TELEGRAM, metadata={"chat_id": 42}
    )
    await tc.send_message(msg)

    tc.app.bot.send_message.assert_called_once_with(chat_id=42, text="hi")


@pytest.mark.asyncio
async def test_send_message_skips_when_no_chat_id(caplog):
    import logging

    tc, _ = make_telegram_channel()
    tc.app = MagicMock()
    tc.app.bot.send_message = AsyncMock()

    msg = OutgoingMessage(content="hi", channel=ChannelType.TELEGRAM, metadata={})
    with caplog.at_level(logging.ERROR):
        await tc.send_message(msg)

    tc.app.bot.send_message.assert_not_called()
    assert "no chat_id" in caplog.text


# --- process_message ---


def make_update(text="hello", user_id=123, chat_id=456):
    update = MagicMock()
    update.effective_user.id = user_id
    update.effective_chat.id = chat_id
    update.message.text = text
    update.message.reply_text = AsyncMock()
    update.effective_message = update.message
    return update


@pytest.mark.asyncio
async def test_process_message_puts_to_incoming_queue():
    tc, mq = make_telegram_channel()
    update = make_update(text="do something", user_id=1, chat_id=10)

    await tc.process_message(update, AsyncMock())

    assert not mq.incoming.empty()
    msg = await mq.incoming.get()
    assert msg.content == "do something"
    assert msg.channel == ChannelType.TELEGRAM
    assert msg.metadata == {"chat_id": 10}


@pytest.mark.asyncio
async def test_process_message_rejects_unauthorized_user():
    tc, mq = make_telegram_channel(allow_from=[999])
    update = make_update(user_id=123)

    await tc.process_message(update, MagicMock())

    assert mq.incoming.empty()
    update.message.reply_text.assert_called_once()
    assert "not authorized" in update.message.reply_text.call_args[0][0]


@pytest.mark.asyncio
async def test_process_message_allows_when_allow_from_empty():
    tc, mq = make_telegram_channel(allow_from=[])
    update = make_update(user_id=999, text="hi")

    await tc.process_message(update, AsyncMock())

    assert not mq.incoming.empty()


@pytest.mark.asyncio
async def test_process_message_rejects_empty_text():
    tc, mq = make_telegram_channel()
    update = make_update(text="   ")

    await tc.process_message(update, MagicMock())

    assert mq.incoming.empty()
    update.message.reply_text.assert_called_once()


@pytest.mark.asyncio
async def test_process_message_rejects_non_text_message():
    tc, mq = make_telegram_channel()
    update = make_update()
    update.message.text = None  # no text

    await tc.process_message(update, MagicMock())

    assert mq.incoming.empty()
    update.message.reply_text.assert_called_once()


# --- /command@bot ---


@pytest.mark.asyncio
async def test_command_with_this_bots_name_runs_without_it():
    tc, mq = make_telegram_channel()
    tc.app = MagicMock()
    tc.app.bot.username = "MyBot"

    await tc.command_handler(make_update(text="/model@mybot gpt-4"), MagicMock())

    assert (await mq.incoming.get()).content == "/model gpt-4"


@pytest.mark.asyncio
async def test_channel_handled_command_with_this_bots_name_is_answered_here():
    tc, mq = make_telegram_channel()
    tc.app = MagicMock()
    tc.app.bot.username = "mybot"
    tc.send_message = AsyncMock()

    await tc.command_handler(make_update(text="/stop@mybot"), MagicMock())

    assert tc.has_stopped is True
    assert mq.incoming.empty()


@pytest.mark.asyncio
async def test_command_for_another_bot_is_ignored():
    tc, mq = make_telegram_channel()
    tc.app = MagicMock()
    tc.app.bot.username = "mybot"
    tc.send_message = AsyncMock()

    await tc.command_handler(make_update(text="/stop@otherbot"), MagicMock())

    assert tc.has_stopped is False
    assert mq.incoming.empty()
    tc.send_message.assert_not_called()


@pytest.mark.parametrize(
    "text, expected",
    [
        ("/tg_code_review", "/code-review"),
        ("/tg_code_review fix  this", "/code-review fix  this"),
        ("/tg_code_review@mybot fix this", "/code-review fix this"),
        ("/tg_long_multi_word", "/long-multi-word"),
        ("/status tg_keep_this", "/status tg_keep_this"),
    ],
)
@pytest.mark.asyncio
async def test_menu_names_become_the_real_command(text, expected):
    tc, mq = make_telegram_channel()
    tc.app = MagicMock()
    tc.app.bot.username = "mybot"

    await tc.command_handler(make_update(text=text), MagicMock())

    assert (await mq.incoming.get()).content == expected


def test_every_shipped_skill_can_be_run_from_its_menu_entry():
    """The real skills, through the menu name and back to the agent's dispatch."""
    from app.channels.commands import CommandRegistry
    from app.channels.telegram import _from_menu_name, bot_commands
    from app.infra import skills

    menu = {c.command for c in bot_commands(CommandRegistry())}
    for name in skills.discover_skills():
        assert (entry := name.replace("-", "_")) in menu or f"tg_{entry}" in menu
    assert "tg_code_review" in menu
    prompt = skills.skill_invocation(_from_menu_name("/tg_code_review check this"))
    assert prompt.startswith('Use the "code-review" skill')


# --- command menu ---


def _registry(*names):
    from app.channels.commands import BotCommand as Cmd
    from app.channels.commands import CommandRegistry

    registry = CommandRegistry()
    for name in names:
        registry.register(Cmd(name, f"{name} help", AsyncMock()))
    return registry


def _skill(monkeypatch, *names):
    monkeypatch.setattr(
        "app.channels.commands.skills.discover_skills",
        lambda: {n: SimpleNamespace(name=n, description="d" * 400) for n in names},
    )


def test_bot_commands_lists_commands_whoami_and_valid_skills(monkeypatch):
    from app.channels.telegram import bot_commands

    _skill(monkeypatch, "planning", "code-review", "status")
    commands = bot_commands(_registry("status", "help", "whoami"))

    # status: the command shadows the skill.
    assert [c.command for c in commands] == [
        "status",
        "help",
        "whoami",
        "planning",
        "tg_code_review",
    ]
    assert commands[0].description == "status help"
    assert len(commands[-1].description) <= 40


@pytest.mark.parametrize(
    "description, expected",
    [
        ("Show available commands.", "Show available commands"),
        ("Get or set model. Usage: /model [name]", "Get or set model"),
        ("skill: Review code for real bugs - the local tree", "Review code for real bugs"),
        (
            "Read files and git, plus its own todo list; no file writes",
            "Read files and git, plus its own todo…",
        ),
        ("x" * 60, "…"),
    ],
)
def test_menu_description_is_short_enough_to_leave_room_for_the_name(
    description, expected
):
    from app.channels.telegram import _menu_description

    short = _menu_description(description)
    assert len(short) <= 40
    if expected != "…":
        assert short == expected
    assert short.strip("…")  # never empty: Telegram rejects that


@pytest.mark.parametrize("description", ["", " ", ".", "...", " - x"])
def test_a_skill_without_a_usable_description_doesnt_break_the_menu(
    monkeypatch, description
):
    """Telegram rejects the whole list if one description is empty."""
    from app.channels.commands import CommandRegistry
    from app.channels.telegram import bot_commands

    monkeypatch.setattr(
        "app.channels.commands.skills.discover_skills",
        lambda: {"notes": SimpleNamespace(name="notes", description=description)},
    )
    commands = bot_commands(CommandRegistry())
    entries = [(c.command, c.description) for c in commands]
    assert ("notes", "<no description>") in entries


def test_bot_commands_leaves_out_a_name_too_long_for_telegram(monkeypatch):
    from app.channels.telegram import bot_commands

    _skill(monkeypatch, "a-" + "b" * 27, "a-" + "b" * 28)  # 32 and 33 with tg_
    commands = bot_commands(_registry())
    assert [c.command for c in commands] == ["tg_a_" + "b" * 27]


def test_bot_commands_stays_within_telegrams_limit(monkeypatch):
    from app.channels.telegram import bot_commands

    _skill(monkeypatch)
    assert len(bot_commands(_registry(*(f"c{i}" for i in range(120))))) == 100


def test_every_real_command_is_accepted_by_telegram(monkeypatch):
    """A hyphen in a built-in command would silently drop it from the menu."""
    from app.channels.commands import build_command_registry
    from app.channels.telegram import bot_commands

    _skill(monkeypatch)
    registry = build_command_registry(MagicMock())
    shown = {c.command for c in bot_commands(registry)}
    assert {c.name for c in registry.list()} <= shown


@pytest.mark.asyncio
async def test_publish_clears_narrower_scopes_before_setting_the_menu(monkeypatch):
    from telegram import BotCommandScopeAllPrivateChats, BotCommandScopeChat

    _skill(monkeypatch)
    tc, _ = make_telegram_channel(allow_from=[42])
    tc.commands = _registry("help")
    calls = MagicMock()
    tc.app = MagicMock()
    calls.delete = AsyncMock()
    calls.set = AsyncMock()
    tc.app.bot.delete_my_commands = calls.delete
    tc.app.bot.set_my_commands = calls.set

    await tc._publish_commands()

    scopes = [c.kwargs["scope"] for c in calls.delete.call_args_list]
    assert BotCommandScopeAllPrivateChats() in scopes
    assert BotCommandScopeChat(42) in scopes
    assert [c[0] for c in calls.mock_calls][-1] == "set"  # after every delete
    sent = calls.set.call_args.args[0]
    assert [c.command for c in sent] == ["help"]


@pytest.mark.asyncio
async def test_publish_failure_does_not_stop_the_bot(monkeypatch, caplog):
    from telegram.error import BadRequest, NetworkError

    _skill(monkeypatch)
    tc, _ = make_telegram_channel(allow_from=[42])
    tc.commands = _registry("help")
    tc.app = MagicMock()
    tc.app.bot.delete_my_commands = AsyncMock(side_effect=BadRequest("Chat not found"))
    tc.app.bot.set_my_commands = AsyncMock(side_effect=NetworkError("down"))

    await tc._publish_commands()  # doesn't raise

    tc.app.bot.set_my_commands.assert_awaited_once()  # tried despite the deletes
    assert "command menu" in caplog.text


@pytest.mark.asyncio
async def test_run_polling_publishes_commands_and_still_shuts_down(monkeypatch):
    import asyncio

    _skill(monkeypatch)
    tc, _ = make_telegram_channel()
    tc.commands = _registry("help")
    tc.app = AsyncMock()

    task = asyncio.ensure_future(tc.run_polling())
    await asyncio.sleep(0.05)
    tc.app.bot.set_my_commands.assert_awaited_once()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    tc.app.shutdown.assert_awaited_once()


# --- error_handler ---


@pytest.mark.asyncio
async def test_error_handler_notifies_user_on_chat_update():
    tc, _ = make_telegram_channel()
    from telegram import Update as TelegramUpdate

    update = MagicMock(spec=TelegramUpdate)
    update.effective_message.reply_text = AsyncMock()
    context = MagicMock()
    context.error = RuntimeError("boom")

    await tc.error_handler(update, context)

    update.effective_message.reply_text.assert_called_once()
    assert "error" in update.effective_message.reply_text.call_args[0][0].lower()


# --- command_handler ---


@pytest.mark.asyncio
async def test_stop_sets_has_stopped():
    tc, mq = make_telegram_channel()
    tc.send_message = AsyncMock()

    await tc.command_handler(make_update(text="/stop"), MagicMock())

    assert tc.has_stopped is True
    assert mq.incoming.empty()
    tc.send_message.assert_called_once()


@pytest.mark.asyncio
async def test_clear_stopped_resets_state():
    tc, _ = make_telegram_channel()
    tc.stopped = True
    assert tc.has_stopped is True

    tc.clear_stopped()
    assert tc.has_stopped is False


@pytest.mark.asyncio
async def test_command_handler_whoami_replies_with_user_info():
    tc, _ = make_telegram_channel()
    tc.send_message = AsyncMock()

    await tc.command_handler(make_update(text="/whoami", user_id=42), MagicMock())

    tc.send_message.assert_called_once()
    text = tc.send_message.call_args[0][0].content
    assert "42" in text


@pytest.mark.asyncio
async def test_command_handler_dispatches_with_args():
    tc, mq = make_telegram_channel()
    tc.send_message = AsyncMock()

    await tc.command_handler(make_update(text="/model gpt-4"), MagicMock())

    assert not mq.incoming.empty()
    msg = await mq.incoming.get()
    assert msg.content == "/model gpt-4"


# --- error_handler ---


@pytest.mark.asyncio
async def test_error_handler_handles_non_update_object():
    tc, _ = make_telegram_channel()
    context = MagicMock()
    context.error = RuntimeError("boom")

    # Should not raise even when update is not a Telegram Update
    await tc.error_handler("not-an-update", context)

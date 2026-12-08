"""Telegram channel, built on python-telegram-bot (long polling)."""

import asyncio
import logging
import re

from telegram import (
    BotCommand,
    BotCommandScopeAllChatAdministrators,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChat,
    Update,
    constants,
)
from telegram.error import TelegramError
from telegram.ext import (
    ApplicationBuilder,
    ContextTypes,
    MessageHandler,
    filters,
)

from .message_queue import MessageQueue
from .channel import Channel, ChannelType
from .commands import CommandRegistry, skill_completions
from .message import OutgoingMessage, IncomingMessage

log = logging.getLogger(__name__)

MAX_TG_LENGTH = 2048
_COMMAND_NAME_RE = re.compile(r"^[a-z0-9_]{1,32}$")
_MENU_DESCRIPTION_CHARS = 40
_NO_DESCRIPTION = "<no description>"  # Telegram rejects an empty one
_HYPHEN_PREFIX = "tg_"  # Telegram rejects hyphens: code-review is tg_code_review


def _menu_name(name: str) -> str:
    """``name`` as Telegram accepts it."""
    return f"{_HYPHEN_PREFIX}{name.replace('-', '_')}" if "-" in name else name


def _from_menu_name(content: str) -> str:
    """Undo ``_menu_name`` in a command. Skill names have no underscores."""
    first = content.split(maxsplit=1)[0] if content else ""
    if not first.startswith(f"/{_HYPHEN_PREFIX}"):
        return content
    name = first[len(_HYPHEN_PREFIX) + 1 :].replace("_", "-")
    return f"/{name}{content[len(first) :]}"


def _menu_description(description: str) -> str:
    """First clause, short: in the menu a long description hides the command name."""
    text = description.removeprefix("skill: ")
    text = re.split(r"(?<=[.;])\s| - ", text, maxsplit=1)[0].strip(" .;")
    if len(text) <= _MENU_DESCRIPTION_CHARS:
        return text
    cut = text[: _MENU_DESCRIPTION_CHARS - 1].rsplit(" ", 1)[0]
    return f"{cut.rstrip(' ,')}…"


def bot_commands(registry: CommandRegistry) -> list[BotCommand]:
    """The command menu: registered commands, ``/whoami``, then skills.

    A name too long for Telegram is left out (it still works when typed).
    """
    entries = [(c.name, c.description) for c in registry.list()]
    entries.append(("whoami", "Show your Telegram user ID."))
    entries += [(n, d) for n, d in skill_completions(registry) if n != "whoami"]
    commands = [
        BotCommand(_menu_name(name), _menu_description(description) or _NO_DESCRIPTION)
        for name, description in entries
        if _COMMAND_NAME_RE.match(_menu_name(name))
    ]
    if len(commands) > constants.BotCommandLimit.MAX_COMMAND_NUMBER:
        log.warning(
            "Telegram allows %d commands; leaving out %d",
            constants.BotCommandLimit.MAX_COMMAND_NUMBER,
            len(commands) - constants.BotCommandLimit.MAX_COMMAND_NUMBER,
        )
    return commands[: constants.BotCommandLimit.MAX_COMMAND_NUMBER]


class TelegramChannel(Channel):
    """Telegram bot front end.

    Only users in ``allow_from`` may talk to the bot (an empty list allows
    everyone). ``/whoami`` and ``/stop`` are answered here; other commands and
    all text go to the agent via the message queue.
    """

    def __init__(
        self, mq: MessageQueue, bot_token: str, allow_from: list[int] = None
    ) -> None:
        self.bot_token = bot_token
        self.allow_from = allow_from or []
        self.mq = mq
        self.stopped = False
        self.app = None  # telegram Application, built in start()
        self.commands: CommandRegistry | None = None  # for the command menu
        mq.register(self, self.send_message)

    @property
    def has_stopped(self) -> bool:
        return self.stopped

    def clear_stopped(self) -> None:
        self.stopped = False

    @property
    def channel_type(self) -> ChannelType:
        return ChannelType.TELEGRAM

    @property
    def default_metadata(self) -> dict:
        return {"chat_id": self.allow_from[0]} if self.allow_from else {}

    async def error_handler(
        self, update: object, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        log.error("Telegram error:", exc_info=context.error)

        # optionally notify user if update was from a chat
        if isinstance(update, Update) and update.effective_message:
            await update.effective_message.reply_text(
                "⚠ An error occurred, please try again."
            )

    async def command_handler(
        self, update: Update, _context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle ``/commands``: answer ``/whoami`` and ``/stop`` here, forward the rest."""
        user_id = update.effective_user.id if update.effective_user else None
        if user_id is None or (self.allow_from and user_id not in self.allow_from):
            log.warning(
                "Received message from unauthorized user id=%s, ignoring.", user_id
            )
            await update.message.reply_text(
                "Sorry, you are not authorized to use this bot."
            )
            return

        if update.message and update.message.text:
            content = self._without_bot_name(update.message.text.strip())
            if content is None:
                return
            content = _from_menu_name(content)
            if content.startswith("/"):
                cmd_name = content[1:].split(maxsplit=1)[0].lower()
                metadata = {"chat_id": update.effective_chat.id}
                if cmd_name == "whoami":
                    user = update.effective_user
                    text = (
                        f"Your user ID is {user.id} and your name is {user.first_name}."
                    )
                    await self.send_message(
                        OutgoingMessage(
                            content=text,
                            channel=ChannelType.TELEGRAM,
                            metadata=metadata,
                        )
                    )
                    return
                if cmd_name == "stop":
                    self.stopped = True
                    await self.send_message(
                        OutgoingMessage(
                            content="Stopped.",
                            channel=ChannelType.TELEGRAM,
                            metadata=metadata,
                        )
                    )
                    return
                await self.mq.incoming.put(
                    IncomingMessage(
                        content=content, channel=ChannelType.TELEGRAM, metadata=metadata
                    )
                )

    def _without_bot_name(self, content: str) -> str | None:
        """``/status@this_bot x`` as ``/status x``; ``None`` if for another bot.

        Telegram adds the bot's name to commands tapped in a group's menu.
        """
        first = content.split(maxsplit=1)[0] if content else ""
        name, at, target = first.partition("@")
        if not at:
            return content
        if target.lower() != (self.app.bot.username or "").lower():
            return None
        return name + content[len(first) :]

    async def send_message(self, message: OutgoingMessage) -> None:
        # Called by the MessageQueue for each outgoing message on this channel.
        # Replies go to the chat_id carried in the message metadata (the chat the
        # request came from, or the default chat for scheduled-task deliveries).
        chat_id = message.metadata.get("chat_id")
        if not chat_id:
            log.error("Cannot send Telegram message: no chat_id in message metadata")
            return
        log.info("Sending message to Telegram chat %s: %s", chat_id, message.content)
        for i in range(0, len(message.content), MAX_TG_LENGTH):
            chunk = message.content[i : i + MAX_TG_LENGTH]
            await self.app.bot.send_message(chat_id=chat_id, text=chunk)

    async def process_message(  # pylint: disable=arguments-differ  # PTB handler signature
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        user_id = update.effective_user.id if update.effective_user else None
        if user_id is None or (self.allow_from and user_id not in self.allow_from):
            log.warning(
                "Received message from unauthorized user id=%s, ignoring.", user_id
            )
            await update.message.reply_text(
                "Sorry, you are not authorized to use this bot."
            )
            return

        if update.message and update.message.text:
            content = update.message.text.strip()
            if content != "":
                await self.mq.incoming.put(
                    IncomingMessage(
                        content=content,
                        channel=ChannelType.TELEGRAM,
                        metadata={"chat_id": update.effective_chat.id},
                    )
                )
                await context.bot.send_chat_action(
                    chat_id=update.effective_chat.id, action=constants.ChatAction.TYPING
                )
            else:
                await update.message.reply_text("Please send a non-empty message.")
        else:
            await update.message.reply_text("Sorry, I can only process text messages.")

    def start(self) -> None:
        """Build the Telegram application and register the message, command and error handlers."""
        log.info("Starting Telegram channel...")

        self.app = (
            ApplicationBuilder()
            .token(self.bot_token)
            .connect_timeout(30)
            .read_timeout(30)
            .write_timeout(30)
            .build()
        )

        self.app.add_handler(MessageHandler(filters.COMMAND, self.command_handler))
        self.app.add_handler(
            MessageHandler(filters.TEXT & ~filters.COMMAND, self.process_message)
        )
        self.app.add_error_handler(self.error_handler)

    async def run_polling(self) -> None:
        """Poll Telegram for updates until cancelled, then shut the application down."""
        await self.app.initialize()
        await self.app.start()
        await self.app.updater.start_polling()
        try:
            await self._publish_commands()
            await asyncio.Event().wait()
        finally:
            await self.app.updater.stop()
            await self.app.stop()
            await self.app.shutdown()

    async def _publish_commands(self) -> None:
        """Set the bot's command menu. Best-effort: the bot works without one.

        Telegram keeps commands per scope, on the bot token, and a narrower
        scope wins over the default one. So commands an earlier app set on this
        token are cleared first, or they would keep hiding these.
        """
        if self.commands is None:
            return
        scopes = [
            BotCommandScopeAllPrivateChats(),
            BotCommandScopeAllGroupChats(),
            BotCommandScopeAllChatAdministrators(),
            *(BotCommandScopeChat(chat_id) for chat_id in self.allow_from),
        ]
        for scope in scopes:
            try:
                await self.app.bot.delete_my_commands(scope=scope)
            except TelegramError as e:  # e.g. a chat the bot hasn't seen yet
                log.debug("Couldn't clear Telegram commands for %s: %s", scope, e)
        try:
            await self.app.bot.set_my_commands(bot_commands(self.commands))
        except TelegramError as e:
            log.warning("Couldn't set the Telegram command menu: %s", e)

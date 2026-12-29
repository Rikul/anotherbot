"""Slack channel, built on slack-bolt in Socket Mode (no public webhook needed)."""

import logging
import re

from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp

from .channel import Channel, ChannelType
from .message import IncomingMessage, OutgoingMessage
from .message_queue import MessageQueue

log = logging.getLogger(__name__)

# chat.postMessage's text field takes far more, but long messages read badly.
MAX_SLACK_LENGTH = 3800

# Message events that aren't something the user said to the bot. Other
# subtypes (file_share, me_message, thread_broadcast) carry real text.
_IGNORED_SUBTYPES = {
    "message_changed",
    "message_deleted",
    "channel_join",
    "channel_leave",
    "channel_topic",
    "channel_purpose",
    "channel_name",
    "group_join",
    "group_leave",
}

# "<@U123ABC> /stop" in a channel: the mention in front of the text.
_LEADING_MENTION = re.compile(r"^<@[A-Z0-9]+>\s*")

UNAUTHORIZED_REPLY = "Sorry, you are not authorized to use this bot."


class SlackChannel(Channel):
    """Slack bot front end.

    Only users in ``allow_from`` (Slack user IDs such as ``U123ABC``) may talk
    to the bot; an empty list allows nobody. Replies go to the conversation the
    message came from; scheduled-task results go to the last active one. In
    channels the bot only answers messages that start with an @mention of it.
    """

    def __init__(
        self,
        mq: MessageQueue,
        bot_token: str,
        app_token: str,
        allow_from: list[str] | None = None,
    ) -> None:
        self.bot_token = bot_token
        self.app_token = app_token
        self.allow_from = allow_from or []
        self.mq = mq
        self.stopped = False
        self._last_channel_id: str | None = None
        self.app = AsyncApp(token=bot_token)
        mq.register(self, self.send_message)
        self._register_handlers()

    def _register_handlers(self) -> None:
        self.app.event("message")(self._handle_message)
        self.app.command(re.compile(r".*"))(self._handle_slash_command)
        self.app.error(self._slack_error_handler)

    @property
    def has_stopped(self) -> bool:
        return self.stopped

    def clear_stopped(self) -> None:
        self.stopped = False

    @property
    def channel_type(self) -> ChannelType:
        return ChannelType.SLACK

    @property
    def default_metadata(self) -> dict:
        return {"channel_id": self._last_channel_id} if self._last_channel_id else {}

    def _is_allowed(self, user_id: str) -> bool:
        return bool(user_id) and user_id in self.allow_from

    async def _answer_inline(self, cmd_name: str, user_id: str, metadata: dict) -> bool:
        """Answer ``/whoami`` and ``/stop`` here; True if ``cmd_name`` was one of them.

        ``/stop`` must not wait in the queue behind the turn it should stop.
        """
        if cmd_name == "whoami":
            text = f"Your user ID is {user_id}."
        elif cmd_name == "stop":
            self.stopped = True
            text = "Stopped."
        else:
            return False
        await self.send_message(
            OutgoingMessage(content=text, channel=ChannelType.SLACK, metadata=metadata)
        )
        return True

    async def _handle_slash_command(self, ack, command: dict, say) -> None:
        """slack-bolt handler for registered ``/commands``."""
        await ack()
        user_id = command.get("user_id", "")
        channel_id = command.get("channel_id", "")
        if not self._is_allowed(user_id):
            log.warning(
                "Slack: ignoring slash command from unauthorized user id=%s", user_id
            )
            await say(UNAUTHORIZED_REPLY)
            return
        if channel_id:
            self._last_channel_id = channel_id
        cmd_name = (command.get("command") or "").lstrip("/").lower()
        text = (command.get("text") or "").strip()
        metadata = {"channel_id": channel_id}
        if await self._answer_inline(cmd_name, user_id, metadata):
            return
        await self.mq.incoming.put(
            IncomingMessage(
                content=f"/{cmd_name} {text}".strip(),
                channel=ChannelType.SLACK,
                metadata=metadata,
            )
        )

    async def _handle_message(self, event: dict, say, context=None) -> None:
        """slack-bolt handler for message events (DMs and channels the bot is in).

        Outside DMs only messages that start with an @mention of the bot count,
        so channel chatter doesn't start turns and nobody there gets a refusal.
        """
        if event.get("bot_id") or event.get("subtype") in _IGNORED_SUBTYPES:
            return

        text = (event.get("text") or "").strip()
        in_dm = event.get("channel_type", "im") == "im"
        if not in_dm:
            bot_user_id = (context or {}).get("bot_user_id")
            if not bot_user_id or not text.startswith(f"<@{bot_user_id}>"):
                return

        user_id = event.get("user", "")
        if not self._is_allowed(user_id):
            log.warning("Slack: ignoring message from unauthorized user id=%s", user_id)
            await say(UNAUTHORIZED_REPLY)
            return

        content = _LEADING_MENTION.sub("", text)
        if not content:
            return

        channel_id = event.get("channel", "")
        if not channel_id:
            log.warning("Slack: ignoring message with no channel in event")
            return
        self._last_channel_id = channel_id
        metadata = {"channel_id": channel_id}

        if content.startswith("/"):
            parts = content[1:].split(maxsplit=1)
            cmd_name = parts[0].lower() if parts else ""
            if await self._answer_inline(cmd_name, user_id, metadata):
                return

        await self.mq.incoming.put(
            IncomingMessage(
                content=content, channel=ChannelType.SLACK, metadata=metadata
            )
        )

    # slack-bolt passes body by name
    async def _slack_error_handler(  # pylint: disable=unused-argument
        self, error: Exception, body: dict, logger
    ) -> None:
        logger.error("Slack error: %s", error, exc_info=True)

    async def send_message(self, message: OutgoingMessage) -> None:
        channel_id = message.metadata.get("channel_id")
        if not channel_id:
            log.error("Slack: cannot send message, no channel_id in metadata")
            return
        for i in range(0, len(message.content), MAX_SLACK_LENGTH):
            chunk = message.content[i : i + MAX_SLACK_LENGTH]
            await self.app.client.chat_postMessage(channel=channel_id, text=chunk)

    async def process_message(self, message) -> None:
        pass  # handled by the slack-bolt event handlers

    async def error_handler(self, update, context) -> None:
        pass  # slack-bolt errors go to _slack_error_handler (registered via app.error)

    def start(self) -> None:
        """Sync setup hook; the connection is made in ``run_polling``."""
        log.info("Starting Slack channel...")

    async def run_polling(self) -> None:
        """Connect over Socket Mode and process Slack events until cancelled."""
        handler = AsyncSocketModeHandler(self.app, self.app_token)
        try:
            await handler.start_async()
        finally:
            await handler.close_async()

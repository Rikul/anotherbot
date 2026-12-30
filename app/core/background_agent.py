"""Agent behind a chat channel (Telegram, Discord, web), fed by a ``MessageQueue``."""

from __future__ import annotations

import asyncio
from datetime import datetime

from ..channels.channel import Channel
from ..channels.commands import BotCommand, answered_elsewhere, build_command_registry
from ..channels.message import IncomingMessage, OutgoingMessage
from ..channels.message_queue import MessageQueue
from ..infra import restart, skills
from ..infra.app_logging import log
from ..infra.conversations import ConversationStore, current_dir
from ..infra.message_history import MessageHistory
from ..tools.todo import init_task_todos
from . import runtime
from .agent import (
    MAX_CONTEXT_MESSAGES,
    STOPPED_REPLY,
    ChatAgent,
    TurnStopped,
    get_default_sys_prompt,
)

_MAX_EMPTY_RETRIES = 5
# How often a running turn checks the channel's stop flag. /stop cancels the
# turn (a model call, a tool, a helper agent) instead of waiting for the step.
STOP_POLL_SECS = 0.2
# How long a cancelled turn (by /stop, or from outside) waits for its work to
# unwind before it ends anyway.
CANCEL_WAIT_SECS = 5
# Stored when a turn is cancelled from outside (restart, shutdown).
INTERRUPTED_REPLY = "[Interrupted]"


class BackgroundAgent(ChatAgent):
    """Serves one channel: runs slash commands and agent turns for its messages.

    Keeps its own active conversation (persisted via ``ConversationStore``) and
    sends thinking text, tool status and replies back through the queue.

    Raises:
        ValueError: if no channel is given.
    """

    saves_trajectories = True

    def __init__(
        self,
        mq: MessageQueue = None,
        channel: Channel = None,
        max_iterations: int = 250,
    ) -> None:
        super().__init__(max_iterations)
        self.mq = mq
        self.channel = channel

        if self.channel is None:
            raise ValueError("channel must be specified for BackgroundAgent")

        self.channel_str = channel.channel_type.value
        self.tracer.label = self.channel_str
        self.store = ConversationStore()
        self.history = MessageHistory(channel_type=self.channel_str)

        conv = self.store.get_last(self.channel_str)
        if conv is None:
            cid = self.store.create(self.channel_str, cwd=current_dir())
            conv = self.store.get(cid)

        self.conversation_id: int = conv["id"]
        runtime.set(f"conversation_id:{self.channel_str}", conv["id"])
        runtime.set(f"conversation_name:{self.channel_str}", conv["name"])
        self.messages.extend(
            self.store.load_messages(self.conversation_id, limit=MAX_CONTEXT_MESSAGES)
        )

        self._reply_metadata: dict = {}
        self._empty_retries: int = 0
        # A stopped turn's loop that ignored the cancel and still runs. Until
        # it ends, _should_stop() stays true for it and no new turn starts.
        self._leftover: asyncio.Future | None = None

        self.registry = build_command_registry(
            self,
            status_channel=self.channel_str,
            extra=(
                BotCommand("stop", "Stop the running turn.", self._stop_cmd),
                BotCommand(
                    "restart",
                    "Restart the bot, loading the latest code.",
                    self._restart_cmd,
                ),
                # Listed here; each channel answers it, needing the sender.
                BotCommand(
                    "whoami", "Show your ID on this channel.", answered_elsewhere
                ),
            ),
        )

    async def _restart_cmd(self, _args: str = "") -> str:
        restart.request_restart()
        return "Restarting... I'll be back in a few seconds."

    async def _stop_cmd(self, _args: str = "") -> str:
        # Listed in /help, but every channel answers /stop itself so it can
        # reach the running turn; a /stop that does get here runs between
        # turns, and setting the flag now would only cut the next turn short.
        return "Nothing to stop."

    def switch_conversation(self, conv: dict) -> None:
        """Make ``conv`` the channel's active conversation and load its messages."""
        self.conversation_id = conv["id"]
        self.messages = self.store.load_messages(conv["id"], limit=MAX_CONTEXT_MESSAGES)
        runtime.set(f"conversation_id:{self.channel_str}", conv["id"])
        runtime.set(f"conversation_name:{self.channel_str}", conv["name"])

    async def _on_thinking(self, content: str | None) -> None:
        if self.mq and content:
            text = content.strip().rstrip(":").strip()
            if text:
                await self.mq.outgoing_msg(
                    OutgoingMessage(
                        content=text,
                        channel=self.channel,
                        metadata=self._reply_metadata,
                    )
                )

    async def _on_tool_start(self, tool_name: str, tool_args: dict) -> None:
        if self.mq:
            first_arg = (
                str(next(iter(tool_args.values()), ""))[:50] if tool_args else ""
            )
            status = f"> {tool_name} [{first_arg}]..."
            await self.mq.outgoing_msg(
                OutgoingMessage(
                    content=status, channel=self.channel, metadata=self._reply_metadata
                )
            )

    async def _on_response(self, content: str | None) -> None:
        if self.mq and content and content.strip():
            # "final" tells the web UI this is the turn's reply, not a status line
            await self.mq.outgoing_msg(
                OutgoingMessage(
                    content=content.strip(),
                    channel=self.channel,
                    metadata={**self._reply_metadata, "final": True},
                )
            )

    async def _on_no_choices(self) -> None:
        self._empty_retries += 1
        if self._empty_retries > _MAX_EMPTY_RETRIES:
            raise RuntimeError(
                f"No choices in API response after {_MAX_EMPTY_RETRIES} retries"
            )
        wait = min(2**self._empty_retries, 60)
        log.warning(
            "No choices in API response, retrying in %ss (attempt %s/%s)",
            wait,
            self._empty_retries,
            _MAX_EMPTY_RETRIES,
        )
        await asyncio.sleep(wait)

    def _should_stop(self) -> bool:
        # A leftover loop keeps seeing the stop after the channel flag is
        # cleared (no other turn runs meanwhile; see _wait_for_leftover).
        return self.channel.has_stopped or self._leftover is not None

    def _keep_leftover(self, task: asyncio.Future) -> None:
        """Track a stopped turn's loop that is still running after the cancel."""
        self._leftover = task

        def done(t: asyncio.Future) -> None:
            if self._leftover is t:
                self._leftover = None
            if not t.cancelled():
                t.exception()  # retrieved, so asyncio doesn't log it

        task.add_done_callback(done)

    async def _wait_for_leftover(self) -> None:
        """Before a new turn: cancel a stopped turn's leftover loop again and
        wait for it, so two loops never share this agent.

        Raises:
            RuntimeError: it is still running after ``CANCEL_WAIT_SECS``.
        """
        task = self._leftover
        if task is None:
            return
        task.cancel()
        await asyncio.wait({task}, timeout=CANCEL_WAIT_SECS)
        if not task.done():
            raise RuntimeError(
                "The stopped turn is still finishing; send that again in a moment."
            )

    async def process_incoming(self) -> None:
        """Consume the incoming queue forever: run commands and agent turns.

        Runs as its own asyncio task, so it binds the channel's own todo list
        first. Errors are reported back to the user instead of stopping the loop.
        """
        log.info("BackgroundAgent started processing incoming messages...")
        init_task_todos()  # per-channel todo list (this coroutine runs as its own task)
        while True:
            msg = await self.mq.incoming.get()
            reply_metadata = msg.metadata
            try:
                content = msg.content
                reply = None
                if content.startswith("/"):
                    reply, content = await self._run_slash(msg)
                if reply is not None:
                    await self.mq.outgoing_msg(
                        OutgoingMessage(
                            content=reply, channel=self.channel, metadata=msg.metadata
                        )
                    )
                elif restart.requested():
                    # Draining for a restart: don't start work it would cut off.
                    await self.mq.outgoing_msg(
                        OutgoingMessage(
                            content="Restarting, please send that again in a few seconds.",
                            channel=self.channel,
                            # tells the web UI this message's turn never started
                            metadata={**(msg.metadata or {}), "not_started": True},
                        )
                    )
                else:
                    # Tag the turn's replies (and an error) with its conversation,
                    # so the web UI can tell which conversation they belong to.
                    reply_metadata = {
                        **(msg.metadata or {}),
                        "conversation_id": self.conversation_id,
                    }
                    # A /stop that arrived while idle must not cut this turn short.
                    self.channel.clear_stopped()
                    await self.channel.on_agent_turn(True)
                    try:
                        with restart.turn():  # a restart waits for this turn
                            await self.agent_loop(content, reply_metadata)
                    finally:
                        await self.channel.on_agent_turn(False)
            except Exception as e:  # pylint: disable=broad-exception-caught  # report it, keep serving
                log.error("Agent loop error: %s", e)
                await self.mq.outgoing_msg(
                    OutgoingMessage(
                        content=str(e), channel=self.channel, metadata=reply_metadata
                    )
                )

    async def _run_slash(self, msg: IncomingMessage) -> tuple[str | None, str]:
        """Run a ``/command``, or turn ``/<skill> [request]`` into a prompt.

        Returns ``(reply, content)``: the command's reply (``Unknown command``
        if there is neither a command nor a skill by that name), or ``None``
        and the prompt to run as an agent turn.
        """
        parts = msg.content[1:].split(maxsplit=1)
        cmd_name = parts[0].lower() if parts else ""
        result = await self.registry.execute(
            cmd_name, parts[1] if len(parts) > 1 else ""
        )
        if result is not None:
            return result, msg.content
        skill_prompt = skills.skill_invocation(msg.content)
        if skill_prompt is None:
            return f"Unknown command: /{cmd_name}", msg.content
        # A turn, not a command: its replies are chat messages (web UI).
        if msg.metadata and msg.metadata.get("is_command"):
            msg.metadata = {**msg.metadata, "is_command": False}
        return None, skill_prompt

    async def _run_stoppable(self, coro):
        """Run ``coro`` (the turn's loop) and cancel it once /stop sets the flag.

        Cancelling ends whatever the turn is waiting on: a model call, a tool
        or a helper agent (a tool running in a thread finishes on its own;
        see ``tool_calls._run_in_thread``).

        Raises:
            TurnStopped: the turn was cancelled because of /stop.
        """
        task = asyncio.ensure_future(coro)
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=STOP_POLL_SECS)
                if task.done() or not self._should_stop():
                    continue
                task.cancel()
                # Bounded: a step that ignores the cancel can't hold up /stop
                # (or the next turn) for good; it is left to finish alone.
                await asyncio.wait({task}, timeout=CANCEL_WAIT_SECS)
                if not task.done():
                    log.warning(
                        "Stopped turn still running after %ss", CANCEL_WAIT_SECS
                    )
                    self._keep_leftover(task)
                elif not task.cancelled():
                    task.exception()  # retrieved, so asyncio doesn't log it
                # Even if the loop swallowed the cancel and returned.
                raise TurnStopped()
        except asyncio.CancelledError:
            # e.g. a restart: don't leave the turn running, and let its
            # cleanup (killing a bash command, …) finish before the turn is
            # recorded as interrupted. Bounded, so shutdown can't hang on it.
            task.cancel()
            await asyncio.wait({task}, timeout=CANCEL_WAIT_SECS)
            raise
        return task.result()

    async def _run_turn(self, user_content: str, turn: dict) -> str:
        """Run the turn's loop until it answers, is stopped, fails or is cancelled.

        Returns the reply to store: the answer, or ``STOPPED_REPLY`` after
        /stop (not sent: each channel already says it stopped). A failed or
        cancelled turn stores its own reply and re-raises.
        """
        try:
            final_content = await self._run_stoppable(
                self._loop(turn["session_messages"], self.tool_specs())
            )
            return STOPPED_REPLY if self._stopped else final_content
        except TurnStopped:
            return STOPPED_REPLY
        except asyncio.CancelledError:  # restart or shutdown
            self._store_unfinished_turn(user_content, INTERRUPTED_REPLY, **turn)
            raise
        except Exception as e:
            # process_incoming reports the error; the history keeps it as the reply.
            self._store_unfinished_turn(user_content, f"[Error: {e}]", **turn)
            raise
        finally:
            self.channel.clear_stopped()

    async def agent_loop(self, message: str, metadata: dict = None) -> str:
        # Before anything is stored, so a refused message leaves no trace.
        await self._wait_for_leftover()
        self._trim_messages()
        self._empty_retries = 0
        self._reply_metadata = metadata or {}
        attachments = self._as_list((metadata or {}).get("files"))
        user_msg = self._build_user_message(message, metadata)
        placeholder_content = self._build_placeholder_content(message, attachments)
        self.history.add_message("user", placeholder_content, self.conversation_id)

        conv = self.store.get(self.conversation_id)
        system_context = get_default_sys_prompt(
            {
                "channel": self.channel_str,
                "conversation_id": self.conversation_id,
                "conversation_name": conv["name"] if conv else "New Conversation",
                "tool_mode": self.restricted_mode(),
                "conversation_tools": self.has_conversation_tools(),
                "can_prompt": self.prompts_for_tools,
            }
        )
        system = (
            [{"role": "system", "content": system_context}] if system_context else []
        )
        session_messages = system + self.messages[:] + [user_msg]
        turn = {
            "session_messages": session_messages,
            "turn_start": len(session_messages) - 1,
            "started_at": datetime.now(),
        }
        self.tracer.start_turn(session_messages, self.conversation_id)
        if self.tracer.enabled() and self.tracer.path:
            runtime.set("last_trace", self.tracer.path.name)

        final_content = await self._run_turn(placeholder_content, turn)
        message_id, saved = self._store_turn(placeholder_content, final_content, **turn)
        if saved:
            await self.channel.on_trajectory_saved(
                message_id, self.conversation_id, self._reply_metadata
            )

        if self.store.count_user_messages(self.conversation_id) == 1:
            conv = self.store.get(self.conversation_id)
            if conv and conv["name"] == "New Conversation":
                asyncio.create_task(
                    self._auto_name(
                        self.store,
                        self.conversation_id,
                        list(self.messages),
                        f"conversation_name:{self.channel_str}",
                    )
                )

        return final_content

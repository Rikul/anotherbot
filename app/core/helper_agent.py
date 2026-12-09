"""Agent without a channel, used for scheduled tasks, sub-tasks and auto-naming."""

from __future__ import annotations

from ..infra.app_logging import log
from .agent import STOPPED_REPLY, Agent
from .toolsets import HELPER_FORBIDDEN_TOOLS


class HelperAgent(Agent):
    """A one-off agent with no user, history or conversation.

    It gets only the tools of its ``toolsets`` (``toolsets.TOOLSETS``); the
    default, ``helper``, has no scheduled-task mutation, delegation, memory
    writes or MCP tools. Toolsets that include any of
    ``HELPER_FORBIDDEN_TOOLS`` are refused (``ValueError``), so no caller can
    give a helper recursion or those writes. ``Agent.handle_tool_call``
    refuses any tool outside its toolsets that the model names.

    With a ``parent`` (the agent whose tool call started it), the helper
    reports its tool calls and notes through the parent's hooks under
    ``label`` (``name`` if given, made unique within the turn), so the user
    sees what it is doing, and it stops when the parent's turn is stopped.
    """

    trace_label = "helper"

    def __init__(
        self,
        system_prompt: str = None,
        max_iterations: int = 50,
        toolsets: tuple[str, ...] = ("helper",),
        parent: Agent | None = None,
        name: str | None = None,
    ) -> None:
        super().__init__(max_iterations)
        self.parent = parent
        self.label = parent.next_helper_label(name) if parent else (name or "helper")
        # Lazy: tool_calls -> scheduled_tasks -> helper_agent (circular import).
        from .tool_calls import resolve_toolset  # pylint: disable=import-outside-toplevel

        forbidden = resolve_toolset(*toolsets)[0] & HELPER_FORBIDDEN_TOOLS
        if forbidden:
            raise ValueError(
                f"Toolsets {', '.join(toolsets)} include tools a helper agent may "
                f"not have: {', '.join(sorted(forbidden))}"
            )
        self.set_toolsets(toolsets)
        # Restricted from the start, not only once a turn has begun.
        self._allowed_tools = {s["function"]["name"] for s in self.tool_specs()}
        if system_prompt:
            self.messages.insert(0, {"role": "system", "content": system_prompt})

    # --- report to the parent agent ---

    async def _report(self, hook, *args) -> None:
        """Call one of the parent's helper hooks; a failure there is only logged."""
        try:
            await hook(self.label, *args)
        except Exception as e:  # pylint: disable=broad-exception-caught  # display only
            log.warning("Reporting %s activity failed: %s", self.label, e)

    async def _on_thinking(self, content: str | None) -> None:
        if self.parent and content and content.strip():
            await self._report(
                self.parent._on_helper_thinking,  # pylint: disable=protected-access
                content.strip(),
            )

    async def _on_tool_start(self, tool_name: str, tool_args: dict) -> None:
        if self.parent:
            await self._report(
                self.parent._on_helper_tool_start,  # pylint: disable=protected-access
                tool_name,
                tool_args,
            )

    async def handle_tool_call(self, tool_call) -> str:
        result = await super().handle_tool_call(tool_call)
        if self.parent:
            await self._report(
                self.parent._on_helper_tool_result,  # pylint: disable=protected-access
                tool_call.function.name,
                result,
            )
        return result

    def _should_stop(self) -> bool:
        # Stop between steps when the parent's turn is stopped (the bot also
        # cancels the whole turn, this helper included).
        return bool(self.parent and self.parent._should_stop())  # pylint: disable=protected-access

    async def run(self, prompt: str) -> str:
        """Run ``prompt`` to completion and return the final answer."""
        log.info("Running HelperAgent with prompt: %s", prompt)
        return await self.agent_loop(prompt)

    async def agent_loop(self, message: str, metadata: dict = None) -> str:
        self.messages.append(self._build_user_message(message, metadata))
        self.tracer.start_turn(self.messages)
        try:
            reply = await self._loop(self.messages, self.tool_specs())
        finally:
            self.tracer.close()
        if self._stopped:
            return f"{STOPPED_REPLY} The helper was stopped before it finished."
        return reply

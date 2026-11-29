"""Agent without a channel, used for scheduled tasks, sub-tasks and auto-naming."""

from __future__ import annotations

from ..infra.app_logging import log
from .agent import Agent
from .toolsets import HELPER_FORBIDDEN_TOOLS


class HelperAgent(Agent):
    """A one-off agent with no user, history or conversation.

    It gets only the tools of its ``toolsets`` (``toolsets.TOOLSETS``); the
    default, ``helper``, has no scheduled-task mutation, delegation, memory
    writes or MCP tools. Toolsets that include any of
    ``HELPER_FORBIDDEN_TOOLS`` are refused (``ValueError``), so no caller can
    give a helper recursion or those writes. ``Agent.handle_tool_call``
    refuses any tool outside its toolsets that the model names.
    """

    trace_label = "helper"

    def __init__(
        self,
        system_prompt: str = None,
        max_iterations: int = 50,
        toolsets: tuple[str, ...] = ("helper",),
    ) -> None:
        super().__init__(max_iterations)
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

    async def run(self, prompt: str) -> str:
        """Run ``prompt`` to completion and return the final answer."""
        log.info("Running HelperAgent with prompt: %s", prompt)
        return await self.agent_loop(prompt)

    async def agent_loop(self, message: str, metadata: dict = None) -> str:
        self.messages.append(self._build_user_message(message, metadata))
        self.tracer.start_turn(self.messages)
        try:
            return await self._loop(self.messages, self.tool_specs())
        finally:
            self.tracer.close()

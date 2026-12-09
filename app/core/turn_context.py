"""Which agent's turn is running in the current asyncio task.

Kept apart from ``agent`` so tools can read it without an import cycle.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .agent import Agent

# Set by ``Agent._loop`` for the length of a turn. Tool calls run in child
# tasks and inherit it, so the ``helper_agent`` tool can report a helper's
# activity to the agent that started it, and stop it with that agent's turn.
CURRENT_AGENT: ContextVar[Agent | None] = ContextVar("current_agent", default=None)


def current_agent() -> Agent | None:
    """The agent whose turn is running in this task, if any."""
    return CURRENT_AGENT.get()

"""Named groups of tools ("toolsets") that agents can be given.

A toolset is a list of members, each one of:

* a built-in tool name (``"read_file"``),
* another toolset, prefixed with ``@`` (``"@read_only"``),
* every tool of one MCP server, prefixed with ``mcp:`` (``"mcp:nmap"``),
  resolved when the specs are built, since MCP servers connect at startup,
* ``"*"`` (every built-in tool) or ``"mcp:*"`` (every MCP server's tools).
  Both leave out optional tools (``Tool.optional``) and optional MCP servers
  (``"optional": true`` in mcp_servers.json): those are only given when named,
  by a toolset here or directly (``/toolset all nmap_scan`` / ``mcp:scanner``).

Agents are given toolsets instead of hand-written tool lists, so a new agent
role is a new entry here composed from existing groups, e.g. a security
reviewer could be ``["@read_only", "@web", "mcp:scanner"]``.

This module holds only names (no tool imports); ``tool_calls`` resolves them
against ``tool_registry`` and checks every name when it is imported.
"""

TOOLSETS: dict[str, tuple[str, ...]] = {
    # Every built-in and MCP tool: the default for the CLI and the bot.
    "all": ("*", "mcp:*"),
    # Read local files, directories, git and past conversations, run nothing: no permission prompt
    # in the CLI. Must match the tools marked ``read_only`` (checked in tests).
    "read_only": (
        "read_file",
        "list_dir",
        "glob",
        "grep",
        "git_status",
        "git_diff",
        "git_log",
        "use_skill",
        "list_conversations",
        "get_conversation",
    ),
    "files": ("@read_only", "write_file"),
    "shell": ("bash",),
    "web": (
        "web_fetch",
        "websearch_text",
        "websearch_images",
        "websearch_videos",
        "websearch_news",
        "websearch_books",
        "hackernews",
    ),
    "utility": ("calculator", "get_datetime", "get_city_state"),
    "todo": ("todo_add", "todo_list", "todo_update", "todo_clear"),
    "memory_read": ("search_memory",),
    "memory": ("@memory_read", "save_memory", "delete_memory"),
    "schedule_read": ("list_scheduled_tasks", "get_scheduled_task_output"),
    "schedule": (
        "@schedule_read",
        "add_scheduled_task",
        "update_scheduled_task",
        "remove_scheduled_task",
    ),
    "delegate": ("helper_agent",),
    # HelperAgent (scheduled tasks, helper_agent sub-tasks): no scheduled-task
    # changes, no delegation (recursion), memories read-only, no MCP tools.
    "helper": (
        "@files",
        "@shell",
        "@web",
        "@utility",
        "@schedule_read",
        "@memory_read",
    ),
}

# Tools a HelperAgent may never have, whatever toolsets it is given: it
# would recurse (helper_agent), change scheduled tasks (which run helpers),
# or write memories that reach every future prompt from untrusted output.
HELPER_FORBIDDEN_TOOLS = frozenset(
    {
        "helper_agent",
        "add_scheduled_task",
        "update_scheduled_task",
        "remove_scheduled_task",
        "save_memory",
        "delete_memory",
    }
)

# Tool modes the CLI and bot agents switch between with /ask, /yolo and
# /readonly (any toolsets can be chosen with /toolset). Agents start in
# DEFAULT_MODE, except the TUI, which starts in TUI_START_MODE.
AGENT_MODES: dict[str, tuple[str, ...]] = {
    # Every tool; the CLI asks before running one (unless started with -y).
    "ask": ("all",),
    # Every tool and no permission prompts, like -y (bots never ask anyway).
    "yolo": ("all",),
    # Look, don't touch: read files and git, read memories and scheduled
    # tasks. No file writes, shell, web or MCP tools. The todo tools stay:
    # they only change the agent's own in-memory plan for the conversation.
    "readonly": ("read_only", "utility", "todo", "memory_read", "schedule_read"),
}
# Modes that turn the CLI's permission prompts off; every other mode turns
# them back on.
AUTO_APPROVE_MODES = frozenset({"yolo"})
# Modes that only differ for an agent that can ask before running a tool.
PROMPTING_MODES = frozenset({"ask"})
DEFAULT_MODE = "ask"
# The interactive TUI starts read-only (unless run with -y): /ask or /yolo
# to let it change things.
TUI_START_MODE = "readonly"


def mode_name(toolsets: tuple[str, ...], auto_approve: bool = False) -> str:
    """The mode these toolsets (and prompt setting) are, or the toolsets
    joined by '+'; "+auto-approve" is added when prompts are off outside an
    auto-approve mode (e.g. Shift+Tab in readonly), so it is never hidden."""
    toolsets = tuple(toolsets)
    for name, sets in AGENT_MODES.items():
        if toolsets == sets and auto_approve == (name in AUTO_APPROVE_MODES):
            return name
    base = next(
        (
            name
            for name, sets in AGENT_MODES.items()
            if toolsets == sets and name not in AUTO_APPROVE_MODES
        ),
        "+".join(toolsets),
    )
    return f"{base}+auto-approve" if auto_approve else base

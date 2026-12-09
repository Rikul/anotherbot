from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core import tool_calls
from app.core.helper_agent import HelperAgent
from app.core.tool_calls import (
    _HELPER_AGENT_TOOLS,
    resolve_toolset,
    tool_registry,
    toolset_specs,
)
from app.core.toolsets import TOOLSETS
from app.tools.helper_agent import HELPER_TOOLSET_CHOICES, HelperAgentTool


def _names(specs):
    return {s["function"]["name"] for s in specs}


def test_every_toolset_resolves():
    for name in TOOLSETS:
        tools, _ = resolve_toolset(name)
        assert tools <= set(tool_registry)


def test_read_only_toolset_matches_read_only_flag():
    flagged = {k for k, t in tool_registry.items() if t.read_only}
    assert resolve_toolset("read_only")[0] == flagged


def test_helper_toolset_is_the_old_allowlist():
    assert _HELPER_AGENT_TOOLS == {
        "read_file", "write_file", "bash", "list_dir", "glob", "grep",
        "git_status", "git_diff", "git_log", "web_fetch", "use_skill",
        "calculator", "hackernews", "websearch_text", "websearch_images",
        "websearch_videos", "websearch_news", "websearch_books",
        "get_city_state", "get_datetime", "list_scheduled_tasks",
        "get_scheduled_task_output", "search_memory",
    }  # fmt: skip
    for forbidden in ("add_scheduled_task", "helper_agent", "save_memory"):
        assert forbidden not in _HELPER_AGENT_TOOLS


def test_nested_toolsets_combine():
    tools, servers = resolve_toolset("read_only", "shell")
    assert "bash" in tools and "read_file" in tools
    assert servers == ()


def test_unknown_toolset_raises():
    with pytest.raises(ValueError, match="Unknown toolset"):
        resolve_toolset("nope")


def test_unknown_tool_raises():
    with patch.dict(TOOLSETS, {"bad": ("no_such_tool",)}):
        with pytest.raises(ValueError, match="unknown tool no_such_tool"):
            resolve_toolset("bad")


def test_cycle_raises():
    with patch.dict(TOOLSETS, {"a": ("@b",), "b": ("@a",)}):
        with pytest.raises(ValueError, match="cycle"):
            resolve_toolset("a")


def test_mcp_member_includes_server_tools():
    spec = {"type": "function", "function": {"name": "scan__ports"}}
    mgr = MagicMock()
    mgr.get_tools_for_server.return_value = [spec]
    with (
        patch.dict(TOOLSETS, {"security": ("@read_only", "mcp:scan")}),
        patch("app.core.mcp_manager.mcp_manager", mgr),
    ):
        assert resolve_toolset("security")[1] == ("scan",)
        specs = toolset_specs("security")
    mgr.get_tools_for_server.assert_called_once_with("scan")
    assert spec in specs
    assert "read_file" in _names(specs) and "bash" not in _names(specs)


def test_toolset_specs_keep_registry_order():
    order = [k for k in tool_registry if k in resolve_toolset("files")[0]]
    assert [s["function"]["name"] for s in toolset_specs("files")] == order


def test_helper_agent_default_toolset():
    with patch("app.core.agent.Client"):
        assert _names(HelperAgent().tool_specs()) == _HELPER_AGENT_TOOLS


@pytest.mark.asyncio
async def test_helper_agent_refuses_tool_outside_its_toolset():
    with patch("app.core.agent.Client"):
        agent = HelperAgent(toolsets=("read_only",))
    call = SimpleNamespace(
        id="1", function=SimpleNamespace(name="bash", arguments='{"command": "ls"}')
    )
    with patch.object(tool_calls, "run_tool", AsyncMock()) as run:
        result = await agent.handle_tool_call(call)
    run.assert_not_called()
    assert "not available" in result


def test_helper_agent_tool_choices_never_widen_helper():
    for name in HELPER_TOOLSET_CHOICES:
        tools, servers = resolve_toolset(name)
        assert tools <= _HELPER_AGENT_TOOLS, name
        assert servers == (), name
    enum = HelperAgentTool.spec()["function"]["parameters"]["properties"]["toolset"]
    assert enum["enum"] == list(HELPER_TOOLSET_CHOICES)


@pytest.mark.asyncio
async def test_helper_agent_tool_passes_toolset():
    helper = AsyncMock()
    helper.run = AsyncMock(return_value="ok")
    with patch("app.core.helper_agent.HelperAgent", return_value=helper) as cls:
        assert await HelperAgentTool.call(prompt="p", toolset="read_only") == "ok"
    cls.assert_called_once_with(
        system_prompt=None, toolsets=("read_only",), parent=None, name=None
    )


@pytest.mark.asyncio
async def test_helper_agent_tool_rejects_unknown_toolset():
    with patch("app.core.helper_agent.HelperAgent") as cls:
        result = await HelperAgentTool.call(prompt="p", toolset="schedule")
    cls.assert_not_called()
    assert result.startswith("Error: unknown toolset")


# ---------------------------------------------------------------------------
# Agent tool modes (/ask, /yolo, /readonly, /toolset)
# ---------------------------------------------------------------------------

from app.channels.channel import ChannelType  # noqa: E402
from app.channels.commands import build_command_registry  # noqa: E402
from app.core.agent import Agent  # noqa: E402
from app.core.toolsets import AGENT_MODES, DEFAULT_MODE, mode_name  # noqa: E402


class _ModeAgent(Agent):
    """Just enough of a conversation agent for the command registry."""

    channel_str = "cli"
    prompts_for_tools = True
    conversation_id = 1
    store = MagicMock()

    def switch_conversation(self, conv):  # pragma: no cover - unused
        pass

    async def agent_loop(self, message, metadata=None):  # pragma: no cover
        return ""


@pytest.fixture
def mode_agent():
    with patch("app.core.agent.Client"):
        yield _ModeAgent()


def test_agents_default_to_every_tool(mode_agent):
    assert DEFAULT_MODE == "ask"
    assert mode_agent.toolsets == AGENT_MODES["ask"] == ("all",)
    assert not mode_agent.auto_approve
    assert mode_agent.mode_name() == "ask"
    mcp_spec = {"type": "function", "function": {"name": "srv__x"}}
    mgr = MagicMock()
    mgr.get_tool_specs.return_value = [mcp_spec]
    with patch("app.core.mcp_manager.mcp_manager", mgr):
        names = _names(mode_agent.tool_specs())
    assert names == set(tool_registry) | {"srv__x"}


def test_readonly_mode_has_no_writes_shell_web_or_mcp(mode_agent):
    mode_agent.set_toolsets(AGENT_MODES["readonly"])
    tools, servers = resolve_toolset(*mode_agent.toolsets)
    assert servers == ()
    assert resolve_toolset("read_only")[0] <= tools
    for name in ("write_file", "bash", "web_fetch", "save_memory", "helper_agent"):
        assert name not in tools
    assert mode_name(mode_agent.toolsets) == "readonly"


def test_set_toolsets_rejects_unknown(mode_agent):
    with pytest.raises(ValueError):
        mode_agent.set_toolsets(("nope",))
    assert mode_agent.toolsets == AGENT_MODES["ask"]


@pytest.mark.asyncio
async def test_agent_refuses_tool_outside_the_turns_specs(mode_agent):
    mode_agent._allowed_tools = {"read_file"}
    call = SimpleNamespace(
        id="1", function=SimpleNamespace(name="bash", arguments='{"command": "ls"}')
    )
    with patch.object(tool_calls, "run_tool_async", AsyncMock()) as run:
        result = await mode_agent.handle_tool_call(call)
    run.assert_not_called()
    assert "not available" in result


@pytest.mark.asyncio
async def test_loop_gives_model_only_the_current_tools(mode_agent):
    mode_agent.set_toolsets(AGENT_MODES["readonly"])
    from tests.test_agent import make_mock_client

    mode_agent.client = make_mock_client(content="done")
    await mode_agent._loop([{"role": "user", "content": "hi"}], mode_agent.tool_specs())
    sent = mode_agent.client.chat.completions.create.call_args.kwargs["tools"]
    assert "bash" not in _names(sent) and "read_file" in _names(sent)
    assert mode_agent._allowed_tools == _names(sent)


@pytest.mark.asyncio
async def test_mode_commands_switch_toolsets(mode_agent):
    registry = build_command_registry(mode_agent)
    reply = await registry.execute("readonly")
    assert mode_agent.toolsets == AGENT_MODES["readonly"]
    assert reply.startswith("Tools: readonly")
    assert "Tools:        readonly" in await registry.execute("status")
    assert not mode_agent.auto_approve


@pytest.mark.asyncio
async def test_yolo_turns_prompts_off_and_other_modes_back_on(mode_agent):
    registry = build_command_registry(mode_agent)
    reply = await registry.execute("yolo")
    assert mode_agent.toolsets == ("all",) and mode_agent.auto_approve
    assert "no permission prompts" in reply
    assert mode_agent.mode_name() == "yolo"
    assert "Tools:        yolo" in await registry.execute("status")
    await registry.execute("readonly")
    assert not mode_agent.auto_approve
    await registry.execute("yolo")
    await registry.execute("ask")
    assert mode_agent.toolsets == ("all",) and not mode_agent.auto_approve
    assert mode_agent.mode_name() == "ask"


def test_cli_dash_y_reads_as_yolo():
    with patch("app.core.agent.Client"):
        agent = _ModeAgent()
    agent.auto_approve = True  # what CliAgent(auto_approve=True) sets
    assert agent.mode_name() == "yolo"
    agent.set_toolsets(AGENT_MODES["readonly"])
    assert agent.mode_name() == "readonly+auto-approve"  # never hidden


@pytest.mark.asyncio
async def test_toolset_command(mode_agent):
    registry = build_command_registry(mode_agent)
    listing = await registry.execute("toolset")
    assert "Current: ask" in listing and "read_only —" in listing
    assert (await registry.execute("toolset", "read_only, web")).startswith(
        "Tools: read_only+web"
    )
    assert mode_agent.toolsets == ("read_only", "web")
    assert "Unknown toolset" in await registry.execute("toolset", "bogus")
    assert mode_agent.toolsets == ("read_only", "web")


@pytest.mark.asyncio
async def test_toolset_accepts_mode_names(mode_agent):
    registry = build_command_registry(mode_agent)
    await registry.execute("toolset", "yolo")
    assert mode_agent.mode_name() == "yolo" and mode_agent.auto_approve
    await registry.execute("toolset", "readonly")
    assert mode_agent.toolsets == AGENT_MODES["readonly"]
    assert not mode_agent.auto_approve
    await registry.execute("toolset", "readonly web")
    assert mode_agent.toolsets == (*AGENT_MODES["readonly"], "web")


def test_unconfigured_mcp_server_warns_once(caplog):
    mgr = MagicMock()
    mgr.get_tools_for_server.return_value = []
    mgr.get_server_status.return_value = [{"name": "scan"}]
    with (
        patch.dict(TOOLSETS, {"typo": ("mcp:scna",), "ok": ("mcp:scan",)}),
        patch("app.core.mcp_manager.mcp_manager", mgr),
        patch.object(tool_calls, "_warned_servers", set()),
    ):
        toolset_specs("ok")
        toolset_specs("typo")
        toolset_specs("typo")
    warnings = [r for r in caplog.records if "isn't configured" in r.getMessage()]
    assert len(warnings) == 1 and "'scna'" in warnings[0].getMessage()


@pytest.mark.parametrize(
    "toolsets", [("all",), ("delegate",), ("memory",), ("schedule",)]
)
def test_helper_agent_refuses_forbidden_toolsets(toolsets):
    with patch("app.core.agent.Client"), pytest.raises(ValueError, match="may not"):
        HelperAgent(toolsets=toolsets)


def test_helper_toolset_has_no_forbidden_tools():
    from app.core.toolsets import HELPER_FORBIDDEN_TOOLS

    assert not _HELPER_AGENT_TOOLS & HELPER_FORBIDDEN_TOOLS
    with patch("app.core.agent.Client"):
        HelperAgent(toolsets=("read_only", "web"))  # allowed


# --- optional tools --------------------------------------------------------


def _optional_tool(name="nmap_scan"):
    from app.core.tool import Tool

    class OptionalTool(Tool):
        optional = True
        call = staticmethod(lambda: "ok")

        @staticmethod
        def spec():
            return {"type": "function", "function": {"name": name}}

    return OptionalTool


def test_optional_tool_left_out_of_wildcard():
    with patch.dict(tool_registry, {"nmap_scan": _optional_tool()}):
        assert "nmap_scan" not in resolve_toolset("all")[0]
        assert "nmap_scan" not in _names(toolset_specs("all"))


def test_optional_tool_included_when_a_toolset_names_it():
    with (
        patch.dict(tool_registry, {"nmap_scan": _optional_tool()}),
        patch.dict(TOOLSETS, {"security": ("@read_only", "nmap_scan")}),
    ):
        assert "nmap_scan" in resolve_toolset("all", "security")[0]
        assert "nmap_scan" in _names(toolset_specs("security"))


def test_bare_tool_name_enables_one_tool():
    with patch.dict(tool_registry, {"nmap_scan": _optional_tool()}):
        tools, _ = resolve_toolset("all", "nmap_scan")
        assert "nmap_scan" in tools and "bash" in tools
    with pytest.raises(ValueError, match="Unknown toolset or tool: nope"):
        resolve_toolset("all", "nope")


def test_bare_mcp_server_name_is_a_member():
    assert resolve_toolset("read_only", "mcp:scan")[1] == ("scan",)


def _mcp_mgr(optional_servers=("scan",)):
    from app.core.mcp_manager import MCPManager

    mgr = MCPManager()
    mgr._server_configs = {
        "scan": {"command": "x", "optional": "scan" in optional_servers},
        "time": {"command": "y"},
    }
    for key in ("scan__ports", "time__now"):
        mgr._specs[key] = {"type": "function", "function": {"name": key}}
    return mgr


def test_optional_mcp_server_left_out_of_mcp_wildcard():
    with patch("app.core.mcp_manager.mcp_manager", _mcp_mgr()):
        assert _names(toolset_specs("all")) >= {"time__now"}
        assert "scan__ports" not in _names(toolset_specs("all"))
        names = [s["function"]["name"] for s in toolset_specs("all", "mcp:scan")]
    assert names.count("scan__ports") == 1 and names.count("time__now") == 1


def test_named_non_optional_server_not_duplicated_with_wildcard():
    with patch("app.core.mcp_manager.mcp_manager", _mcp_mgr(optional_servers=())):
        names = [s["function"]["name"] for s in toolset_specs("all", "mcp:time")]
    assert names.count("time__now") == 1 and names.count("scan__ports") == 1


def test_mcp_status_marks_optional_server():
    mgr = _mcp_mgr()
    status = {s["name"]: s["optional"] for s in mgr.get_server_status()}
    assert status == {"scan": True, "time": False}
    assert _names(mgr.get_tool_specs()) == {"scan__ports", "time__now"}


@pytest.mark.asyncio
async def test_toolset_command_enables_one_optional_tool(mode_agent):
    registry = build_command_registry(mode_agent)
    with patch.dict(tool_registry, {"nmap_scan": _optional_tool()}):
        reply = await registry.execute("toolset", "all nmap_scan")
        assert reply.startswith("Tools: all+nmap_scan")
        assert "nmap_scan" in _names(mode_agent.tool_specs())


@pytest.mark.asyncio
async def test_toolset_listing_shows_optional_tools(mode_agent):
    registry = build_command_registry(mode_agent)
    with patch.dict(tool_registry, {"nmap_scan": _optional_tool()}):
        listing = await registry.execute("toolset")
    assert "Optional tools" in listing and "nmap_scan" in listing


def test_empty_mcp_server_name_raises():
    with pytest.raises(ValueError, match="Missing MCP server name"):
        resolve_toolset("all", "mcp:")
    with patch.dict(TOOLSETS, {"bad": ("mcp:",)}):
        with pytest.raises(ValueError, match="Missing MCP server name"):
            resolve_toolset("bad")


def test_unknown_server_with_wildcard_still_warns():
    tool_calls._warned_servers.discard("typo")
    with (
        patch("app.core.mcp_manager.mcp_manager", _mcp_mgr()),
        patch.object(tool_calls.log, "warning") as warning,
    ):
        toolset_specs("all", "mcp:typo")
    assert any("typo" in str(c.args) for c in warning.call_args_list)


@pytest.mark.asyncio
async def test_status_shows_auto_approve_outside_yolo(mode_agent):
    """Shift+Tab in readonly (or /toolset readonly after -y) turns prompts off
    without leaving the mode: /status must say so."""
    registry = build_command_registry(mode_agent)
    await registry.execute("readonly")
    mode_agent.auto_approve = True  # what Shift+Tab does
    assert "Tools:        readonly+auto-approve" in await registry.execute("status")
    assert mode_agent.restricted_mode() == "readonly"  # the prompt names tools only
    mode_agent.set_toolsets(("read_only", "web"))
    assert mode_agent.mode_name() == "read_only+web+auto-approve"
    reply = await registry.execute("toolset", "readonly")  # a mode: prompts back on
    assert "auto-approve" not in reply and not mode_agent.auto_approve
    mode_agent.auto_approve = True
    reply = await registry.execute("toolset", "read_only")
    assert reply.startswith("Tools: read_only+auto-approve (")
    assert "no permission prompts" not in reply  # said once, in the name
    await registry.execute("yolo")
    assert "Tools:        yolo\n" in await registry.execute("status")


class _BotModeAgent(_ModeAgent):
    channel_str = "telegram"
    prompts_for_tools = False


@pytest.fixture
def bot_agent():
    with patch("app.core.agent.Client"):
        yield _BotModeAgent()


@pytest.mark.asyncio
async def test_agents_that_cant_prompt_have_no_ask_command(bot_agent):
    registry = build_command_registry(bot_agent)
    names = {c.name for c in registry.list()}
    assert "ask" not in names
    assert {"yolo", "readonly"} <= names
    assert await registry.execute("ask") is None
    assert "/ask" not in await registry.execute("help")
    assert "/ask" not in await registry.execute("toolset")


@pytest.mark.asyncio
async def test_agents_that_can_prompt_keep_ask(mode_agent):
    registry = build_command_registry(mode_agent)
    assert "/ask" in await registry.execute("help")
    assert "/ask" in await registry.execute("toolset")


@pytest.mark.asyncio
async def test_a_bot_reports_every_tool_as_yolo_not_ask(bot_agent):
    registry = build_command_registry(bot_agent)
    assert bot_agent.mode_name() == "yolo"  # from the start: it never asks
    await registry.execute("readonly")
    assert bot_agent.mode_name() == "readonly"
    await registry.execute("toolset", "all")
    assert bot_agent.mode_name() == "yolo"
    assert "yolo" in await registry.execute("toolset", "ask")  # same tools, truthfully


def test_only_the_cli_agent_can_prompt():
    from app.cli.cli_agent import CliAgent
    from app.core.background_agent import BackgroundAgent
    from app.core.helper_agent import HelperAgent

    assert CliAgent.prompts_for_tools is True
    assert BackgroundAgent.prompts_for_tools is False
    assert HelperAgent.prompts_for_tools is False


@pytest.mark.asyncio
async def test_descriptions_dont_mention_one_channels_defaults(mode_agent):
    text = await build_command_registry(mode_agent).execute("help")
    assert "TUI" not in text and "-y" not in text


def _real_bot_agent(channel_type):
    from app.channels.message_queue import MessageQueue
    from app.core.background_agent import BackgroundAgent

    channel = MagicMock()
    channel.channel_type = channel_type
    with patch("app.core.agent.Client"):
        return BackgroundAgent(mq=MessageQueue(), channel=channel, max_iterations=5)


@pytest.mark.parametrize(
    "channel_type", [ChannelType.TELEGRAM, ChannelType.DISCORD, ChannelType.WEB]
)
@pytest.mark.asyncio
async def test_every_bot_channel_has_the_same_modes_and_no_ask(channel_type):
    agent = _real_bot_agent(channel_type)
    help_text = await agent.registry.execute("help")

    assert "/ask" not in help_text
    assert "/yolo" in help_text and "/readonly" in help_text
    assert "/whoami" in help_text
    assert await agent.registry.execute("ask") is None
    assert agent.mode_name() == "yolo"


def test_web_autocomplete_has_no_ask():
    from starlette.testclient import TestClient

    from app.channels.message_queue import MessageQueue
    from app.channels.web_channel import WebChannel

    web = WebChannel(mq=MessageQueue(), host="127.0.0.1", port=8765)
    web.start()
    web.commands = _real_bot_agent(ChannelType.WEB).registry
    names = [
        c["name"]
        for c in TestClient(web._asgi_app).get("/api/commands").json()["commands"]
    ]

    assert "ask" not in names
    assert {"yolo", "readonly", "whoami"} <= set(names)
    assert names.count("whoami") == 1

"""/stop cancelling a running turn, replies stored for every turn, and helper
agents reporting to (and stopping with) the agent that started them."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from openai.types.chat import ChatCompletion

from app.channels.message_queue import MessageQueue
from app.core.agent import EMPTY_REPLY, STOPPED_REPLY, Agent
from app.core.background_agent import INTERRUPTED_REPLY, BackgroundAgent
from app.core.helper_agent import HelperAgent
from app.core import tool_calls


def _completion(message, finish_reason="stop"):
    return ChatCompletion.model_validate(
        {
            "id": "x",
            "object": "chat.completion",
            "created": 0,
            "model": "m",
            "choices": [
                {"index": 0, "finish_reason": finish_reason, "message": message}
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
    )


def _reply(text):
    return _completion({"role": "assistant", "content": text})


def _tool_turn(name, args, call_id="tc1", content=None):
    return _completion(
        {
            "role": "assistant",
            "content": content,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
            ],
        },
        "tool_calls",
    )


@pytest.fixture
def web_agent(tmp_path):
    """A web BackgroundAgent on a real conversation DB, with a mock LLM client
    that helper agents created during the test share."""
    from app.channels.web_channel import WebChannel
    from app.infra.conversations import ConversationStore
    from app.infra.message_history import MessageHistory

    mq = MessageQueue()
    web = WebChannel(mq=mq)
    db = tmp_path / "app.db"
    store = ConversationStore(db_path=db)
    client = MagicMock()
    with (
        patch("app.core.agent.Client") as client_cls,
        patch("app.core.background_agent.ConversationStore", return_value=store),
        patch(
            "app.core.background_agent.MessageHistory",
            return_value=MessageHistory("web", db_path=db),
        ),
        patch("app.core.background_agent.get_default_sys_prompt", return_value=""),
    ):
        client_cls.return_value.get_client.return_value = client
        agent = BackgroundAgent(mq=mq, channel=web)
        with patch.object(agent, "_auto_name", new=AsyncMock()):
            yield agent, web, mq, store, client


def _history(store, agent):
    return [
        (m["role"], m["content"]) for m in store.load_messages(agent.conversation_id)
    ]


def _outgoing(mq):
    out = []
    while not mq.outgoing.empty():
        out.append(mq.outgoing.get_nowait())
    return out


@pytest.mark.asyncio
async def test_stop_cancels_a_running_tool_and_stores_a_reply(web_agent):
    agent, web, mq, store, client = web_agent
    client.chat.completions.create = AsyncMock(
        side_effect=[_tool_turn("bash", {"command": "sleep 100"})]
    )
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_tool(**_kwargs):
        started.set()
        try:
            await asyncio.sleep(100)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    with patch("app.core.tool_calls.run_tool", side_effect=slow_tool):
        turn = asyncio.create_task(agent.agent_loop("do it", {"websocket_id": "t"}))
        await started.wait()
        web.stopped = True  # what /stop does
        reply = await asyncio.wait_for(turn, timeout=2)

    assert reply == STOPPED_REPLY
    assert cancelled.is_set()
    assert web.has_stopped is False  # cleared for the next turn
    assert _history(store, agent) == [("user", "do it"), ("assistant", STOPPED_REPLY)]
    assert agent.messages[-1] == {"role": "assistant", "content": STOPPED_REPLY}
    # the channel says "Stopped." itself; no reply is sent as the turn's answer
    assert not any(m.metadata.get("final") for m in _outgoing(mq))


@pytest.mark.asyncio
async def test_stop_between_steps_stores_stopped_reply_not_thinking_text(web_agent):
    agent, web, _mq, store, client = web_agent
    client.chat.completions.create = AsyncMock(
        side_effect=[_tool_turn("bash", {"command": "echo"}, content="Let me check")]
    )

    async def tool(**_kwargs):
        web.stopped = True
        return "hi"

    with patch("app.core.tool_calls.run_tool", side_effect=tool):
        assert await agent.agent_loop("x") == STOPPED_REPLY
    assert _history(store, agent)[-1] == ("assistant", STOPPED_REPLY)


@pytest.mark.asyncio
async def test_failed_turn_stores_the_error_as_reply(web_agent):
    agent, _web, _mq, store, client = web_agent
    client.chat.completions.create = AsyncMock(side_effect=RuntimeError("API down"))
    with pytest.raises(RuntimeError, match="API down"):
        await agent.agent_loop("hello")
    assert _history(store, agent) == [
        ("user", "hello"),
        ("assistant", "[Error: API down]"),
    ]
    assert len(agent.messages) == 2


@pytest.mark.asyncio
async def test_cancelled_turn_stores_interrupted_reply(web_agent):
    agent, _web, _mq, store, client = web_agent
    called = asyncio.Event()

    async def hang(**_kwargs):
        called.set()
        await asyncio.sleep(100)

    client.chat.completions.create = hang
    turn = asyncio.create_task(agent.agent_loop("hello"))
    await called.wait()
    turn.cancel()  # e.g. a restart
    with pytest.raises(asyncio.CancelledError):
        await turn
    assert _history(store, agent)[-1] == ("assistant", INTERRUPTED_REPLY)


@pytest.mark.asyncio
async def test_empty_reply_is_said_and_stored(web_agent):
    agent, _web, mq, store, client = web_agent
    client.chat.completions.create = AsyncMock(return_value=_reply(""))
    assert await agent.agent_loop("hello") == EMPTY_REPLY
    assert _history(store, agent)[-1] == ("assistant", EMPTY_REPLY)
    finals = [m.content for m in _outgoing(mq) if m.metadata.get("final")]
    assert finals == [EMPTY_REPLY]


@pytest.mark.asyncio
async def test_running_out_of_iterations_says_so(web_agent):
    agent, _web, mq, store, client = web_agent
    agent.max_iterations = 2
    client.chat.completions.create = AsyncMock(
        return_value=_tool_turn("bash", {"command": "echo"})
    )
    with patch("app.core.tool_calls.run_tool", new=AsyncMock(return_value="ok")):
        reply = await agent.agent_loop("loop")
    assert "max iterations" in reply
    assert _history(store, agent)[-1] == ("assistant", reply)
    assert [m.content for m in _outgoing(mq) if m.metadata.get("final")] == [reply]


# --- helper agents ---------------------------------------------------------

_real_run_tool = tool_calls.run_tool


@pytest.mark.asyncio
async def test_helper_agent_activity_is_shown_by_the_parent(web_agent):
    agent, _web, mq, store, client = web_agent
    client.chat.completions.create = AsyncMock(
        side_effect=[
            _tool_turn("helper_agent", {"prompt": "look around"}),  # parent
            _tool_turn("read_file", {"path": "a.txt"}, content="Reading"),  # helper
            _reply("Helper found it."),  # helper
            _reply("All done."),  # parent
        ]
    )

    async def run_tool(tool_name, tool_args):
        if tool_name == "helper_agent":
            return await _real_run_tool(tool_name=tool_name, tool_args=tool_args)
        return "file text"

    with patch("app.core.tool_calls.run_tool", side_effect=run_tool):
        assert await agent.agent_loop("go") == "All done."

    contents = [m.content for m in _outgoing(mq)]
    assert "> helper_agent [look around]..." in contents
    assert "[helper 1] Reading" in contents
    assert "> helper 1 › read_file [a.txt]..." in contents
    assert _history(store, agent)[-1] == ("assistant", "All done.")


@pytest.mark.asyncio
async def test_stop_cancels_a_running_helper_agent(web_agent):
    agent, web, _mq, store, client = web_agent
    client.chat.completions.create = AsyncMock(
        side_effect=[
            _tool_turn("helper_agent", {"prompt": "slow job"}),
            _tool_turn("bash", {"command": "sleep 100"}),
        ]
    )
    started = asyncio.Event()

    async def run_tool(tool_name, tool_args):
        if tool_name == "helper_agent":
            return await _real_run_tool(tool_name=tool_name, tool_args=tool_args)
        started.set()
        await asyncio.sleep(100)
        return "never"

    with patch("app.core.tool_calls.run_tool", side_effect=run_tool):
        turn = asyncio.create_task(agent.agent_loop("go"))
        await started.wait()
        web.stopped = True
        assert await asyncio.wait_for(turn, timeout=2) == STOPPED_REPLY
    assert _history(store, agent)[-1] == ("assistant", STOPPED_REPLY)


def _helper(parent=None):
    with patch("app.core.agent.Client"):
        return HelperAgent(parent=parent)


class _Parent(Agent):
    async def agent_loop(self, message, metadata=None):
        return ""


def test_helpers_are_numbered_per_parent_and_stop_with_it():
    with patch("app.core.agent.Client"):
        parent = _Parent()
    first, second = _helper(parent), _helper(parent)
    assert (first.label, second.label) == ("helper 1", "helper 2")
    assert _helper().label == "helper"
    assert first._should_stop() is False
    parent._should_stop = lambda: True
    assert first._should_stop() is True


@pytest.mark.asyncio
async def test_stopped_helper_says_it_did_not_finish():
    with patch("app.core.agent.Client"):
        parent = _Parent()
    parent._should_stop = lambda: True
    helper = _helper(parent)
    helper.client.chat.completions.create = AsyncMock(
        return_value=_tool_turn("read_file", {"path": "a"})
    )
    with patch("app.core.tool_calls.run_tool", new=AsyncMock(return_value="x")):
        result = await helper.run("job")
    assert result.startswith(STOPPED_REPLY)


@pytest.mark.asyncio
async def test_helper_reporting_failure_does_not_break_the_helper():
    with patch("app.core.agent.Client"):
        parent = _Parent()
    parent._on_tool_start = AsyncMock(side_effect=RuntimeError("UI gone"))
    helper = _helper(parent)
    helper.client.chat.completions.create = AsyncMock(
        side_effect=[_tool_turn("read_file", {"path": "a"}), _reply("done")]
    )
    with patch("app.core.tool_calls.run_tool", new=AsyncMock(return_value="x")):
        assert await helper.run("job") == "done"


@pytest.mark.asyncio
async def test_cli_failed_turn_stores_the_error_as_reply(tmp_path):
    from app.cli.cli_agent import CliAgent
    from app.infra.conversations import ConversationStore
    from app.infra.message_history import MessageHistory

    db = tmp_path / "app.db"
    store = ConversationStore(db_path=db)
    with (
        patch("app.core.agent.Client"),
        patch("app.cli.cli_agent.ConversationStore", return_value=store),
        patch(
            "app.cli.cli_agent.MessageHistory",
            return_value=MessageHistory("cli", db_path=db),
        ),
        patch("app.cli.cli_agent.get_default_sys_prompt", return_value=""),
    ):
        agent = CliAgent(ui=MagicMock())
        agent.client.chat.completions.create = AsyncMock(side_effect=ValueError("bad"))
        with pytest.raises(ValueError):
            await agent.agent_loop("hi")
    assert _history(store, agent) == [("user", "hi"), ("assistant", "[Error: bad]")]


def test_named_helpers_get_unique_clean_labels():
    with patch("app.core.agent.Client"):
        parent = _Parent()
    labels = [
        parent.next_helper_label("docs  research"),
        parent.next_helper_label("docs research"),
        parent.next_helper_label("bad\x1b[31m\nname"),
        parent.next_helper_label("x" * 100),
        parent.next_helper_label("   "),
        parent.next_helper_label(),
        parent.next_helper_label(5),  # a model may send a number
    ]
    assert labels == [
        "docs research",
        "docs research 2",
        "bad [31m name",
        "x" * 40,
        "helper 1",
        "helper 2",
        "5",
    ]


@pytest.mark.asyncio
async def test_helper_agent_tool_name_is_shown(web_agent):
    agent, _web, mq, _store, client = web_agent
    client.chat.completions.create = AsyncMock(
        side_effect=[
            _tool_turn("helper_agent", {"prompt": "p", "name": "price check"}),
            _tool_turn("read_file", {"path": "a.txt"}),
            _reply("found"),
            _reply("done"),
        ]
    )

    async def run_tool(tool_name, tool_args):
        if tool_name == "helper_agent":
            return await _real_run_tool(tool_name=tool_name, tool_args=tool_args)
        return "text"

    with patch("app.core.tool_calls.run_tool", side_effect=run_tool):
        await agent.agent_loop("go")
    assert "> price check › read_file [a.txt]..." in [m.content for m in _outgoing(mq)]


def test_repeated_long_helper_name_stays_within_limit():
    from app.core.agent import MAX_HELPER_NAME_CHARS

    with patch("app.core.agent.Client"):
        parent = _Parent()
    first = parent.next_helper_label("y" * 60)
    second = parent.next_helper_label("y" * 60)
    assert len(first) == len(second) == MAX_HELPER_NAME_CHARS
    assert second.endswith(" 2") and second != first


@pytest.mark.asyncio
async def test_cancelled_turn_waits_for_its_cleanup(web_agent):
    """A turn cancelled from outside (restart) lets its tool's cleanup finish
    before the interrupted reply is stored."""
    agent, _web, _mq, store, client = web_agent
    client.chat.completions.create = AsyncMock(
        side_effect=[_tool_turn("bash", {"command": "sleep 100"})]
    )
    started = asyncio.Event()
    events = []

    async def slow_tool(**_kwargs):
        started.set()
        try:
            await asyncio.sleep(100)
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)  # cleanup that takes a moment
            events.append("cleaned up")
            raise

    real_store = agent._store_unfinished_turn

    def store_unfinished(*args, **kwargs):
        events.append("stored")
        real_store(*args, **kwargs)

    with (
        patch("app.core.tool_calls.run_tool", side_effect=slow_tool),
        patch.object(agent, "_store_unfinished_turn", side_effect=store_unfinished),
    ):
        turn = asyncio.create_task(agent.agent_loop("go"))
        await started.wait()
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn
    assert events == ["cleaned up", "stored"]
    assert _history(store, agent)[-1] == ("assistant", INTERRUPTED_REPLY)


def test_tui_shows_the_helper_label_on_its_results():
    from app.cli.tui import Tui

    printed = []
    tui = Tui.__new__(Tui)
    tui._interrupting = False
    tui.print = lambda text: printed.append(str(text))
    tui._set_activity = lambda _activity: None
    tui.tool_result("bash", "ok", label="docs research")
    tui.tool_result("bash", "ok")
    assert printed[0].startswith("  ⎿ [docs research] ")
    assert printed[1].startswith("  ⎿ ") and "[" not in printed[1]


@pytest.mark.asyncio
async def test_stop_counts_even_if_the_loop_swallows_the_cancel(web_agent):
    agent, web, _mq, _store, _client = web_agent

    async def stubborn():
        try:
            await asyncio.sleep(100)
        except asyncio.CancelledError:
            return "finished anyway"

    from app.core.agent import TurnStopped

    task = asyncio.create_task(agent._run_stoppable(stubborn()))
    await asyncio.sleep(0.05)
    web.stopped = True
    with pytest.raises(TurnStopped):
        await asyncio.wait_for(task, timeout=2)


@pytest.mark.asyncio
async def test_stop_ends_in_bounded_time_if_the_loop_ignores_the_cancel(web_agent):
    """The stop ends in bounded time; the leftover loop keeps seeing the stop
    after the channel flag is cleared, and the next turn waits for it."""
    from app.core.agent import TurnStopped

    agent, web, _mq, _store, _client = web_agent
    stubborn = True
    saw_stop = []

    async def ignores_cancel():
        while True:
            try:
                await asyncio.sleep(100)
            except asyncio.CancelledError:
                saw_stop.append(agent._should_stop())
                if not stubborn:
                    raise

    with patch("app.core.background_agent.CANCEL_WAIT_SECS", 0.1):
        task = asyncio.create_task(agent._run_stoppable(ignores_cancel()))
        await asyncio.sleep(0.05)
        web.stopped = True
        with pytest.raises(TurnStopped):
            await asyncio.wait_for(task, timeout=2)
        web.clear_stopped()  # what _run_turn does
        assert agent._should_stop() is True  # still stopped for the leftover

        # a new turn is refused (nothing stored) while the leftover runs
        with pytest.raises(RuntimeError, match="still finishing"):
            await agent.agent_loop("next")
        assert _history(_store, agent) == []

        stubborn = False
        await agent._wait_for_leftover()  # cancels it again; now it ends
    await asyncio.sleep(0)
    assert agent._leftover is None
    assert agent._should_stop() is False
    assert saw_stop and all(saw_stop)

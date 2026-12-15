"""Turn lifecycle in the web UI: working state, replies, stop, errors, tabs.

A turn is: the user sends a message, the UI shows it is working (dots, Stop
button, conversation switching locked), status lines and the reply arrive,
and the UI goes idle again. Every tab shares the bot's one agent, so every
tab follows the turn.
"""

import re

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.e2e

LOCKED_MSG = "The agent is still working"


def test_reply_ends_the_turn(chat, fake_llm):
    step = fake_llm.hold("Hello there")

    chat.send("hi")

    expect(chat.user_messages).to_have_text(["hi"])
    step.wait_started()
    chat.expect_working()
    expect(chat.input).to_have_value("")

    step.release()

    expect(chat.ai_messages).to_have_text(["Hello there"])
    chat.expect_idle()
    expect(chat.trajectory_buttons(chat.ai_rows.last)).to_have_count(1)


def test_status_lines_arrive_before_the_reply(chat, fake_llm):
    fake_llm.tool_call(
        "calculator",
        {"command": "add", "argument1": 2, "argument2": 3},
        text="Let me add those",
    )
    step = fake_llm.hold("The answer is 5")

    chat.send("what is 2+3?")

    step.wait_started()
    expect(chat.ai_messages).to_have_text(
        ["Let me add those", re.compile(r"calculator \[add\]")]
    )
    chat.expect_working()

    step.release()

    expect(chat.ai_messages).to_have_count(3)
    expect(chat.ai_messages.last).to_have_text("The answer is 5")
    chat.expect_idle()
    # Only the reply gets the download, not the status lines.
    expect(chat.trajectory_buttons()).to_have_count(1)
    expect(chat.trajectory_buttons(chat.ai_rows.last)).to_have_count(1)


def test_stop_button_cancels_the_turn(chat, fake_llm):
    step = fake_llm.hold("never shown")
    chat.send("take your time")
    step.wait_started()
    chat.expect_working()

    chat.stop_button.click()

    expect(chat.stop_button).to_have_accessible_name("Stopping…")
    expect(chat.stop_button).to_be_disabled()
    chat.expect_idle()
    expect(chat.system_messages.last).to_have_text("Stopped.")
    expect(chat.ai_messages).to_have_count(0)
    expect(chat.trajectory_buttons()).to_have_count(0)

    # The stop doesn't carry over: the next turn runs normally.
    fake_llm.reply("Back again")
    chat.send("hello?")
    expect(chat.ai_messages).to_have_text(["Back again"])
    chat.expect_idle()
    expect(chat.stop_button).to_have_attribute("aria-label", "Stop")


def test_typed_stop_while_idle_does_nothing(chat):
    chat.send("/stop")

    expect(chat.system_messages.last).to_have_text("Nothing to stop.")
    chat.expect_idle()


def test_model_error_ends_the_turn(chat, fake_llm):
    fake_llm.fail("model exploded")

    chat.send("hi")

    expect(chat.ai_messages.last).to_contain_text("model exploded")
    chat.expect_idle()


def test_switching_conversations_is_locked_during_a_turn(bot_unstarted, page, fake_llm):
    from tests.e2e.conftest import ChatPage  # pylint: disable=import-outside-toplevel

    bot_unstarted.seed_conversation(
        "Other chat", [("user", "old question")], channel="telegram"
    )
    bot_unstarted.seed_conversation("Main chat")
    bot_unstarted.start()
    chat = ChatPage(page, bot_unstarted).open()
    expect(chat.new_button).to_be_enabled()
    step = fake_llm.hold("Done.")

    chat.send("work on this")
    step.wait_started()

    expect(chat.new_button).to_be_disabled()
    chat.conversation("Other chat").click()
    expect(chat.system_messages.last).to_contain_text(LOCKED_MSG)
    chat.send("/new")
    expect(chat.system_messages).to_have_count(2)
    expect(chat.user_messages).to_have_text(
        ["work on this"]
    )  # still on this conversation

    step.release()

    expect(chat.ai_messages).to_have_text(["Done."])
    expect(chat.new_button).to_be_enabled()
    chat.conversation("Other chat").click()
    expect(chat.user_messages).to_have_text(["old question"])


def test_other_tab_follows_the_turn(chat, new_tab, fake_llm):
    other = new_tab()
    step = fake_llm.hold("Hello both")

    chat.send("hi from tab one")
    step.wait_started()

    other.expect_working()
    expect(other.user_messages).to_have_text(["hi from tab one"])

    step.release()

    expect(other.ai_messages).to_have_text(["Hello both"])
    other.expect_idle()
    expect(chat.ai_messages).to_have_text(["Hello both"])


def test_stop_from_another_tab(chat, new_tab, fake_llm):
    other = new_tab()
    step = fake_llm.hold("never shown")
    chat.send("long job")
    step.wait_started()
    other.expect_working()

    other.stop_button.click()

    for tab in (chat, other):
        tab.expect_idle()
        expect(tab.system_messages.last).to_have_text("Stopped.")
        expect(tab.ai_messages).to_have_count(0)


def test_tab_opened_mid_turn_catches_up(chat, new_tab, fake_llm):
    fake_llm.tool_call(
        "calculator", {"command": "factorial", "argument1": 5}, text="Working on it"
    )
    step = fake_llm.hold("120")
    chat.send("5!")
    step.wait_started()
    expect(chat.ai_messages).to_have_count(2)

    late = new_tab()

    late.expect_working()
    expect(late.user_messages).to_have_text(["5!"])
    expect(late.ai_messages).to_have_text(
        ["Working on it", re.compile(r"calculator \[factorial\]")]
    )

    step.release()

    expect(late.ai_messages).to_have_count(3)
    expect(late.ai_messages.last).to_have_text("120")
    late.expect_idle()
    expect(late.trajectory_buttons(late.ai_rows.last)).to_have_count(1)


def test_reload_mid_turn_catches_up(chat, fake_llm):
    step = fake_llm.hold("still here")
    chat.send("hi")
    step.wait_started()

    chat.page.reload()
    chat.wait_connected()

    chat.expect_working()
    expect(chat.user_messages).to_have_text(["hi"])

    step.release()

    expect(chat.ai_messages).to_have_text(["still here"])
    chat.expect_idle()


def test_reload_after_the_turn_shows_it_once(chat, fake_llm):
    fake_llm.reply("Hello there")
    chat.send("hi")
    expect(chat.ai_messages).to_have_text(["Hello there"])
    chat.expect_idle()

    chat.page.reload()
    chat.wait_connected()

    expect(chat.user_messages).to_have_text(["hi"])
    expect(chat.ai_messages).to_have_text(["Hello there"])
    chat.expect_idle()
    expect(chat.trajectory_buttons(chat.ai_rows.last)).to_have_count(1)
